"""Cluster settings for transformer pilot pods: `pilot_settings.py`, plus what only
Kubernetes has.

Kubernetes fragments a site writes in its values (`cvmfs_volume`, `tolerations`,
`affinity`, `vector.resources`) are kept verbatim in Kubernetes' own camelCase shape and
go into the pod spec as is.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from servicex_orchestrator.backends.pilot_settings import PilotSettings, given


@dataclass(frozen=True)
class VectorConfig:
    """The per-pod Vector that forwards the pilot's logs to the release's aggregator."""

    image: str
    config_map: str
    pull_policy: str = "IfNotPresent"
    port: int = 9000
    log_level: str = "info"
    threads: int = 2
    resources: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VectorConfig":
        return cls(
            image=data["image"],
            config_map=data["config_map"],
            **given(
                data,
                pull_policy=str,
                port=int,
                log_level=str,
                threads=int,
                resources=dict,
            ),
        )


@dataclass(frozen=True, kw_only=True)
class TransformerPodConfig(PilotSettings):
    namespace: str
    # Secret with the pilots' client certificate for an mTLS frontend (`tls.crt`,
    # `tls.key`, and the CA as `temporal_tls_ca_key`). None: plaintext.
    temporal_tls_secret: Optional[str] = None
    sidecar_pull_policy: str = "Always"
    science_pull_policy: str = "Always"
    cpu_limit: str = "1"
    cpu_request: str = "1"
    memory_limit: str = "4Gi"
    memory_request: str = "1Gi"
    x509_secret: Optional[str] = None
    cvmfs_volume: Optional[dict] = None
    # A host directory mounted at /data (the chart's `hostMount`)
    host_mount: Optional[str] = None
    # Dev only: mount the sidecar's source from the host
    mount_local: bool = False
    persistence_claim: Optional[str] = None
    persistence_subdir: str = ""
    # The PVC of generated code that the pilots mount. Without `generated_code_root`,
    # the orchestrator doesn't delete a finished request's directory from it.
    generated_code_claim: Optional[str] = None
    node_selector: dict = field(default_factory=dict)
    tolerations: list = field(default_factory=list)
    affinity: dict = field(default_factory=dict)
    pod_annotations: dict = field(default_factory=dict)
    priority_class: Optional[str] = None
    vector: Optional[VectorConfig] = None
    ttl_seconds_after_finished: int = 300

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], env: Mapping[str, str] = os.environ
    ) -> "TransformerPodConfig":
        sidecar = data["sidecar"]
        science = data.get("science") or {}
        resources = data.get("resources") or {}
        limits = resources.get("limits") or {}
        requests = resources.get("requests") or {}
        persistence = data.get("persistence") or {}
        generated_code = data.get("generated_code") or {}
        vector = data.get("vector")
        return cls(
            **cls.shared_settings(data, env),
            namespace=data["namespace"],
            temporal_tls_secret=data["temporal"].get("tls_secret") or None,
            sidecar_pull_policy=sidecar.get("pull_policy", cls.sidecar_pull_policy),
            science_pull_policy=science.get("pull_policy", cls.science_pull_policy),
            cpu_limit=str(limits.get("cpu", cls.cpu_limit)),
            cpu_request=str(requests.get("cpu", cls.cpu_request)),
            memory_limit=str(limits.get("memory", cls.memory_limit)),
            memory_request=str(requests.get("memory", cls.memory_request)),
            x509_secret=data.get("x509_secret") or None,
            cvmfs_volume=data.get("cvmfs_volume") or None,
            host_mount=data.get("host_mount") or None,
            persistence_claim=persistence.get("existing_claim") or None,
            persistence_subdir=persistence.get("subdir") or "",
            generated_code_claim=generated_code.get("existing_claim") or None,
            priority_class=data.get("priority_class") or None,
            vector=VectorConfig.from_dict(vector) if vector else None,
            **given(
                data,
                mount_local=bool,
                node_selector=dict,
                tolerations=list,
                affinity=dict,
                pod_annotations=dict,
            ),
            **given(
                data.get("pilot") or {},
                ttl_seconds_after_finished=int,
                termination_grace_period_seconds=int,
            ),
        )
