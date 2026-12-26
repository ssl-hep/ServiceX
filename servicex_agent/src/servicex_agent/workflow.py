import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    is_cancelled_exception,
)

with workflow.unsafe.imports_passed_through():
    from agents import Agent, ModelRetrySettings, ModelSettings, RunConfig, Runner
    from agents.exceptions import AgentsException, MaxTurnsExceeded, ModelRefusalError

    from servicex_agent import failures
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
    from servicex_agent.limits import (
        MAX_ATTEMPTS,
        MAX_OUTPUT_TOKENS,
        LimitReached,
        TurnBudget,
        failure_kind,
    )
    from servicex_agent.prompt import NO_TOOLS_TAIL, Preparation, TurnSetup
    from servicex_agent.question import build_input
    from servicex_agent.stub import Answer, AnswerInput, StubAgent

# Reads and writes on the orchestrator. Retried without end: the app gives the workflow 15
# minutes in all, and an answer is worth waiting that long to save.
ORCHESTRATOR_TIMEOUT = timedelta(seconds=30)
# The answer has to leave time to save it, or to save that there is none.
ANSWER_TIMEOUT = timedelta(minutes=12)
# One try of the stub
STUB_ATTEMPT_TIMEOUT = timedelta(minutes=4)

# Without tools, the first call should be the answer. A model that calls a tool anyway is
# told that there is none, and may try again.
MAX_STEPS_WITHOUT_TOOLS = 3

WRAP_UP = (
    "You can't take any more steps. Answer now, in words, from what you already know, and "
    "say what you could not check."
)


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

        reply = await self._reply(input, context)
        saved = await self._orchestrator(RECORD_REPLY, input, reply, bool)
        return AgentTurnResult(reply.status if saved else TURN_GONE)

    async def _reply(self, input: AgentTurnInput, context: TurnContext) -> TurnReply:
        """An answer, or else a reply that says why there is none. Whatever goes wrong,
        the user hears of it."""
        turn = (input.request_id, input.turn, input.attempt)
        setup = TurnSetup()
        clock: asyncio.Timeout | None = None
        try:
            setup = await workflow.execute_activity_method(
                Preparation.prepare_turn,
                context.prompt_version,
                start_to_close_timeout=timedelta(seconds=30),
                schedule_to_close_timeout=timedelta(seconds=90),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if setup.stub:
                answer = await self._canned(input, context)
            else:
                async with asyncio.timeout(setup.limits.seconds) as clock:
                    answer = await self._ask(context, setup)
        except Exception as err:
            if clock is not None and clock.expired():
                # What comes out then is the LLM call's activity, cancelled
                kind = failures.TIME_LIMIT
            elif is_cancelled_exception(err):
                raise
            else:
                kind = self._failure_kind(err)
            # No more than the kinds: the error itself may quote the chat.
            workflow.logger.warning(
                "Turn %d ended without an answer: %s",
                input.turn,
                kind or type(err).__name__,
            )
            message = failures.user_message(
                kind,
                request_id=input.request_id,
                calls=setup.limits.llm_calls,
                tokens=setup.limits.tokens,
                seconds=setup.limits.seconds,
            )
            return TurnReply(*turn, TURN_FAILED, message)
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
    def _failure_kind(err: Exception) -> str | None:
        if isinstance(err, LimitReached):
            return err.kind
        if isinstance(err, MaxTurnsExceeded):
            return failures.CALL_LIMIT
        if isinstance(err, ModelRefusalError):
            return failures.REFUSED
        return failure_kind(err)

    async def _canned(self, input: AgentTurnInput, context: TurnContext) -> Answer:
        return await workflow.execute_activity_method(
            StubAgent.answer,
            AnswerInput(context, input.attempt),
            schedule_to_close_timeout=ANSWER_TIMEOUT,
            start_to_close_timeout=STUB_ATTEMPT_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _ask(self, context: TurnContext, setup: TurnSetup) -> Answer:
        budget = TurnBudget(setup.limits)
        agent = Agent(
            name="servicex-diagnosis",
            instructions=f"{setup.prompt}\n\n{NO_TOOLS_TAIL}",
            model=setup.model,
            model_settings=ModelSettings(
                max_tokens=MAX_OUTPUT_TOKENS,
                retry=ModelRetrySettings(
                    max_retries=MAX_ATTEMPTS - 1, policy=budget.may_retry
                ),
            ),
        )
        # By default, a tool name that the model made up ends the run.
        config = RunConfig(tool_not_found_behavior="return_error_to_model")
        asked: list[Any] = build_input(context, setup.send)
        try:
            result = await Runner.run(
                agent,
                asked,
                max_turns=MAX_STEPS_WITHOUT_TOOLS,
                hooks=budget,
                run_config=config,
            )
        except (LimitReached, MaxTurnsExceeded) as err:
            # One more call, which the budget has kept, for an answer from what is there
            budget.wrapping_up = True
            result = await Runner.run(
                agent,
                [*self._so_far(asked, err), {"role": "user", "content": WRAP_UP}],
                max_turns=1,
                hooks=budget,
                run_config=config,
            )
        content = str(result.final_output)
        return Answer(
            content=content,
            # Calls of tools that don't exist are no lookups, so nobody sees them. Step 5
            # adds the real ones here and to the items.
            tools=[],
            # Only this turn's own. The orchestrator puts the turns together again.
            items=[{"role": "assistant", "content": content}],
            prompt_version=setup.prompt_version,
        )

    @staticmethod
    def _so_far(asked: list[Any], err: AgentsException) -> list[Any]:
        items = err.run_data.new_items if err.run_data else []
        return [*asked, *(item.to_input_item() for item in items)]

    @staticmethod
    async def _orchestrator(name: str, input: AgentTurnInput, arg, result_type: type):
        return await workflow.execute_activity(
            name,
            arg,
            result_type=result_type,
            task_queue=input.orchestrator_queue,
            start_to_close_timeout=ORCHESTRATOR_TIMEOUT,
        )
