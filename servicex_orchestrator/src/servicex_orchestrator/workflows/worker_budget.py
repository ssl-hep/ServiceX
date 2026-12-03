from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from servicex_orchestrator.models import (
        PoolLease,
        ReserveWorkersInput,
        WorkerBudgetInput,
        WorkerBudgetState,
    )
    from servicex_orchestrator.workflows.common import signal_workflow

# Warn about a pool that has wanted pilots but been granted none for this long. Its
# files wait in the queue, and TRANSFORM_SCHEDULE_TO_CLOSE (24 h) counts that wait.
STARVED_WARNING_SECONDS = 3600.0


def shares_in_arrival_order(cap: int, demands: list[tuple[str, int]]) -> dict[str, int]:
    """Split `cap` slots between `demands`, given oldest first: each pool gets what it
    asks for, as far as the slots go, before any newer pool gets one."""
    shares = {}
    remaining = cap
    for key, demand in demands:
        shares[key] = min(max(demand, 0), remaining)
        remaining -= shares[key]
    return shares


def held(lease: PoolLease) -> int:
    """Slots a pool takes: its live pilots, or what it was granted if that's more,
    since it may still be launching those."""
    return max(lease.live, lease.granted)


@workflow.defn
class WorkerBudgetWorkflow:
    """Shares MAX_TOTAL_WORKERS pilots between every request's pool.

    One per namespace, id `worker-budget`, started by the first `reserve_workers`
    (update-with-start). It never sees pilots: on every reconcile each pool reports
    how many it wants and how many are live (`reserve`), and gets back how many it may
    have. Pilots that exit show up as a smaller `live` in the pool's next report. A
    pool that ends sends `release`; one that stops reporting expires after its lease.

    Slots go to requests in the order they arrived: a newer request gets only what
    the older ones don't want. No pilot is killed to make room. When slots free up for
    a pool waiting on them, the pool gets a `wake` signal, so it reconciles at once
    instead of on its next timer.
    """

    @workflow.init
    def __init__(self, input: WorkerBudgetInput) -> None:
        state = input.state
        self._cap = state.cap
        self._leases: dict[str, PoolLease] = {
            lease.request_id: lease for lease in state.leases
        }
        self._pending_wakes: list[str] = list(state.pending_wakes)
        self._last_report = state.last_report
        self._lease_clock = state.lease_clock

    @workflow.update
    def reserve(self, input: ReserveWorkersInput) -> int:
        """Record the pool's report; return how many pilots it may have."""
        now = workflow.now().timestamp()
        self._advance_lease_clock(now, input.reconcile_seconds)
        self._cap = input.cap
        lease = self._leases.get(input.request_id)
        if lease is None:
            lease = PoolLease(
                request_id=input.request_id,
                pool_workflow_id=input.pool_workflow_id,
                demand=0,
                live=0,
                granted=0,
                first_seen=now,
                last_seen=self._lease_clock,
                lease_seconds=input.lease_seconds,
            )
            self._leases[input.request_id] = lease
        lease.pool_workflow_id = input.pool_workflow_id
        lease.demand = max(input.demand, 0)
        lease.live = max(input.live, 0)
        lease.last_seen = self._lease_clock
        lease.lease_seconds = input.lease_seconds
        lease.woken = False
        self._expire()

        shares = self._shares()
        others = sum(
            held(other) for other in self._leases.values() if other is not lease
        )
        lease.granted = max(0, min(shares[lease.request_id], self._cap - others))
        self._track_starvation(lease, now)
        self._wake_waiting(shares)
        return lease.granted

    @workflow.signal
    def release(self, request_id: str) -> None:
        """The pool ended and its pilots are deleted."""
        if self._leases.pop(request_id, None) is not None:
            workflow.logger.info("Pool of %s released its workers", request_id)
            self._wake_waiting(self._shares())

    @workflow.query
    def state(self) -> WorkerBudgetState:
        return self._state()

    @workflow.run
    async def run(self, input: WorkerBudgetInput) -> None:
        while True:
            await workflow.wait_condition(
                lambda: bool(self._pending_wakes)
                or workflow.info().is_continue_as_new_suggested()
            )
            while self._pending_wakes:
                await signal_workflow(self._pending_wakes.pop(0), "wake")
            if workflow.info().is_continue_as_new_suggested():
                break
        await workflow.wait_condition(workflow.all_handlers_finished)
        workflow.continue_as_new(WorkerBudgetInput(self._state()))

    # ----- bookkeeping --------------------------------------------------------------

    def _state(self) -> WorkerBudgetState:
        return WorkerBudgetState(
            cap=self._cap,
            leases=list(self._leases.values()),
            pending_wakes=list(self._pending_wakes),
            last_report=self._last_report,
            lease_clock=self._lease_clock,
        )

    def _shares(self) -> dict[str, int]:
        return shares_in_arrival_order(
            self._cap, [(key, lease.demand) for key, lease in self._leases.items()]
        )

    def _advance_lease_clock(self, now: float, reconcile_seconds: float) -> None:
        """Leases age on a clock that moves with real time between reports, but by
        at most one reconcile per report. A long silence from every pool means the
        orchestrator (or Temporal) was down, not that the pools vanished, and the
        first pool to report afterwards mustn't take everyone's slots."""
        if self._last_report:
            gap = max(now - self._last_report, 0.0)
            if gap > reconcile_seconds * 2:
                workflow.logger.info("No pool reported for %.0fs", gap)
            self._lease_clock += min(gap, reconcile_seconds)
        self._last_report = now

    def _expire(self) -> None:
        for key, lease in list(self._leases.items()):
            if self._lease_clock - lease.last_seen > lease.lease_seconds:
                workflow.logger.warning(
                    "Pool of %s stopped reporting; freeing its %d workers",
                    key,
                    held(lease),
                )
                del self._leases[key]

    def _wake_waiting(self, shares: dict[str, int]) -> None:
        """Signal `wake` to pools below their share while slots are free, oldest
        first, until the free slots are spoken for."""
        free = self._cap - sum(held(lease) for lease in self._leases.values())
        for key, lease in self._leases.items():
            if free <= 0:
                break
            if lease.woken:
                continue
            gap = shares[key] - held(lease)
            if gap > 0:
                lease.woken = True
                self._pending_wakes.append(lease.pool_workflow_id)
                free -= gap

    def _track_starvation(self, lease: PoolLease, now: float) -> None:
        if lease.granted > 0 or lease.demand == 0:
            lease.starved_since = None
            lease.starved_warned = False
            return
        if lease.starved_since is None:
            lease.starved_since = now
        elif (
            not lease.starved_warned
            and now - lease.starved_since > STARVED_WARNING_SECONDS
        ):
            lease.starved_warned = True
            workflow.logger.warning(
                "Request %s has waited %.0f min for a worker; MAX_TOTAL_WORKERS (%d) "
                "is shared by %d requests",
                lease.request_id,
                (now - lease.starved_since) / 60,
                self._cap,
                len(self._leases),
            )
