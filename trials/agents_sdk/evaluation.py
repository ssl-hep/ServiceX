"""Evaluates the diagnosis prompt with MLflow (temporal-migration-plan.md §8.8).

    uv run --group eval python evaluation.py rucio [TOOL JSON]    # ask Rucio directly
    uv run --group eval python evaluation.py check-cases          # do the cases still hold?
    uv run --group eval python evaluation.py load-cases           # cases.yaml -> MLflow
    uv run --group eval python evaluation.py register-prompt -m "why it changed"
    uv run --group eval python evaluation.py run --prompt-version 1 --model NAME --split dev

Settings come from .env, as for the worker. Nothing here moves an alias or deletes anything.
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import traceback
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import yaml
from dotenv import dotenv_values

import scorers
from harness import Agent, Processes, find_trace, gaps
from trial import config
from trial.contract import ORCHESTRATOR_QUEUE, TurnResult

HERE = Path(__file__).parent
DATASET = "servicex-diagnosis-cases"
ENOUGH_RIGHT = 0.8


# --- settings and secrets ----------------------------------------------------------------


def load_env() -> dict[str, str]:
    env = dict(os.environ)
    if not env.get("TRIAL_SKIP_ENV_FILE"):
        env.update({k: v for k, v in dotenv_values(HERE / ".env").items() if v})
    env |= {"MLFLOW_DISABLE_TELEMETRY": "true", "MLFLOW_DISABLE_AGENT_HINT": "1"}
    # config.load() and MLflow's client read the process's own environment.
    os.environ.update(env)
    return env


def private_values(env: dict[str, str]) -> dict[str, str]:
    """What must not be printed or saved, and what to put in its place."""
    names = ["LLM_API_KEY", "MLFLOW_TRACKING_PASSWORD", "MLFLOW_TRACKING_TOKEN"]
    names += ["MLFLOW_TRACKING_USERNAME"]
    urls = {"LLM_BASE_URL": env.get("LLM_BASE_URL")}
    urls["MLFLOW_TRACKING_URI"] = env.get("MLFLOW_TRACKING_URI")
    for server in json.loads(env.get("TRIAL_MCP_SERVERS") or "[]"):
        names.append(server.get("token_env") or "")
        urls[f"MCP_{server['name']}"] = server["url"]
    hidden = {env[name]: name for name in names if env.get(name)}
    for name, url in urls.items():
        if url and (host := urlparse(url).hostname) not in (None, "127.0.0.1"):
            hidden[url] = name
            hidden.setdefault(host, f"{name}_HOST")
    return dict(sorted(hidden.items(), key=lambda item: -len(item[0])))


def mask(text: str, hidden: dict[str, str]) -> str:
    for value, name in hidden.items():
        text = text.replace(value, f"<{name}>")
    return text


# --- cases -------------------------------------------------------------------------------


def read_cases(path: Path) -> list[dict]:
    cases = yaml.safe_load(path.read_text())
    seen = set()
    for case in cases:
        name, answer = case["inputs"]["name"], case["expectations"]["answer"]
        right = case["expectations"]["right_name"]
        problems = [
            (name != name.strip(" ,;`'\""), "stray characters around the name"),
            (name in seen, "the same name twice"),
            (answer not in ("exists", "use", "none"), f"unknown answer {answer!r}"),
            (bool(right) != (answer == "use"), "right_name goes with answer: use"),
            (case["tags"]["split"] not in ("dev", "held_out"), "unknown split"),
            (case["tags"]["origin"] not in ("real", "made_up"), "unknown origin"),
        ]
        if wrong := [text for is_wrong, text in problems if is_wrong]:
            sys.exit(f"{path.name}, {case['id']}: {'; '.join(wrong)}")
        seen.add(name)
    return cases


def record(case: dict) -> dict:
    """The case as MLflow keeps it. merge_records matches records by their inputs, and only
    adds or replaces keys, so every record always has all of them."""
    return {
        "inputs": dict(case["inputs"]),
        "expectations": dict(case["expectations"]),
        "tags": {**case["tags"], "case": case["id"]},
    }


def question(inputs: dict[str, str]) -> str:
    """What the agent is asked. The name is alone on its line, so nothing touches it."""
    return (
        "My ServiceX request failed because its dataset lookup failed. What should I "
        f"change?\n\nDataset: {inputs['name']}\nError: {inputs['error']}"
    )


def find_dataset(experiment: str):
    # Not get_dataset(name=...): it searches every experiment, which mlflow-oidc-auth refuses
    # for an account that can't read them all.
    from mlflow.genai.datasets import search_datasets

    found = search_datasets(
        experiment_ids=[experiment], filter_string=f"name = '{DATASET}'"
    )
    return next(iter(found), None)


def load_cases(args, env) -> None:
    from mlflow.genai.datasets import create_dataset

    cases = read_cases(args.cases)
    experiment = env["MLFLOW_EXPERIMENT_ID"]
    dataset = find_dataset(experiment)
    before = 0 if dataset is None else len(dataset.to_df())
    if dataset is None:
        dataset = create_dataset(DATASET, experiment_id=experiment)
    dataset.merge_records([record(case) for case in cases])
    total = len(find_dataset(experiment).to_df())
    print(
        f"{DATASET}: {len(cases)} cases in the file, {total - before} new in MLflow, "
        f"{total} there now"
    )
    if total > len(cases):
        print(
            f"{total - len(cases)} old records are not in the file. Runs ignore them."
        )


def cases_for(dataset, cases: list[dict], split: str) -> list[dict]:
    """The split's cases, once MLflow is known to hold the same ones as the file."""
    stored = {
        json.dumps(row["inputs"], sort_keys=True): row
        for row in dataset.to_df().to_dict("records")
    }
    for case in cases:
        wanted = record(case)
        found = stored.pop(json.dumps(wanted["inputs"], sort_keys=True), None)
        same = (
            found is not None
            and found["expectations"] == wanted["expectations"]
            and wanted["tags"].items() <= found["tags"].items()
        )
        if not same:
            sys.exit(
                f"{case['id']} is different or missing in MLflow. Run load-cases first."
            )
    if stored:
        print(f"Ignoring {len(stored)} records in MLflow that are not in the file.")
    return [case for case in cases if case["tags"]["split"] == split]


# --- the prompt --------------------------------------------------------------------------


def register_prompt(args, env) -> None:
    import mlflow

    from trial.activities import BUILT_IN_PROMPT

    settings, experiment = config.load(), env["MLFLOW_EXPERIMENT_ID"]
    client = mlflow.MlflowClient()
    latest = mlflow.genai.load_prompt(
        f"prompts:/{settings.prompt_name}@latest",
        allow_missing=True,
        link_to_model=False,
        cache_ttl_seconds=0,
    )
    if latest is not None and latest.template == BUILT_IN_PROMPT:
        print(f"Version {latest.version} already has this text. Nothing to do.")
        return
    mlflow.set_experiment(experiment_id=experiment)
    prompt = mlflow.genai.register_prompt(
        settings.prompt_name, BUILT_IN_PROMPT, commit_message=args.message
    )
    print(f"Registered {settings.prompt_name} version {prompt.version}.")
    # MLflow links the prompt to the experiment in the background, and only warns on failure.
    for _ in range(15):
        linked = client.get_prompt(settings.prompt_name).tags
        if f",{experiment}," in linked.get("_mlflow_experiment_ids", ""):
            return
        time.sleep(1)
    sys.exit("The prompt was registered, but not linked to the experiment.")


# --- Rucio, without an LLM ---------------------------------------------------------------


async def rucio_calls(calls: list[tuple[str, dict]] | None) -> list[str]:
    """Runs allowed tools directly. With None, describes them."""
    from trial.worker import mcp_factory

    answers = []
    settings = config.load()
    for server in settings.mcp_servers:
        async with mcp_factory(server, settings.max_tool_result_chars)() as gateway:
            if calls is None:
                for tool in await gateway.list_tools():
                    if tool.name in server.allowed_tools:
                        answers.append(f"{tool.name}: {tool.description}\n")
                continue
            for name, arguments in calls:
                if name in server.allowed_tools:
                    result = await gateway.call_tool(name, arguments)
                    answers.append("\n".join(part.text for part in result.content))
    if calls is not None and len(answers) != len(calls):
        sys.exit("That tool is not among the allowed ones.")
    return answers


def rucio(args, env) -> None:
    calls = [(args.tool, json.loads(args.arguments))] if args.tool else None
    print("\n".join(asyncio.run(rucio_calls(calls))))


def check_cases(args, env) -> None:
    cases = read_cases(args.cases)
    wanted = []  # case, name, whether Rucio should have it
    for case in cases:
        expected = case["expectations"]
        wanted.append((case, case["inputs"]["name"], expected["answer"] == "exists"))
        if expected["right_name"]:
            wanted.append((case, expected["right_name"], True))
    lookups = [(scorers.EXACT_LOOKUP, {"did": name}) for _, name, _ in wanted]
    wrong = 0
    for (case, name, expected), output in zip(
        wanted, asyncio.run(rucio_calls(lookups)), strict=True
    ):
        found = scorers.shows(output, name)
        # An outage must not pass for a missing name.
        clear = found or re.search(r"not found|does not exist|no such", output, re.I)
        # Rucio keeps a container after its datasets are deleted.
        empty = found and "- **bytes:** 0 B" in output.splitlines()
        good = bool(clear) and found == expected and not empty
        wrong += not good
        state = "found" if found else "not found" if clear else "UNCLEAR"
        state += ", but EMPTY" if empty else ""
        print(f"{'ok   ' if good else 'WRONG'} {case['id']}: {name} {state}")
    if wrong:
        sys.exit(f"{wrong} lookups don't match the cases.")


# --- running the cases -------------------------------------------------------------------


def require_version(turn: TurnResult, version: str) -> None:
    """The worker falls back to its built-in prompt. That's right in production, but here it
    would score the wrong prompt."""
    if turn.prompt_version != version:
        raise RuntimeError(
            f"The worker used prompt {turn.prompt_version!r}, not version {version}. "
            "Nothing was scored."
        )


async def whole_trace(env: dict[str, str], turn: TurnResult, seconds: float = 60):
    """The trace, once it has its root span and every tool call of the turn."""
    deadline = time.monotonic() + seconds
    while True:
        trace = await find_trace(env, turn.trace_id, seconds)
        # A failed turn doesn't return its tool calls, so there is nothing to compare with.
        if turn.status != "ready" or gaps(trace.data.spans, turn.items) == 0:
            return trace
        if time.monotonic() > deadline:
            raise TimeoutError(f"{turn.trace_id} is still incomplete in MLflow")
        await asyncio.sleep(2)


async def ask_all(
    env: dict[str, str],
    cases: list[dict],
    version: str,
    model: str,
    repeats: int,
    parallel: int,
    out: Path,
) -> list[dict]:
    """Every case, `repeats` times, through the trial's own worker and workflow."""
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from trial.orchestrator import ParentWorkflow

    processes, slots = Processes(out), asyncio.Semaphore(parallel)
    limit = config.load().turn_timeout_seconds + 120
    todo = [(case, n) for n in range(1, repeats + 1) for case in cases]

    async def ask(agent: Agent, case: dict, repeat: int) -> dict:
        async with slots:
            began = time.monotonic()
            turn = await agent.ask(
                question(case["inputs"]),
                seconds=limit,
                request_id=f"eval-{out.name}-{case['id']}-{repeat}",
                prompt_version=version,
            )
            require_version(turn, version)
            took = time.monotonic() - began
        print(f"  {case['id']} {repeat}: {turn.status} in {took:.0f} s", flush=True)
        return {"case": case["id"], "repeat": repeat, "turn": asdict(turn)}

    try:
        async with await WorkflowEnvironment.start_local(
            dev_server_log_level="error"
        ) as temporal:
            address = temporal.client.service_client.config.target_host
            env = {**env, "TEMPORAL_ADDRESS": address}
            agent = Agent(processes, temporal.client, env, "eval", LLM_MODEL=model)
            async with Worker(
                temporal.client,
                task_queue=ORCHESTRATOR_QUEUE,
                workflows=[ParentWorkflow],
            ):
                # One alone first, so that a wrong setup costs one turn.
                first = await ask(agent, *todo[0])
                rest = await asyncio.gather(*(ask(agent, *one) for one in todo[1:]))
                return [first, *rest]
    finally:
        processes.stop_all()  # the worker sends its last spans


def readable(answers: list[dict], cases: dict[str, dict]) -> str:
    """The answers and tool calls as Markdown, to be read by a person."""
    parts = []
    for answer in sorted(answers, key=lambda a: (a["case"], a["repeat"])):
        case, turn = cases[answer["case"]], answer["turn"]
        expected = case["expectations"]
        parts.append(
            f"## {answer['case']}, run {answer['repeat']}\n\n"
            f"- Asked: `{case['inputs']['name']}`\n"
            f"- Expected: {expected['answer']} `{expected['right_name']}`\n"
            f"- Trace: {turn['trace_id']}, {turn['status']}, {turn['note'] or 'no note'}\n"
        )
        for item in turn["items"]:
            if item.get("type") == "function_call":
                parts.append(f"- `{item['name']}` {item['arguments']}")
        parts.append(f"\n{turn['answer']}\n")
    return "\n".join(parts)


def code_version() -> dict[str, str]:
    """The commit alone isn't enough: the trial may not be committed."""

    def git(*command: str) -> str:
        return subprocess.run(
            ["git", *command], cwd=HERE, capture_output=True, text=True, check=True
        ).stdout.strip()

    digest = hashlib.sha256()
    names = ["evaluation.py", "harness.py", "scorers.py"]
    for path in [*(HERE / name for name in names), *sorted(HERE.glob("trial/*.py"))]:
        digest.update(path.read_bytes())
    return {
        "git_commit": git("rev-parse", "HEAD"),
        "git_dirty": str(bool(git("status", "--porcelain", "--", "."))).lower(),
        "code_digest": digest.hexdigest()[:12],
    }


def score(env, answers, cases: dict[str, dict], dataset, prompt, params) -> tuple:
    """One evaluation run in MLflow over the finished traces."""
    import mlflow
    import pandas

    async def traces():
        turns = [TurnResult(**answer["turn"]) for answer in answers]
        return await asyncio.gather(*(whole_trace(env, turn) for turn in turns))

    rows = []
    for answer, trace in zip(answers, asyncio.run(traces()), strict=True):
        case, turn = cases[answer["case"]], answer["turn"]
        rows.append(
            {
                "inputs": case["inputs"],
                "outputs": {key: turn[key] for key in ("answer", "status", "note")},
                "expectations": case["expectations"],
                "trace": trace,
                "tags": {"case": case["id"], "split": case["tags"]["split"]},
            }
        )
    client = mlflow.MlflowClient()
    name = f"{params['model']} v{params['prompt_version']} {params['split']}"
    with mlflow.start_run(
        experiment_id=env["MLFLOW_EXPERIMENT_ID"], run_name=name
    ) as run:
        mlflow.log_params(params)
        # With a DataFrame, evaluate() doesn't know which dataset the cases came from.
        mlflow.log_input(dataset, context="evaluation")
        client.link_prompt_version_to_run(run.info.run_id, prompt)
        result = mlflow.genai.evaluate(
            data=pandas.DataFrame(rows), scorers=scorers.mlflow_scorers()
        )
    return run.info.run_id, result


def summary(result, answers: list[dict]) -> str:
    """The table, and whether it is good enough to go on."""
    case_of = {answer["turn"]["trace_id"]: answer["case"] for answer in answers}
    checks = ["looked_up_first", "recommended_names_found", "no_false_denial"]
    checks += ["right_answer", "finished"]
    by_case, total = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    for row in result.result_df.to_dict("records"):
        for check in [*checks, "llm_calls"]:
            value = row[f"{check}/value"]
            by_case[case_of[row["trace_id"]]][check].append(value)
            total[check].append(value)

    def cells(values: dict[str, list]) -> list[str]:
        shown = []
        for check in checks:
            good = sum(value in (True, "yes") for value in values[check])
            unclear = values[check].count("unclear")
            shown.append(
                f"{good}/{len(values[check])}" + (f" ({unclear}?)" if unclear else "")
            )
        calls = [int(value) for value in values["llm_calls"]]
        return [*shown, f"{min(calls)}-{max(calls)}"]

    table = [["case", *checks, "llm_calls"]]
    table += [[case, *cells(values)] for case, values in sorted(by_case.items())]
    table.append(["all", *cells(total)])
    widths = [max(len(row[i]) for row in table) for i in range(len(table[0]))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(row, widths)) for row in table]

    runs = len(total["right_answer"])
    right = sum(bool(value) for value in total["right_answer"]) / runs
    denials = total["no_false_denial"].count("no")
    unclear = total["no_false_denial"].count("unclear")
    unfound = sum(not value for value in total["recommended_names_found"])
    llm = sum(int(value) for value in total["llm_calls"])
    lines += [
        "",
        f"{'ok  ' if not denials else 'MISS'} {denials} of {runs} runs deny a name that "
        f"exists ({unclear} more to read)",
        f"{'ok  ' if not unfound else 'MISS'} {unfound} of {runs} runs recommend a name they "
        "didn't find in Rucio",
        f"{'ok  ' if right >= ENOUGH_RIGHT else 'MISS'} {right:.0%} of runs give the "
        f"expected answer (at least {ENOUGH_RIGHT:.0%})",
        f"{llm} LLM calls in all",
    ]
    return "\n".join(lines)


def run_link(env: dict[str, str], run_id: str) -> str:
    """The one place that shows MLflow's address, without any sign-in it may hold."""
    parts = urlparse(env["MLFLOW_TRACKING_URI"])
    base = urlunparse(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1]))
    experiment = env["MLFLOW_EXPERIMENT_ID"]
    return (
        f"{base.rstrip('/')}/#/experiments/{experiment}/evaluation-runs"
        f"?selectedRunUuid={run_id}"
    )


def run(args, env) -> None:
    import mlflow

    settings, hidden = config.load(), private_values(env)
    all_cases = read_cases(args.cases)
    dataset = find_dataset(env["MLFLOW_EXPERIMENT_ID"])
    if dataset is None:
        sys.exit("The dataset isn't in MLflow yet. Run load-cases first.")
    chosen = cases_for(dataset, all_cases, args.split)
    version = str(args.prompt_version)
    prompt = mlflow.MlflowClient().get_prompt_version(settings.prompt_name, version)
    if prompt is None:
        sys.exit(f"{settings.prompt_name} has no version {version}.")

    if args.answers:
        saved = json.loads(args.answers.read_text())
        asked = {k: saved["params"][k] for k in ("prompt_version", "model", "split")}
        if asked != {
            "prompt_version": version,
            "model": args.model,
            "split": args.split,
        }:
            sys.exit(f"Those answers are for {asked}.")
        answers, params = saved["answers"], {**saved["params"], **code_version()}
        params["scored_again"] = "true"
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        model = re.sub(r"[^\w.\-]+", "_", args.model)
        out = HERE / "eval-out" / f"{stamp}-v{version}-{args.split}-{model}"
        out.mkdir(parents=True)
        params = {
            "prompt_version": version,
            "model": args.model,
            "split": args.split,
            "repeats": args.repeats,
            "tools": ",".join(
                tool for s in settings.mcp_servers for tool in s.allowed_tools
            ),
            "max_llm_calls": settings.max_llm_calls,
            "max_tool_result_chars": settings.max_tool_result_chars,
            "turn_timeout_seconds": settings.turn_timeout_seconds,
            "llm_attempts": settings.llm_attempts,
            **code_version(),
        }
        print(f"{len(chosen)} cases, {args.repeats} times each:")
        try:
            answers = asyncio.run(
                ask_all(
                    env,
                    chosen,
                    version,
                    args.model,
                    args.repeats,
                    args.parallel,
                    out,
                )
            )
        finally:
            for log in out.glob("*.log"):  # they name the hosts
                log.write_text(mask(log.read_text(), hidden))
        saved = json.dumps({"params": params, "answers": answers}, indent=2)
        (out / "answers.json").write_text(mask(saved, hidden))
        by_id = {case["id"]: case for case in chosen}
        (out / "answers.md").write_text(mask(readable(answers, by_id), hidden))
        print(f"Answers saved in {out.relative_to(HERE)}")

    by_id = {case["id"]: case for case in chosen}
    run_id, result = score(env, answers, by_id, dataset, prompt, params)
    print("\n" + summary(result, answers))
    print(f"\n{run_link(env, run_id)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", type=Path, default=HERE / "cases.yaml")
    commands = parser.add_subparsers(required=True)

    command = commands.add_parser("rucio", help="call one allowed tool, or list them")
    command.add_argument("tool", nargs="?")
    command.add_argument("arguments", nargs="?", default="{}", help="as JSON")
    command.set_defaults(do=rucio)

    command = commands.add_parser("check-cases", help="look every case up in Rucio")
    command.set_defaults(do=check_cases)

    command = commands.add_parser("load-cases", help="put the cases in MLflow")
    command.set_defaults(do=load_cases)

    command = commands.add_parser("register-prompt", help="prompt.md as a new version")
    command.add_argument("-m", "--message", required=True)
    command.set_defaults(do=register_prompt)

    command = commands.add_parser("run", help="ask the cases, and score the answers")
    command.add_argument("--prompt-version", type=int, required=True)
    command.add_argument("--model", required=True)
    command.add_argument("--split", choices=["dev", "held_out"], required=True)
    command.add_argument("--repeats", type=int, default=3)
    command.add_argument("--parallel", type=int, default=3, help="turns at a time")
    command.add_argument(
        "--answers", type=Path, help="score a saved answers.json again, with no LLM"
    )
    command.set_defaults(do=run)

    args = parser.parse_args()
    env = load_env()
    try:
        args.do(args, env)
    except Exception:
        sys.exit(mask(traceback.format_exc(), private_values(env)))


if __name__ == "__main__":
    main()
