"""Checks evaluation.py end to end, with stubs and a local MLflow. No real service is used.

    uv run --group eval python check_evaluation.py

Runs the same commands as a person would. Takes about a minute.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

HERE = Path(__file__).parent
MLFLOW = Path(sys.executable).with_name("mlflow")
failed = []


def report(name: str, passed: bool, detail: object = "") -> None:
    if not passed:
        failed.append(name)
    print(f"{'PASS' if passed else 'FAIL'}  {name}  {'' if passed else detail}")


def command(env: dict, cases: Path, *words: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "evaluation.py", "--cases", str(cases), *words],
        cwd=HERE,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def check_loading(env: dict, cases: Path, edited: Path) -> None:
    import evaluation

    first, second = (command(env, cases, "load-cases") for _ in range(2))
    report("cases load", "4 new in MLflow, 4 there" in first.stdout, first)
    report("twice adds nothing", "0 new in MLflow, 4 there" in second.stdout, second)

    changed = yaml.safe_load(cases.read_text())
    changed[0]["expectations"] = {"answer": "none", "right_name": ""}
    edited.write_text(yaml.safe_dump(changed))
    stale = command(
        env, edited, *"run --prompt-version 1 --model x --split dev".split()
    )
    report("a stale dataset stops a run", "Run load-cases first" in stale.stderr, stale)
    command(env, edited, "load-cases")
    rows = (
        evaluation.find_dataset(env["MLFLOW_EXPERIMENT_ID"]).to_df().to_dict("records")
    )
    now = next(r for r in rows if r["tags"]["case"] == "exists")["expectations"]
    report("an edited case is updated", len(rows) == 4 and now["answer"] == "none", now)
    command(env, cases, "load-cases")  # back to the file


def check_prompt(env: dict, cases: Path) -> None:
    from mlflow import MlflowClient

    first, second = (command(env, cases, "register-prompt", "-m", m) for m in "ab")
    report("the prompt registers", "version 1" in first.stdout, first)
    report("the same text does nothing", "Nothing to do" in second.stdout, second)
    client = MlflowClient()
    prompt = client.get_prompt("servicex-diagnosis")
    version = client.get_prompt_version("servicex-diagnosis", "1")
    versions = client.search_prompt_versions("servicex-diagnosis")
    report("one version, with its message", len(versions) == 1, versions)
    report("its commit message", version.commit_message == "a", version)
    ids = prompt.tags["_mlflow_experiment_ids"]
    report("it is linked to the experiment", env["MLFLOW_EXPERIMENT_ID"] in ids, ids)
    report("no alias was set", not version.aliases, version.aliases)


def table(text: str) -> dict[str, list[str]]:
    rows = [re.split(r"\s{2,}", line.strip()) for line in text.splitlines()]
    return {row[0]: row[1:] for row in rows if len(row) == 7}


def check_run(env: dict, model: str, done: subprocess.CompletedProcess) -> None:
    import mlflow

    link = re.search(
        r"experiments/(\d+)/evaluation-runs\?selectedRunUuid=(\w+)", done.stdout
    )
    report(f"{model}: ran, with a link", link is not None, done.stdout + done.stderr)
    if link is None:
        return
    rows = table(done.stdout)
    if model == "stub-good":
        want = {
            "exists": ["2/2"] * 5 + ["2-2"],
            "old-tag": ["2/2"] * 5 + ["4-4"],
            "no-match": ["2/2"] * 5 + ["3-3"],
        }
    else:
        want = {
            "exists": ["0/2", "0/2", "0/2", "0/2", "2/2", "2-2"],
            "old-tag": ["0/2", "0/2", "2/2", "0/2", "2/2", "2-2"],
            "no-match": ["0/2", "2/2", "2/2", "0/2", "0/2", "1-1"],
        }
    got = {case: rows.get(case) for case in want}
    report(f"{model}: every score is as expected", got == want, done.stdout)

    client = mlflow.MlflowClient()
    run = client.get_run(link[2])
    names = {i.dataset.name for i in run.inputs.dataset_inputs}
    report(f"{model}: dataset", "servicex-diagnosis-cases" in names, names)
    prompts = run.data.tags.get("mlflow.linkedPrompts", "")
    report(f"{model}: prompt version", '"version": "1"' in prompts, run.data.tags)
    needed = {"model", "split", "repeats", "tools", "max_llm_calls", "git_commit"}
    report(f"{model}: parameters", needed <= run.data.params.keys(), run.data.params)
    traces = mlflow.search_traces(run_id=link[2], return_type="list")
    whole = all(
        "Dataset: " in (t.info.request_preview or "") and t.info.response_preview
        for t in traces
    )
    report(f"{model}: 6 traces with their text", len(traces) == 6 and whole, traces)
    why = [a.rationale for t in traces for a in t.info.assessments if a.feedback]
    report(f"{model}: every score says why", len(why) == 36 and all(why), len(why))


async def check_wrong_prompt(env: dict, cases: Path) -> None:
    """The worker falls back to its built-in prompt without an error. That must not count."""
    from mlflow import MlflowClient

    import evaluation

    unknown = await asyncio.to_thread(
        command, env, cases, *"run --prompt-version 99 --model x --split dev".split()
    )
    report("an unknown version stops", unknown.returncode != 0, unknown)
    with tempfile.TemporaryDirectory() as out:
        try:
            await evaluation.ask_all(
                env,
                evaluation.read_cases(cases)[:1],
                "99",
                "stub-good",
                1,
                1,
                Path(out),
            )
            report("a fallback to the built-in prompt is an error", False, "none")
        except RuntimeError as err:
            message = str(err)
            report(
                "a fallback to the built-in prompt is an error",
                "'built-in', not version 99" in message,
                message,
            )
    runs = MlflowClient().search_runs([env["MLFLOW_EXPERIMENT_ID"]])
    named = [run.info.run_name for run in runs]
    report("neither left a run", not any(" v99 " in name for name in named), named)


async def main() -> int:
    from harness import Processes, start_stubs

    env = {
        **os.environ,
        "TRIAL_SKIP_ENV_FILE": "1",
        "MLFLOW_DISABLE_TELEMETRY": "true",
        "MLFLOW_DISABLE_AGENT_HINT": "1",
    }
    os.environ.update(env)
    before = set((HERE / "eval-out").glob("*"))
    with tempfile.TemporaryDirectory() as folder:
        out, processes = Path(folder), Processes(Path(folder))
        try:
            await start_stubs(processes, env, str(MLFLOW), with_prompt=False)
            os.environ.update(env)
            cases = HERE / "stubs/cases.yaml"
            looked = await asyncio.to_thread(command, env, cases, "check-cases")
            report("the cases hold", looked.returncode == 0, looked)
            await asyncio.to_thread(check_loading, env, cases, out / "edited.yaml")
            await asyncio.to_thread(check_prompt, env, cases)
            words = "run --prompt-version 1 --split dev --repeats 2 --model".split()
            good, bad, _ = await asyncio.gather(
                asyncio.to_thread(command, env, cases, *words, "stub-good"),
                asyncio.to_thread(command, env, cases, *words, "stub-bad"),
                check_wrong_prompt(env, cases),
            )
            check_run(env, "stub-good", good)
            check_run(env, "stub-bad", bad)
            new = set((HERE / "eval-out").glob("*")) - before
            check_saved(env, cases, new)
        finally:
            processes.stop_all()
    print(f"\n{len(failed)} failed")
    return 1 if failed else 0


def check_saved(env: dict, cases: Path, folders: set[Path]) -> None:
    text = "".join(f.read_text() for d in folders for f in d.iterdir())
    secrets = ["LLM_API_KEY", "MLFLOW_TRACKING_PASSWORD", "STUB_MCP_TOKEN"]
    leaked = [name for name in secrets if env[name] in text]
    report("no secret in the saved files", bool(text) and not leaked, leaked)
    for folder in folders:
        saved = json.loads((folder / "answers.json").read_text())
        if saved["params"]["model"] == "stub-good":
            words = "run --prompt-version 1 --split dev --model stub-good --answers"
            again = command(env, cases, *words.split(), str(folder / "answers.json"))
            fine = "100% of runs" in again.stdout and "stub" not in again.stderr
            report("saved answers can be scored again", fine, again)
    for folder in folders:  # made by this check
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
