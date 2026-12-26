from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    is_cancelled_exception,
)

with workflow.unsafe.imports_passed_through():
    from servicex_agent.contract import (
        READ_TURN_CONTEXT,
        RECORD_REPLY,
        TURN_FAILED,
        TURN_GONE,
        TURN_READY,
        AgentTurnInput,
        AgentTurnResult,
        TurnContext,
        TurnReply,
    )
    from servicex_agent.stub import Answer, AnswerInput, StubAgent

# Reads and writes on the orchestrator. Retried without end: the app gives the workflow 15
# minutes in all, and an answer is worth waiting that long to save.
ORCHESTRATOR_TIMEOUT = timedelta(seconds=30)
# The answer has to leave time to save it, or to save that there is none.
ANSWER_TIMEOUT = timedelta(minutes=12)
# One try, so that a worker that died doesn't hold up the answer for all of it
ANSWER_ATTEMPT_TIMEOUT = timedelta(minutes=4)

FAILED_REPLY = "I couldn't finish this answer. Please try again in a few minutes."


@workflow.defn
class AgentTurnWorkflow:
    """One turn of the chat about a failed request (plan §8.5).

    Id `diagnosis-<request_id>-turn-<n>`, started by the app. Turn 0 is the diagnosis
    itself, and each message from the user is one more. The app shows the turn as pending
    until this has saved a reply, and as failed if none comes within about 15 minutes.
    """

    @workflow.run
    async def run(self, input: AgentTurnInput) -> AgentTurnResult:
        try:
            context: TurnContext = await self._orchestrator(
                READ_TURN_CONTEXT, input, input, TurnContext
            )
        except ActivityError as err:
            if isinstance(err.cause, ApplicationError) and err.cause.type == TURN_GONE:
                return AgentTurnResult(TURN_GONE)
            raise

        reply = await self._answer(input, context)
        saved = await self._orchestrator(RECORD_REPLY, input, reply, bool)
        return AgentTurnResult(reply.status if saved else TURN_GONE)

    async def _answer(self, input: AgentTurnInput, context: TurnContext) -> TurnReply:
        turn = (input.request_id, input.turn, input.attempt)
        try:
            answer: Answer = await workflow.execute_activity_method(
                StubAgent.answer,
                AnswerInput(context, input.attempt),
                schedule_to_close_timeout=ANSWER_TIMEOUT,
                start_to_close_timeout=ANSWER_ATTEMPT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except ActivityError as err:
            if is_cancelled_exception(err):
                raise
            # The cause is in the workflow's history. It may quote the chat, so it stays
            # out of the log.
            workflow.logger.warning("Turn %d ended without an answer", input.turn)
            return TurnReply(*turn, TURN_FAILED, FAILED_REPLY)
        return TurnReply(
            *turn,
            TURN_READY,
            answer.content,
            tools=answer.tools,
            items=answer.items,
            prompt_version=answer.prompt_version,
            trace_id=answer.trace_id,
        )

    @staticmethod
    async def _orchestrator(name: str, input: AgentTurnInput, arg, result_type: type):
        return await workflow.execute_activity(
            name,
            arg,
            result_type=result_type,
            task_queue=input.orchestrator_queue,
            start_to_close_timeout=ORCHESTRATOR_TIMEOUT,
        )
