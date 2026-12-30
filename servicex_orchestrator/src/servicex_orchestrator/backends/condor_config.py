"""Settings for transformer pilots on an HTCondor pool, read from a JSON file.

Like `pod_config.py`: Helm renders the file (`<release>-orchestrator-transformer`
ConfigMap) and the orchestrator reads it at start-up (`TRANSFORMER_CONFIG_FILE`).
What depends on the pool is in the `htcondor` block, from `orchestrator.htcondor` in
the values. The object-store credentials come from the orchestrator's environment.
"""

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from servicex_orchestrator.backends.pod_config import (
    DEFAULT_SIDECAR_COMMAND,
    ObjectStoreConfig,
)
from servicex_orchestrator.backends.xcache import VPSConfig

# The submit commands the backend sets itself, which `submit` must not override
RESERVED_SUBMIT_COMMANDS = frozenset(
    {
        "arguments",
        "error",
        "executable",
        "initialdir",
        "job_max_vacate_time",
        "leave_in_queue",
        "on_exit_hold",
        "on_exit_hold_reason",
        "output",
        "periodic_remove",
        "request_cpus",
        "request_disk",
        "request_memory",
        "requirements",
        "should_transfer_files",
        "transfer_input_files",
        "transfer_output_files",
        "when_to_transfer_output",
        "+servicexgeneration",
        "+servicexrequestid",
        "my.servicexgeneration",
        "my.servicexrequestid",
    }
)


@dataclass(frozen=True)
class CondorVectorConfig:
    """The Vector that each job runs, to send the pilot's logs to the aggregator."""

    image: str
    # Its config, as the orchestrator sees it. The chart renders all of it.
    config_file: str
    log_level: str = "warn"
    # Vector starts a thread for each core of the machine otherwise
    threads: int = 2

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CondorVectorConfig":
        return cls(
            image=data["image"],
            config_file=data["config_file"],
            log_level=data.get("log_level") or cls.log_level,
            threads=int(data.get("threads") or cls.threads),
        )


@dataclass(frozen=True)
class HTCondorPilotConfig:
    collector: str
    schedd: str
    # The IDTOKEN, with READ and WRITE on the schedd. Read again for every call, so a
    # renewed one is picked up.
    token_file: str
    sidecar_image: str
    # Where the pilots reach Temporal from the worker nodes
    temporal_address: str
    temporal_namespace: str
    # Directory with the pilots' client certificate for an mTLS frontend (`tls.crt`,
    # `tls.key`), and the file in it of the CA that signed the server's certificate.
    # None: plaintext, and the system roots.
    temporal_tls_dir: Optional[str] = None
    temporal_tls_ca_key: Optional[str] = None
    sidecar_command: tuple[str, ...] = DEFAULT_SIDECAR_COMMAND
    # Turns an image's name into what Apptainer runs. {image} is the name itself, and
    # {slug} the name with every `/`, `:` and `@` made `_`, for a file name.
    image_template: str = "docker://{image}"
    # Options and extra binds (`source[:destination[:options]]`) of the science
    # container, and the home and working directory its image expects
    apptainer_options: tuple[str, ...] = ("--fakeroot", "--no-home")
    binds: tuple[str, ...] = ()
    science_home: str = "/root"
    science_workdir: str = "/servicex"
    # A directory the worker nodes can write to, for `result-destination: volume`.
    # Each request gets a subdirectory. None: that destination is refused.
    results_dir: Optional[str] = None
    # A directory the worker nodes can write to, for a copy of each pilot's log:
    # <logs_dir>/<request id>/<pilot name>.log. None: only the job's own output.
    logs_dir: Optional[str] = None
    # None: the pilots' logs don't go to the request's log grid
    vector: Optional[CondorVectorConfig] = None
    cpus: str = "1"
    memory: str = "4GB"
    disk: str = "20GB"
    # The images' CPU type, as in the machines' Arch attribute. Always sent: the
    # bindings otherwise ask for the orchestrator's own.
    arch: str = "X86_64"
    # Another ClassAd expression the machine has to match
    requirements: Optional[str] = None
    # Other submit commands, such as accounting_group
    submit: dict = field(default_factory=dict)
    # How long a failed pilot stays on hold, counting as live, before it is removed:
    # what keeps a bad node or image from getting new pilots on every reconcile
    hold_seconds: int = 300
    # How long a finished pilot stays in the queue. Its spool directory holds the
    # object store's credentials until then, so keep it short.
    finished_seconds: int = 600
    # Time the pilot gets on condor_rm or eviction to finish the file in hand
    termination_grace_period_seconds: int = 5 * 60
    output_dir: str = "/servicex/output"
    instance_name: str = "Unknown"
    log_level: str = "INFO"
    # The grid proxy, as the orchestrator sees it. None for none.
    x509_proxy_file: Optional[str] = None
    # Where the orchestrator mounts the volume of generated code
    # (backends/generated_code.py)
    generated_code_root: str = "/servicex/generated-code"
    cache_prefix: Optional[str] = None
    cache_vps: Optional[VPSConfig] = None
    object_store: Optional[ObjectStoreConfig] = None
    idle_timeout_seconds: int = 120
    # None for no limit but the proxy's
    max_lifetime_seconds: Optional[int] = None
    # Backstop on how long a pilot runs
    active_deadline_seconds: int = 24 * 60 * 60

    def __post_init__(self) -> None:
        if not re.search(r"\{(image|slug)\}", self.image_template):
            raise ValueError(
                "The HTCondor image template needs {image} or {slug} in it: "
                f"{self.image_template!r}"
            )
        reserved = sorted(
            name for name in self.submit if name.lower() in RESERVED_SUBMIT_COMMANDS
        )
        if reserved:
            raise ValueError(
                "ServiceX sets these HTCondor submit commands itself: "
                + ", ".join(reserved)
            )

    def image_source(self, image: str) -> str:
        """What Apptainer runs for `image`: a URI to pull, or a path."""
        # Not str.format: a stray brace in the template isn't an error
        return self.image_template.replace(
            "{slug}", re.sub(r"[/:@]", "_", image)
        ).replace("{image}", image)

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], env: Mapping[str, str] = os.environ
    ) -> "HTCondorPilotConfig":
        condor = data["htcondor"]
        temporal = data["temporal"]
        sidecar = data["sidecar"]
        pilot = data.get("pilot") or {}
        generated_code = data.get("generated_code") or {}

        def given(source: Mapping[str, Any], **names: Any) -> dict[str, Any]:
            """The settings the file has, converted; the rest keep their default."""
            return {
                name: convert(source[name])
                for name, convert in names.items()
                if source.get(name) is not None
            }

        return cls(
            collector=condor["collector"],
            schedd=condor["schedd"],
            token_file=condor["token_file"],
            sidecar_image=sidecar["image"],
            sidecar_command=tuple(sidecar.get("command") or DEFAULT_SIDECAR_COMMAND),
            temporal_address=temporal["address"],
            temporal_namespace=temporal["namespace"],
            temporal_tls_dir=temporal.get("tls_dir") or None,
            temporal_tls_ca_key=temporal.get("tls_ca_key") or None,
            requirements=condor.get("requirements") or None,
            results_dir=condor.get("results_dir") or None,
            logs_dir=condor.get("logs_dir") or None,
            vector=(
                CondorVectorConfig.from_dict(data["vector"])
                if data.get("vector")
                else None
            ),
            x509_proxy_file=data.get("x509_proxy_file") or None,
            cache_prefix=data.get("cache_prefix") or None,
            cache_vps=VPSConfig.from_dict(data.get("cache_vps")),
            object_store=ObjectStoreConfig.from_dict(data.get("object_store"), env),
            max_lifetime_seconds=int(pilot.get("max_lifetime_seconds") or 0) or None,
            log_level=str(data.get("log_level") or "INFO").upper(),
            **given(
                condor,
                image_template=str,
                apptainer_options=tuple,
                binds=tuple,
                science_home=str,
                science_workdir=str,
                cpus=str,
                memory=str,
                disk=str,
                arch=str,
                submit=dict,
                hold_seconds=int,
                finished_seconds=int,
                termination_grace_period_seconds=int,
            ),
            **given(data, output_dir=str, instance_name=str),
            **given(pilot, idle_timeout_seconds=int, active_deadline_seconds=int),
            **(
                {"generated_code_root": generated_code["root"]}
                if generated_code.get("root")
                else {}
            ),
        )

    @classmethod
    def from_file(
        cls, path: str, env: Mapping[str, str] = os.environ
    ) -> "HTCondorPilotConfig":
        with open(path) as f:
            return cls.from_dict(json.load(f), env)
