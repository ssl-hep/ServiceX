"""Ask the agent about a failed lookup, without ServiceX: to try a model or a prompt.

    poetry run python scripts/ask.py mc23_13TeV:mc23_13p6TeV.601229.x.deriv.DAOD_PHYS.p1
    poetry run python scripts/ask.py --cases scripts/cases_with_instructions.yaml

The settings are those of the worker (README.md): LLM_BASE_URL, LLM_MODEL, LLM_API_KEY,
AGENT_LLM_SEND, and with MLFLOW_TRACKING_URI also the prompt and the traces. Workflow and
worker are the real ones, on a local Temporal dev server (evaluation/run_turns.py). Nothing
is saved. Every name goes to the language model: use no real user's request.

A case file is a list of `{id, inputs: {name, error, title, selection, logs}, ask: [{message},
...]}`. Only `id` and `inputs.name` are needed. To score answers, use evaluation/evaluate.py.
"""

import argparse
import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "evaluation"))

from run_turns import Settings, Turn, agent, snapshot  # noqa: E402  isort:skip  first

import yaml  # noqa: E402


def readable(id: str, inputs: dict, turns: list[Turn]) -> str:
    lines = [f"===== {id}", snapshot(inputs)["error"]]
    for turn in turns:
        if turn.message:
            lines.append(f"\n> {turn.message}")
        reply = turn.reply
        lines.append(f"\n[{reply['status']}, prompt {reply['prompt_version']}]")
        lines.append(reply["content"])
    return "\n".join(lines)


async def ask(cases: dict[str, dict], at_once: int) -> None:
    limit = asyncio.Semaphore(at_once)
    async with agent(Settings.from_env()) as chats:

        async def one(id, case):
            async with limit:
                messages = [follow_up["message"] for follow_up in case["ask"]]
                turns = await chats.run(id, case["inputs"], messages)
                print(readable(id, case["inputs"], turns), "\n", flush=True)

        await asyncio.gather(*(one(id, case) for id, case in cases.items()))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("name", nargs="?", help="the dataset, as scope:name")
    parser.add_argument("--error", help="default: '<name> not found'")
    parser.add_argument("--ask", action="append", default=[], help="a follow-up")
    parser.add_argument("--cases", type=pathlib.Path, help="ask about these instead")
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
    extra = [{"message": message} for message in args.ask]
    repeated = {
        f"{case['id']}-{i + 1}" if args.repeats > 1 else case["id"]: {
            **case,
            "ask": [*case.get("ask", []), *extra],
        }
        for case in cases
        for i in range(args.repeats)
    }
    asyncio.run(ask(repeated, args.at_once))


if __name__ == "__main__":
    main()
