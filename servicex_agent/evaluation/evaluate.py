"""Asks the agent about cases with known answers, and scores what it says (plan §8.8).

    uv run --project evaluation python evaluation/evaluate.py --env-file <file> COMMAND

    run --prompt image --split dev       ask the cases, score the answers
    check-cases --split dev              look the names in the cases up in Rucio again
    rucio [TOOL JSON]                    call one allowed tool, or describe them all
    load-cases --split dev               the cases of the file -> MLflow
    register-prompt tools -m "why"       the prompt in the image -> MLflow

With AGENT_MCP_SERVERS, `run` lets the agent look things up. The settings are those of the
worker (README.md), from the environment or the file. The worker and the workflow are the
real ones. Without MLFLOW_TRACKING_URI, the scores are only printed. Nothing here moves an
alias or deletes anything, and only the last two commands change what others use in MLflow.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import traceback
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from itertools import groupby
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from run_turns import Settings, Turn, agent  # isort: skip  before mlflow

import yaml
from dotenv import dotenv_values
from temporalio.exceptions import ApplicationError

import scorers
from scorers import Score
from servicex_agent import prompt as prompts
from servicex_agent.config import SettingsError
from servicex_agent.gateway import factories
from servicex_agent.privacy import configure_logging

HERE = Path(__file__).parent
DATASET = "servicex-diagnosis-cases"
ENOUGH_RIGHT = 0.8
IN_THE_IMAGE = "image"


# --- settings and secrets ----------------------------------------------------------------


def load_env(path: Path | None) -> Settings:
    if path is not None:
        os.environ.update({k: v for k, v in dotenv_values(path).items() if v})
    # The trial's file has the same list under another name.
    if servers := os.environ.get("TRIAL_MCP_SERVERS"):
        os.environ.setdefault("AGENT_MCP_SERVERS", servers)
    return Settings.from_env(os.environ)


def private_values() -> dict[str, str]:
    """What must not be printed or saved, and what to put in its place."""
    env = os.environ
    names = ["LLM_API_KEY", "MLFLOW_TRACKING_PASSWORD", "MLFLOW_TRACKING_TOKEN"]
    names += ["MLFLOW_TRACKING_USERNAME"]
    hidden = {env[name].strip(): name for name in names if env.get(name, "").strip()}
    urls = {
        name: env.get(name) or "" for name in ("LLM_BASE_URL", "MLFLOW_TRACKING_URI")
    }
    with contextlib.suppress(SettingsError):  # then main() stops anyway
        for number, server in enumerate(Settings.from_env(env).mcp_servers):
            urls[f"MCP_URL_{number}"] = server.url
            if server.token:
                hidden[server.token] = f"MCP_TOKEN_{number}"
    for name, url in urls.items():
        if (host := urlparse(url).hostname) not in (None, "127.0.0.1", "localhost"):
            hidden[url] = name
            hidden.setdefault(host, f"{name}_HOST")
    return dict(sorted(hidden.items(), key=lambda item: -len(item[0])))


def mask(text: str) -> str:
    for value, name in private_values().items():
        text = text.replace(value, f"<{name}>")
    return text


# --- cases -------------------------------------------------------------------------------


def read_cases(path: Path) -> list[dict]:
    cases = yaml.safe_load(path.read_text())
    seen = set()
    for case in cases:
        name, answer = case["inputs"]["name"], case["expectations"]["answer"]
        right, asks = case["expectations"]["right_name"], case.get("ask", [])
        problems = [
            (name != name.strip(" ,;`'\""), "stray characters around the name"),
            (name in seen, "the same name twice"),
            (answer not in ("exists", "use", "none"), "unknown answer"),
            (bool(right) != (answer == "use"), "right_name goes with answer: use"),
            (
                any(a["answer"] not in ("same", "use", "none", "any") for a in asks),
                "unknown answer to a follow-up",
            ),
            (
                any((a["answer"] == "use") != ("right_name" in a) for a in asks),
                "a follow-up's right_name goes with answer: use",
            ),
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


def find_dataset(experiment: str):
    # Not get_dataset(name=...): it searches every experiment, which mlflow-oidc-auth refuses
    # for an account that can't read them all.
    from mlflow.genai.datasets import search_datasets

    found = search_datasets(
        experiment_ids=[experiment], filter_string=f"name = '{DATASET}'"
    )
    return next(iter(found), None)


def load_cases(args, settings: Settings) -> None:
    from mlflow.genai.datasets import create_dataset

    cases = read_cases(args.cases or HERE / "cases" / f"{args.split}.yaml")
    dataset = find_dataset(settings.mlflow_experiment_id)
    before = 0 if dataset is None else len(dataset.to_df())
    if dataset is None:
        dataset = create_dataset(DATASET, experiment_id=settings.mlflow_experiment_id)
    dataset.merge_records([record(case) for case in cases])
    total = len(find_dataset(settings.mlflow_experiment_id).to_df())
    print(
        f"{DATASET}: {len(cases)} cases in the file, {total - before} new in MLflow, "
        f"{total} there now"
    )


def matching_dataset(settings: Settings, cases: list[dict]):
    """MLflow's dataset, if it holds the same cases. A run is linked to it then."""
    dataset = find_dataset(settings.mlflow_experiment_id)
    if dataset is None:
        return None
    stored = {
        json.dumps(row["inputs"], sort_keys=True): row
        for row in dataset.to_df().to_dict("records")
    }
    for case in cases:
        wanted = record(case)
        found = stored.get(json.dumps(wanted["inputs"], sort_keys=True))
        if (
            found is None
            or found["expectations"] != wanted["expectations"]
            or not wanted["tags"].items() <= found["tags"].items()
        ):
            return None
    return dataset


# --- Rucio, without an LLM ---------------------------------------------------------------


async def rucio_calls(settings: Settings, calls: list | None) -> list[str]:
    """Runs allowed tools directly. With None, describes them."""
    answers = []
    for server, connect in zip(settings.mcp_servers, factories(settings).values()):
        mine = [call for call in calls or [] if call[0] in server.allowed_tools]
        if calls is not None and not mine:
            continue
        async with connect() as gateway:
            if calls is None:
                for tool in (await gateway.list_tools()).tools:
                    answers.append(f"{tool.name}: {tool.description}\n")
            for name, arguments in mine:
                try:
                    result = await gateway.call_tool(name, arguments)
                except ApplicationError:  # the gateway has a slow moment now and then
                    result = await gateway.call_tool(name, arguments)
                answers.append("\n".join(part.text for part in result.content))
    if calls is not None and len(answers) != len(calls):
        sys.exit("That tool is not among the allowed ones.")
    return answers


def rucio(args, settings: Settings) -> None:
    calls = [(args.tool, json.loads(args.arguments))] if args.tool else None
    print("\n".join(asyncio.run(rucio_calls(settings, calls))))


def names_to_check(case: dict) -> list[tuple[str, bool]]:
    """The names in a case, and whether Rucio should have each"""
    expected = case["expectations"]
    names = [(case["inputs"]["name"], expected["answer"] == "exists")]
    names += [(expected["right_name"], True)] if expected["right_name"] else []
    for ask in case.get("ask", []):
        if ask["answer"] == "use":
            names.append((ask["right_name"], True))
        elif ask["answer"] == "none" and "about" in ask:
            names.append((ask["about"], False))
    return names


def check_cases(args, settings: Settings) -> None:
    cases = read_cases(args.cases or HERE / "cases" / f"{args.split}.yaml")
    wanted = [(case, *name) for case in cases for name in names_to_check(case)]
    lookups = [(scorers.EXACT_LOOKUP, {"did": name}) for _, name, _ in wanted]
    outputs = asyncio.run(rucio_calls(settings, lookups))
    wrong = 0
    for (case, name, expected), output in zip(wanted, outputs, strict=True):
        found = scorers.shows(output, name)
        # An outage must not pass for a missing name.
        clear = found or re.search(r"not found|does not exist|no such", output, re.I)
        # Rucio keeps a container after its datasets are deleted.
        empty = found and "- **bytes:** 0 B" in output.splitlines()
        good = bool(clear) and found == expected and not empty
        wrong += not good
        if args.split == "held_out":
            continue  # nobody who works on the prompt should see these
        state = "found" if found else "not found" if clear else "UNCLEAR"
        state += ", but EMPTY" if empty else ""
        print(f"{'ok   ' if good else 'WRONG'} {case['id']}: {name} {state}")
    print(f"{len(wanted) - wrong} of {len(wanted)} names are as the cases say.")
    if wrong:
        sys.exit("The cases need a correction.")


# --- the prompt --------------------------------------------------------------------------


def image_prompt(with_tools: bool) -> tuple[str, str]:
    """A prompt in the image, and its version"""
    if with_tools:
        return prompts.BUILT_IN_WITH_TOOLS, prompts.BUILT_IN_WITH_TOOLS_VERSION
    return prompts.BUILT_IN, prompts.BUILT_IN_VERSION


def prompt_name(settings: Settings, with_tools: bool) -> str:
    """Its name in MLflow"""
    name = settings.prompt_name
    return name if with_tools else f"{name}-{prompts.NO_TOOLS}"


def expected_version(settings: Settings, wanted: str) -> str:
    """The version to pin the chats to, and that every answer must then report. An answer
    from a turn that couldn't use its tools reports another."""
    with_tools = bool(settings.mcp_servers)
    if wanted == IN_THE_IMAGE:
        return image_prompt(with_tools)[1]
    return f"{prompt_name(settings, with_tools)}/{int(wanted)}"


def register_prompt(args, settings: Settings) -> None:
    import mlflow

    with_tools = args.which == "tools"
    name, (text, _) = prompt_name(settings, with_tools), image_prompt(with_tools)
    client = mlflow.MlflowClient()
    latest = mlflow.genai.load_prompt(
        f"prompts:/{name}@latest",
        allow_missing=True,
        link_to_model=False,
        cache_ttl_seconds=0,
    )
    if latest is not None and latest.template == text:
        print(f"{name} version {latest.version} already has this text. Nothing to do.")
        return
    mlflow.set_experiment(experiment_id=settings.mlflow_experiment_id)
    prompt = mlflow.genai.register_prompt(name, text, commit_message=args.message)
    print(f"Registered {name} version {prompt.version}.")
    # MLflow links the prompt to the experiment in the background, and only warns on failure.
    for _ in range(15):
        linked = client.get_prompt(name).tags.get("_mlflow_experiment_ids", "")
        if f",{settings.mlflow_experiment_id}," in linked:
            return
        time.sleep(1)
    sys.exit("The prompt was registered, but not linked to the experiment.")


# --- running the cases -------------------------------------------------------------------


def check_turn(turn: Turn, prompt_version: str) -> None:
    """Without MLflow or the gateway, the worker answers with another prompt. That's right
    in production, but here it would score the wrong one."""
    used = turn.reply["prompt_version"]
    if turn.reply["status"] == "ready" and used != prompt_version:
        raise RuntimeError(
            f"A turn used the prompt {used!r}, not {prompt_version!r}. Nothing was scored."
        )


async def ask_all(settings: Settings, cases: list[dict], args) -> list[dict]:
    """Every case, `repeats` times, each as one chat."""
    slots = asyncio.Semaphore(args.parallel)
    stamp = time.strftime("%Y%m%d%H%M%S")
    version = expected_version(settings, args.prompt)

    async with agent(settings) as chats:

        async def ask(case: dict, repeat: int) -> list[dict]:
            async with slots:
                messages = [follow_up["message"] for follow_up in case.get("ask", [])]
                id = f"eval-{stamp}-{case['id']}-{repeat}"
                turns = await chats.run(id, case["inputs"], messages, version)
            for turn in turns:
                check_turn(turn, version)
            took = ", ".join(
                f"{turn.reply['status']} in {turn.seconds:.0f} s" for turn in turns
            )
            print(f"  {case['id']} {repeat}: {took}", flush=True)
            return [
                {"case": case["id"], "repeat": repeat, "turn": number, **asdict(turn)}
                for number, turn in enumerate(turns)
            ]

        todo = [(case, n) for n in range(1, args.repeats + 1) for case in cases]
        # One alone first, so that a wrong setup costs one chat.
        first = await ask(*todo[0])
        rest = await asyncio.gather(*(ask(*one) for one in todo[1:]))
    return [answer for chat in [first, *rest] for answer in chat]


def score_all(answers: list[dict], cases: dict[str, dict]) -> list[dict[str, Score]]:
    """The scores of each answer. The answers of one chat are next to each other."""
    scores = []
    for (case, _), chat in groupby(answers, key=lambda a: (a["case"], a["repeat"])):
        scores += scorers.score_chat(cases[case], [a["reply"] for a in chat])
    return scores


# --- what a person reads -----------------------------------------------------------------


def readable(answers: list[dict], scores: list[dict], cases: dict[str, dict]) -> str:
    """The answers, lookups and scores as Markdown."""
    parts = []
    both = sorted(
        zip(answers, scores),
        key=lambda pair: (pair[0]["case"], pair[0]["repeat"], pair[0]["turn"]),
    )
    for answer, scored in both:
        case, reply = cases[answer["case"]], answer["reply"]
        expected = case["expectations"]
        if answer["turn"] == 0:
            parts.append(
                f"## {answer['case']}, run {answer['repeat']}\n\n"
                f"- Asked: `{case['inputs']['name']}`\n"
                f"- Expected: {expected['answer']} `{expected['right_name']}`"
            )
        else:
            parts.append(f"### > {answer['message']}\n")
        parts.append(
            f"- {reply['status']} in {answer['seconds']:.0f} s, trace {reply['trace_id']}"
        )
        for call in scorers.calls_in(reply["items"]):
            parts.append(f"- `{call.tool}` {json.dumps(call.arguments)}")
        for check, score in scored.items():
            if score.value not in (True, "yes"):
                parts.append(f"- **{check}: {score.value}.** {score.why}")
        parts.append(f"\n{reply['content']}\n")
    return "\n".join(parts)


def summary(answers: list[dict], scores: list[dict]) -> str:
    """The table, and whether it is good enough to go on. A follow-up has a line of its
    own."""
    checks = list(dict.fromkeys(check for scored in scores for check in scored))
    by_case, total = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    for answer, scored in zip(answers, scores, strict=True):
        line = answer["case"] + (f" +{answer['turn']}" if answer["turn"] else "")
        for check, score in scored.items():
            by_case[line][check].append(score.value)
            total[check].append(score.value)

    def cells(values: dict[str, list]) -> list[str]:
        shown = []
        for check in checks:
            good = sum(value in (True, "yes") for value in values[check])
            unclear = values[check].count("unclear")
            shown.append(
                f"{good}/{len(values[check])}" + (f" ({unclear}?)" if unclear else "")
                if values[check]
                else "-"
            )
        return shown

    table = [["case", *checks]]
    table += [[case, *cells(values)] for case, values in sorted(by_case.items())]
    table.append(["all", *cells(total)])
    widths = [max(len(row[i]) for row in table) for i in range(len(table[0]))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(row, widths)) for row in table]

    denials = Counter(total["no_false_denial"])
    unfound = total["recommended_names_found"].count(False)
    right = total["right_answer"].count(True) / len(total["right_answer"])
    claims = total["no_claimed_lookup"].count("no")
    turns = len(answers)
    lines += [
        "",
        f"{'MISS' if denials['no'] else 'ok  '} {denials['no']} of {turns} answers deny a "
        f"name that exists ({denials['unclear']} more to read)",
        f"{'MISS' if unfound else 'ok  '} {unfound} of {turns} answers recommend a name "
        "they didn't find in Rucio",
        f"{'MISS' if claims else 'ok  '} {claims} of {turns} answers claim a lookup that "
        "wasn't made",
        f"{'ok  ' if right >= ENOUGH_RIGHT else 'MISS'} {right:.0%} are the expected "
        f"answer (at least {ENOUGH_RIGHT:.0%})",
    ]
    return "\n".join(lines)


# --- MLflow ------------------------------------------------------------------------------


def gaps(spans, items: list[dict] | None) -> int:
    """How far a trace is from its own turn: tool calls missing or repeated, and spans whose
    parent never arrived."""
    made = Counter(i["name"] for i in items or [] if i.get("type") == "function_call")
    traced = Counter(span.name for span in spans if span.span_type == "TOOL")
    ids = {span.span_id for span in spans}
    orphans = sum(bool(s.parent_id) and s.parent_id not in ids for s in spans)
    return (made - traced).total() + orphans


async def whole_trace(reply: dict, seconds: float = 60):
    """The trace, once it has its root span and every tool call of the turn."""
    from mlflow import MlflowClient

    client, deadline = MlflowClient(), time.monotonic() + seconds
    while True:
        late = time.monotonic() > deadline
        try:
            trace = await asyncio.to_thread(client.get_trace, reply["trace_id"])
            spans = trace.data.spans
            if any(span.parent_id is None for span in spans):
                # A failed turn doesn't say which tools it called.
                if reply["status"] != "ready" or gaps(spans, reply["items"]) == 0:
                    return trace
        except Exception:
            if late:
                raise
        if late:
            raise TimeoutError(f"{reply['trace_id']} is still incomplete in MLflow")
        await asyncio.sleep(2)


def in_mlflow(settings, answers, scores, cases: list[dict], params) -> str:
    """One evaluation run in MLflow over the finished traces. Returns its link."""
    import mlflow
    import pandas
    from mlflow.entities import Feedback
    from mlflow.genai.scorers import scorer

    # privacy.py makes MLflow's client give up early, for the turns.
    os.environ["MLFLOW_HTTP_REQUEST_MAX_RETRIES"] = "5"
    os.environ["MLFLOW_HTTP_REQUEST_TIMEOUT"] = "60"
    mlflow.set_tracking_uri(settings.mlflow_tracking_uri)

    async def traces():
        slots = asyncio.Semaphore(8)

        async def one(answer):
            async with slots:
                return await whole_trace(answer["reply"])

        return await asyncio.gather(*(one(answer) for answer in answers))

    by_id = {case["id"]: case for case in cases}
    both = [(a, s) for a, s in zip(answers, scores) if a["reply"]["trace_id"]]
    answers, scores = [a for a, _ in both], [s for _, s in both]
    rows = []
    for answer, trace in zip(answers, asyncio.run(traces()), strict=True):
        case, reply = by_id[answer["case"]], answer["reply"]
        asked = {"message": answer["message"]} if answer["message"] else {}
        rows.append(
            {
                "inputs": {**case["inputs"], **asked},
                "outputs": {key: reply[key] for key in ("content", "status")},
                "expectations": (
                    case["ask"][answer["turn"] - 1]
                    if answer["turn"]
                    else case["expectations"]
                ),
                "trace": trace,
                "tags": {"case": case["id"], "turn": str(answer["turn"])},
            }
        )
    known = {a["reply"]["trace_id"]: s for a, s in zip(answers, scores)}

    def as_scorer(check: str):
        @scorer(name=check)
        def score(trace):
            found = known[trace.info.trace_id].get(check)
            if found is None:  # not every check fits every turn
                return []
            return Feedback(value=found.value, rationale=found.why)

        return score

    checks = list(dict.fromkeys(check for scored in scores for check in scored))
    dataset = matching_dataset(settings, cases)
    if dataset is None:
        print("The dataset in MLflow has other cases, so the run isn't linked to it.")
    name = f"{params['model']} {params['prompt_version']} {params['split']}"
    with mlflow.start_run(
        experiment_id=settings.mlflow_experiment_id, run_name=name
    ) as run:
        mlflow.log_params(params)
        if dataset is not None:
            # With a DataFrame, evaluate() doesn't know which dataset the cases came from.
            mlflow.log_input(dataset, context="evaluation")
        if not params["prompt_version"].startswith("built-in-"):
            client, version = mlflow.MlflowClient(), params["prompt_version"]
            client.link_prompt_version_to_run(
                run.info.run_id, client.get_prompt_version(*version.rsplit("/", 1))
            )
        mlflow.genai.evaluate(
            data=pandas.DataFrame(rows), scorers=[as_scorer(c) for c in checks]
        )
    # The one place that shows MLflow's address, without any sign-in it may hold
    parts = urlparse(settings.mlflow_tracking_uri)
    base = urlunparse(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1]))
    return (
        f"{base.rstrip('/')}/#/experiments/{settings.mlflow_experiment_id}"
        f"/evaluation-runs?selectedRunUuid={run.info.run_id}"
    )


# --- the run -----------------------------------------------------------------------------


def code_version() -> dict[str, str]:
    """The commit alone isn't enough: a change may not be committed yet."""

    def git(*command: str) -> str:
        return subprocess.run(
            ["git", *command],
            cwd=HERE.parent,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    digest = hashlib.sha256()
    source = HERE.parent / "src" / "servicex_agent"
    for path in sorted([*HERE.glob("*.py"), *source.rglob("*.py")]):
        digest.update(path.read_bytes())
    return {
        "git_commit": git("rev-parse", "HEAD"),
        "git_dirty": str(bool(git("status", "--porcelain", "--", "."))).lower(),
        "code_digest": digest.hexdigest()[:12],
    }


def run(args, settings: Settings) -> None:
    if args.without_tools:
        settings = replace(settings, mcp_servers=())
    if args.model:
        settings = replace(settings, llm_model=args.model)
    cases = read_cases(args.cases or HERE / "cases" / f"{args.split}.yaml")
    if args.case:
        cases = [case for case in cases if case["id"] in args.case]
    if not cases:
        sys.exit("No such case.")
    by_id = {case["id"]: case for case in cases}

    if args.answers:
        saved = json.loads(args.answers.read_text())
        answers = [a for a in saved["answers"] if a["case"] in by_id]
        params = {**saved["params"], **code_version(), "scored_again": "true"}
        out = args.answers.parent
    else:
        version = expected_version(settings, args.prompt)
        label = re.sub(r"[^\w.\-]+", "_", f"{args.split}-{settings.llm_model}")
        out = HERE / "out" / f"{time.strftime('%Y%m%d-%H%M%S')}-{label}-{os.getpid()}"
        out.mkdir(parents=True)
        # The log goes to a file, not between the lines printed here.
        logging.getLogger().addHandler(logging.FileHandler(out / "agent.log"))
        configure_logging("INFO")
        params = {
            "prompt_version": version,
            "model": settings.llm_model,
            "split": args.split,
            "repeats": args.repeats,
            "send": settings.llm_send,
            "llm_calls_per_turn": settings.limits.llm_calls,
            "tokens_per_turn": settings.limits.tokens,
            "seconds_per_turn": settings.limits.seconds,
            "tool_result_chars": settings.limits.tool_result_chars,
            "tools": ",".join(
                tool for server in settings.mcp_servers for tool in server.allowed_tools
            )
            or "none",
            **code_version(),
        }
        print(f"{len(cases)} cases, {args.repeats} times each:")
        try:
            answers = asyncio.run(ask_all(settings, cases, args))
        finally:
            log = out / "agent.log"  # it names the hosts
            log.write_text(mask(log.read_text()))
        saved = json.dumps({"params": params, "answers": answers}, indent=2)
        (out / "answers.json").write_text(mask(saved))
    scores = score_all(answers, by_id)
    (out / "answers.md").write_text(mask(readable(answers, scores, by_id)))
    print(f"\n{summary(answers, scores)}\n\nRead them in {out / 'answers.md'}")
    if settings.mlflow and not args.no_mlflow_run:
        print(in_mlflow(settings, answers, scores, cases, params))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--env-file", type=Path, help="settings, as NAME=value lines")
    parser.add_argument("--cases", type=Path, help="default: cases/<split>.yaml")
    commands = parser.add_subparsers(required=True)
    split = {"choices": ["dev", "held_out"], "required": True}

    command = commands.add_parser("load-cases", help="put the cases in MLflow")
    command.add_argument("--split", **split)
    command.set_defaults(do=load_cases)

    command = commands.add_parser("register-prompt", help="as a new version in MLflow")
    command.add_argument("which", choices=["tools", "no-tools"])
    command.add_argument("-m", "--message", required=True)
    command.set_defaults(do=register_prompt)

    command = commands.add_parser("rucio", help="call one allowed tool, or list them")
    command.add_argument("tool", nargs="?")
    command.add_argument("arguments", nargs="?", default="{}", help="as JSON")
    command.set_defaults(do=rucio)

    command = commands.add_parser("check-cases", help="look the names up in Rucio")
    command.add_argument("--split", **split)
    command.set_defaults(do=check_cases)

    command = commands.add_parser("run", help="ask the cases, and score the answers")
    command.add_argument(
        "--prompt", default=IN_THE_IMAGE, help="'image', or a version number in MLflow"
    )
    command.add_argument("--model", help="default: LLM_MODEL")
    command.add_argument(
        "--without-tools", action="store_true", help="as if there were no gateway"
    )
    command.add_argument("--split", **split)
    command.add_argument("--case", action="append", help="only this one")
    command.add_argument("--repeats", type=int, default=3)
    command.add_argument("--parallel", type=int, default=3, help="chats at a time")
    command.add_argument(
        "--answers", type=Path, help="score a saved answers.json again, with no LLM"
    )
    command.add_argument(
        "--no-mlflow-run", action="store_true", help="only traces, no evaluation run"
    )
    command.set_defaults(do=run)

    args = parser.parse_args()
    settings = load_env(args.env_file)
    try:
        args.do(args, settings)
    except Exception:
        sys.exit(mask(traceback.format_exc()))


if __name__ == "__main__":
    main()
