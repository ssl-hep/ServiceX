"""The cluster-wide worker cap: WorkerBudgetWorkflow and the pools that ask it."""

import asyncio
import time
import uuid
from collections import defaultdict

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.converter import DataConverter
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from servicex_orchestrator.activities import PoolActivities
from servicex_orchestrator.config import WORKER_BUDGET_WORKFLOW_ID
from servicex_orchestrator.models import (
    PoolInput,
    PoolLease,
    PoolSpec,
    WorkerBudgetState,
)
from servicex_orchestrator.workflows import (
    WORKFLOWS,
    PoolManagerWorkflow,
    WorkerBudgetWorkflow,
)
from servicex_orchestrator.workflows.worker_budget import shares_in_arrival_order

# ----- shares -----------------------------------------------------------------------


def test_older_pools_get_slots_first():
    assert shares_in_arrival_order(10, [("a", 7), ("b", 5), ("c", 5)]) == {
        "a": 7,
        "b": 3,
        "c": 0,
    }


def test_shares_never_exceed_demand():
    assert shares_in_arrival_order(10, [("a", 3), ("b", 0), ("c", 4)]) == {
        "a": 3,
        "b": 0,
        "c": 4,
    }


async def test_budget_state_round_trips():
    """Continue-as-new state must survive JSON."""
    state = WorkerBudgetState(
        cap=10,
        leases=[PoolLease("r", "pool-r", 5, 3, 5, 1.0, 2.0, 90.0, starved_since=1.5)],
        pending_wakes=["pool-x"],
        last_report=2.0,
        lease_clock=1.5,
    )
    converter = DataConverter.default
    [payload] = await converter.encode([state])
    [decoded] = await converter.decode([payload], [WorkerBudgetState])
    assert decoded == state


# ----- pools under a cap ------------------------------------------------------------


class CountingBackend:
    """A WorkerBackend whose pilots exist only as counts the test can change."""

    def __init__(self):
        self.live: dict[str, int] = defaultdict(int)
        self.most_at_once = 0

    def total(self) -> int:
        return sum(self.live.values())

    async def count_live_pilots(self, request_id: str) -> int:
        return self.live[request_id]

    async def launch_pilots(self, spec: PoolSpec, count: int, generation: int) -> None:
        self.live[spec.request_id] += count
        self.most_at_once = max(self.most_at_once, self.total())

    async def delete_pool(self, request_id: str) -> None:
        self.live[request_id] = 0

    async def cleanup_request(self, request_id: str) -> None:
        self.live[request_id] = 0

    def exit_pilots(self, request_id: str, n: int) -> None:
        self.live[request_id] -= n


@pytest.fixture
async def env():
    # A real dev server: the time-skipping one lacks update-with-start
    async with await WorkflowEnvironment.start_local() as env:
        yield env


@pytest.fixture
async def budgeted(env):
    """An orchestrator worker whose pools share a cap of 10; yields (queue, backend)."""
    backend = CountingBackend()
    task_queue = f"test-{uuid.uuid4()}"
    async with Worker(
        env.client,
        task_queue=task_queue,
        workflows=WORKFLOWS,
        activities=PoolActivities(backend, max_total_workers=10).all(),
    ):
        yield task_queue, backend


async def _start_pool(env, task_queue, request_id, backlog=50, reconcile=0.2):
    spec = PoolSpec(request_id, "img", "cm", "python", "cmd", "object-store", "x")
    handle = await env.client.start_workflow(
        PoolManagerWorkflow.run,
        PoolInput(spec=spec, max_workers=20, reconcile_seconds=reconcile),
        id=f"pool-{request_id}",
        task_queue=task_queue,
    )
    await handle.signal(PoolManagerWorkflow.backlog, args=[backlog, 1])
    return handle


async def _eventually(check, timeout=5.0):
    """Wait for `check()` (sync or async) to be true."""
    deadline = time.monotonic() + timeout
    while True:
        result = check()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


async def _budget(env) -> WorkerBudgetState:
    return await env.client.get_workflow_handle(WORKER_BUDGET_WORKFLOW_ID).query(
        WorkerBudgetWorkflow.state
    )


async def test_older_request_keeps_its_slots(env, budgeted):
    task_queue, backend = budgeted
    a = await _start_pool(env, task_queue, "a")
    await _eventually(lambda: backend.live["a"] == 10)

    await _start_pool(env, task_queue, "b")
    await asyncio.sleep(1)  # several reconciles of both
    assert backend.live["b"] == 0  # the cap is full; no one is killed for b

    # a's pilots exit, and a, the older request, replaces them
    backend.exit_pilots("a", 3)
    await _eventually(lambda: backend.live["a"] == 10)
    assert backend.live["b"] == 0

    # Once a wants fewer, its exits go to b
    await a.signal(PoolManagerWorkflow.backlog, args=[4, 2])
    backend.exit_pilots("a", 6)
    await _eventually(lambda: backend.live == {"a": 4, "b": 6})
    assert backend.most_at_once == 10


async def test_freed_slots_wake_a_waiting_pool(env, budgeted):
    task_queue, backend = budgeted
    a = await _start_pool(env, task_queue, "a")
    await _eventually(lambda: backend.live["a"] == 10)
    # b reconciles only every 60 s on its own
    await _start_pool(env, task_queue, "b", reconcile=60)
    await _eventually(lambda: _known(env, "b"))

    await a.signal(PoolManagerWorkflow.backlog, args=[6, 2])
    backend.exit_pilots("a", 4)
    # a reports the exits, and the budget wakes b long before b's timer
    await _eventually(lambda: backend.live["b"] == 4, timeout=3)
    assert backend.most_at_once == 10


async def test_canceled_pool_returns_its_slots(env, budgeted):
    task_queue, backend = budgeted
    a = await _start_pool(env, task_queue, "a")
    await _eventually(lambda: backend.live["a"] == 10)
    await _start_pool(env, task_queue, "b", backlog=8, reconcile=60)
    await _eventually(lambda: _known(env, "b"))

    await a.cancel()
    with pytest.raises(WorkflowFailureError):
        await a.result()

    await _eventually(lambda: backend.live["b"] == 8, timeout=3)
    assert [lease.request_id for lease in (await _budget(env)).leases] == ["b"]


async def test_pool_that_stops_reporting_expires(env, budgeted):
    task_queue, backend = budgeted
    a = await _start_pool(env, task_queue, "a")
    await _eventually(lambda: backend.live["a"] == 10)
    await _start_pool(env, task_queue, "b")

    # Gone without a release: its lease (3 reconciles, 0.6 s) runs out
    await a.terminate()
    del backend.live["a"]  # cleanup_request's job
    await _eventually(lambda: backend.live["b"] == 10)
    assert [lease.request_id for lease in (await _budget(env)).leases] == ["b"]


async def test_no_cap_never_starts_the_budget(env):
    backend = CountingBackend()
    task_queue = f"test-{uuid.uuid4()}"
    async with Worker(
        env.client,
        task_queue=task_queue,
        workflows=WORKFLOWS,
        activities=PoolActivities(backend).all(),
    ):
        a = await _start_pool(env, task_queue, "a")
        await _eventually(lambda: backend.live["a"] == 20)
        await a.cancel()
        with pytest.raises(WorkflowFailureError):
            await a.result()

    with pytest.raises(RPCError) as err:
        await env.client.get_workflow_handle(WORKER_BUDGET_WORKFLOW_ID).describe()
    assert err.value.status == RPCStatusCode.NOT_FOUND


async def _known(env, request_id: str) -> bool:
    """The budget has heard from the pool, and it's waiting for slots."""
    leases = {lease.request_id: lease for lease in (await _budget(env)).leases}
    lease = leases.get(request_id)
    return lease is not None and lease.demand > 0


async def test_orchestrator_outage_expires_no_one(env):
    """After the worker was down for many leases, the first pool to report must not
    take the slots of the others, whose pilots are still running."""
    backend = CountingBackend()
    task_queue = f"test-{uuid.uuid4()}"

    def worker():
        return Worker(
            env.client,
            task_queue=task_queue,
            workflows=WORKFLOWS,
            activities=PoolActivities(backend, max_total_workers=10).all(),
        )

    async with worker():
        await _start_pool(env, task_queue, "a", backlog=5)
        await _eventually(lambda: backend.live["a"] == 5)
        await _start_pool(env, task_queue, "b")
        await _eventually(lambda: backend.live == {"a": 5, "b": 5})
        await _start_pool(env, task_queue, "c")
        await _eventually(lambda: _known(env, "c"))

    await asyncio.sleep(3)  # five leases

    async with worker():
        await asyncio.sleep(2)
        leases = (await _budget(env)).leases
    assert sorted(lease.request_id for lease in leases) == ["a", "b", "c"]
    assert backend.most_at_once == 10
