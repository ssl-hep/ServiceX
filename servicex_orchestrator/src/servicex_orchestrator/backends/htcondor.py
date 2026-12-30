"""Transformer pilots as jobs on an HTCondor pool (plan §4.5).

A pilot is a vanilla-universe job that runs `condor_pilot.sh`, which does what the pod
does for `kubernetes_job.py`: it starts the sidecar and the science container under
Apptainer, sharing a directory, and ends when they do. The jobs go to a remote schedd,
authenticated with an IDTOKEN, and carry their input files with them (`spool`), so the
worker nodes need nothing from the cluster but Temporal and the object store.

- Every schedd call is a process of its own (`condor_client.py` says why).
- The jobs carry ServiceXRequestId and ServiceXGeneration, which is how the methods
  below find them.
- Credentials travel as input files, never in the job's environment or arguments, which
  `condor_q -l` shows to every user of the schedd.
- A failed pilot goes on hold and counts as live until it is removed (`hold_seconds`).
  Without that, a bad node or image would get new pilots on every reconcile.
"""

import asyncio
import logging
import os
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Optional

from cryptography import x509

from servicex_orchestrator.backends.condor_client import CondorClient, CondorError
from servicex_orchestrator.backends.condor_config import HTCondorPilotConfig
from servicex_orchestrator.backends.condor_watch import (
    ATTRIBUTES,
    COMPLETED,
    HELD,
    IDLE,
    REMOVED,
    RUNNING,
    SPOOLING_HOLD_CODE,
    SUSPENDED,
    TRANSFERRING_OUTPUT,
    PilotWatcher,
    pilot_name,
)
from servicex_orchestrator.backends.generated_code import (
    check_dir_name,
    delete_request_code,
)
from servicex_orchestrator.backends.pilot_contract import (
    SHUTDOWN_MARGIN_SECONDS,
    VOLUME_DEST,
    cache_env,
    graceful_shutdown_seconds,
    object_store_env,
    pilot_env,
    science_command,
    shared_env,
)
from servicex_orchestrator.backends.xcache import CachePrefixSource
from servicex_orchestrator.models import PoolSpec

logger = logging.getLogger(__name__)

WRAPPER = Path(__file__).with_name("condor_pilot.sh")
CODE_ZIP = "generated.zip"
PROXY_FILE = "x509up"
TLS_FILES = ("tls.crt", "tls.key")

VECTOR_CONFIG = "vector.yaml"
# The job's Vector, seen from the containers. The first is in the chart's config of it too
# (orchestrator/_condor-vector.tpl), and condor_pilot.sh binds the directories.
VECTOR_SOCKET = "/run/servicex-vector/vector.sock"
VECTOR_CONFIG_MOUNT = "/etc/vector/vector.yaml"
# How long Vector may hold up the pilot before it goes on without: Vector is pulled and
# started first
VECTOR_PULL_SECONDS = 5 * 60
VECTOR_START_SECONDS = 30
# Vector stops last. After the sidecar's exit it gets this long to read what is left. It
# tries a file that has been quiet for 10 s only every 10 s, and sleeps up to 2 s between
# two rounds, so with less it misses what a quiet container says at its end.
VECTOR_DRAIN_SECONDS = 13
# Then, on SIGTERM, this long to send it. The kill comes 2 s later.
VECTOR_SHUTDOWN_SECONDS = 5
VECTOR_KILL_SECONDS = VECTOR_SHUTDOWN_SECONDS + 2
# More than SHUTDOWN_MARGIN_SECONDS: with Vector the wrapper needs up to 15 s for a stuck
# sidecar, 9 s for a stuck science container and 20 s for Vector. That is 4 s over, but
# the first two hardly ever come together. If they do, Vector gets less time to read.
VECTOR_SHUTDOWN_MARGIN_SECONDS = 40
# On condor_rm it is told to stop at most this long after the sidecar's grace period, so
# that 2 s are left for the copy of the log
VECTOR_STOP_BY_SECONDS = VECTOR_SHUTDOWN_MARGIN_SECONDS - VECTOR_KILL_SECONDS - 2

LIVE_STATUSES = frozenset({IDLE, RUNNING, HELD, TRANSFERRING_OUTPUT, SUSPENDED})
# A job whose input files are still being spooled is removed after this long, in case no
# retried launch gets to it. Longer than a launch may take.
SPOOLING_HOLD_SECONDS = 15 * 60
# A pilot retires this long before its proxy expires, to finish the file in hand
PROXY_MARGIN_SECONDS = 60 * 60
# StageInFinish, which marks a finished spool, shows up about a second after it
SPOOL_SETTLE_SECONDS = 10.0
# Less than the workflow's LAUNCH_TIMEOUT, so that an attempt is over, and its client
# process killed, before the next one looks at what is in the queue
LAUNCH_DEADLINE_SECONDS = 280.0
# For the log only, so it must leave time for the removal that follows it
LAST_LOOK_SECONDS = 5.0

_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]+$")


# ----- the job ----------------------------------------------------------------------


def request_constraint(request_id: str, generation: Optional[int] = None) -> str:
    """The ClassAd expression that matches a request's jobs."""
    if not _REQUEST_ID.match(request_id):
        raise ValueError(f"Bad request id: {request_id!r}")
    constraint = f'ServiceXRequestId == "{request_id}"'
    if generation is not None:
        constraint += f" && ServiceXGeneration == {int(generation)}"
    return constraint


def proxy_expiry(pem: bytes) -> int:
    """When the grid proxy expires, as a Unix time: the first of its chain to do so."""
    certificates = x509.load_pem_x509_certificates(pem)
    return int(min(c.not_valid_after_utc for c in certificates).timestamp())


def build_submit(
    spec: PoolSpec,
    generation: int,
    cfg: HTCondorPilotConfig,
    job_dir: str,
    input_files: Iterable[str],
    proxy_expires: Optional[int] = None,
) -> dict[str, str]:
    """The submit description for pilots of the request. Pure, and holds no secrets.

    `job_dir` has the wrapper and the `input_files` that aren't absolute paths.
    """
    name = pilot_name(spec.request_id, generation, "$(ClusterId)", "$(ProcId)")
    requirements = [f'TARGET.Arch == "{cfg.arch}"', 'TARGET.OpSys == "LINUX"']
    if cfg.requirements:
        requirements.append(cfg.requirements)

    in_status = "(time() - EnteredCurrentStatus)"
    remove_when = [
        f"JobStatus == {HELD} && {in_status} > ifThenElse("
        f"HoldReasonCode =?= {SPOOLING_HOLD_CODE}, "
        f"{SPOOLING_HOLD_SECONDS}, {cfg.hold_seconds})",
        f"JobStatus == {RUNNING} && {in_status} > {cfg.active_deadline_seconds}",
    ]
    if proxy_expires is not None:
        # Waited so long that it would retire as soon as it started
        retire_at = proxy_expires - PROXY_MARGIN_SECONDS
        remove_when.append(f"JobStatus == {IDLE} && time() > {retire_at}")

    return {
        **{str(key): str(value) for key, value in cfg.submit.items()},
        "universe": "vanilla",
        # Absolute: the bindings don't look for it in initialdir
        "executable": os.path.join(job_dir, WRAPPER.name),
        "arguments": name,
        "initialdir": job_dir,
        "transfer_input_files": ", ".join(input_files),
        "should_transfer_files": "YES",
        "when_to_transfer_output": "ON_EXIT",
        # Otherwise every new file in the scratch directory comes back
        "transfer_output_files": '""',
        "output": "pilot.out",
        "error": "pilot.err",
        "request_cpus": cfg.cpus,
        "request_memory": cfg.memory,
        "request_disk": cfg.disk,
        "requirements": " && ".join(f"({r})" for r in requirements),
        "job_max_vacate_time": str(cfg.termination_grace_period_seconds),
        "on_exit_hold": "ExitCode =!= 0",
        "on_exit_hold_reason": (
            'ifThenElse(ExitBySignal =?= true, strcat("killed by signal ", ExitSignal), '
            'strcat("the pilot exited with code ", ExitCode))'
        ),
        "periodic_remove": " || ".join(f"({r})" for r in remove_when),
        # Finished jobs stay for a while, so that a retried launch still finds them.
        # Always set: a spooled job otherwise stays for 10 days.
        "leave_in_queue": (
            f"JobStatus == {COMPLETED} && "
            f"(time() - CompletionDate) < {cfg.finished_seconds}"
        ),
        "+ServiceXRequestId": f'"{spec.request_id}"',
        "+ServiceXGeneration": str(int(generation)),
    }


def _shell(value: object) -> str:
    """As a bash word, or an array of them."""
    if isinstance(value, (list, tuple)):
        return "(" + " ".join(shlex.quote(str(item)) for item in value) + ")"
    return shlex.quote("" if value is None else str(value))


def _assignments(values: Mapping[str, object]) -> str:
    """Bash assignments. Apptainer reads an --env-file as shell too."""
    return "".join(f"{name}={_shell(value)}\n" for name, value in values.items())


def write_job_files(
    job_dir: Path,
    spec: PoolSpec,
    cfg: HTCondorPilotConfig,
    cache_prefix: Optional[str] = None,
) -> tuple[list[str], Optional[int]]:
    """Fill `job_dir` with the wrapper and what it reads. Returns the job's input files
    and the proxy's expiry. Raises OSError if one of the sources isn't there."""
    volume = spec.result_destination == VOLUME_DEST
    if volume and not cfg.results_dir:
        raise ValueError(
            "HTCondor pilots can't write to the volume destination without "
            "orchestrator.htcondor.resultsDir"
        )
    code_zip = Path(
        cfg.generated_code_root, check_dir_name(spec.generated_code_dir), CODE_ZIP
    )
    code_zip.stat()
    input_files = [str(code_zip)]

    def add(name: str, content: bytes) -> None:
        path = job_dir / name
        path.touch(mode=0o600)
        path.write_bytes(content)
        input_files.append(name)

    proxy_expires = None
    if cfg.x509_proxy_file:
        # One read, so the expiry is that of the proxy we send
        proxy = Path(cfg.x509_proxy_file).read_bytes()
        proxy_expires = proxy_expiry(proxy)
        add(PROXY_FILE, proxy)
    tls_files = []
    if cfg.temporal_tls_dir:
        tls_files += TLS_FILES
        if cfg.temporal_tls_ca_key:
            tls_files.append(cfg.temporal_tls_ca_key)
        for name in tls_files:
            add(name, Path(cfg.temporal_tls_dir, name).read_bytes())

    margin = VECTOR_SHUTDOWN_MARGIN_SECONDS if cfg.vector else SHUTDOWN_MARGIN_SECONDS
    shared = {**shared_env(cfg), **cache_env(cache_prefix)}
    if not cfg.vector:
        # Nothing reads, and deletes, the science log's chunks
        shared["SCIENCE_LOG_CHUNKS"] = "0"
    add("science.env", _assignments(shared).encode())
    pilot = {
        **shared,
        **object_store_env(spec, cfg.object_store),
        **pilot_env(
            spec,
            cfg,
            tls=bool(cfg.temporal_tls_dir),
            tls_ca_key=cfg.temporal_tls_ca_key,
            # The directory outlives the request, so requests must not share it
            output_subdir=spec.request_id,
            shutdown_margin=margin,
        ),
        **({"VECTOR_SOCKET": VECTOR_SOCKET} if cfg.vector else {}),
    }
    add("pilot.env", _assignments(pilot).encode())
    settings = {
        "SIDECAR_IMAGE": cfg.image_source(cfg.sidecar_image),
        "SIDECAR_COMMAND": cfg.sidecar_command,
        "SCIENCE_IMAGE": cfg.image_source(spec.image),
        "SCIENCE_COMMAND": science_command(
            spec, cfg.output_dir, bool(cfg.x509_proxy_file)
        ),
        "SCIENCE_HOME": cfg.science_home,
        "SCIENCE_WORKDIR": cfg.science_workdir,
        "SCIENCE_OPTIONS": cfg.apptainer_options,
        "SCIENCE_BINDS": cfg.binds,
        "SHARED_MOUNT": cfg.output_dir,
        "RESULTS_DIR": cfg.results_dir if volume else None,
        "LOGS_DIR": (
            os.path.join(cfg.logs_dir, spec.request_id) if cfg.logs_dir else None
        ),
        "TLS_FILES": tls_files,
        "MAX_LIFETIME": cfg.max_lifetime_seconds,
        "PROXY_EXPIRES": proxy_expires,
        "PROXY_MARGIN": PROXY_MARGIN_SECONDS,
        "SHUTDOWN_GRACE": graceful_shutdown_seconds(cfg, margin),
    }
    if cfg.vector:
        add(VECTOR_CONFIG, Path(cfg.vector.config_file).read_bytes())
        # No credentials: Vector reads files that the user's code can write
        vector_env = {"REQUEST_ID": spec.request_id, "VECTOR_LOG": cfg.vector.log_level}
        add("vector.env", _assignments(vector_env).encode())
        settings |= {
            "VECTOR_IMAGE": cfg.image_source(cfg.vector.image),
            "VECTOR_COMMAND": (
                "vector",
                "--config",
                VECTOR_CONFIG_MOUNT,
                "--threads",
                cfg.vector.threads,
                "--graceful-shutdown-limit-secs",
                VECTOR_SHUTDOWN_SECONDS,
            ),
            "VECTOR_PULL_SECONDS": VECTOR_PULL_SECONDS,
            "VECTOR_START_SECONDS": VECTOR_START_SECONDS,
            "VECTOR_DRAIN_SECONDS": VECTOR_DRAIN_SECONDS,
            "VECTOR_STOP_BY": VECTOR_STOP_BY_SECONDS,
            "VECTOR_KILL_SECONDS": VECTOR_KILL_SECONDS,
        }
    add("job.conf", _assignments(settings).encode())

    shutil.copyfile(WRAPPER, job_dir / WRAPPER.name)
    (job_dir / WRAPPER.name).chmod(0o755)
    return input_files, proxy_expires


# ----- backend ----------------------------------------------------------------------


class HTCondorBackend:
    """WorkerBackend on the jobs of a remote schedd. A failed call raises CondorError,
    and Temporal retries the activity."""

    def __init__(
        self,
        cfg: HTCondorPilotConfig,
        condor: Optional[CondorClient] = None,
        cache_prefix: Optional[CachePrefixSource] = None,
        settle_seconds: float = SPOOL_SETTLE_SECONDS,
    ):
        self.cfg = cfg
        self.condor = condor or CondorClient(cfg.collector, cfg.schedd, cfg.token_file)
        self.cache_prefix = cache_prefix or CachePrefixSource(
            cfg.cache_prefix, cfg.cache_vps
        )
        self.settle_seconds = settle_seconds
        self.watcher = PilotWatcher(cfg.schedd, cfg.logs_dir)

    async def check_access(self) -> None:
        """Raise CondorError if the schedd can't be reached or doesn't let us write.

        A pool that lets anyone read answers a query even with a bad token, so this
        removes jobs that can't exist.
        """
        try:
            await self.condor.remove(request_constraint("startup-check"))
        except CondorError as err:
            # The bindings report a refused token as a failure to communicate
            raise CondorError(
                f"{err} Check that collector {self.cfg.collector} and schedd "
                f"{self.cfg.schedd} can be reached, and that the token is valid there "
                "and has READ and WRITE"
            ) from err
        logger.info("Launching pilots on HTCondor schedd %s", self.cfg.schedd)

    async def count_live_pilots(self, request_id: str) -> int:
        jobs = await self.condor.query(request_constraint(request_id), ATTRIBUTES)
        self.watcher.observe(request_id, jobs)
        return sum(1 for job in jobs if job.get("JobStatus") in LIVE_STATUSES)

    async def launch_pilots(self, spec: PoolSpec, count: int, generation: int) -> None:
        self.watcher.open(spec.request_id)
        async with asyncio.timeout(LAUNCH_DEADLINE_SECONDS):
            launched = await self._already_launched(spec.request_id, generation)
            missing = count - launched
            if launched:
                logger.info(
                    "%d of %d pilots of generation %d are already in the queue",
                    launched,
                    count,
                    generation,
                    extra={"request_id": spec.request_id},
                )
            if missing > 0:
                await self._submit(spec, missing, generation)

    async def _already_launched(self, request_id: str, generation: int) -> int:
        """How many of the generation's pilots an earlier attempt launched.

        Submitting and spooling are two steps. If the second failed, the jobs are left
        on hold without their files: remove them.
        """
        # Not the ones being removed
        launched = (
            f"{request_constraint(request_id, generation)} && JobStatus != {REMOVED}"
        )
        give_up = time.monotonic() + self.settle_seconds
        while True:
            jobs = await self.condor.query(launched, ["ClusterId", "StageInFinish"])
            unspooled = [job for job in jobs if not job.get("StageInFinish")]
            if not unspooled:
                return len(jobs)
            if time.monotonic() >= give_up:
                break
            await asyncio.sleep(1)
        logger.warning(
            "Removing %d pilots of generation %d that never got their files",
            len(unspooled),
            generation,
            extra={"request_id": request_id},
        )
        await self.condor.remove(f"{launched} && StageInFinish =?= undefined")
        return len(jobs) - len(unspooled)

    async def _submit(self, spec: PoolSpec, count: int, generation: int) -> None:
        # May fetch the VPS liveness feed
        cache_prefix = await asyncio.to_thread(self.cache_prefix.prefix)
        # Private (0700), as it holds credentials. The schedd has its own copy once the
        # submit returns.
        with tempfile.TemporaryDirectory(prefix="condor-job-") as job_dir:
            input_files, proxy_expires = await asyncio.to_thread(
                write_job_files, Path(job_dir), spec, self.cfg, cache_prefix
            )
            if (
                proxy_expires is not None
                and proxy_expires - PROXY_MARGIN_SECONDS <= time.time()
            ):
                raise CondorError(
                    f"The grid proxy {self.cfg.x509_proxy_file} has less than "
                    f"{PROXY_MARGIN_SECONDS // 60} minutes left: not launching pilots "
                    "that would retire at once"
                )
            cluster = await self.condor.submit(
                build_submit(
                    spec, generation, self.cfg, job_dir, input_files, proxy_expires
                ),
                count,
            )
        logger.info(
            "Submitted %d pilots of generation %d as cluster %d",
            count,
            generation,
            cluster,
            extra={"request_id": spec.request_id},
        )

    async def delete_pool(self, request_id: str) -> None:
        await self._last_look(request_id)
        # The pilots get SIGTERM and job_max_vacate_time
        await self.condor.remove(request_constraint(request_id))
        self.watcher.close(request_id)

    async def _last_look(self, request_id: str) -> None:
        """Log where the pilots ran. A short request is over before a poll saw them."""
        try:
            async with asyncio.timeout(LAST_LOOK_SECONDS):
                await self.count_live_pilots(request_id)
        except (CondorError, TimeoutError) as err:
            logger.info(
                "Could not look at the pilots before removing them: %s",
                err or "timed out",
                extra={"request_id": request_id},
            )

    async def cleanup_request(self, request_id: str) -> None:
        await self.delete_pool(request_id)
        # The app's kubernetes-cleanup sweep catches what this misses
        await asyncio.to_thread(
            delete_request_code, self.cfg.generated_code_root, request_id
        )
