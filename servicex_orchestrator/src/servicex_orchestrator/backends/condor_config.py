"""Settings for transformer pilots on an HTCondor pool: `pilot_settings.py`, plus what
only HTCondor has. That is mostly in the file's `htcondor` block, from
`orchestrator.htcondor` in the values.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from servicex_orchestrator.backends.pilot_settings import PilotSettings, given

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


@dataclass(frozen=True, kw_only=True)
class HTCondorPilotConfig(PilotSettings):
    collector: str
    schedd: str
    # The IDTOKEN, with READ and WRITE on the schedd. Read again for every call, so a
    # renewed one is picked up.
    token_file: str
    # Directory with the pilots' client certificate for an mTLS frontend (`tls.crt`,
    # `tls.key`, and the CA as `temporal_tls_ca_key`). None: plaintext.
    temporal_tls_dir: Optional[str] = None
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
    # The grid proxy, as the orchestrator sees it. None for none.
    x509_proxy_file: Optional[str] = None
    # Always set: the orchestrator sends the code with the jobs
    generated_code_root: str = "/servicex/generated-code"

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
        return cls(
            **cls.shared_settings(data, env),
            collector=condor["collector"],
            schedd=condor["schedd"],
            token_file=condor["token_file"],
            temporal_tls_dir=data["temporal"].get("tls_dir") or None,
            requirements=condor.get("requirements") or None,
            results_dir=condor.get("results_dir") or None,
            logs_dir=condor.get("logs_dir") or None,
            vector=(
                CondorVectorConfig.from_dict(data["vector"])
                if data.get("vector")
                else None
            ),
            x509_proxy_file=data.get("x509_proxy_file") or None,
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
        )
