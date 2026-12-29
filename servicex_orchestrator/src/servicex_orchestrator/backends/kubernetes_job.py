"""Transformer pilots as single-pod Kubernetes Jobs (plan §4.4).

The pod is the one `servicex_app.transformer_manager.TransformerManager` builds for a
Deployment today (science container, sidecar, Vector, x509, CVMFS and output volumes),
ported here because the orchestrator doesn't import the app. The differences:

- The generated code comes from the shared generated-code volume
  (`backends/generated_code.py`), not a ConfigMap.
- It's a Job that runs once: `backoffLimit: 0` and `restartPolicy: Never`, since
  Temporal, not Kubernetes, retries the file a dead pilot was holding.
- The sidecar is a Temporal pilot that polls `transform-<request_id>`, configured by
  environment (the pilot contract, `backends/pilot_contract.py`).
- Vector is a native sidecar (an init container with `restartPolicy: Always`), so
  Kubernetes stops it once the pilot and science containers exit and the Job can
  complete. Needs Kubernetes 1.29 or later.
"""

import asyncio
import json
import logging
from collections.abc import Mapping
from typing import Any, Optional

from kubernetes import client, config
from kubernetes.client.rest import ApiException
from kubernetes.config.config_exception import ConfigException

from servicex_orchestrator.backends.base import pilot_job_name
from servicex_orchestrator.backends.generated_code import (
    GENERATED_CODE_MOUNT,
    code_sub_path,
    delete_request_code,
)
from servicex_orchestrator.backends.pilot_contract import (
    POSIX_VOLUME_MOUNT,
    TEMPORAL_TLS_MOUNT,
    VOLUME_DEST,
    cache_env,
    object_store_env,
    pilot_env,
    science_command,
    shared_env,
)
from servicex_orchestrator.backends.pod_config import TransformerPodConfig
from servicex_orchestrator.backends.xcache import CachePrefixSource
from servicex_orchestrator.models import PoolSpec

logger = logging.getLogger(__name__)

REQUEST_ID_LABEL = "servicex/request-id"
GENERATION_LABEL = "servicex/generation"
# Job conditions after which a Job's pod is gone or going. SuccessCriteriaMet and
# FailureTarget come before Complete/Failed on Kubernetes 1.31+.
TERMINAL_JOB_CONDITIONS = frozenset(
    {"Complete", "Failed", "SuccessCriteriaMet", "FailureTarget"}
)


def request_selector(request_id: str) -> str:
    return f"{REQUEST_ID_LABEL}={request_id}"


def load_kube_config() -> None:
    """In-cluster credentials, or ~/.kube/config when running outside a cluster."""
    try:
        config.load_incluster_config()
    except ConfigException:
        config.load_kube_config()


# ----- pod template ---------------------------------------------------------------


def _env(name: str, value: Any) -> client.V1EnvVar:
    return client.V1EnvVar(name=name, value=str(value))


def _envs(values: Mapping[str, str]) -> list[client.V1EnvVar]:
    return [_env(name, value) for name, value in values.items()]


def _field_env(name: str, field_path: str) -> client.V1EnvVar:
    return client.V1EnvVar(
        name=name,
        value_from=client.V1EnvVarSource(
            field_ref=client.V1ObjectFieldSelector(field_path=field_path)
        ),
    )


def _volumes(
    spec: PoolSpec, cfg: TransformerPodConfig
) -> tuple[list[Any], list[client.V1VolumeMount]]:
    """Volumes of the pod, and the mounts shared by the sidecar and science containers.

    Site-provided volume sources (CVMFS) are plain dicts in Kubernetes' own shape; the
    API client sends them as they are.
    """
    volumes: list[Any] = [
        client.V1Volume(
            name="sidecar-volume", empty_dir=client.V1EmptyDirVolumeSource()
        )
    ]
    mounts = [client.V1VolumeMount(name="sidecar-volume", mount_path=cfg.output_dir)]

    if cfg.mount_local:
        for name, host_path, mount_path in (
            ("host-volume", "/mnt/servicex/transformer_sidecar/src", "/servicex"),
            (
                "host-scripts-volume",
                "/mnt/servicex/transformer_sidecar/scripts",
                "/servicex/scripts",
            ),
        ):
            volumes.append(
                client.V1Volume(
                    name=name,
                    host_path=client.V1HostPathVolumeSource(
                        path=host_path, type="DirectoryOrCreate"
                    ),
                )
            )
            mounts.append(client.V1VolumeMount(name=name, mount_path=mount_path))

    if cfg.x509_secret:
        volumes.append(
            client.V1Volume(
                name="x509-secret",
                secret=client.V1SecretVolumeSource(secret_name=cfg.x509_secret),
            )
        )
        mounts.append(
            client.V1VolumeMount(name="x509-secret", mount_path="/etc/grid-security-ro")
        )

    # The transformer code the code generator wrote for this request, on the shared
    # generated-code volume (backends/generated_code.py)
    if cfg.generated_code_claim and spec.generated_code_dir:
        volumes.append(
            client.V1Volume(
                name="generated-code",
                persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                    claim_name=cfg.generated_code_claim, read_only=True
                ),
            )
        )
        mounts.append(
            client.V1VolumeMount(
                name="generated-code",
                mount_path=GENERATED_CODE_MOUNT,
                sub_path=code_sub_path(spec.generated_code_dir),
                read_only=True,
            )
        )

    if cfg.host_mount:
        volumes.append(
            client.V1Volume(
                name="rootfiles",
                host_path=client.V1HostPathVolumeSource(path=cfg.host_mount),
            )
        )
        mounts.append(client.V1VolumeMount(name="rootfiles", mount_path="/data"))

    if cfg.cvmfs_volume:
        volumes.append({**cfg.cvmfs_volume, "name": "cvmfs"})
        mounts.append(
            client.V1VolumeMount(
                name="cvmfs",
                mount_path="/cvmfs",
                read_only=True,
                mount_propagation=(
                    "HostToContainer" if "hostPath" in cfg.cvmfs_volume else None
                ),
            )
        )

    if spec.result_destination == VOLUME_DEST:
        if cfg.persistence_claim:
            volumes.append(
                client.V1Volume(
                    name="posix-volume",
                    persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                        claim_name=cfg.persistence_claim
                    ),
                )
            )
        else:
            volumes.append(
                client.V1Volume(
                    name="posix-volume", empty_dir=client.V1EmptyDirVolumeSource()
                )
            )
        mounts.append(
            client.V1VolumeMount(name="posix-volume", mount_path=POSIX_VOLUME_MOUNT)
        )

    if cfg.vector:
        volumes += [
            client.V1Volume(
                name="vector-config",
                config_map=client.V1ConfigMapVolumeSource(name=cfg.vector.config_map),
            ),
            client.V1Volume(
                name="vector-data", empty_dir=client.V1EmptyDirVolumeSource()
            ),
        ]
    return volumes, mounts


def _shared_env(
    spec: PoolSpec, cfg: TransformerPodConfig, cache_prefix: Optional[str]
) -> list[client.V1EnvVar]:
    """Environment of both the sidecar and the science container."""
    env = [
        *_envs(shared_env(cfg)),
        _field_env("POD_NAME", "metadata.name"),
        _field_env("HOST_NAME", "spec.nodeName"),
    ]
    if cfg.vector:
        # The sidecar logs to the pod's own Vector
        env += [_env("VECTOR_HOST", "127.0.0.1"), _env("VECTOR_PORT", cfg.vector.port)]
    env += _envs(cache_env(cache_prefix))
    env += _envs(object_store_env(spec, cfg.object_store))
    return env


def _vector_container(
    spec: PoolSpec, cfg: TransformerPodConfig
) -> Optional[client.V1Container]:
    """Vector as a native sidecar: it tails the science container's logs off the
    shared volume and receives the pilot's over localhost.

    It has its own mount list: the science and sidecar containers share theirs, and
    Vector's config doesn't belong in them. No --watch-config: the watcher takes an
    inotify instance, and a node packed with pilots runs out of them.
    """
    vector = cfg.vector
    if vector is None:
        return None
    return client.V1Container(
        name="vector",
        image=vector.image,
        image_pull_policy=vector.pull_policy,
        restart_policy="Always",
        args=["--config", "/etc/vector/vector.yaml"],
        env=[
            _env("VECTOR_LOG", vector.log_level),
            # One thread per node core otherwise, and memory grows with threads
            _env("VECTOR_THREADS", vector.threads),
            # Interpolated by the vector config; Vector won't start without them
            _env("REQUEST_ID", spec.request_id),
            _field_env("POD_NAME", "metadata.name"),
            _field_env("HOST_NAME", "spec.nodeName"),
        ],
        volume_mounts=[
            # Writable: Vector deletes the science log chunks it has read
            client.V1VolumeMount(name="sidecar-volume", mount_path=cfg.output_dir),
            client.V1VolumeMount(
                name="vector-config", mount_path="/etc/vector", read_only=True
            ),
            client.V1VolumeMount(name="vector-data", mount_path="/vector-data-dir"),
        ],
        resources=client.V1ResourceRequirements(
            limits=vector.resources.get("limits"),
            requests=vector.resources.get("requests"),
        ),
    )


def build_pilot_job(
    spec: PoolSpec,
    generation: int,
    index: int,
    cfg: TransformerPodConfig,
    cache_prefix: Optional[str] = None,
) -> client.V1Job:
    """The Job for one pilot of the request. Pure: no API calls.

    `cache_prefix` is the pilot's CACHE_PREFIX; None for none.
    """
    volumes, mounts = _volumes(spec, cfg)
    container_env = _shared_env(spec, cfg, cache_prefix)
    sidecar_env = pilot_env(
        spec,
        cfg,
        tls=bool(cfg.temporal_tls_secret),
        tls_ca_key=cfg.temporal_tls_ca_key,
        output_subdir=cfg.persistence_subdir,
    )
    # The sidecar's alone: the science container runs the user's code, which must not
    # get hold of the Temporal client key.
    sidecar_mounts = list(mounts)
    if cfg.temporal_tls_secret:
        volumes.append(
            client.V1Volume(
                name="temporal-tls",
                secret=client.V1SecretVolumeSource(secret_name=cfg.temporal_tls_secret),
            )
        )
        sidecar_mounts.append(
            client.V1VolumeMount(
                name="temporal-tls", mount_path=TEMPORAL_TLS_MOUNT, read_only=True
            )
        )
    resources = client.V1ResourceRequirements(
        limits={"cpu": cfg.cpu_limit, "memory": cfg.memory_limit},
        requests={"cpu": cfg.cpu_request, "memory": cfg.memory_request},
    )

    sidecar = client.V1Container(
        name="sidecar",
        image=cfg.sidecar_image,
        image_pull_policy=cfg.sidecar_pull_policy,
        command=list(cfg.sidecar_command),
        env=container_env + _envs(sidecar_env),
        volume_mounts=sidecar_mounts,
        resources=resources,
    )
    science = client.V1Container(
        name="transformer",
        image=spec.image,
        image_pull_policy=cfg.science_pull_policy,
        command=["bash", "--login", "-c"],
        args=[science_command(spec, cfg.output_dir, bool(cfg.x509_secret))],
        env=container_env,
        volume_mounts=mounts,
        resources=resources,
    )
    vector = _vector_container(spec, cfg)

    labels = {
        "app": f"transformer-{spec.request_id}",
        REQUEST_ID_LABEL: spec.request_id,
        GENERATION_LABEL: str(generation),
    }
    pod_spec = client.V1PodSpec(
        restart_policy="Never",
        termination_grace_period_seconds=cfg.termination_grace_period_seconds,
        priority_class_name=cfg.priority_class,
        node_selector=cfg.node_selector or None,
        tolerations=cfg.tolerations or None,
        affinity=cfg.affinity or None,
        init_containers=[vector] if vector else None,
        containers=[sidecar, science],  # started in this order
        volumes=volumes,
    )
    return client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=client.V1ObjectMeta(
            name=pilot_job_name(spec.request_id, generation, index),
            namespace=cfg.namespace,
            labels=labels,
        ),
        spec=client.V1JobSpec(
            # Temporal retries the file; a restarted pod would only race it.
            backoff_limit=0,
            ttl_seconds_after_finished=cfg.ttl_seconds_after_finished,
            active_deadline_seconds=cfg.active_deadline_seconds,
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(
                    labels=labels, annotations=cfg.pod_annotations or None
                ),
                spec=pod_spec,
            ),
        ),
    )


def is_live(job: Mapping[str, Any]) -> bool:
    """Not finished. A Job whose pod is still Pending is live. `job` is the API's JSON."""
    conditions = job.get("status", {}).get("conditions") or []
    return not any(
        c["type"] in TERMINAL_JOB_CONDITIONS and c["status"] == "True"
        for c in conditions
    )


# ----- backend ----------------------------------------------------------------------


class KubernetesJobBackend:
    """WorkerBackend on Kubernetes Jobs, in the transformer namespace.

    The kubernetes client is synchronous, so each call runs in a thread. API errors
    other than the expected 404/409 propagate, and Temporal retries the activity.
    """

    def __init__(
        self,
        cfg: TransformerPodConfig,
        batch_api: Optional[client.BatchV1Api] = None,
        cache_prefix: Optional[CachePrefixSource] = None,
    ):
        self.cfg = cfg
        self.batch_api = batch_api or client.BatchV1Api()
        self.cache_prefix = cache_prefix or CachePrefixSource(
            cfg.cache_prefix, cfg.cache_vps
        )

    async def check_access(self) -> None:
        """Nothing to check: `load_kube_config` found the credentials."""

    async def count_live_pilots(self, request_id: str) -> int:
        jobs = await asyncio.to_thread(self._list_jobs, request_id)
        return sum(1 for job in jobs if is_live(job))

    def _list_jobs(self, request_id: str) -> list[dict[str, Any]]:
        """The request's Jobs as plain JSON. The client would build an object for every
        part of them, which holds the GIL for about 2 ms a Job, on every reconcile."""
        response = self.batch_api.list_namespaced_job(
            self.cfg.namespace,
            label_selector=request_selector(request_id),
            _preload_content=False,
        )
        return json.loads(response.data)["items"]

    async def launch_pilots(self, spec: PoolSpec, count: int, generation: int) -> None:
        # One lookup per launch; it may fetch the VPS liveness feed.
        cache_prefix = await asyncio.to_thread(self.cache_prefix.prefix)
        for index in range(count):
            job = build_pilot_job(spec, generation, index, self.cfg, cache_prefix)
            try:
                await asyncio.to_thread(
                    self.batch_api.create_namespaced_job, self.cfg.namespace, job
                )
            except ApiException as err:
                if err.status != 409:
                    raise
                # A retried launch: this pilot was created by an earlier attempt.
                logger.info(
                    "Pilot %s already exists",
                    job.metadata.name,
                    extra={"request_id": spec.request_id},
                )

    async def delete_pool(self, request_id: str) -> None:
        # Background propagation: pods get SIGTERM and their grace period.
        await asyncio.to_thread(
            self.batch_api.delete_collection_namespaced_job,
            self.cfg.namespace,
            label_selector=request_selector(request_id),
            propagation_policy="Background",
        )

    async def cleanup_request(self, request_id: str) -> None:
        await self.delete_pool(request_id)
        # The app's kubernetes-cleanup sweep catches what this misses (no root set,
        # or the orchestrator never got here).
        if self.cfg.generated_code_root:
            await asyncio.to_thread(
                delete_request_code, self.cfg.generated_code_root, request_id
            )
