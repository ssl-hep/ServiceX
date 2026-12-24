import asyncio
import contextlib
import logging
import os
import signal
import uuid
from unittest import mock

import pytest
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment

from fakes import FakeDatabase

from servicex_orchestrator import db, worker
from servicex_orchestrator.activities import StubPoolBackend, build_stubs
from servicex_orchestrator.backends.condor_client import CondorError
from servicex_orchestrator.backends.condor_config import HTCondorPilotConfig
from servicex_orchestrator.backends.htcondor import HTCondorBackend
from servicex_orchestrator.config import Settings
from servicex_orchestrator.models import REQUEST_COMPLETE, TransformRequestInput
from servicex_orchestrator.worker import build_worker, build_workers, connect, running
from servicex_orchestrator.workflows import PingWorkflow, TransformRequestWorkflow


def _settings(env: WorkflowEnvironment, **kwargs) -> Settings:
    return Settings(
        temporal_address=env.client.service_client.config.target_host,
        temporal_namespace=env.client.namespace,
        task_queue=f"test-{uuid.uuid4()}",
        log_level="INFO",
        **kwargs,
    )


async def test_ping_workflow_runs_on_worker():
    async with await WorkflowEnvironment.start_time_skipping() as env:
        settings = _settings(env)
        async with build_worker(
            env.client, settings, db_activities=FakeDatabase().all()
        ):
            result = await env.client.execute_workflow(
                PingWorkflow.run,
                "hello",
                id=f"ping-{uuid.uuid4()}",
                task_queue=settings.task_queue,
            )
    assert result.startswith("pong from ")
    assert result.endswith(": hello")


async def test_connect_returns_client_once_namespace_exists():
    async with await WorkflowEnvironment.start_local() as env:
        client = await connect(_settings(env))
        assert client.namespace == env.client.namespace


async def test_stub_did_finders_serve_lookups():
    async with await WorkflowEnvironment.start_time_skipping() as env:
        settings = _settings(
            env,
            stub_dataset_files=3,
            stub_activity_delay_seconds=0.0,
            stub_did_finder_schemes=("rucio", "cernopendata"),
        )
        workers = build_workers(
            env.client, settings, db_activities=FakeDatabase().all()
        )
        assert [w.task_queue for w in workers] == [
            settings.task_queue,
            "did-finder-rucio",
            "did-finder-cernopendata",
        ]
        request_id = str(uuid.uuid4())
        async with running(workers):
            result = await env.client.execute_workflow(
                TransformRequestWorkflow.run,
                TransformRequestInput(
                    request_id=request_id,
                    did="mc23:some.dataset",
                    did_scheme="rucio",
                    dataset_id=1,
                    image="img",
                    generated_code_dir="req-1",
                    transformer_language="python",
                    transformer_command="cmd",
                    result_destination="object-store",
                    result_format="parquet",
                    max_workers=2,
                ),
                id=f"transform-{request_id}",
                task_queue=settings.task_queue,
            )
    assert result.status == REQUEST_COMPLETE
    assert result.files_completed == 3


# ----- connect: waiting for the frontend and namespace -----------------------------


class _FakeWorkflowService:
    def __init__(self, errors):
        self.errors = list(errors)

    async def describe_namespace(self, request):
        if self.errors:
            raise self.errors.pop(0)


class _FakeClient:
    def __init__(self, describe_errors=()):
        self.workflow_service = _FakeWorkflowService(describe_errors)


def _plain_settings(**kwargs) -> Settings:
    return Settings(
        temporal_address="temporal:7233",
        temporal_namespace="servicex",
        task_queue="orchestrator",
        log_level="INFO",
        **kwargs,
    )


def _rpc_error(status: RPCStatusCode) -> RPCError:
    return RPCError("nope", status, b"")


@pytest.fixture
def sleeps(monkeypatch) -> list:
    """The backoffs connect waits, without waiting them."""
    waited = []

    async def fake_sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(worker.asyncio, "sleep", fake_sleep)
    return waited


async def test_connect_retries_until_frontend_and_namespace_exist(
    monkeypatch, sleeps, caplog
):
    client = _FakeClient(
        [_rpc_error(RPCStatusCode.NOT_FOUND), _rpc_error(RPCStatusCode.UNAVAILABLE)]
    )
    outcomes = [RuntimeError("connection refused"), client, client, client]

    async def fake_connect(address, namespace):
        assert (address, namespace) == ("temporal:7233", "servicex")
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(worker.Client, "connect", fake_connect)
    caplog.set_level(logging.WARNING, logger=worker.__name__)

    assert await connect(_plain_settings()) is client
    assert sleeps == [1.0, 2.0, 4.0]
    messages = caplog.text
    assert "not reachable yet: connection refused" in messages
    assert "namespace 'servicex' does not exist yet" in messages
    assert "frontend unavailable" in messages


async def test_connect_backoff_is_capped(monkeypatch, sleeps):
    failures = 8

    async def fake_connect(address, namespace):
        nonlocal failures
        if failures:
            failures -= 1
            raise RuntimeError("connection refused")
        return _FakeClient()

    monkeypatch.setattr(worker.Client, "connect", fake_connect)
    await connect(_plain_settings())
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]


async def test_connect_raises_other_rpc_errors(monkeypatch, sleeps):
    async def fake_connect(address, namespace):
        return _FakeClient([_rpc_error(RPCStatusCode.PERMISSION_DENIED)])

    monkeypatch.setattr(worker.Client, "connect", fake_connect)
    with pytest.raises(RPCError):
        await connect(_plain_settings())
    assert sleeps == []


# ----- open_database and run ------------------------------------------------------


class _FakeEngine:
    def __init__(self):
        self.disposed = False

    async def dispose(self):
        self.disposed = True


async def test_open_database_needs_a_url():
    with pytest.raises(db.DatabaseUnavailable, match="DATABASE_URL is not set"):
        await worker.open_database(_plain_settings())


async def test_open_database_checks_the_schema(monkeypatch, caplog):
    engine = _FakeEngine()
    monkeypatch.setattr(worker.db, "create_engine", lambda settings: engine)
    monkeypatch.setattr(worker.db, "describe", lambda engine: "db:5432/servicex")

    async def startup_check(checked):
        assert checked is engine
        return "v1_10_0"

    monkeypatch.setattr(worker.db, "startup_check", startup_check)
    caplog.set_level(logging.INFO, logger=worker.__name__)

    settings = _plain_settings(database_url="postgresql://u:p@db/servicex")
    assert await worker.open_database(settings) is engine
    assert not engine.disposed
    assert "db:5432/servicex (schema revision v1_10_0, pool 5+5)" in caplog.text


async def test_open_database_disposes_the_pool_when_the_check_fails(monkeypatch):
    engine = _FakeEngine()
    monkeypatch.setattr(worker.db, "create_engine", lambda settings: engine)

    async def startup_check(checked):
        raise db.SchemaMismatch(None, ["no requests table"])

    monkeypatch.setattr(worker.db, "startup_check", startup_check)
    settings = _plain_settings(database_url="postgresql://u:p@db/servicex")
    with pytest.raises(db.SchemaMismatch):
        await worker.open_database(settings)
    assert engine.disposed


@pytest.mark.parametrize("fails", [False, True])
async def test_run_disposes_the_pool(monkeypatch, fails):
    engine = _FakeEngine()
    settings = _plain_settings()

    async def open_database(opened):
        assert opened is settings
        return engine

    async def fake_run(ran, ran_engine):
        assert (ran, ran_engine) == (settings, engine)
        if fails:
            raise RuntimeError("worker failed")

    monkeypatch.setattr(worker, "open_database", open_database)
    monkeypatch.setattr(worker, "_run", fake_run)
    if fails:
        with pytest.raises(RuntimeError, match="worker failed"):
            await worker.run(settings)
    else:
        await worker.run(settings)
    assert engine.disposed


# ----- _run: start-up and shutdown --------------------------------------------------


def _send_sigterm():
    os.kill(os.getpid(), signal.SIGTERM)


async def test_shutdown_while_waiting_for_temporal(monkeypatch, caplog):
    async def never_connects(settings):
        _send_sigterm()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "connect", never_connects)
    monkeypatch.setattr(
        worker,
        "build_workers",
        lambda *args, **kwargs: pytest.fail("no workers without Temporal"),
    )
    caplog.set_level(logging.INFO, logger=worker.__name__)

    await asyncio.wait_for(worker._run(_plain_settings(), object()), timeout=10)
    assert "Shutdown requested before Temporal was reachable" in caplog.text


class _KubernetesLikeBackend:
    """Any backend but the stub one: _run leaves closing it to its owner."""

    def __getattr__(self, name):
        async def unused(*args, **kwargs):
            pytest.fail(f"{name} should not run")

        return unused


@pytest.mark.parametrize("stub", [True, False], ids=["stub", "kubernetes"])
async def test_run_polls_until_sigterm_then_drains(monkeypatch, caplog, stub):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        schemes = ("rucio",) if stub else ()
        settings = _settings(env, stub_did_finder_schemes=schemes)
        closed = []
        if stub:
            backend = StubPoolBackend(build_stubs(settings))

            async def close():
                closed.append(True)

            monkeypatch.setattr(backend, "close", close)
        else:
            backend = _KubernetesLikeBackend()
        monkeypatch.setattr(worker, "build_backend", lambda s: backend)

        async def fake_connect(connected):
            assert connected is settings
            return env.client

        monkeypatch.setattr(worker, "connect", fake_connect)

        queues = [settings.task_queue, *(f"did-finder-{s}" for s in schemes)]
        real_running = worker.running

        @contextlib.asynccontextmanager
        async def running_then_stop(workers):
            async with real_running(workers) as started:
                assert [w.task_queue for w in started] == queues
                _send_sigterm()
                yield started

        monkeypatch.setattr(worker, "running", running_then_stop)
        caplog.set_level(logging.INFO, logger=worker.__name__)

        # The DB activities only hold the engine until they run.
        await asyncio.wait_for(worker._run(settings, object()), timeout=30)

    assert closed == ([True] if stub else [])
    polling = ", ".join(repr(q) for q in queues)
    assert f"Polling task queues {polling} in namespace" in caplog.text
    assert ("Serving STUB dataset lookups for DID schemes rucio" in caplog.text) == stub
    assert "Shutdown requested, draining in-flight tasks" in caplog.text


# ----- main ------------------------------------------------------------------------


class _FakeVector:
    def __init__(self):
        self.stopped = False
        self.handlers = [mock.Mock(), mock.Mock()]

    def stop(self):
        self.stopped = True


def _patch_main(monkeypatch, vector, run):
    settings = _plain_settings(vector_host="vector", vector_port=9000)
    monkeypatch.setattr(worker.Settings, "from_env", classmethod(lambda cls: settings))
    configured = []

    def configure_logging(level, vector_host, vector_port, instance):
        configured.append((level, vector_host, vector_port, instance))
        return vector

    monkeypatch.setattr(worker, "configure_logging", configure_logging)
    monkeypatch.setattr(worker, "run", run)
    return configured


def test_main_runs_and_flushes_vector(monkeypatch):
    vector = _FakeVector()
    ran = []

    async def run(settings):
        ran.append(settings.task_queue)

    configured = _patch_main(monkeypatch, vector, run)
    worker.main()
    assert configured == [("INFO", "vector", 9000, "Unknown")]
    assert ran == ["orchestrator"]
    assert vector.stopped
    for handler in vector.handlers:
        handler.close.assert_called_once_with()


@pytest.mark.parametrize(
    "error",
    [
        db.DatabaseUnavailable("connection refused"),
        db.SchemaMismatch("v1_9_0", ["files.file_key is missing"]),
    ],
)
def test_main_exits_1_on_a_database_check_failure(monkeypatch, caplog, error):
    async def run(settings):
        raise error

    _patch_main(monkeypatch, None, run)
    with pytest.raises(SystemExit) as exit_:
        worker.main()
    assert exit_.value.code == 1
    assert "Orchestrator database check failed" in caplog.text


def test_main_exits_1_when_the_schedd_refuses_us(monkeypatch, caplog):
    async def run(settings):
        raise CondorError("denied")

    _patch_main(monkeypatch, None, run)
    with pytest.raises(SystemExit) as exit_:
        worker.main()
    assert exit_.value.code == 1
    assert "Orchestrator HTCondor check failed: denied" in caplog.text


async def test_the_schedd_is_checked_before_polling(monkeypatch):
    """A bad token ends the worker at start-up, not at its first launch."""
    backend = HTCondorBackend(
        HTCondorPilotConfig("cm", "schedd", "/token", "sidecar:1", "t:443", "servicex")
    )

    async def refuse():
        raise CondorError("denied")

    async def connect(settings):
        return None

    def build_workers(*args, **kwargs):
        raise AssertionError("built the workers first")

    monkeypatch.setattr(backend, "check_access", refuse)
    monkeypatch.setattr(worker, "connect", connect)
    monkeypatch.setattr(worker, "build_backend", lambda settings: backend)
    monkeypatch.setattr(worker, "build_workers", build_workers)
    with pytest.raises(CondorError):
        await worker._run(Settings.from_env({}), None)


def test_main_lets_other_errors_through_after_flushing(monkeypatch):
    vector = _FakeVector()

    async def run(settings):
        raise RuntimeError("boom")

    _patch_main(monkeypatch, vector, run)
    with pytest.raises(RuntimeError, match="boom"):
        worker.main()
    assert vector.stopped
