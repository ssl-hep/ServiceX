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
    from agents import (
        Agent,
        ModelRetrySettings,
        ModelSettings,
        RunConfig,
        Runner,
        trace,
    )
    from agents.exceptions import MaxTurnsExceeded, ModelRefusalError
    from opentelemetry import trace as otel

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
    from servicex_agent.lookups import Lookups, NoLookups
    from servicex_agent.prompt import (
        NO_TOOLS_NOW_TAIL,
        NO_TOOLS_TAIL,
        SOME_UNAVAILABLE_TAIL,
        UNAVAILABLE_TAIL,
        Preparation,
        TurnSetup,
    )
    from servicex_agent.question import build_input, build_question, has_lookups
    from servicex_agent.stub import Answer, AnswerInput, StubAgent
    from servicex_agent.tracing import TraceRecord, Tracing, trace_id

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
# With tools, what is kept of the turn's time for an answer from what was found by then
WRAP_UP_SECONDS = 60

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

    def __init__(self) -> None:
        # What the turn used, for the trace, also if it fails
        self._prompt_version = ""
        self._lookups: Lookups | None = None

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

        try:
            setup = await self._prepare(context)
        except ActivityError as err:
            if is_cancelled_exception(err):
                raise
            reply = self._failed(input, TurnSetup(), None, err)
        else:
            reply = await self._traced(input, context, setup)
        saved = await self._orchestrator(RECORD_REPLY, input, reply, bool)
        # Only now: MLflow must not hold up the answer, and a reply that nobody waited for
        # is no turn of the chat.
        if saved and reply.trace_id is not None:
            await self._record_trace(setup, reply)
        return AgentTurnResult(reply.status if saved else TURN_GONE)

    async def _prepare(self, context: TurnContext) -> TurnSetup:
        return await workflow.execute_activity_method(
            Preparation.prepare_turn,
            context.prompt_version,
            start_to_close_timeout=timedelta(seconds=30),
            schedule_to_close_timeout=timedelta(seconds=90),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _traced(
        self, input: AgentTurnInput, context: TurnContext, setup: TurnSetup
    ) -> TurnReply:
        if not setup.mlflow:
            return await self._reply(input, context, setup)
        with trace("servicex-diagnosis", group_id=input.request_id):
            root = otel.get_current_span()
            # MLflow shows these two as the trace's request and response. After a restart
            # the span is a new object with the same id, so they are set again on replay.
            root.set_attribute(
                "input.value",
                context.message or build_question(context.snapshot, setup.send),
            )
            reply = await self._reply(input, context, setup)
            root.set_attribute("output.value", reply.content)
            reply.trace_id = trace_id(root)
        return reply

    async def _record_trace(self, setup: TurnSetup, reply: TurnReply) -> None:
        version = self._prompt_version
        usage = {} if self._lookups is None else self._lookups.tags()
        record = TraceRecord(
            reply.trace_id,
            {
                "servicex.request_id": reply.request_id,
                "servicex.turn": str(reply.turn),
                "servicex.attempt": str(reply.attempt),
                "servicex.status": reply.status,
                # What this turn used. The chat's pin can be another one, if MLflow was
                # down in between.
                "servicex.prompt_version": version,
                "servicex.model": setup.model,
                "servicex.send": setup.send,
                "servicex.agent_version": setup.agent_version or "unknown",
                **usage,
            },
            None if version.startswith("built-in-") else version,
        )
        try:
            await workflow.execute_activity_method(
                Tracing.record_trace,
                record,
                start_to_close_timeout=timedelta(seconds=20),
                schedule_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(
                    maximum_attempts=5, initial_interval=timedelta(seconds=1)
                ),
            )
        except ActivityError as err:
            if is_cancelled_exception(err):
                raise
            workflow.logger.warning(
                "The trace of turn %d has no tags, or isn't in MLflow", reply.turn
            )

    async def _reply(
        self, input: AgentTurnInput, context: TurnContext, setup: TurnSetup
    ) -> TurnReply:
        """An answer, or else a reply that says why there is none. Whatever goes wrong,
        the user hears of it."""
        clock: asyncio.Timeout | None = None
        try:
            if setup.stub:
                answer = await self._canned(input, context)
            else:
                async with asyncio.timeout(setup.limits.seconds) as clock:
                    answer = await self._ask(input, context, setup)
        except Exception as err:
            if clock is not None and clock.expired():
                # What comes out then is the LLM call's activity, cancelled
                return self._failed(input, setup, failures.TIME_LIMIT, err)
            if is_cancelled_exception(err):
                raise
            return self._failed(input, setup, self._failure_kind(err), err)
        return TurnReply(
            input.request_id,
            input.turn,
            input.attempt,
            TURN_READY,
            answer.content,
            tools=answer.tools,
            items=answer.items,
            prompt_version=answer.prompt_version,
        )

    @staticmethod
    def _failed(
        input: AgentTurnInput, setup: TurnSetup, kind: str | None, err: Exception
    ) -> TurnReply:
        # No more than the kind: the error itself may quote the chat.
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
        return TurnReply(
            input.request_id, input.turn, input.attempt, TURN_FAILED, message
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

    async def _ask(
        self, input: AgentTurnInput, context: TurnContext, setup: TurnSetup
    ) -> Answer:
        began = workflow.time()
        budget = TurnBudget(setup.limits)
        asked: list[Any] = build_input(context, setup.send)
        lookups = self._lookups = Lookups(setup.servers, budget)
        self._prompt_version = setup.prompt_version
        await lookups.open()
        if lookups.tools:
            instructions = setup.tools_prompt
            self._prompt_version = setup.tools_prompt_version
            if lookups.failed:
                missing = SOME_UNAVAILABLE_TAIL.format(", ".join(lookups.failed))
                instructions = f"{instructions}\n\n{missing}"
            agent = self._agent(setup, budget, instructions, lookups.tools)
            reserve = min(WRAP_UP_SECONDS, setup.limits.seconds / 4)
            seconds = setup.limits.seconds - reserve - (workflow.time() - began)
            budget.gate = lookups.check
            try:
                content, new = await self._run(
                    # The budget ends it, not the number of steps
                    *(agent, asked, budget, setup.limits.llm_calls + 1, seconds)
                )
            except NoLookups:
                budget.gate, budget.definitions = None, []
                self._prompt_version = setup.prompt_version
            else:
                return Answer(
                    content=content,
                    tools=lookups.for_the_page(),
                    items=[*lookups.items(input.turn, new), *self._as_items(content)],
                    prompt_version=self._prompt_version,
                )
        tail = NO_TOOLS_NOW_TAIL if has_lookups(context) else NO_TOOLS_TAIL
        if setup.servers:
            tail = f"{tail} {UNAVAILABLE_TAIL}"
        agent = self._agent(setup, budget, f"{setup.prompt}\n\n{tail}", [])
        content, _ = await self._run(agent, asked, budget, MAX_STEPS_WITHOUT_TOOLS)
        return Answer(
            content=content,
            # Calls of tools that don't exist are no lookups, so nobody sees them.
            tools=lookups.for_the_page(),
            items=self._as_items(content),
            prompt_version=self._prompt_version,
        )

    @staticmethod
    def _agent(
        setup: TurnSetup, budget: TurnBudget, instructions: str, tools: list[Any]
    ) -> Agent:
        return Agent(
            name="servicex-diagnosis",
            instructions=instructions,
            model=setup.model,
            tools=tools,
            model_settings=ModelSettings(
                max_tokens=MAX_OUTPUT_TOKENS,
                retry=ModelRetrySettings(
                    max_retries=MAX_ATTEMPTS - 1, policy=budget.may_retry
                ),
            ),
        )

    async def _run(
        self,
        agent: Agent,
        asked: list[Any],
        budget: TurnBudget,
        max_turns: int,
        seconds: float | None = None,
    ) -> tuple[str, list[Any]]:
        """The answer, and what the turn added to the conversation before it. When a limit
        is reached, one more call asks for an answer from what is there."""
        # By default, a tool name that the model made up ends the run.
        config = RunConfig(tool_not_found_behavior="return_error_to_model")
        try:
            async with asyncio.timeout(seconds) as clock:
                result = await Runner.run(
                    agent, asked, max_turns=max_turns, hooks=budget, run_config=config
                )
            new = [item.to_input_item() for item in result.new_items]
            return str(result.final_output), new
        except (LimitReached, MaxTurnsExceeded) as err:
            items = err.run_data.new_items if err.run_data else []
            so_far = [*asked, *(item.to_input_item() for item in items)]
        except Exception:
            if not clock.expired():
                raise
            # Without the step that took too long
            so_far = budget.last_input or asked
        known = len(asked)
        budget.wrapping_up = True
        if agent.tools:
            settings = agent.model_settings.resolve(ModelSettings(tool_choice="none"))
            agent = agent.clone(model_settings=settings)
        result = await Runner.run(
            agent,
            [*so_far, {"role": "user", "content": WRAP_UP}],
            max_turns=1,
            hooks=budget,
            run_config=config,
        )
        return str(result.final_output), so_far[known:]

    @staticmethod
    def _as_items(content: str) -> list[Any]:
        # Only this turn's own. The orchestrator puts the turns together again.
        return [{"role": "assistant", "content": content}]

    @staticmethod
    async def _orchestrator(name: str, input: AgentTurnInput, arg, result_type: type):
        return await workflow.execute_activity(
            name,
            arg,
            result_type=result_type,
            task_queue=input.orchestrator_queue,
            start_to_close_timeout=ORCHESTRATOR_TIMEOUT,
        )
