from sqlalchemy.ext.asyncio import AsyncEngine

from servicex_orchestrator.activities.datasets import DatasetActivities
from servicex_orchestrator.activities.diagnosis import DiagnosisActivities
from servicex_orchestrator.activities.files import FileActivities
from servicex_orchestrator.activities.health import ping
from servicex_orchestrator.activities.lookup import start_dataset_lookup
from servicex_orchestrator.activities.pool import PoolActivities
from servicex_orchestrator.activities.request_status import RequestActivities
from servicex_orchestrator.backends.base import WorkerBackend
from servicex_orchestrator.config import (
    KUBERNETES_BACKEND,
    WORKER_BACKENDS,
    Settings,
)


def build_backend(settings: Settings) -> WorkerBackend:
    """The WorkerBackend WORKER_BACKEND names. Raises ValueError on a bad setting,
    so a misconfigured orchestrator fails at start-up, not on its first request."""
    if settings.worker_backend not in WORKER_BACKENDS:
        raise ValueError(
            f"Unknown WORKER_BACKEND {settings.worker_backend!r}; "
            f"expected one of {', '.join(WORKER_BACKENDS)}"
        )
    if not settings.transformer_config_file:
        raise ValueError(
            f"WORKER_BACKEND={settings.worker_backend} needs TRANSFORMER_CONFIG_FILE, "
            "the pilots' settings"
        )
    # Each is imported only when it is used: neither needs the other's client
    if settings.worker_backend == KUBERNETES_BACKEND:
        from servicex_orchestrator.backends.kubernetes_job import (
            KubernetesJobBackend,
            load_kube_config,
        )
        from servicex_orchestrator.backends.pod_config import TransformerPodConfig

        cfg = TransformerPodConfig.from_file(settings.transformer_config_file)
        load_kube_config()
        return KubernetesJobBackend(cfg)

    from servicex_orchestrator.backends.condor_config import HTCondorPilotConfig
    from servicex_orchestrator.backends.htcondor import HTCondorBackend

    return HTCondorBackend(
        HTCondorPilotConfig.from_file(settings.transformer_config_file)
    )


def build_db_activities(engine: AsyncEngine) -> list:
    """The activities that read and write the ServiceX Postgres."""
    return [
        *DatasetActivities(engine).all(),
        *RequestActivities(engine).all(),
        *FileActivities(engine).all(),
        *DiagnosisActivities(engine).all(),
    ]


__all__ = [
    "DatasetActivities",
    "DiagnosisActivities",
    "FileActivities",
    "PoolActivities",
    "RequestActivities",
    "build_backend",
    "build_db_activities",
    "ping",
    "start_dataset_lookup",
]
