import asyncio
import json
import shutil
import ssl
import subprocess
import threading
import time
import uuid
from datetime import timedelta

import pytest
from temporalio import workflow
from temporalio.client import WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from transformer_sidecar import pilot as pilot_module
from transformer_sidecar.file_transformer import PublishError, TransformOutcome
from transformer_sidecar.pilot import (
    EXIT_BROKEN,
    EXIT_OK,
    Pilot,
    PilotSettings,
    TransformActivity,
    connect,
    init_logging,
    start_transformer,
    stop_science_container,
    tls_config,
)
from transformer_sidecar.science_container_command import ScienceContainerException
from transformer_sidecar.temporal_models import (
    FILE_FAILED,
    TRANSIENT_IO,
    FileRef,
    FileResult,
    TransformFileInput,
    TransformSpec,
)

REQUEST_ID = "req-1"
INPUT = TransformFileInput(
    spec=TransformSpec(REQUEST_ID, "object-store", "parquet"),
    file=FileRef(file_id=7, file_key="k", replicas=["root://a/f.root"]),
)
SUCCESS = TransformOutcome(
    success=True,
    replica_used="root://a/f.root",
    object_name="obj.parquet",
    events=10,
    bytes=20,
    seconds=1.5,
)


class FakeTransformer:
    """Returns (or raises) each of `results` in turn; waits on `release` if set."""

    def __init__(self, *results, release: threading.Event = None):
        self.request_id = REQUEST_ID
        self.results = list(results)
        self.release = release
        self.calls = []
        self.science_container = None

    def transform(self, file):
        self.calls.append(file)
        if self.release is not None:
            self.release.wait(10)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


# ----- the activity --------------------------------------------------------------


async def test_success_returns_file_result():
    transform = TransformActivity(FakeTransformer(SUCCESS))

    result = await ActivityEnvironment().run(transform.transform_file, INPUT)

    assert result == FileResult(
        file_id=7,
        status="success",
        object_name="obj.parquet",
        replica_used="root://a/f.root",
        events=10,
        bytes=20,
        transform_seconds=1.5,
    )
    assert transform.in_flight == 0
    assert not transform.broken.is_set()


async def test_every_replica_failed_is_non_retryable():
    failed = TransformOutcome(
        success=False,
        replica_used="root://a/f.root",
        error_info="Property naming error",
        log_body="x" * 100_000,
    )
    transform = TransformActivity(FakeTransformer(failed))

    with pytest.raises(ApplicationError) as err:
        await ActivityEnvironment().run(transform.transform_file, INPUT)

    assert err.value.type == FILE_FAILED
    assert err.value.non_retryable
    assert err.value.message == "Property naming error"
    [details] = err.value.details
    assert details["error_info"] == "Property naming error"
    assert details["replica"] == "root://a/f.root"
    assert len(details["log_body"]) == pilot_module.MAX_LOG_BODY_CHARS


async def test_publish_error_is_retryable():
    transform = TransformActivity(FakeTransformer(PublishError("minio down")))

    with pytest.raises(ApplicationError) as err:
        await ActivityEnvironment().run(transform.transform_file, INPUT)

    assert err.value.type == TRANSIENT_IO
    assert not err.value.non_retryable
    assert not transform.broken.is_set()


async def test_broken_science_container_is_retryable_and_breaks_the_pilot():
    transform = TransformActivity(FakeTransformer(ScienceContainerException("gone")))

    with pytest.raises(ApplicationError) as err:
        await ActivityEnvironment().run(transform.transform_file, INPUT)

    assert err.value.type == TRANSIENT_IO
    assert not err.value.non_retryable
    assert transform.broken.is_set()


async def test_unexpected_error_propagates():
    transform = TransformActivity(FakeTransformer(KeyError("stats-parser")))

    with pytest.raises(KeyError):
        await ActivityEnvironment().run(transform.transform_file, INPUT)
    assert transform.in_flight == 0


async def test_file_of_another_request_is_refused():
    transformer = FakeTransformer(SUCCESS)
    transform = TransformActivity(transformer)
    other = TransformFileInput(
        spec=TransformSpec("someone-else", "object-store", "parquet"), file=INPUT.file
    )

    with pytest.raises(ApplicationError) as err:
        await ActivityEnvironment().run(transform.transform_file, other)

    assert err.value.type == TRANSIENT_IO
    assert transformer.calls == []


async def test_heartbeats_while_transforming():
    release = threading.Event()
    transform = TransformActivity(
        FakeTransformer(SUCCESS, release=release), heartbeat_interval=0.01
    )
    env = ActivityEnvironment()
    heartbeats = []

    def on_heartbeat(*details):
        heartbeats.append(details)
        if len(heartbeats) >= 3:
            release.set()

    env.on_heartbeat = on_heartbeat

    result = await env.run(transform.transform_file, INPUT)

    assert result.status == "success"
    assert len(heartbeats) >= 3


# ----- the pilot -----------------------------------------------------------------


@workflow.defn(sandboxed=False)
class OneFileWorkflow:
    """Schedules transform_file on the request's queue, as FileBatchWorkflow does."""

    @workflow.run
    async def run(
        self, input: TransformFileInput, heartbeat_timeout_seconds: float = 180
    ) -> FileResult:
        return await workflow.execute_activity(
            "transform_file",
            input,
            result_type=FileResult,
            task_queue=f"transform-{input.spec.request_id}",
            start_to_close_timeout=timedelta(minutes=5),
            heartbeat_timeout=timedelta(seconds=heartbeat_timeout_seconds),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


@pytest.fixture
async def env():
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


def settings(**overrides) -> PilotSettings:
    values = dict(
        request_id=REQUEST_ID,
        result_destination="object-store",
        result_format="parquet",
        idle_timeout_seconds=60,
        graceful_shutdown_seconds=1,
    )
    values.update(overrides)
    return PilotSettings(**values)


async def run_one_file(env, workflow_queue="workflows", heartbeat_timeout_seconds=180):
    async with Worker(
        env.client,
        task_queue=workflow_queue,
        workflows=[OneFileWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        return await env.client.execute_workflow(
            OneFileWorkflow.run,
            args=[INPUT, heartbeat_timeout_seconds],
            id=f"one-file-{uuid.uuid4()}",
            task_queue=workflow_queue,
        )


async def test_pilot_polls_the_request_queue(env):
    pilot = Pilot(
        settings(), TransformActivity(FakeTransformer(SUCCESS)), poll_interval=0.05
    )
    assert pilot.settings.task_queue == f"transform-{REQUEST_ID}"
    stop = asyncio.Event()
    running = asyncio.create_task(pilot.run(env.client, stop))

    result = await run_one_file(env)

    assert result.object_name == "obj.parquet"
    assert not running.done()
    stop.set()
    assert await asyncio.wait_for(running, 10) == EXIT_OK


async def test_pilot_exits_when_idle(env):
    pilot = Pilot(
        settings(idle_timeout_seconds=0.2),
        TransformActivity(FakeTransformer()),
        poll_interval=0.05,
    )

    assert await asyncio.wait_for(pilot.run(env.client, asyncio.Event()), 10) == EXIT_OK


async def test_pilot_is_not_idle_while_transforming(env):
    release = threading.Event()
    transform = TransformActivity(FakeTransformer(SUCCESS, release=release))
    pilot = Pilot(settings(idle_timeout_seconds=0.2), transform, poll_interval=0.05)
    # Count idle time from the moment the file arrives, so the pilot waits for it
    transform.last_finished = float("inf")
    running = asyncio.create_task(pilot.run(env.client, asyncio.Event()))
    file_done = asyncio.create_task(run_one_file(env))

    while transform.in_flight == 0:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)  # well past the idle timeout
    assert not running.done()

    release.set()
    assert (await file_done).status == "success"
    assert await asyncio.wait_for(running, 10) == EXIT_OK


async def test_pilot_exits_broken_when_science_container_dies(env):
    transform = TransformActivity(FakeTransformer(ScienceContainerException("gone")))
    pilot = Pilot(settings(), transform, poll_interval=0.05)
    running = asyncio.create_task(pilot.run(env.client, asyncio.Event()))

    with pytest.raises(WorkflowFailureError) as err:
        await run_one_file(env)

    assert isinstance(err.value.cause, ActivityError)
    assert err.value.cause.cause.type == TRANSIENT_IO
    assert await asyncio.wait_for(running, 10) == EXIT_BROKEN


async def until(condition, timeout=10):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.02)


async def test_retiring_pilot_finishes_its_file_and_takes_no_other(env):
    """The deadline comes mid-file, with another file waiting in the queue. The file
    outlives both its heartbeat timeout and the SIGTERM grace, so it only succeeds (on
    its one attempt) if the pilot keeps heartbeating after it stops polling."""
    release = threading.Event()
    transformer = FakeTransformer(SUCCESS, SUCCESS, release=release)
    transform = TransformActivity(transformer, heartbeat_interval=0.1)
    pilot = Pilot(
        settings(graceful_shutdown_seconds=0.1),
        transform,
        poll_interval=0.05,
        deadline=time.monotonic() + 1,
    )
    running = asyncio.create_task(pilot.run(env.client, asyncio.Event()))
    with env.auto_time_skipping_disabled():
        first = asyncio.create_task(run_one_file(env, heartbeat_timeout_seconds=1))
        await until(lambda: transform.in_flight == 1)
        second = asyncio.create_task(run_one_file(env, workflow_queue="workflows-2"))

        await asyncio.sleep(4)
        assert not running.done()
        release.set()

        assert (await asyncio.wait_for(first, 10)).status == "success"
        assert await asyncio.wait_for(running, 10) == EXIT_OK
        assert len(transformer.calls) == 1
        assert not second.done()
        second.cancel()


async def test_pilot_past_its_lifetime_retires_at_once(env):
    pilot = Pilot(
        settings(),
        TransformActivity(FakeTransformer()),
        poll_interval=0.05,
        deadline=time.monotonic() - 1,
    )
    assert await asyncio.wait_for(pilot.run(env.client, asyncio.Event()), 10) == EXIT_OK


@pytest.mark.parametrize("retiring", [False, True])
async def test_sigterm_gives_the_file_back_after_the_grace(env, retiring):
    """Also when the pilot is already finishing its last file."""
    release = threading.Event()
    transform = TransformActivity(FakeTransformer(SUCCESS, release=release))
    pilot = Pilot(
        settings(graceful_shutdown_seconds=0.3),
        transform,
        poll_interval=0.05,
        deadline=time.monotonic() + 0.5 if retiring else None,
    )
    stop = asyncio.Event()
    running = asyncio.create_task(pilot.run(env.client, stop))
    file_done = asyncio.create_task(run_one_file(env))
    try:
        await until(lambda: transform.in_flight == 1)
        if retiring:
            await asyncio.sleep(1)
            assert not running.done()
        stop.set()

        with pytest.raises(WorkflowFailureError) as err:
            await asyncio.wait_for(file_done, 10)
        assert err.value.cause.cause.type == TRANSIENT_IO
        assert not err.value.cause.cause.non_retryable
        assert await asyncio.wait_for(running, 10) == EXIT_OK
    finally:
        release.set()


async def test_file_within_the_sigterm_grace_is_finished(env):
    release = threading.Event()
    transform = TransformActivity(FakeTransformer(SUCCESS, release=release))
    pilot = Pilot(settings(graceful_shutdown_seconds=5), transform, poll_interval=0.05)
    stop = asyncio.Event()
    running = asyncio.create_task(pilot.run(env.client, stop))
    file_done = asyncio.create_task(run_one_file(env))
    await until(lambda: transform.in_flight == 1)
    stop.set()
    await asyncio.sleep(0.5)
    release.set()

    assert (await asyncio.wait_for(file_done, 10)).status == "success"
    assert await asyncio.wait_for(running, 10) == EXIT_OK


async def test_abandoned_pilot_refuses_a_late_file():
    transformer = FakeTransformer(SUCCESS)
    transform = TransformActivity(transformer)
    transform.abandon()

    with pytest.raises(ApplicationError) as err:
        await ActivityEnvironment().run(transform.transform_file, INPUT)
    assert err.value.type == TRANSIENT_IO
    assert transformer.calls == []


async def test_cancellation_by_temporal_stays_a_cancellation():
    release = threading.Event()
    transform = TransformActivity(FakeTransformer(SUCCESS, release=release))
    env = ActivityEnvironment()
    running = asyncio.create_task(env.run(transform.transform_file, INPUT))
    try:
        await until(lambda: transform.transformer.calls)
        env.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, 5)
    finally:
        release.set()


# ----- connecting ------------------------------------------------------------------


async def test_connect_gives_up_at_the_deadline(mocker):
    dial = mocker.patch.object(
        pilot_module.Client, "connect", side_effect=RuntimeError("refused")
    )
    started = time.monotonic()

    client = await connect(settings(), asyncio.Event(), started + 0.3)

    assert client is None
    assert time.monotonic() - started < 0.9  # not the 1 s backoff
    assert dial.call_args.kwargs["tls"] is False


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    """A CA, and a server and a client certificate it signed."""
    if shutil.which("openssl") is None:
        pytest.skip("needs the openssl command")
    d = tmp_path_factory.mktemp("certs")

    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=d, check=True, capture_output=True)

    (d / "ca.cnf").write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n"
        "[dn]\nCN=test-ca\n"
        "[v3]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n"
        "subjectKeyIdentifier=hash\n"
    )
    new_key = ("-newkey", "rsa:2048", "-nodes")
    openssl(
        *("req", "-x509", *new_key, "-days", "2", "-config", "ca.cnf"),
        *("-keyout", "ca.key", "-out", "ca.crt"),
    )
    for name, usage in (("server", "serverAuth"), ("client", "clientAuth")):
        (d / f"{name}.ext").write_text(
            "basicConstraints=CA:FALSE\nsubjectAltName=DNS:localhost\n"
            f"extendedKeyUsage={usage}\nauthorityKeyIdentifier=keyid\n"
        )
        openssl(
            *("req", *new_key, "-subj", f"/CN={name}"),
            *("-keyout", f"{name}.key", "-out", f"{name}.csr"),
        )
        openssl(
            *("x509", "-req", "-in", f"{name}.csr", "-days", "2", "-sha256"),
            *("-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial"),
            *("-extfile", f"{name}.ext", "-out", f"{name}.crt"),
        )
    return d


@pytest.fixture
async def mtls_address(env, certs):
    """An mTLS-terminating proxy in front of the test server, as an off-cluster
    pilot will have."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certs / "server.crt", certs / "server.key")
    context.load_verify_locations(certs / "ca.crt")
    context.verify_mode = ssl.CERT_REQUIRED
    context.set_alpn_protocols(["h2"])
    host, port = env.client.service_client.config.target_host.rsplit(":", 1)
    connections = set()

    async def pipe(reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    async def handle(reader, writer):
        connections.add(asyncio.current_task())
        up_reader, up_writer = await asyncio.open_connection(host, int(port))
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))

    server = await asyncio.start_server(handle, "localhost", 0, ssl=context)
    yield f"localhost:{server.sockets[0].getsockname()[1]}"
    server.close()
    for task in connections:
        task.cancel()
    await asyncio.gather(*connections, return_exceptions=True)


async def test_pilot_works_over_mtls(env, mtls_address, certs):
    s = settings(
        temporal_address=mtls_address,
        tls_cert=str(certs / "client.crt"),
        tls_key=str(certs / "client.key"),
        tls_ca=str(certs / "ca.crt"),
    )
    stop = asyncio.Event()
    client = await asyncio.wait_for(connect(s, stop), 20)
    pilot = Pilot(s, TransformActivity(FakeTransformer(SUCCESS)), poll_interval=0.05)
    running = asyncio.create_task(pilot.run(client, stop))

    assert (await run_one_file(env)).status == "success"

    stop.set()
    assert await asyncio.wait_for(running, 10) == EXIT_OK


@pytest.mark.parametrize("tls", [{}, {"tls_ca": "ca.crt"}], ids=["plain", "no-cert"])
async def test_proxy_refuses_a_pilot_without_a_certificate(mtls_address, certs, tls):
    s = settings(
        temporal_address=mtls_address, **{k: str(certs / v) for k, v in tls.items()}
    )
    assert await connect(s, asyncio.Event(), time.monotonic() + 1) is None


@pytest.mark.parametrize("over_tls", [True, False])
async def test_worker_heartbeats_are_off_over_tls_only(mocker, tmp_path, over_tls):
    """The mTLS Ingress refuses the calls they make (temporal/pilot-ingress.yaml)."""
    (tmp_path / "ca.crt").write_bytes(b"ca")
    runtime = mocker.patch.object(pilot_module, "Runtime")
    dial = mocker.patch.object(
        pilot_module.Client, "connect", side_effect=RuntimeError("refused")
    )
    s = settings(tls_ca=str(tmp_path / "ca.crt")) if over_tls else settings()

    await connect(s, asyncio.Event(), time.monotonic() + 0.1)

    if over_tls:
        assert runtime.call_args.kwargs["worker_heartbeat_interval"] is None
        assert dial.call_args.kwargs["runtime"] is runtime.return_value
    else:
        runtime.assert_not_called()
        assert dial.call_args.kwargs["runtime"] is None  # the SDK's default


def test_tls_config(tmp_path):
    for name in ("cert", "key", "ca"):
        (tmp_path / name).write_bytes(name.encode())
    cert, key, ca = (str(tmp_path / n) for n in ("cert", "key", "ca"))

    assert tls_config(settings()) is False

    tls = tls_config(settings(tls_cert=cert, tls_key=key, tls_ca=ca))
    assert (tls.client_cert, tls.client_private_key) == (b"cert", b"key")
    assert tls.server_root_ca_cert == b"ca"

    # The system roots
    assert tls_config(settings(tls_cert=cert, tls_key=key)).server_root_ca_cert is None
    # The server's certificate is checked, but the pilot shows none
    assert tls_config(settings(tls_ca=ca)).client_cert is None

    for half in ({"tls_cert": cert}, {"tls_key": key}):
        with pytest.raises(ValueError, match="go together"):
            tls_config(settings(tls_ca=ca, **half))
    with pytest.raises(FileNotFoundError):
        tls_config(settings(tls_ca=str(tmp_path / "missing")))


# ----- settings and startup --------------------------------------------------------


def test_settings_from_env():
    s = PilotSettings.from_env(
        {
            "REQUEST_ID": "r9",
            "RESULT_DESTINATION": "volume",
            "RESULT_FORMAT": "root-file",
            "TEMPORAL_ADDRESS": "temporal:7233",
            "TEMPORAL_NAMESPACE": "servicex",
            "SHARED_DIR": "/servicex/output",
            "OUTPUT_DIR": "/posix_volume/out",
            "WORKER_IDLE_TIMEOUT_SECONDS": "30",
        }
    )
    assert s.task_queue == "transform-r9"
    assert s.temporal_address == "temporal:7233"
    assert s.temporal_namespace == "servicex"
    assert s.output_dir == "/posix_volume/out"
    assert s.idle_timeout_seconds == 30
    assert s.graceful_shutdown_seconds == 25
    assert s.max_lifetime_seconds is None
    assert (s.tls_cert, s.tls_key, s.tls_ca) == (None, None, None)

    assert (
        PilotSettings.from_env(
            {
                "REQUEST_ID": "r9",
                "RESULT_DESTINATION": "volume",
                "RESULT_FORMAT": "root-file",
                "TEMPORAL_TASK_QUEUE": "custom",
            }
        ).task_queue
        == "custom"
    )


def test_lifetime_and_tls_settings_from_env():
    required = {
        "REQUEST_ID": "r9",
        "RESULT_DESTINATION": "volume",
        "RESULT_FORMAT": "root-file",
    }
    s = PilotSettings.from_env(
        {
            **required,
            "WORKER_MAX_LIFETIME_SECONDS": "3600",
            "WORKER_GRACEFUL_SHUTDOWN_SECONDS": "270",
            "TEMPORAL_TLS_CERT": "/tls/tls.crt",
            "TEMPORAL_TLS_KEY": "/tls/tls.key",
            "TEMPORAL_TLS_CA": "/tls/ca.crt",
        }
    )
    assert s.max_lifetime_seconds == 3600
    assert s.graceful_shutdown_seconds == 270
    assert (s.tls_cert, s.tls_key) == ("/tls/tls.crt", "/tls/tls.key")
    assert s.tls_ca == "/tls/ca.crt"

    # No time left is not "no limit"
    s = PilotSettings.from_env({**required, "WORKER_MAX_LIFETIME_SECONDS": "0"})
    assert s.max_lifetime_seconds == 0


@pytest.mark.parametrize("lifetime, expected", [(None, None), (60, 160)])
def test_main_counts_the_lifetime_from_the_start(mocker, lifetime, expected):
    mocker.patch.object(
        PilotSettings, "from_env", return_value=settings(max_lifetime_seconds=lifetime)
    )
    mocker.patch.object(pilot_module, "init_logging")
    mocker.patch.object(pilot_module.time, "monotonic", return_value=100)
    transformer = mocker.patch.object(pilot_module, "start_transformer").return_value
    serve = mocker.patch.object(pilot_module, "serve", mocker.Mock())
    mocker.patch.object(pilot_module.asyncio, "run", return_value=EXIT_OK)

    assert pilot_module.main() == EXIT_OK

    assert serve.call_args.args[2] == expected
    transformer.science_container.close.assert_called_once()


def test_bad_tls_files_still_stop_the_science_container(mocker, tmp_path):
    """Otherwise it would wait for work until the Job's deadline."""
    bad = settings(tls_ca=str(tmp_path / "missing"))
    mocker.patch.object(PilotSettings, "from_env", return_value=bad)
    mocker.patch.object(pilot_module, "init_logging")
    transformer = mocker.patch.object(pilot_module, "start_transformer").return_value

    with pytest.raises(FileNotFoundError):
        pilot_module.main()

    transformer.science_container.close.assert_called_once()


def test_settings_need_the_request():
    with pytest.raises(ValueError, match="REQUEST_ID"):
        PilotSettings.from_env({"RESULT_DESTINATION": "volume", "RESULT_FORMAT": "x"})


def test_start_transformer(tmp_path, mocker):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "transformer_capabilities.json").write_text(
        json.dumps({"file-formats": ["root-file"], "stats-parser": "UprootStats"})
    )
    store = mocker.patch("transformer_sidecar.pilot.ObjectStoreManager")
    science = mocker.patch("transformer_sidecar.pilot.ScienceContainerCommand")

    transformer = start_transformer(settings(shared_dir=str(shared)))

    assert (shared / "scripts" / "watch.sh").is_file()
    assert (shared / "scripts" / "proxy-exporter.sh").is_file()
    science.assert_called_once_with(
        socket_path=str(shared / "sidecar.sock"), request_id=REQUEST_ID
    )
    assert transformer.science_container is science.return_value
    assert transformer.object_store is store.return_value
    assert transformer.convert_to_parquet


def test_stop_science_container_tolerates_a_dead_socket(mocker):
    transformer = mocker.MagicMock()
    transformer.science_container.close.side_effect = BrokenPipeError()

    stop_science_container(transformer)

    transformer.science_container.close.assert_called_once()


def test_init_logging_prints_each_line_once(monkeypatch):
    import logging

    monkeypatch.delenv("VECTOR_HOST", raising=False)
    monkeypatch.delenv("VECTOR_SOCKET", raising=False)
    monkeypatch.delenv("LOGSTASH_HOST", raising=False)
    root = logging.getLogger()
    saved = list(root.handlers)
    try:
        init_logging(REQUEST_ID)
        streams = [h for h in root.handlers if type(h) is logging.StreamHandler]
        assert len(streams) == 1
    finally:
        root.handlers[:] = saved
