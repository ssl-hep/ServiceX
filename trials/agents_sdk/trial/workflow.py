"""One chat turn: one workflow. Every LLM call and tool call is an activity."""

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from agents import Agent, RunConfig, Runner, trace
    from agents.exceptions import AgentsException
    from opentelemetry import trace as otel
    from temporalio.openai_agents.workflow import temporal_mcp_server

    from .activities import TraceRecord, TurnSetup, prepare_turn, record_trace
    from .contract import TurnInput, TurnResult

FAILED = "I couldn't finish this answer. Please try again in a few minutes."
WRAP_UP = (
    "You have reached the limit of tool calls. Answer now from what you already know, and "
    "say what you could not check."
)


@workflow.defn
class AgentTurnWorkflow:
    @workflow.run
    async def run(self, turn: TurnInput) -> TurnResult:
        setup = await workflow.execute_activity(
            prepare_turn,
            turn.prompt_version,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        notes: list[str] = []
        trace_id: str | None = None
        with trace(
            "servicex-diagnosis",
            group_id=turn.request_id,
            metadata={"turn": str(turn.turn)},
        ):
            root = otel.get_current_span()
            context = root.get_span_context()
            if context.is_valid:
                trace_id = f"tr-{context.trace_id:032x}"  # how MLflow names it
            # MLflow shows these two as the trace's request and response. They are plain
            # workflow code, with no check for replay: after a restart the span is a new
            # object with the same id, so it needs them again. Only its end is sent once.
            root.set_attribute("input.value", turn.message)
            status, answer, items = await self._answer(turn, setup, notes)
            root.set_attribute("output.value", answer)

        if trace_id and setup.mlflow:
            # Never at the expense of the answer, so failures are only noted.
            try:
                await workflow.execute_activity(
                    record_trace,
                    TraceRecord(
                        trace_id, setup.prompt_version, turn.request_id, turn.turn
                    ),
                    start_to_close_timeout=timedelta(seconds=15),
                    retry_policy=RetryPolicy(
                        maximum_attempts=4, initial_interval=timedelta(seconds=2)
                    ),
                )
            except ActivityError as err:
                notes.append(f"trace not recorded: {err.cause}")

        return TurnResult(
            status=status,
            answer=answer,
            items=items,
            prompt_version=setup.prompt_version,
            trace_id=trace_id,
            note="; ".join(notes) or None,
        )

    async def _answer(
        self, turn: TurnInput, setup: TurnSetup, notes: list[str]
    ) -> tuple[str, str, list]:
        asked = [*turn.history, {"role": "user", "content": turn.message}]
        servers = []
        for name in setup.mcp_servers:
            server = temporal_mcp_server(
                name,
                activity_config=workflow.ActivityConfig(
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                ),
            )
            try:
                await server.list_tools()  # cached, so the run doesn't list them again
                servers.append(server)
            except ActivityError as err:
                notes.append(f"no tools from {name}: {err.cause}")

        async def wrap_up(failure):
            """Out of LLM calls: one more, without tools, instead of an exception."""
            notes.append("reached the limit of LLM calls")
            last = await Runner.run(
                Agent(name="servicex-wrap-up", instructions=setup.prompt),
                [*failure.run_data.history, {"role": "user", "content": WRAP_UP}],
                max_turns=1,
                run_config=RunConfig(model=setup.model),
            )
            return last.final_output

        agent = Agent(
            name="servicex-diagnosis", instructions=setup.prompt, mcp_servers=servers
        )
        run_config = RunConfig(
            model=setup.model,
            # By default, a tool name the LLM made up ends the run.
            tool_not_found_behavior="return_error_to_model",
        )
        try:
            result = await asyncio.wait_for(
                Runner.run(
                    agent,
                    asked,
                    max_turns=setup.max_llm_calls,
                    error_handlers={"max_turns": wrap_up},
                    run_config=run_config,
                ),
                timeout=setup.turn_timeout_seconds,
            )
        except (AgentsException, ActivityError, asyncio.TimeoutError) as err:
            cause = getattr(err, "cause", None) or err
            notes.append(f"{type(err).__name__}: {cause or 'out of time'}")
            return "failed", FAILED, asked
        return "ready", str(result.final_output), result.to_input_list()
