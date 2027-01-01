"""Dataset lookups end to end on a real Postgres: the real app's PUT files endpoint,
the real orchestrator worker and the real DIDFinderWorker (with a fake catalog,
fake_finder.py). Transforms are the stubs of tests/stubs.py; claiming files, recording
their results and finishing the request are real.

Run it with scripts/lookup-e2e-test.sh, which sets up the database and the env:
CONTRACT_ADMIN_URL, CONTRACT_ORCHESTRATOR_URL, E2E_APP_DIR (servicex_app) and
DID_FINDER_LIB_DIR (a ServiceX_DID_Finder_lib checkout with its poetry env).
"""

import os
import pathlib
import uuid

import pytest
import pytest_asyncio
from temporalio.testing import WorkflowEnvironment

from pg_seed import ADMIN_URL, ORCHESTRATOR_URL, Seeder, engine
from processes import native, process, servicex_app, wait_for_log
from servicex_orchestrator.activities import build_db_activities
from servicex_orchestrator.config import Settings
from servicex_orchestrator.models import (
    REQUEST_COMPLETE,
    TransformRequestInput,
    TransformRequestTuning,
)
from servicex_orchestrator.worker import build_worker
from servicex_orchestrator.workflows import TransformRequestWorkflow
from stubs import STUB_FILE_BYTES, STUB_FILE_EVENTS, StubPoolBackend

APP_DIR = os.environ.get("E2E_APP_DIR")
LIB_DIR = os.environ.get("DID_FINDER_LIB_DIR")
FAKE_FINDER = pathlib.Path(__file__).with_name("fake_finder.py")

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not (ADMIN_URL and ORCHESTRATOR_URL and APP_DIR and LIB_DIR),
        reason="run scripts/lookup-e2e-test.sh",
    ),
    pytest.mark.asyncio(loop_scope="module"),
]

FILE_SIZE = 1000
FILE_EVENTS = 10


@pytest.fixture(scope="module")
def state_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("e2e")


@pytest.fixture(scope="module")
def app_endpoint(state_dir):
    """The real ServiceX app, in Temporal mode, on the e2e Postgres."""
    with servicex_app(APP_DIR, ADMIN_URL, state_dir) as url:
        yield f"{url}/servicex/internal/transformation/"


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def temporal():
    async with await WorkflowEnvironment.start_local() as env:
        yield env


@pytest.fixture(scope="module")
def finder(temporal, app_endpoint, state_dir):
    """The fake catalog behind the real DIDFinderWorker, in the lib's poetry env."""
    env = {
        "TEMPORAL_ADDRESS": temporal.client.service_client.config.target_host,
        "SERVICEX_INTERNAL_ENDPOINT": app_endpoint,
        "E2E_STATE_DIR": str(state_dir),
    }
    args = native(["poetry", "run", "python", str(FAKE_FINDER)])
    log = state_dir / "finder.log"
    with process(args, LIB_DIR, env, log) as running:
        wait_for_log(log, "polling task queue", running)
        yield state_dir / "lookups.log"


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def task_queue(temporal):
    """The orchestrator worker, with its real DB activities as its own role."""
    orchestrator = engine(ORCHESTRATOR_URL)
    settings = Settings(
        temporal_address=temporal.client.service_client.config.target_host,
        temporal_namespace=temporal.client.namespace,
        task_queue=f"e2e-{uuid.uuid4()}",
        log_level="INFO",
    )
    async with build_worker(
        temporal.client, settings, build_db_activities(orchestrator), StubPoolBackend()
    ):
        yield settings.task_queue
    await orchestrator.dispose()


@pytest_asyncio.fixture(loop_scope="module")
async def seed():
    admin = engine(ADMIN_URL)
    seeder = Seeder(admin)
    yield seeder
    await seeder.cleanup()
    await admin.dispose()


async def _run(temporal, task_queue, request_id, dataset_id, did):
    return await temporal.client.execute_workflow(
        TransformRequestWorkflow.run,
        TransformRequestInput(
            request_id=request_id,
            did=f"rucio://{did}",
            did_scheme="rucio",
            dataset_id=dataset_id,
            image="img",
            generated_code_dir="req-1",
            transformer_language="python",
            transformer_command="cmd",
            result_destination="object-store",
            result_format="parquet",
            max_workers=2,
            tuning=TransformRequestTuning(batch_size=50, pool_reconcile_seconds=1),
        ),
        id=f"transform-{request_id}",
        task_queue=task_queue,
    )


def _lookups(log: pathlib.Path, dataset_id: int) -> int:
    if not log.exists():
        return 0
    lines = log.read_text().splitlines()
    return sum(1 for line in lines if line.split()[0] == str(dataset_id))


async def _dataset(seed, dataset_id):
    return await seed.row(
        "SELECT d.lookup_status, d.n_files, d.size, d.events, "
        "(SELECT count(*) FROM files f WHERE f.dataset_id = d.id) AS rows, "
        "(SELECT count(DISTINCT file_key) FROM files f WHERE f.dataset_id = d.id) "
        "AS keys FROM datasets d WHERE d.id = :d",
        d=dataset_id,
    )


async def _request(seed, request_id):
    return await seed.row(
        "SELECT status, files, files_completed, files_failed, total_events, "
        "total_bytes, failure_description, finish_time IS NOT NULL AS finished, "
        "(SELECT count(*) FROM transform_result t WHERE t.request_id = r.request_id "
        "AND t.transform_status = 'success') AS results "
        "FROM requests r WHERE request_id = :r",
        r=request_id,
    )


def _finished(n):
    """The request row once its n files transformed."""
    return (
        REQUEST_COMPLETE,
        n,
        n,
        0,
        n * STUB_FILE_EVENTS,
        n * STUB_FILE_BYTES,
        None,
        True,
        n,
    )


def _complete(n):
    return ("complete", n, n * FILE_SIZE, n * FILE_EVENTS, n, n)


async def test_lookup_twice_then_cache_hit(temporal, task_queue, finder, seed):
    did = "e2e:twice-10"
    dataset_id = await seed.dataset("looking")

    first = await seed.request(dataset_id, status="lookup")
    result = await _run(temporal, task_queue, first, dataset_id, did)
    assert result.status == REQUEST_COMPLETE
    assert tuple(await _dataset(seed, dataset_id)) == _complete(10)
    assert tuple(await _request(seed, first)) == _finished(10)
    assert _lookups(finder, dataset_id) == 1

    # The lookup runs again on the same row (as after a failed lookup, which submit
    # marks `looking` again): the files are upserted, not duplicated.
    await seed.execute(
        "UPDATE datasets SET lookup_status = 'looking' WHERE id = :d", d=dataset_id
    )
    again = await seed.request(dataset_id, status="lookup")
    result = await _run(temporal, task_queue, again, dataset_id, did)
    assert result.status == REQUEST_COMPLETE
    assert _lookups(finder, dataset_id) == 2
    assert tuple(await _dataset(seed, dataset_id)) == _complete(10)
    assert tuple(await _request(seed, again)) == _finished(10)

    # A request for the complete dataset (submit marks it running) skips the lookup.
    cached = await seed.request(dataset_id, status="running")
    result = await _run(temporal, task_queue, cached, dataset_id, did)
    assert result.status == REQUEST_COMPLETE
    assert _lookups(finder, dataset_id) == 2
    assert tuple(await _request(seed, cached)) == _finished(10)


async def test_forced_retry_leaves_no_duplicates(temporal, task_queue, finder, seed):
    dataset_id = await seed.dataset("looking")
    request_id = await seed.request(dataset_id, status="lookup")

    result = await _run(
        temporal, task_queue, request_id, dataset_id, "e2e:retry-12-failonce"
    )

    assert result.status == REQUEST_COMPLETE
    assert _lookups(finder, dataset_id) == 2, "the first attempt fails and is retried"
    assert tuple(await _dataset(seed, dataset_id)) == _complete(12)
    assert tuple(await _request(seed, request_id)) == _finished(12)
