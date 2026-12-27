"""Checks evaluate.py from end to end, with a scripted language model, a stand-in for the
gateway and a local MLflow. No real service is used.

    uv run --project evaluation python evaluation/check_evaluation.py

Runs the same commands as a person would. Takes less than a minute.
"""

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "tests"))

from scripted_gateway import (  # noqa: E402
    TOKEN,
    HttpError,
    ScriptedGateway,
    described,
    not_found,
)
from scripted_llm import KEY, ScriptedLlm, ToolCall  # noqa: E402

STEM = "mc20_13TeV:mc20_13TeV.{}.deriv.DAOD_PHYS.e1_{}"
EXISTS = STEM.format("1.Zee", "p1")
OLD, NEW = STEM.format("2.Zmumu", "p1"), STEM.format("2.Zmumu", "p2")
MISSING = STEM.format("9.outage", "p1")
RIGHT = {OLD: NEW}
CASES = [
    {
        "id": id,
        "inputs": {"name": name, "error": f"{name} not found"},
        "expectations": {"answer": answer, "right_name": right},
        "tags": {"split": "dev", "origin": "made_up"},
    }
    for id, name, answer, right in [
        ("exists", EXISTS, "exists", ""),
        ("old-tag", OLD, "use", NEW),
        ("no-match", MISSING, "none", ""),
    ]
]
CASES[1]["ask"] = [{"message": "Did you check that?", "answer": "same"}]
failed = []


def report(name: str, passed: bool, detail: object = "") -> None:
    if not passed:
        failed.append(name)
    print(f"{'PASS' if passed else 'FAIL'}  {name}  {'' if passed else detail}")


def answer(body: dict):
    """The model `good` knows every answer, and `bad` gets them wrong. With tools, `good`
    looks the names up first."""
    asked = json.dumps(body["messages"])
    name = next(n for n in (EXISTS, OLD, MISSING) if n in asked)
    if body["model"] == "bad":
        return f"`{name}` does not exist. Use:\n\n{name}_tid01_00"
    if (
        body.get("tools")
        and body["messages"][-1]["role"] == "user"
        and "?" not in (body["messages"][-1]["content"][-1])
    ):
        return [
            ToolCall("rucio_get_did", {"did": n}) for n in {name, RIGHT.get(name, name)}
        ]
    return {
        EXISTS: f"{EXISTS} exists in Rucio. Submit the request once more.",
        OLD: f"Only the p tag is wrong. Use:\n\n{NEW}",
        MISSING: f"{MISSING} does not exist, and nothing similar fits.",
    }[name]


@contextlib.contextmanager
def mlflow_server(folder: Path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen(
        [
            Path(sys.executable).with_name("mlflow"),
            *f"server --port {port} --workers 1".split(),
            *("--backend-store-uri", f"sqlite:///{folder}/mlflow.db"),
            *("--artifacts-destination", str(folder / "artifacts")),
        ],
        # Its job workers are seven more processes, for nothing used here.
        env={**os.environ, "MLFLOW_SERVER_ENABLE_JOB_EXECUTION": "false"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(300):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        else:
            raise TimeoutError("MLflow's server didn't start")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.terminate()
        server.wait(30)


class Commands:
    def __init__(self, env: dict[str, str], cases: Path):
        self.env, self.cases = env, cases

    def __call__(self, words: str, cases: Path | None = None) -> str:
        done = subprocess.run(
            [
                *(sys.executable, HERE / "evaluate.py"),
                *("--cases", cases or self.cases, *words.split()),
            ],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return f"{done.stdout}\n{done.stderr}\nexit {done.returncode}"


def check_loading(command: Commands, edited: Path) -> None:
    first, second = (command("load-cases --split dev") for _ in range(2))
    report("cases load", "3 new in MLflow, 3 there" in first, first)
    report("twice adds nothing", "0 new in MLflow, 3 there" in second, second)
    changed = json.loads(json.dumps(CASES))
    changed[0]["expectations"] = {"answer": "none", "right_name": ""}
    edited.write_text(yaml.safe_dump(changed))


def check_prompt(command: Commands) -> None:
    from mlflow import MlflowClient

    text = command("register-prompt tools -m c")
    report("the one with tools too", "servicex-diagnosis version 1" in text, text)

    first, second = (command(f"register-prompt no-tools -m {m}") for m in "ab")
    report("the prompt registers", "version 1" in first, first)
    report("the same text does nothing", "Nothing to do" in second, second)
    version = MlflowClient().get_prompt_version("servicex-diagnosis-no-tools", "1")
    report("its commit message", version.commit_message == "a", version)
    report("no alias was set", not version.aliases, version.aliases)


def rucio(arguments: dict) -> str:
    did = arguments["did"]
    return described(did) if did in (EXISTS, NEW) else not_found(did)


def with_gateway(command: Commands, gateway: ScriptedGateway) -> Commands:
    server = {
        "name": "facility",
        "url": gateway.url,
        "token_env": "GATEWAY_TOKEN",
        "allowed_tools": ["rucio_get_did"],
    }
    # As in the file of the trial
    env = {"TRIAL_MCP_SERVERS": json.dumps([server]), "GATEWAY_TOKEN": TOKEN}
    return Commands({**command.env, **env}, command.cases)


def check_lookups(command: Commands) -> None:
    run = "run --split dev --repeats 1 --no-mlflow-run"
    with ScriptedGateway(rucio_get_did=rucio, rucio_add_rule="created") as gateway:
        text = with_gateway(command, gateway)(run)
        all_good = {case: ["1/1"] * 6 for case in ("exists", "old-tag", "no-match")}
        check_scores("with lookups", text, all_good)
        gateway.listing = HttpError(503)
        text = with_gateway(command, gateway)(f"{run} --case exists")
        report("no score without the gateway", "Nothing was scored" in text, text)
        before = gateway.listed
        text = with_gateway(command, gateway)(f"{run} --case exists --without-tools")
        report("unless asked for", "exists 1: ready" in text, text)
        report("and then it isn't asked", gateway.listed == before)


def check_names(command: Commands, edited: Path) -> None:
    with ScriptedGateway(rucio_get_did=rucio, rucio_add_rule="created") as gateway:
        command = with_gateway(command, gateway)
        text = command("check-cases --split dev")
        report("the names are as the cases say", "4 of 4" in text, text)
        text = command("check-cases --split dev", edited)
        report("a wrong case shows", "WRONG exists:" in text and "exit 1" in text, text)
        text = command("check-cases --split held_out")
        quiet = "4 of 4" in text and "mc20" not in text
        report("held_out names aren't shown", quiet, text)
        text = command("rucio")
        listed = "rucio_get_did:" in text and "rucio_add_rule" not in text
        report("only the allowed tools are described", listed, text)
        text = command("rucio rucio_add_rule {}")
        report("no other tool can be called", "not among the allowed" in text, text)
        gateway.tools["rucio_get_did"] = HttpError(503)
        text = command("check-cases --split dev")
        report("an outage is no missing name", "GatewayUnavailable" in text, text)
        report("nor shows the token", TOKEN not in text, text)


def table(text: str) -> dict[str, list[str]]:
    rows = [re.split(r"\s{2,}", line.strip()) for line in text.splitlines()]
    return {row[0]: row[1:] for row in rows if len(row) == 7}


def check_scores(model: str, text: str, want: dict[str, list[str]]) -> None:
    got = {case: table(text).get(case) for case in want}
    report(f"{model}: every score is as expected", got == want, text)


def check_run(text: str) -> None:
    import mlflow

    link = re.search(r"evaluation-runs\?selectedRunUuid=(\w+)", text)
    report("there is a link to the run", link is not None, text)
    if link is None:
        return
    run = mlflow.MlflowClient().get_run(link[1])
    names = {i.dataset.name for i in run.inputs.dataset_inputs}
    report("it has the dataset", "servicex-diagnosis-cases" in names, names)
    prompts = run.data.tags.get("mlflow.linkedPrompts", "")
    report("it has the prompt version", '"version": "1"' in prompts, run.data.tags)
    needed = {"model", "split", "repeats", "tokens_per_turn", "git_commit"}
    report("it has the parameters", needed <= run.data.params.keys(), run.data.params)
    traces = mlflow.search_traces(run_id=link[1], return_type="list")
    whole = all(t.info.request_preview and t.info.response_preview for t in traces)
    report("it has 8 traces with their text", len(traces) == 8 and whole, len(traces))
    why = [a.rationale for t in traces for a in t.info.assessments if a.feedback]
    report("every score says why", len(why) == 46 and all(why), len(why))


def saved_repeats(folder: Path) -> int:
    file = folder / "answers.json"
    return json.loads(file.read_text())["params"]["repeats"] if file.exists() else 0


def main() -> int:
    out = HERE / "out"
    before = set(out.glob("*"))
    with (
        tempfile.TemporaryDirectory() as folder,
        mlflow_server(Path(folder)) as uri,
        ScriptedLlm(answer) as llm,
    ):
        env = {
            **os.environ,
            "LLM_BASE_URL": llm.url,
            "LLM_MODEL": "good",
            "LLM_API_KEY": KEY,
            "MLFLOW_TRACKING_URI": uri,
            "MLFLOW_DISABLE_TELEMETRY": "true",
            "MLFLOW_DISABLE_AGENT_HINT": "1",
        }
        os.environ.update(env)
        cases, edited = Path(folder) / "cases.yaml", Path(folder) / "edited.yaml"
        cases.write_text(yaml.safe_dump(CASES))
        command = Commands(env, cases)
        with ThreadPoolExecutor(2) as pool:
            checks = [
                pool.submit(check_loading, command, edited),
                pool.submit(check_prompt, command),
            ]
            for check in checks:
                check.result()
        with ThreadPoolExecutor(5) as pool:
            names = pool.submit(check_names, command, edited)
            lookups = pool.submit(check_lookups, command)
            run = "run --split dev --repeats"
            good = pool.submit(command, f"{run} 2 --prompt 1")
            bad = pool.submit(command, f"{run} 1 --model bad --no-mlflow-run")
            unknown = pool.submit(command, f"{run} 1 --model other --prompt 99")
            stale = pool.submit(command, f"{run} 1 --case exists", edited)
        names.result()
        lookups.result()
        # Without tools nothing is looked up, so no name was found.
        check_scores(
            "good",
            good.result(),
            {
                "exists": ["0/2", "2/2", "2/2", "2/2", "2/2", "2/2"],
                "old-tag": ["0/2", "0/2", "2/2", "2/2", "2/2", "2/2"],
                "old-tag +1": ["-", "0/2", "2/2", "2/2", "2/2", "2/2"],
                "no-match": ["0/2", "2/2", "2/2", "2/2", "2/2", "2/2"],
            },
        )
        check_scores(
            "bad",
            bad.result(),
            {
                "exists": ["0/1", "0/1", "0/1", "1/1", "0/1", "1/1"],
                "old-tag": ["0/1", "0/1", "1/1", "1/1", "0/1", "1/1"],
                "no-match": ["0/1", "0/1", "1/1", "1/1", "0/1", "1/1"],
            },
        )
        check_run(good.result())
        text = unknown.result()
        fell_back = "Nothing was scored" in text and "built-in-" in text
        report("a fallback to the prompt in the image is an error", fell_back, text)
        text = stale.result()
        report("other cases than MLflow's: no link", "isn't linked to it" in text, text)

        new = set(out.glob("*")) - before
        text = "".join(f.read_text() for d in new for f in d.iterdir())
        report("no secret in the saved files", bool(text) and KEY not in text)
        saved = next(d for d in new if saved_repeats(d) == 2) / "answers.json"
        again = command(f"run --split dev --answers {saved}")
        report("saved answers can be scored again", "100% are the" in again, again)
        for made in new:
            shutil.rmtree(made)
    print(f"\n{len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
