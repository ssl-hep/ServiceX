"""Stands in for the orchestrator: default data converter, no agent packages."""

from temporalio import workflow
from temporalio.workflow import ParentClosePolicy

from .contract import AGENT_QUEUE, TurnInput, TurnResult


@workflow.defn
class ParentWorkflow:
    @workflow.run
    async def run(self, turn: TurnInput, queue: str = AGENT_QUEUE) -> TurnResult:
        return await workflow.execute_child_workflow(
            "AgentTurnWorkflow",
            turn,
            id=f"diagnosis-{turn.request_id}-{turn.turn}",
            task_queue=queue,
            result_type=TurnResult,
            parent_close_policy=ParentClosePolicy.ABANDON,
        )
