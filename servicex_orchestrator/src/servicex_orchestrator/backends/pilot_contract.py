"""What every transformer pilot is told, whichever backend launches it (plan §4.5).

Plain dicts and strings, so `kubernetes_job.py` can render them into a pod and
`htcondor.py` into the files of an HTCondor job.

The pilot contract: the sidecar gets TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE,
TEMPORAL_TASK_QUEUE, REQUEST_ID, RESULT_DESTINATION, RESULT_FORMAT, SHARED_DIR,
WORKER_IDLE_TIMEOUT_SECONDS, WORKER_GRACEFUL_SHUTDOWN_SECONDS and, when they apply,
WORKER_MAX_LIFETIME_SECONDS, OUTPUT_DIR (the volume destination) and TEMPORAL_TLS_CERT,
TEMPORAL_TLS_KEY and TEMPORAL_TLS_CA (file paths, for a frontend behind mTLS). With a
Vector beside it, the backend adds where that listens: VECTOR_HOST and VECTOR_PORT on
Kubernetes, VECTOR_SOCKET on HTCondor.

The object-store credentials have a function of their own: Kubernetes gives them to
both containers, HTCondor to the sidecar only.
"""

import os
from typing import Optional, Protocol

from servicex_orchestrator.config import transform_task_queue
from servicex_orchestrator.models import PoolSpec

OBJECT_STORE_DEST = "object-store"
VOLUME_DEST = "volume"
# Where the pilot finds the volume destination and its Temporal client certificate
POSIX_VOLUME_MOUNT = "/posix_volume"
TEMPORAL_TLS_MOUNT = "/etc/temporal-tls"
# The sidecar's Unix socket, in the shared directory. Keep in step with SOCKET_NAME
# in transformer_sidecar/science_container_command.py.
SIDECAR_SOCKET = "sidecar.sock"
# Of the time a pilot gets on SIGTERM, what it keeps for itself: to give an unfinished
# file back to Temporal and stop the science container before the SIGKILL.
SHUTDOWN_MARGIN_SECONDS = 30


class ObjectStore(Protocol):
    url: str
    encrypt: Optional[bool]
    access_key: str
    secret_key: str


class PilotConfig(Protocol):
    """What the contract needs of a backend's settings."""

    temporal_address: str
    temporal_namespace: str
    output_dir: str
    instance_name: str
    log_level: str
    idle_timeout_seconds: int
    max_lifetime_seconds: Optional[int]
    termination_grace_period_seconds: int


def shared_env(cfg: PilotConfig) -> dict[str, str]:
    """Environment of both the sidecar and the science container. The backend adds
    POD_NAME and HOST_NAME, which only it knows."""
    return {
        "BASH_ENV": "/servicex/.bashrc",
        "LOG_LEVEL": cfg.log_level,
        "INSTANCE_NAME": cfg.instance_name,
    }


def cache_env(cache_prefix: Optional[str]) -> dict[str, str]:
    return {"CACHE_PREFIX": cache_prefix} if cache_prefix else {}


def object_store_env(spec: PoolSpec, store: Optional[ObjectStore]) -> dict[str, str]:
    """The object store and its credentials; empty for the volume destination."""
    if spec.result_destination != OBJECT_STORE_DEST or not store:
        return {}
    env = {
        "MINIO_URL": store.url,
        "MINIO_ACCESS_KEY": store.access_key,
        "MINIO_SECRET_KEY": store.secret_key,
    }
    if store.encrypt is not None:
        env["MINIO_ENCRYPT"] = str(store.encrypt)
    return env


def graceful_shutdown_seconds(
    cfg: PilotConfig, margin: int = SHUTDOWN_MARGIN_SECONDS
) -> int:
    """How long the file in hand gets to finish after SIGTERM."""
    return max(cfg.termination_grace_period_seconds - margin, 0)


def pilot_env(
    spec: PoolSpec,
    cfg: PilotConfig,
    *,
    tls: bool,
    tls_ca_key: Optional[str],
    output_subdir: str,
    shutdown_margin: int = SHUTDOWN_MARGIN_SECONDS,
) -> dict[str, str]:
    """The sidecar's pilot contract.

    `tls`: the client certificate is at TEMPORAL_TLS_MOUNT, with the CA in the file
    `tls_ca_key`. `output_subdir` is where on the volume destination the output goes.
    """
    env = {
        "TEMPORAL_ADDRESS": cfg.temporal_address,
        "TEMPORAL_NAMESPACE": cfg.temporal_namespace,
        "TEMPORAL_TASK_QUEUE": transform_task_queue(spec.request_id),
        "REQUEST_ID": spec.request_id,
        "RESULT_DESTINATION": spec.result_destination,
        "RESULT_FORMAT": spec.result_format,
        "SHARED_DIR": cfg.output_dir,
        "WORKER_IDLE_TIMEOUT_SECONDS": str(cfg.idle_timeout_seconds),
        "WORKER_GRACEFUL_SHUTDOWN_SECONDS": str(
            graceful_shutdown_seconds(cfg, shutdown_margin)
        ),
    }
    if cfg.max_lifetime_seconds is not None:
        env["WORKER_MAX_LIFETIME_SECONDS"] = str(cfg.max_lifetime_seconds)
    if tls:
        env["TEMPORAL_TLS_CERT"] = os.path.join(TEMPORAL_TLS_MOUNT, "tls.crt")
        env["TEMPORAL_TLS_KEY"] = os.path.join(TEMPORAL_TLS_MOUNT, "tls.key")
        if tls_ca_key:
            env["TEMPORAL_TLS_CA"] = os.path.join(TEMPORAL_TLS_MOUNT, tls_ca_key)
    if spec.result_destination == VOLUME_DEST:
        env["OUTPUT_DIR"] = os.path.join(POSIX_VOLUME_MOUNT, output_subdir)
    return env


def science_command(spec: PoolSpec, output_dir: str, x509: bool) -> str:
    """What the science container runs, as the argument of `bash --login -c`."""
    command = " "
    if x509:
        # Wait for the sidecar to publish the proxy exporter, then keep it running
        command += (
            "until [ -f /servicex/output/scripts/proxy-exporter.sh ];"
            "do sleep 5;done &&"
            " /servicex/output/scripts/proxy-exporter.sh & sleep 5 && "
        )
    watch_path = os.path.join(output_dir, spec.request_id)
    socket_path = os.path.join(output_dir, SIDECAR_SOCKET)
    command += (
        f"cp /generated/transformer_capabilities.json {output_dir} && "
        "PYTHONPATH=/generated:$PYTHONPATH "
        f"bash {output_dir}/scripts/watch.sh "
        f"{spec.transformer_language} {spec.transformer_command} {watch_path} "
        f"{socket_path}"
    )
    return command
