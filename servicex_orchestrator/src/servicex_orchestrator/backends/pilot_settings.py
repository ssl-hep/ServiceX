"""The settings that transformer pilots have on every backend, read from a JSON file.

Helm renders the file (`<release>-orchestrator-transformer` ConfigMap) from the same
values the app's `TRANSFORMER_*` settings come from, and the orchestrator reads it at
start-up (`TRANSFORMER_CONFIG_FILE`). Keys are snake_case. What only one backend has is
in `pod_config.py` and `condor_config.py`.

The object-store credentials are not in the file: they come from the orchestrator's
environment (`MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`), set from the release's Secret.
"""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional, Self

from servicex_orchestrator.backends.xcache import VPSConfig

DEFAULT_SIDECAR_COMMAND = (
    "bash",
    "-c",
    "PYTHONPATH=/servicex/transformer_sidecar:$PYTHONPATH "
    "python /servicex/transformer_sidecar/pilot.py",
)


def given(source: Mapping[str, Any], **names: Any) -> dict[str, Any]:
    """The settings the file has, converted; the rest keep the dataclass's default."""
    return {
        name: convert(source[name])
        for name, convert in names.items()
        if source.get(name) is not None
    }


@dataclass(frozen=True)
class ObjectStoreConfig:
    url: str
    encrypt: Optional[bool] = None
    access_key: str = field(default="", repr=False)
    secret_key: str = field(default="", repr=False)

    @classmethod
    def from_dict(
        cls, data: Optional[Mapping[str, Any]], env: Mapping[str, str]
    ) -> Optional["ObjectStoreConfig"]:
        if not data:
            return None
        return cls(
            url=data["url"],
            encrypt=data.get("encrypt"),
            access_key=env.get("MINIO_ACCESS_KEY", ""),
            secret_key=env.get("MINIO_SECRET_KEY", ""),
        )


@dataclass(frozen=True, kw_only=True)
class PilotSettings:
    sidecar_image: str
    sidecar_command: tuple[str, ...] = DEFAULT_SIDECAR_COMMAND
    # Where the pilot reaches Temporal. Pilots poll transform-<request_id>.
    temporal_address: str
    temporal_namespace: str
    # For a frontend behind mTLS: the file, beside the pilots' client certificate, of the
    # CA that signed the server's. None: the system roots.
    temporal_tls_ca_key: Optional[str] = None
    # Shared by the sidecar and science containers; the science container's logs and
    # the transformed files are written under it.
    output_dir: str = "/servicex/output"
    instance_name: str = "Unknown"
    log_level: str = "INFO"
    # Where the orchestrator itself mounts the shared volume of generated code
    # (backends/generated_code.py)
    generated_code_root: Optional[str] = None
    # Static xCache prefix (comma-separated host:port list), or the VPS site whose
    # live xCaches to use instead (backends/xcache.py)
    cache_prefix: Optional[str] = None
    cache_vps: Optional[VPSConfig] = None
    object_store: Optional[ObjectStoreConfig] = None
    # A pilot exits after this long without work (passed to the pilot)
    idle_timeout_seconds: int = 120
    # A pilot takes no more files at this age (passed to the pilot). None for no limit.
    max_lifetime_seconds: Optional[int] = None
    # Backstop on a pilot's whole life; Temporal's own timeouts come first.
    active_deadline_seconds: int = 24 * 60 * 60
    # Time the pilot gets, when it is told to stop, to finish the file in hand
    termination_grace_period_seconds: int = 5 * 60

    @staticmethod
    def shared_settings(
        data: Mapping[str, Any], env: Mapping[str, str]
    ) -> dict[str, Any]:
        """What the file has of the fields above, for a subclass's `from_dict`. The
        termination grace period isn't here: each backend has it somewhere else."""
        sidecar = data["sidecar"]
        temporal = data["temporal"]
        pilot = data.get("pilot") or {}
        settings = {
            "sidecar_image": sidecar["image"],
            "temporal_address": temporal["address"],
            "temporal_namespace": temporal["namespace"],
            "temporal_tls_ca_key": temporal.get("tls_ca_key") or None,
            "cache_prefix": data.get("cache_prefix") or None,
            "cache_vps": VPSConfig.from_dict(data.get("cache_vps")),
            "object_store": ObjectStoreConfig.from_dict(data.get("object_store"), env),
            "max_lifetime_seconds": int(pilot.get("max_lifetime_seconds") or 0) or None,
            **given(data, output_dir=str, instance_name=str),
            **given(pilot, idle_timeout_seconds=int, active_deadline_seconds=int),
        }
        # Empty means unset for these
        if sidecar.get("command"):
            settings["sidecar_command"] = tuple(sidecar["command"])
        if data.get("log_level"):
            settings["log_level"] = str(data["log_level"]).upper()
        generated_code = data.get("generated_code") or {}
        if generated_code.get("root"):
            settings["generated_code_root"] = generated_code["root"]
        return settings

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], env: Mapping[str, str] = os.environ
    ) -> Self:
        raise NotImplementedError

    @classmethod
    def from_file(cls, path: str, env: Mapping[str, str] = os.environ) -> Self:
        with open(path) as f:
            return cls.from_dict(json.load(f), env)
