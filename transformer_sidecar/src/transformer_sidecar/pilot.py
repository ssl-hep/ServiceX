# Copyright (c) 2026, IRIS-HEP
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# * Redistributions of source code must retain the above copyright notice, this
#   list of conditions and the following disclaimer.
#
# * Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
#
# * Neither the name of the copyright holder nor the names of its
#   contributors may be used to endorse or promote products derived from
#   this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
"""The transformer sidecar as a Temporal pilot.

The orchestrator's PoolManagerWorkflow launches each pilot as a single-pod
Kubernetes Job. The pilot polls the request's `transform-<request_id>` task queue for
`transform_file`, one file at a time, and exits 0 once it has had no file for
WORKER_IDLE_TIMEOUT_SECONDS, so the pool shrinks by itself and no pod is killed in the
middle of a file (plan §4.4, §5.2). With WORKER_MAX_LIFETIME_SECONDS it also retires at
that age: it takes no more files, finishes the one it holds and exits 0. The result of
each file goes back to the orchestrator as the activity's return value or error: the
pilot makes no calls to the ServiceX app.

Its settings come from the environment (the "pilot contract" in the orchestrator's
README): TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE, TEMPORAL_TASK_QUEUE, REQUEST_ID,
RESULT_DESTINATION, RESULT_FORMAT, SHARED_DIR, OUTPUT_DIR, WORKER_IDLE_TIMEOUT_SECONDS,
WORKER_MAX_LIFETIME_SECONDS and WORKER_GRACEFUL_SHUTDOWN_SECONDS; TEMPORAL_TLS_CERT,
TEMPORAL_TLS_KEY and TEMPORAL_TLS_CA (file paths) to reach Temporal over TLS;
VECTOR_SOCKET (a Unix socket's path), or else VECTOR_HOST and VECTOR_PORT, to send its logs
to Vector; plus the MINIO_* settings for the object store.
"""

import asyncio
import logging
import os
import shutil
import signal
import sys
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Mapping, Optional, Union

from temporalio import activity
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.client import Client
from temporalio.exceptions import ApplicationError
from temporalio.runtime import Runtime, TelemetryConfig
from temporalio.service import RPCError, RPCStatusCode, TLSConfig
from temporalio.worker import Worker

from transformer_sidecar.file_transformer import (
    OBJECT_STORE_DEST,
    FileTransformer,
    PublishError,
)
from transformer_sidecar.object_store_manager import ObjectStoreManager
from transformer_sidecar.science_container_command import (
    SOCKET_NAME,
    ScienceContainerCommand,
    ScienceContainerException,
)
from transformer_sidecar.temporal_models import (
    FILE_FAILED,
    FILE_SUCCESS,
    TRANSFORM_ACTIVITY_NAME,
    TRANSIENT_IO,
    FileResult,
    TransformFileInput,
)
from transformer_sidecar.transform_helpers import (
    get_process_info,
    read_capabilities_file,
)
from transformer_sidecar.transformer_logging import initialize_logging, set_request_id
from transformer_sidecar.transformer_logging.stream_formatter import StreamFormatter

# By name: run as a script, __name__ is __main__
logger = logging.getLogger("transformer_sidecar.pilot")

# The orchestrator's heartbeat_timeout for transform_file is 3 minutes
HEARTBEAT_INTERVAL_SECONDS = 30.0
# Failure details travel in the workflow history: keep the end of the log only
MAX_LOG_BODY_CHARS = 32_000
MAX_CONNECT_BACKOFF_SECONDS = 30.0
# How long a pilot that has stopped polling may take over the file it holds: the
# orchestrator's start_to_close timeout for transform_file, after which Temporal has
# given the file to someone else. SIGTERM cuts it short (graceful_shutdown_seconds).
DRAIN_TIMEOUT = timedelta(hours=4)
# The scripts the science container runs, copied into the shared volume. Relative to
# the working directory, as in transformer.py: /servicex in the image.
SCRIPTS_DIR = "scripts"
SCRIPTS = ("watch.sh", "proxy-exporter.sh")

PLACE = {
    "host": os.getenv("HOST_NAME", "unknown"),
    "site": os.getenv("site", "unknown"),
    "pod": os.getenv("POD_NAME", "unknown"),
}

EXIT_OK = 0
# The science container is gone. The Job fails; the file it held is retried by
# Temporal on another pilot, and the pool manager replaces this one.
EXIT_BROKEN = 1


@dataclass(frozen=True)
class PilotSettings:
    request_id: str
    result_destination: str
    result_format: str
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    task_queue: str = ""
    shared_dir: str = "/servicex/output"
    # Where the volume destination writes the output files
    output_dir: Optional[str] = None
    idle_timeout_seconds: float = 120.0
    # Take no more files this long after the process started. None for no limit; zero
    # or less retires at once.
    max_lifetime_seconds: Optional[float] = None
    # How long the file in hand gets to finish after SIGTERM. Keep it under the pod's
    # terminationGracePeriodSeconds (30 s by default).
    graceful_shutdown_seconds: float = 25.0
    # PEM files for TLS to Temporal; plaintext when none is set. Without a CA the
    # server is checked against the system roots.
    tls_cert: Optional[str] = None
    tls_key: Optional[str] = None
    tls_ca: Optional[str] = None

    def __post_init__(self):
        if not self.task_queue:
            object.__setattr__(self, "task_queue", f"transform-{self.request_id}")

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "PilotSettings":
        missing = [
            name
            for name in ("REQUEST_ID", "RESULT_DESTINATION", "RESULT_FORMAT")
            if not env.get(name)
        ]
        if missing:
            raise ValueError(f"The pilot needs {', '.join(missing)} in its environment")
        return cls(
            request_id=env["REQUEST_ID"],
            result_destination=env["RESULT_DESTINATION"],
            result_format=env["RESULT_FORMAT"],
            temporal_address=env.get("TEMPORAL_ADDRESS") or "localhost:7233",
            temporal_namespace=env.get("TEMPORAL_NAMESPACE") or "default",
            task_queue=env.get("TEMPORAL_TASK_QUEUE") or "",
            shared_dir=env.get("SHARED_DIR") or "/servicex/output",
            output_dir=env.get("OUTPUT_DIR") or None,
            idle_timeout_seconds=float(env.get("WORKER_IDLE_TIMEOUT_SECONDS") or 120),
            max_lifetime_seconds=(
                float(env["WORKER_MAX_LIFETIME_SECONDS"])
                if env.get("WORKER_MAX_LIFETIME_SECONDS")
                else None
            ),
            graceful_shutdown_seconds=float(
                env.get("WORKER_GRACEFUL_SHUTDOWN_SECONDS") or 25
            ),
            tls_cert=env.get("TEMPORAL_TLS_CERT") or None,
            tls_key=env.get("TEMPORAL_TLS_KEY") or None,
            tls_ca=env.get("TEMPORAL_TLS_CA") or None,
        )


class TransformActivity:
    """The transform_file activity, bound to the pilot's FileTransformer.

    It also keeps what the pilot's idle check needs: files in flight, when the last
    one ended, and whether the science container broke. And it lets the pilot give up
    on the file in hand (`abandon`).
    """

    def __init__(
        self,
        transformer: FileTransformer,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_SECONDS,
    ):
        self.transformer = transformer
        self.heartbeat_interval = heartbeat_interval
        self.in_flight = 0
        self.last_finished = time.monotonic()
        self.broken = asyncio.Event()
        self._abandoned = False
        self._work: Optional[asyncio.Task] = None

    def abandon(self) -> None:
        """Give up on the file in hand, and any that still arrives, so that Temporal
        retries it on another pilot now and not after the heartbeat timeout."""
        self._abandoned = True
        if self._work is not None:
            self._work.cancel()

    @activity.defn(name=TRANSFORM_ACTIVITY_NAME)
    async def transform_file(self, input: TransformFileInput) -> FileResult:
        """Transform one file and return its result.

        Every replica failing is a non-retryable FileFailed carrying the science log;
        an output that couldn't be written, a science container that is gone, or a
        pilot told to stop before the file was done, is a retryable TransientIO.
        Anything unexpected propagates, and is retried.
        """
        self.in_flight += 1
        try:
            return await self._transform(input)
        finally:
            self.in_flight -= 1
            self.last_finished = time.monotonic()

    async def _transform(self, input: TransformFileInput) -> FileResult:
        info = activity.info()
        if input.spec.request_id != self.transformer.request_id:
            # Can't happen: the queue is the request's own. Let another pilot take it.
            raise ApplicationError(
                f"Pilot for request {self.transformer.request_id} got a file of "
                f"request {input.spec.request_id}",
                type=TRANSIENT_IO,
            )
        if self._abandoned:
            raise self._shutting_down()
        logger.info(
            f"Transforming file {input.file.file_id} (attempt {info.attempt})",
            extra={"file_id": input.file.file_id, "place": PLACE},
        )

        keepalive = asyncio.create_task(self._keepalive())
        self._work = asyncio.create_task(
            asyncio.to_thread(self.transformer.transform, input.file)
        )
        try:
            outcome = await self._work
        except asyncio.CancelledError:
            if not self._abandoned:
                raise  # Temporal canceled the activity
            logger.warning(
                "Pilot shutting down before the file was done",
                extra={"file_id": input.file.file_id, "place": PLACE},
            )
            raise self._shutting_down() from None
        except ScienceContainerException as err:
            logger.exception(
                "Science container not responding. Shutting down this pilot.",
                extra={"file_id": input.file.file_id},
            )
            self.broken.set()
            raise ApplicationError(
                f"Science container not responding: {err}", type=TRANSIENT_IO
            ) from err
        except PublishError as err:
            raise ApplicationError(str(err), type=TRANSIENT_IO) from err
        finally:
            keepalive.cancel()
            self._work = None

        if not outcome.success:
            raise ApplicationError(
                outcome.error_info,
                {
                    "error_info": outcome.error_info,
                    "log_body": outcome.log_body[-MAX_LOG_BODY_CHARS:],
                    "replica": outcome.replica_used,
                },
                type=FILE_FAILED,
                non_retryable=True,
            )
        return FileResult(
            file_id=input.file.file_id,
            status=FILE_SUCCESS,
            object_name=outcome.object_name,
            replica_used=outcome.replica_used,
            events=outcome.events,
            bytes=outcome.bytes,
            transform_seconds=outcome.seconds,
        )

    @staticmethod
    def _shutting_down() -> ApplicationError:
        return ApplicationError(
            "Pilot shut down before the file was done", type=TRANSIENT_IO
        )

    async def _keepalive(self) -> None:
        """Heartbeat while the transform runs in its thread. This is what tells
        Temporal the pilot is alive, and lets a cancellation reach the activity."""
        while True:
            activity.heartbeat()
            await asyncio.sleep(self.heartbeat_interval)


def past(deadline: Optional[float]) -> bool:
    """Whether the time.monotonic() deadline has come; never, when it is None."""
    return deadline is not None and time.monotonic() >= deadline


class Pilot:
    """Polls the task queue until idle, past its deadline (a time.monotonic() value),
    stopped, or the science container breaks."""

    def __init__(
        self,
        settings: PilotSettings,
        transform: TransformActivity,
        poll_interval: float = 1.0,
        deadline: Optional[float] = None,
    ):
        self.settings = settings
        self.transform = transform
        self.poll_interval = poll_interval
        self.deadline = deadline

    def build_worker(self, client: Client) -> Worker:
        return Worker(
            client,
            task_queue=self.settings.task_queue,
            activities=[self.transform.transform_file],
            # The science container takes one file at a time
            max_concurrent_activities=1,
            # Long enough for a retiring pilot to finish its file. _abandon_after_stop
            # enforces the much shorter grace of a SIGTERM.
            graceful_shutdown_timeout=DRAIN_TIMEOUT,
        )

    async def run(self, client: Client, stop: asyncio.Event) -> int:
        """Serve the queue; return the process exit code."""
        logger.info(
            f"Pilot polling task queue {self.settings.task_queue!r} in namespace "
            f"{self.settings.temporal_namespace!r} at {self.settings.temporal_address}",
            extra={"place": PLACE},
        )
        abandon = asyncio.create_task(self._abandon_after_stop(stop))
        try:
            # Leaving the block shuts the worker down: polling stops at once, and a
            # file in flight is finished, unless a SIGTERM's grace runs out first.
            async with self.build_worker(client):
                reason = await self._wait_until_done(stop)
                logger.info(f"Pilot stopping: {reason}", extra={"place": PLACE})
        finally:
            abandon.cancel()
        return EXIT_BROKEN if self.transform.broken.is_set() else EXIT_OK

    async def _abandon_after_stop(self, stop: asyncio.Event) -> None:
        """Runs beside the worker, so it also covers a SIGTERM that comes while a
        retiring pilot is finishing its file."""
        await stop.wait()
        await asyncio.sleep(self.settings.graceful_shutdown_seconds)
        self.transform.abandon()

    async def _wait_until_done(self, stop: asyncio.Event) -> str:
        idle_timeout = self.settings.idle_timeout_seconds
        while True:
            if stop.is_set():
                return "shutdown requested"
            if self.transform.broken.is_set():
                return "the science container is not responding"
            if past(self.deadline):
                return "it reached its maximum lifetime"
            idle = time.monotonic() - self.transform.last_finished
            if self.transform.in_flight == 0 and idle >= idle_timeout:
                return f"no file for {idle:.0f}s"
            try:
                await asyncio.wait_for(stop.wait(), self.poll_interval)
            except asyncio.TimeoutError:
                pass


def tls_config(settings: PilotSettings) -> Union[TLSConfig, bool]:
    """TLS to Temporal from the settings' PEM files; False for plaintext."""
    if bool(settings.tls_cert) != bool(settings.tls_key):
        raise ValueError("TEMPORAL_TLS_CERT and TEMPORAL_TLS_KEY go together")
    if not (settings.tls_cert or settings.tls_ca):
        return False

    def read(path: Optional[str]) -> Optional[bytes]:
        return Path(path).read_bytes() if path else None

    return TLSConfig(
        server_root_ca_cert=read(settings.tls_ca),
        client_cert=read(settings.tls_cert),
        client_private_key=read(settings.tls_key),
    )


async def connect(
    settings: PilotSettings, stop: asyncio.Event, deadline: Optional[float] = None
) -> Optional[Client]:
    """Connect to Temporal, waiting until the frontend and namespace exist. None if
    stop is set, or the deadline comes, first.

    A certificate the other side refuses looks like an unreachable frontend: the
    warning carries the reason."""
    tls = tls_config(settings)
    # The mTLS Ingress lets a pilot make only the calls it needs, and refuses the SDK's
    # worker heartbeats, so they are off. They only list workers in Temporal's UI; the
    # activity's heartbeats are separate. None is the SDK's default runtime.
    runtime = (
        Runtime(telemetry=TelemetryConfig(), worker_heartbeat_interval=None)
        if tls
        else None
    )
    backoff = 1.0
    while not stop.is_set() and not past(deadline):
        try:
            client = await Client.connect(
                settings.temporal_address,
                namespace=settings.temporal_namespace,
                tls=tls,
                runtime=runtime,
            )
            await client.workflow_service.describe_namespace(
                DescribeNamespaceRequest(namespace=settings.temporal_namespace)
            )
            return client
        except RuntimeError as err:
            # Client.connect raises RuntimeError when the frontend is unreachable
            logger.warning(
                f"Temporal frontend {settings.temporal_address} not reachable yet: {err}"
            )
        except RPCError as err:
            if err.status == RPCStatusCode.NOT_FOUND:
                logger.warning(
                    f"Temporal namespace {settings.temporal_namespace!r} "
                    "does not exist yet"
                )
            elif err.status == RPCStatusCode.UNAVAILABLE:
                logger.warning(f"Temporal frontend unavailable: {err}")
            else:
                raise
        wait = backoff
        if deadline is not None:
            wait = min(wait, max(deadline - time.monotonic(), 0))
        try:
            await asyncio.wait_for(stop.wait(), wait)
        except asyncio.TimeoutError:
            pass
        backoff = min(backoff * 2, MAX_CONNECT_BACKOFF_SECONDS)
    return None


def start_transformer(settings: PilotSettings) -> FileTransformer:
    """Get the pod ready: share the scripts with the science container, wait for its
    capabilities file, and accept its connection.
    Blocks until the science container connects."""
    os.makedirs(settings.shared_dir, exist_ok=True)
    scripts_path = os.path.join(settings.shared_dir, "scripts")
    os.makedirs(scripts_path, exist_ok=True)
    for script in SCRIPTS:
        shutil.copy(os.path.join(SCRIPTS_DIR, script), scripts_path)

    capabilities = read_capabilities_file(settings.shared_dir)
    object_store = (
        ObjectStoreManager()
        if settings.result_destination == OBJECT_STORE_DEST
        else None
    )
    startup = get_process_info()
    logger.info(
        "Startup finished.",
        extra={
            "user": startup.user,
            "sys": startup.system,
            "iowait": startup.iowait,
            "place": PLACE,
        },
    )
    science_container = ScienceContainerCommand(
        socket_path=os.path.join(settings.shared_dir, SOCKET_NAME),
        request_id=settings.request_id,
    )
    logger.debug("Connected to science container", extra={"place": PLACE})
    return FileTransformer(
        request_id=settings.request_id,
        shared_dir=settings.shared_dir,
        result_destination=settings.result_destination,
        result_format=settings.result_format,
        capabilities=capabilities,
        science_container=science_container,
        object_store=object_store,
        output_dir=settings.output_dir,
    )


async def serve(
    settings: PilotSettings,
    transformer: FileTransformer,
    deadline: Optional[float] = None,
) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    # Reads the TLS files here, once the science container is connected: if they are
    # bad, main() still sends it `stop.`, so both containers exit and the Job fails.
    client = await connect(settings, stop, deadline)
    if client is None:
        logger.info(
            "Shutdown requested, or maximum lifetime reached, before Temporal was "
            "reachable"
        )
        return EXIT_OK
    pilot = Pilot(settings, TransformActivity(transformer), deadline=deadline)
    return await pilot.run(client, stop)


def stop_science_container(transformer: FileTransformer) -> None:
    """Send `stop.` so watch.sh exits and the science container ends with the Job."""
    try:
        transformer.science_container.close()
    except OSError as err:
        logger.warning(f"Could not stop the science container cleanly: {err}")


def init_logging(request_id: str) -> None:
    # Stamps the id onto every record, including the Temporal SDK's own
    set_request_id(request_id)
    root = initialize_logging()
    # initialize_logging's basicConfig leaves a plain stdout handler on the root
    # logger next to its own formatted one, which would print every line twice.
    for handler in list(root.handlers):
        if type(handler) is logging.StreamHandler and not isinstance(
            handler.formatter, StreamFormatter
        ):
            root.removeHandler(handler)


def main() -> int:
    started = time.monotonic()
    settings = PilotSettings.from_env()
    # The wait for the science container counts too
    deadline = (
        None
        if settings.max_lifetime_seconds is None
        else started + settings.max_lifetime_seconds
    )
    init_logging(settings.request_id)

    # Before the event loop, SIGTERM keeps its default: the pod just ends.
    transformer = start_transformer(settings)
    try:
        return asyncio.run(serve(settings, transformer, deadline))
    finally:
        stop_science_container(transformer)
        logger.info("Pilot exiting", extra={"place": PLACE})


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
