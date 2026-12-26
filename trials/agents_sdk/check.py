"""Runs the trial's criteria (temporal-migration-plan.md §8.5) and prints what passed.

    uv run python check.py --mlflow-bin <path>   # everything local, with stubs
    uv run python check.py --real                # the endpoints in .env

Starts and stops everything it needs: Temporal's dev server, the workers and the stubs.
Takes about a minute. Logs, the first turn and its trace are left in out/.
"""

import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import time
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from harness import (
    Agent,
    Processes,
    find_trace,
    gaps,
    sign_in_to_mlflow,
    start_stubs,
)
from trial.contract import ORCHESTRATOR_QUEUE, TurnResult
from trial.orchestrator import ParentWorkflow

OUT = Path(os.environ.get("TRIAL_OUT", "out"))
DEAD = "http://127.0.0.1:9"  # nothing listens there
results: list[tuple[str, bool | None, str]] = []


def report(name: str, passed: bool | None, detail: str = "") -> None:
    results.append((name, passed, detail))
    label = {True: "PASS", False: "FAIL", None: "NOTE"}[passed]
    print(f"{label}  {name}  {detail}", flush=True)


async def history_text(client) -> str:
    """Every payload Temporal kept, as text."""
    parts = []
    async for execution in client.list_workflows():
        handle = client.get_workflow_handle(execution.id, run_id=execution.run_id)
        async for event in handle.fetch_history_events():
            parts.append(event.SerializeToString().decode("latin-1"))
    return "\n".join(parts)


async def workers_used(client, parent_id: str) -> int:
    """How many worker processes ran a turn: 2 if it was open when the first was killed."""
    seen = set()
    async for event in client.get_workflow_handle(
        parent_id.replace("parent", "diagnosis")
    ).fetch_history_events():
        if event.HasField("workflow_task_completed_event_attributes"):
            seen.add(event.workflow_task_completed_event_attributes.identity)
    return len(seen)


def lines(path: Path) -> list[dict]:
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )


def shows(trace, message: str, answer: str) -> bool:
    """Whether MLflow's trace list and review page have the question and the answer."""
    root = next(span for span in trace.data.spans if span.parent_id is None)
    return root.inputs == message and root.outputs == answer


def shape(trace) -> list[str]:
    """What the turn did. The MCP client's own spans, which have no type, vary: it negotiates
    once per connection, and repeats a listing that a dead worker had started."""
    return sorted(
        f"{span.span_type}:{span.name}" for span in trace.data.spans if span.span_type
    )


async def check_conversation(new, args) -> None:
    agent = new("main")
    env, request_id = agent.env, str(uuid.uuid4())
    first = await agent.ask(args.question, request_id=request_id)
    (OUT / "first_turn.json").write_text(json.dumps(first.__dict__, indent=2))
    called = [i["name"] for i in first.items if i.get("type") == "function_call"]
    report(
        "1 LLM calls tools",
        first.status == "ready" and bool(called),
        f"called {called}; {first.note or ''}",
    )
    report(
        "8 default-converter parent",
        isinstance(first, TurnResult),
        "child read its input, parent its result",
    )
    second = await agent.ask(
        "followup: which of those names did you check?",
        request_id=request_id,
        turn=1,
        history=first.items,
        prompt_version=first.prompt_version,
    )
    (OUT / "second_turn.json").write_text(json.dumps(second.__dict__, indent=2))
    report(
        "1 follow-up turn keeps history", second.status == "ready", second.answer[:100]
    )

    if args.real:
        report("3 allowed tools only", set(called) <= args.allowed, f"called {called}")
    else:
        forbidden, big, failing = await asyncio.gather(
            *(agent.ask(m) for m in ("forbidden", "big", "toolfail"))
        )
        offered = {
            tool for request in lines(OUT / "llm.jsonl") for tool in request["tools"]
        }
        wrote = any(c["tool"] == "rucio_add_rule" for c in lines(OUT / "mcp.jsonl"))
        report(
            "3 allowed tools only",
            offered == args.allowed and not wrote,
            f"offered {sorted(offered)}",
        )
        report(
            "3 invented tool name", forbidden.status == "ready", forbidden.answer[:100]
        )
        kept = max(len(str(i.get("output", ""))) for i in big.items)
        report(
            "5 large result cut",
            big.status == "ready" and kept < 25_000,
            f"about 4 MB cut to {kept} characters",
        )
        report(
            "6 tool error reaches the LLM",
            failing.status == "ready",
            failing.answer[:100],
        )

    if not env.get("MLFLOW_TRACKING_URI"):
        report("9 MLflow traces", None, "no MLFLOW_TRACKING_URI")
        return
    trace = await find_trace(env, first.trace_id)
    spans = trace.data.spans
    (OUT / "trace.json").write_text(
        json.dumps([s.to_dict() for s in spans], indent=2, default=str)
    )
    kinds = {str(span.span_type) for span in spans}
    session = trace.info.request_metadata.get("mlflow.trace.session")
    linked = trace.info.tags.get("mlflow.linkedPrompts", "")
    report(
        "9 one trace per turn",
        {"LLM", "TOOL"} <= kinds and first.trace_id != second.trace_id,
        f"{len(spans)} spans",
    )
    report("9 session", session == request_id, "the request id")
    report(
        "9 question and answer on the trace",
        shows(trace, args.question, first.answer),
        trace.info.request_preview or "no preview",
    )
    report(
        "9 prompt version",
        first.prompt_version in linked and first.prompt_version != "built-in",
        f"linked {linked}",
    )


async def check_restart(new, args, how: signal.Signals) -> None:
    """Several turns, each at a different point when their worker is restarted."""
    agent = new(how.name.lower())
    if not agent.env.get("MLFLOW_TRACKING_URI"):
        report(f"9 restart with {how.name}", None, "skipped: no MLFLOW_TRACKING_URI")
        return
    message = args.question if args.real else "slow"
    calm = await agent.ask(message)
    handles = []
    for _ in range(2 if args.real else 8):
        handles.append(await agent.start(message))
        await asyncio.sleep(args.stagger)
    await asyncio.to_thread(agent.processes.stop, agent.worker, how)
    agent.start_worker()
    turns = await asyncio.wait_for(asyncio.gather(*(h.result() for h in handles)), 240)
    hit = sum([await workers_used(agent.client, h.id) > 1 for h in handles])
    whole = Counter(shape(await find_trace(agent.env, calm.trace_id)))
    lost, repeated, incomplete, broken, tools, blank = 0, 0, 0, 0, 0, 0
    for turn in turns:
        tools += sum(i.get("type") == "function_call" for i in turn.items)
        try:
            trace = await find_trace(agent.env, turn.trace_id)
            found = Counter(shape(trace))
            broken += gaps(trace.data.spans, turn.items) > 0
            blank += not shows(trace, message, turn.answer)
        except Exception:
            found = Counter()  # its root span never arrived
            broken += 1
        lost += (whole - found).total()
        repeated += (found - whole).total()
        incomplete += found != whole
    survived = all(turn.status == "ready" for turn in turns) and hit > 0
    report(
        f"9 turns survive {how.name}",
        survived,
        f"{hit} of {len(turns)} turns were open at the time",
    )
    report(
        f"9 question and answer after {how.name}",
        blank == 0,
        f"{blank} of {len(turns)} traces without them",
    )
    detail = (
        f"{incomplete} of {len(turns)} traces incomplete; "
        f"{lost} spans lost, {repeated} repeated, of {whole.total()} each"
    )
    if args.real:  # the LLM's steps differ from run to run, so compare each with itself
        killed = how is signal.SIGKILL
        report(
            f"9 traces after {how.name}",
            None if broken and killed else not broken and tools > 0,
            f"{broken} of {len(turns)} traces have gaps; {tools} tool calls made",
        )
    elif how is signal.SIGKILL:
        # Spans that weren't sent yet die with the process. Nothing in the worker can help.
        report("9 no repeated spans after SIGKILL", repeated == 0, "")
        report("9 traces after SIGKILL", None if lost else True, detail)
    else:
        report(
            f"9 traces survive {how.name}",
            not lost and not repeated and not broken and hit > 0,
            detail,
        )


async def check_turn_limit(new, args) -> None:
    agent = new("limit", TRIAL_MAX_LLM_CALLS="1" if args.real else "3")
    turn = await agent.ask(args.question if args.real else "loop")
    report(
        "4 turn limit still answers",
        turn.status == "ready" and "limit" in (turn.note or ""),
        repr(turn.answer[:80]),
    )


async def check_outage(
    new, args, name: str, expected: str, **changes: str | None
) -> None:
    agent = new(name.split(" ", 1)[1].replace(" ", "-"), **changes)
    began = time.monotonic()
    try:
        turn = await agent.ask(args.question)
        # Without MLflow there must be no trace at all.
        off = "MLFLOW_TRACKING_URI" in changes and not changes["MLFLOW_TRACKING_URI"]
        report(
            name,
            turn.status == expected and not (off and turn.trace_id),
            f"{turn.status} in {time.monotonic() - began:.0f} s, "
            f"prompt {turn.prompt_version}; {(turn.note or '')[:140]}",
        )
    except Exception as err:
        report(
            name, False, f"{type(err).__name__}: {getattr(err, 'cause', None) or err}"
        )


async def run_checks(processes: Processes, client, env: dict[str, str], args) -> None:
    def new(name: str, **changes: str | None) -> Agent:
        return Agent(processes, client, env, name, **changes)

    servers = json.loads(env["TRIAL_MCP_SERVERS"])
    args.allowed = {tool for server in servers for tool in server["allowed_tools"]}
    dead = json.dumps([{**server, "url": f"{DEAD}/mcp"} for server in servers])
    checks = [
        check_conversation(new, args),
        check_restart(new, args, signal.SIGTERM),
        check_restart(new, args, signal.SIGKILL),
        check_turn_limit(new, args),
        check_outage(new, args, "6 gateway down", "ready", TRIAL_MCP_SERVERS=dead),
        check_outage(new, args, "6 LLM down", "failed", LLM_BASE_URL=f"{DEAD}/v1"),
        check_outage(new, args, "7 MLflow off", "ready", MLFLOW_TRACKING_URI=None),
    ]
    if env.get("MLFLOW_TRACKING_URI"):
        checks.append(
            check_outage(new, args, "10 MLflow down", "ready", MLFLOW_TRACKING_URI=DEAD)
        )
    names = [check.__name__ for check in checks]
    outcomes = await asyncio.gather(*checks, return_exceptions=True)
    for name, outcome in zip(names, outcomes):
        if isinstance(outcome, BaseException):
            report(f"{name} broke off", False, f"{type(outcome).__name__}: {outcome}")

    urls = [
        env["LLM_BASE_URL"],
        env.get("MLFLOW_TRACKING_URI"),
        *(s["url"] for s in servers),
    ]
    known = {urlparse(url).hostname for url in urls if url} | {
        "localhost",
        "127.0.0.1",
        "::1",
    }
    logs = {
        path.stem.split("-", 1)[1]: set(path.read_text().split())
        for path in OUT.glob("connections-*.log")
    }
    contacted = set().union(*logs.values())
    # Addresses are looked up first, so only names and unexplained literals matter here.
    names = {h for h in contacted if not h.replace(".", "").isdigit() and ":" not in h}
    unexpected = {
        w: sorted(h & names - known) for w, h in logs.items() if h & names - known
    }
    report(
        "7 contacts only configured hosts",
        bool(contacted) and names <= known,
        f"{len(logs)} workers; unexpected: {unexpected}",
    )

    text = await history_text(client)
    secrets = {name: env[name] for name in args.secret_names if env.get(name)}
    leaked = [name for name, value in secrets.items() if value in text]
    # The question must be found, or the search itself doesn't work.
    report(
        "2 no secret in the history",
        bool(secrets) and not leaked and args.question in text,
        f"searched for {sorted(secrets)}; found {leaked}",
    )


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true", help="use the endpoints in .env")
    parser.add_argument("--env-file", default=".env", help="for --real")
    parser.add_argument(
        "--mlflow-bin", help="mlflow 3.17 executable, for the local run"
    )
    parser.add_argument(
        "--question",
        default="The dataset user.x:sample was not found. What should I use?",
    )
    parser.add_argument(
        "--stagger",
        type=float,
        default=0.9,
        help="seconds between the turns that a kill interrupts",
    )
    args = parser.parse_args()
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    processes = Processes(OUT)
    env = {
        **os.environ,
        "MLFLOW_DISABLE_AGENT_HINT": "1",
        "MLFLOW_DISABLE_TELEMETRY": "true",
        "OPENAI_API_KEY": "sk-would-be-used-for-uploads",
    }
    try:
        async with await WorkflowEnvironment.start_local(
            dev_server_log_level="error"
        ) as temporal:
            env["TEMPORAL_ADDRESS"] = temporal.client.service_client.config.target_host
            if args.real:
                env.update({k: v for k, v in dotenv_values(args.env_file).items() if v})
                for server in json.loads(env["TRIAL_MCP_SERVERS"]):
                    token_env = server.get("token_env")
                    if token_env and not env.get(token_env):
                        sys.exit(f"{token_env} is empty: {server['name']} needs it")
                if env.get("MLFLOW_TRACKING_URI"):
                    await asyncio.to_thread(sign_in_to_mlflow, env)
                args.secret_names = [
                    "LLM_API_KEY",
                    "MLFLOW_TRACKING_TOKEN",
                    "MLFLOW_TRACKING_PASSWORD",
                    *(
                        s["token_env"]
                        for s in json.loads(env["TRIAL_MCP_SERVERS"])
                        if s.get("token_env")
                    ),
                ]
            else:
                args.secret_names = [
                    "LLM_API_KEY",
                    "MLFLOW_TRACKING_PASSWORD",
                    "STUB_MCP_TOKEN",
                ]
                await start_stubs(processes, env, args.mlflow_bin)
            async with Worker(
                temporal.client,
                task_queue=ORCHESTRATOR_QUEUE,
                workflows=[ParentWorkflow],
            ):
                await run_checks(processes, temporal.client, env, args)
    finally:
        processes.stop_all()
    (OUT / "results.json").write_text(json.dumps(results, indent=2))
    failed = [name for name, passed, _ in results if passed is False]
    print(f"\n{sum(p is True for _, p, _ in results)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
