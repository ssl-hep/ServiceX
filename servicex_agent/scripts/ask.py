"""Ask the agent about a failed lookup, without ServiceX: to try a model or a prompt.

    poetry run python scripts/ask.py mc23_13TeV:mc23_13p6TeV.601229.x.deriv.DAOD_PHYS.p1
    poetry run python scripts/ask.py --cases scripts/cases_with_instructions.yaml

The settings are those of the worker (README.md): LLM_BASE_URL, LLM_MODEL, LLM_API_KEY,
AGENT_LLM_SEND, and with MLFLOW_TRACKING_URI also the prompt and the traces. Workflow and
worker are the real ones, on a local Temporal dev server. What the app and the orchestrator
do is only imitated here, so nothing is saved. Every name goes to the language model: use
no real user's request.

A case file is a list of `{id, inputs: {name, error, title, selection, logs}, tags: {split},
ask: [follow-up, ...]}`. Only `id` and `inputs.name` are needed.
"""

import argparse
import asyncio
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "src"))

from servicex_agent import privacy  # noqa: E402,F401  isort:skip  before openai

import yaml  # noqa: E402
from temporalio import activity  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from servicex_agent.config import Settings  # noqa: E402
from servicex_agent.contract import (  # noqa: E402
    TASK_QUEUE,
    AgentTurnInput,
    HistoryMessage,
    TurnContext,
    TurnReply,
)
from servicex_agent.tracing import start_tracing  # noqa: E402
from servicex_agent.worker import build_worker, connect  # noqa: E402

QUEUE = "ask-orchestrator"


def snapshot(inputs: dict) -> dict:
    name = inputs["name"]
    return {
        "error": inputs.get("error") or f"{name} not found",
        "did": f"rucio://{name}",
        "title": inputs.get("title"),
        "selection": inputs.get("selection"),
        "logs": [
            {"level": "INFO", "component": "rucio_did_finder", "message": line}
            for line in inputs.get("logs") or []
        ],
    }


class Orchestrator:
    """Keeps the chats in memory, by request id."""

    def __init__(self):
        self.contexts: dict[str, TurnContext] = {}
        self.replies: dict[str, TurnReply] = {}

    @activity.defn
    async def read_turn_context(self, input: AgentTurnInput) -> TurnContext:
        return self.contexts[input.request_id]

    @activity.defn
    async def record_reply(self, reply: TurnReply) -> bool:
        self.replies[reply.request_id] = reply
        return True


async def chat(client, orchestrator, id, case) -> str:
    context = TurnContext("does_not_exist", snapshot(case["inputs"]))
    orchestrator.contexts[id] = context
    lines = [f"===== {id}", f"{context.snapshot['error']}"]
    for turn, message in enumerate([None, *case.get("ask", [])]):
        context.message = message
        await client.execute_workflow(
            "AgentTurnWorkflow",
            AgentTurnInput(id, turn, 1, QUEUE),
            id=f"diagnosis-{id}-turn-{turn}",
            task_queue=TASK_QUEUE,
        )
        reply = orchestrator.replies[id]
        if message:
            lines.append(f"\n> {message}")
            context.history.append(HistoryMessage(turn, "user", message))
        lines.append(f"\n[{reply.status}, prompt {reply.prompt_version}]")
        lines.append(reply.content)
        context.history.append(
            HistoryMessage(turn, "assistant", reply.content, reply.items)
        )
        context.prompt_version = context.prompt_version or reply.prompt_version
    return "\n".join(lines)


async def ask(cases: dict[str, dict], at_once: int) -> None:
    orchestrator = Orchestrator()
    limit = asyncio.Semaphore(at_once)
    async with await WorkflowEnvironment.start_local(
        dev_server_log_level="error"
    ) as env:
        address = env.client.service_client.config.target_host
        settings = Settings.from_env({**os.environ, "TEMPORAL_ADDRESS": address})
        tracer_provider = start_tracing(settings)

        async def one(id, case):
            async with limit:
                print(await chat(env.client, orchestrator, id, case), "\n", flush=True)

        async with (
            Worker(
                env.client,
                task_queue=QUEUE,
                activities=[orchestrator.read_turn_context, orchestrator.record_reply],
            ),
            build_worker(await connect(settings), settings),
        ):
            await asyncio.gather(*(one(id, case) for id, case in cases.items()))
        if tracer_provider is not None:
            await asyncio.to_thread(tracer_provider.force_flush)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("name", nargs="?", help="the dataset, as scope:name")
    parser.add_argument("--error", help="default: '<name> not found'")
    parser.add_argument("--ask", action="append", default=[], help="a follow-up")
    parser.add_argument("--cases", type=pathlib.Path, help="ask about these instead")
    parser.add_argument("--split", help="only the cases with this tag")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--at-once", type=int, default=4)
    args = parser.parse_args()
    if bool(args.name) == bool(args.cases):
        parser.error("give either a name or --cases")
    if args.name:
        inputs = {"name": args.name, "error": args.error}
        cases = [{"id": "asked", "inputs": inputs}]
    else:
        cases = yaml.safe_load(args.cases.read_text())
        if args.split:
            cases = [c for c in cases if c.get("tags", {}).get("split") == args.split]
    if not cases:
        parser.error("no such cases")
    repeated = {
        f"{case['id']}-{i + 1}" if args.repeats > 1 else case["id"]: {
            **case,
            "ask": [*case.get("ask", []), *args.ask],
        }
        for case in cases
        for i in range(args.repeats)
    }
    asyncio.run(ask(repeated, args.at_once))


if __name__ == "__main__":
    main()
