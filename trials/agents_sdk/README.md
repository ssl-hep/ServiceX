# Trial: Temporal's OpenAI Agents SDK integration

Answers one question from `docs/development/temporal-migration-plan.md` (§8.5): can we build
the diagnosis agent on `temporalio-openai-agents`, or do we write the loop ourselves? It is
standalone. It imports nothing from ServiceX, and nothing in ServiceX imports it.

It also evaluates the answers (§8.8). The results are in the plan.

## Run it locally

Needs `uv`. The first run downloads Temporal's dev server.

```bash
uv sync
uv venv .mlflow && uv pip install --python .mlflow/bin/python mlflow==3.17.2
uv run python check.py --mlflow-bin .mlflow/bin/mlflow
```

It takes about a minute, and starts and stops everything itself: Temporal, the workers, a
scripted LLM, an MCP server and MLflow behind a token check. Each line starts with the number
of the criterion it tests.

`check.py` empties its output folder, `out/`, when it starts. Set `TRIAL_OUT` to use another.

## Run it against the real services

1. `cp .env.example .env` and fill it in. git ignores the file.
2. For the first run, leave `MLFLOW_TRACKING_URI` empty.
3. Name a dataset lookup that really failed:

```bash
uv run python check.py --real --question "The dataset <scope:name> was not found. What should I use?"
```

This makes a few dozen LLM calls, and sends the question and the tool results to the LLM and,
if set, to MLflow. It still uses a local Temporal, which keeps its data in memory. Outages are
simulated with an address that doesn't answer, so the real services are never disturbed.

With MLflow, first create the experiment. The worker uses the version of the prompt
`servicex-diagnosis` that has the alias `production`. Until there is one, and without MLflow,
it uses `trial/prompt.md`.

Read `out/first_turn.json` to judge the answer, and `out/second_turn.json` for the follow-up.
The checks only see that there was one. To judge a prompt or a model, run the evaluation.

## Evaluate a prompt or a model

This needs `.env` with real services, including MLflow, and the `eval` packages, which `uv`
installs on first use. Start each command with `uv run --group eval python`:

| Command | What it does |
|---|---|
| `evaluation.py check-cases` | Looks every name in `cases.yaml` up in Rucio. Run it first, since Rucio changes |
| `evaluation.py load-cases` | Copies `cases.yaml` to the MLflow dataset `servicex-diagnosis-cases`. Updates cases that changed, and never adds one twice |
| `evaluation.py register-prompt -m "why"` | Makes `trial/prompt.md` a new version in MLflow. Does nothing if the text is the same |
| `evaluation.py run --prompt-version 4 --model glm-5.4 --split dev` | Asks each `dev` case three times, scores the answers, and prints a table and a link |

- **One `dev` run** is 21 turns: about 80 LLM calls, and a few minutes.
- **Read the answers** in `eval-out/<run>/answers.md`. git ignores the folder. The scores read
  free text, and can be wrong.
- **`held_out` is for the final version only.** Tuning on it makes it worthless.
- **After fixing a scorer,** add `--answers eval-out/<run>/answers.json` to score saved answers
  again without asking the LLM. This adds an evaluation run to MLflow.
- **Nothing here moves an alias.** To put a version into use, move `production` in MLflow.

**To add a case,** find its right name with `evaluation.py rucio rucio_get_did '{"did": "scope:name"}'`,
and check that it holds data: Rucio keeps containers after their datasets are deleted. Add it
to `cases.yaml`, then run `check-cases` and `load-cases`.

**After changing the code,** run these two. They use stubs and a local MLflow, and take about
a minute:

```bash
uv run --group eval pytest test_scorers.py
```

```bash
uv run --group eval python check_evaluation.py
```

## What is where

- `trial/workflow.py`: one chat turn, as one workflow
- `trial/worker.py`: the worker: LLM, MCP servers and tracing
- `trial/activities.py`: loading the prompt, and tagging the trace
- `trial/orchestrator.py`: the parent, with Temporal's default data converter
- `stubs/`: the scripted LLM, the MCP server and the token check
- `check.py`: the criteria
- `harness.py`: starts and stops the services, for `check.py` and the evaluation
- `cases.yaml`: the evaluation cases, with how each was confirmed
- `evaluation.py`: the evaluation commands
- `scorers.py`, `test_scorers.py`: the scores, and their tests
- `check_evaluation.py`: checks the evaluation from end to end
