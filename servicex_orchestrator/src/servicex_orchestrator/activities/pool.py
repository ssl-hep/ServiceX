"""The worker-pool activities, on whichever WorkerBackend this orchestrator runs.

The workflows call these by name (PoolManagerWorkflow: count_live_pilots,
reserve_workers, launch_pilots, delete_pool, release_workers;
TransformRequestWorkflow: cleanup_request), so keep the names and signatures.
"""

import dataclasses

from temporalio import activity
from temporalio.client import WithStartWorkflowOperation
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.service import RPCError, RPCStatusCode

from servicex_orchestrator.backends.base import WorkerBackend
from servicex_orchestrator.config import WORKER_BUDGET_WORKFLOW_ID
from servicex_orchestrator.models import (
    LaunchPilotsInput,
    PoolSpec,
    ReserveWorkersInput,
    WorkerBudgetInput,
)


class PoolActivities:
    """`max_total_workers` is the cluster-wide cap WorkerBudgetWorkflow enforces;
    0 means none, and the budget is never contacted."""

    def __init__(self, backend: WorkerBackend, max_total_workers: int = 0):
        self.backend = backend
        self.max_total_workers = max_total_workers

    @activity.defn
    async def count_live_pilots(self, request_id: str) -> int:
        return await self.backend.count_live_pilots(request_id)

    @activity.defn
    async def reserve_workers(self, input: ReserveWorkersInput) -> int:
        """Report the pool to the worker budget; return how many pilots it may have.

        Workflows can't send updates, so the pool does it through this activity. The
        first call starts the budget (update-with-start), on this activity's queue.
        """
        if self.max_total_workers <= 0:
            return input.demand
        return await activity.client().execute_update_with_start_workflow(
            "reserve",
            dataclasses.replace(input, cap=self.max_total_workers),
            result_type=int,
            start_workflow_operation=WithStartWorkflowOperation(
                "WorkerBudgetWorkflow",
                WorkerBudgetInput(),
                id=WORKER_BUDGET_WORKFLOW_ID,
                task_queue=activity.info().task_queue,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            ),
        )

    @activity.defn
    async def release_workers(self, request_id: str) -> None:
        """Give the request's slots back to the worker budget. No budget is success."""
        try:
            await (
                activity.client()
                .get_workflow_handle(WORKER_BUDGET_WORKFLOW_ID)
                .signal("release", request_id)
            )
        except RPCError as err:
            if err.status != RPCStatusCode.NOT_FOUND:
                raise

    @activity.defn
    async def launch_pilots(self, input: LaunchPilotsInput) -> None:
        activity.logger.info(
            "Launching %d pilots (generation %d) running %s",
            input.count,
            input.generation,
            input.spec.image,
        )
        await self.backend.launch_pilots(input.spec, input.count, input.generation)

    @activity.defn
    async def delete_pool(self, spec: PoolSpec) -> None:
        activity.logger.info("Deleting the pilots of %s", spec.request_id)
        await self.backend.delete_pool(spec.request_id)

    @activity.defn
    async def cleanup_request(self, request_id: str) -> None:
        activity.logger.info("Cleaning up after request %s", request_id)
        await self.backend.cleanup_request(request_id)

    def all(self) -> list:
        return [
            self.count_live_pilots,
            self.reserve_workers,
            self.release_workers,
            self.launch_pilots,
            self.delete_pool,
            self.cleanup_request,
        ]
