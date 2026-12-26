# ServiceX Agent

A [Temporal](https://temporal.io) worker that diagnoses failed ServiceX requests and
answers the user's questions about them. See section 8 of
[the migration plan](../docs/development/temporal-migration-plan.md).

It asks a language model through any Chat Completions endpoint, with the
[OpenAI Agents plugin](https://pypi.org/project/temporalio-openai-agents/) for Temporal.
It has no tools yet, so an answer is only a guess from what the request says, and the prompt
makes the model say so.

It polls the `servicex-agent` task queue and hosts one workflow:

| Workflow | Id | Role |
|---|---|---|
| `AgentTurnWorkflow` | `diagnosis-<request_id>-turn-<n>` | One turn of the chat. Turn 0 is the diagnosis, and each message from the user is one more |

The ServiceX app starts a turn when a user asks for one, never by itself. The workflow:

1. reads the turn's context with `read_turn_context`;
2. gets an answer;
3. saves it with `record_reply`, or saves that there is none.

The first and last are activities on the orchestrator's queue, so this worker has no
access to the database, Kubernetes or a grid proxy. If it is down, a turn waits for it for
up to 15 minutes, and then the page shows the turn as failed.

`src/servicex_agent/contract.py` is what it shares with the orchestrator and the app.
A test compares it with the orchestrator's copy.

It logs to stdout only, not to the log grid on the request's page: every user can read
that, and the chat is private. No text of a chat or a request is in its log, whatever
`LOG_LEVEL` is, and neither are the words a provider puts into an error. Temporal's history
does have the chat, for as long as the namespace keeps it.

| Module | What it decides |
|---|---|
| `question.py` | What of the request the model gets, and what of the chat |
| `prompt.py`, `prompts/` | Its instructions |
| `limits.py` | What a turn may use, and which failed calls get another try |
| `failures.py` | Why a turn can fail, and what the user then reads |
| `llm.py` | The client. It drops the text of error responses and follows no redirect |
| `tracing.py` | What goes to MLflow |
| `privacy.py` | What the libraries may log. Imported before they are |

## The prompt and MLflow

There is one prompt per case. The agent has no tools yet, so it uses
`src/servicex_agent/prompts/no_tools.md`. With MLflow, `servicex-diagnosis-no-tools` with
the alias `production` takes its place. The agent never loads `servicex-diagnosis`: that is
the prompt for a turn with tools, and it orders lookups.

A chat keeps the prompt version of its first answer when the alias moves. If MLflow can't
be reached, the turn uses the prompt in the image, and its trace says so in
`servicex.prompt_version`.

Each turn is one trace. Once the reply is saved, the agent tags it with
`servicex.request_id`, `.turn`, `.attempt`, `.status`, `.prompt_version`, `.model`, `.send`
and `.agent_version`. A trace holds what the model got and answered, so with
`AGENT_LLM_SEND=minimal` there is no title, selection or log in it. MLflow keeps a trace
after ServiceX has deleted the request. Nothing about MLflow can make a turn fail.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TEMPORAL_ADDRESS` | `localhost:7233` | The Temporal frontend |
| `TEMPORAL_NAMESPACE` | `default` | The namespace. The chart uses `servicex` |
| `LOG_LEVEL` | `INFO` | |
| `LLM_BASE_URL` | | The language model's Chat Completions endpoint, up to the `/v1` |
| `LLM_MODEL` | | The model |
| `LLM_API_KEY` | | Its key, if it needs one |
| `AGENT_LLM_SEND` | `minimal` | `full` also sends the title, the selection and the log of the lookup |
| `AGENT_LLM_CALLS_PER_TURN` | `12` | Including attempts that fail |
| `AGENT_TOKENS_PER_TURN` | `100000` | Input and output of all calls |
| `AGENT_SECONDS_PER_TURN` | `300` | From 30 to 720 |
| `MLFLOW_TRACKING_URI` | | MLflow for the prompt and the traces. Empty for neither |
| `MLFLOW_EXPERIMENT_ID` | `0` | Gets the traces |
| `MLFLOW_TRACKING_USERNAME`, `MLFLOW_TRACKING_PASSWORD` or `MLFLOW_TRACKING_TOKEN` | | Its login, if it needs one |
| `AGENT_PROMPT_NAME` | `servicex-diagnosis` | The prompt is `<this>-no-tools` |
| `AGENT_PROMPT_ALIAS` | `production` | |
| `AGENT_VERSION` | | Goes into the traces |
| `AGENT_STUB` | `false` | Instead of a language model, answer with canned text (`src/servicex_agent/stub.py`), for tests and for work on the page |
| `AGENT_STUB_DELAY_SECONDS` | `2` | How long the stub takes to answer |
| `AGENT_STUB_FAIL_ATTEMPTS` | `0` | How many attempts at each diagnosis fail before one works |

It doesn't start without either a language model or the stub, or with both.

In the stub's chat, `!slow` in a message adds 20 seconds, and `!fail` makes its first attempt fail.

## Development

```bash
poetry install --with test
poetry run pytest
poetry run flake8
```

The tests run on Temporal's time-skipping server, with the orchestrator's activities
replaced by an in-memory fake (`tests/harness.py`), and against a scripted language model
(`tests/scripted_llm.py`) and MLflow (`tests/fake_mlflow.py`).

`scripts/ask.py` asks the real workflow and a real language model about a dataset name or a
file of cases, without the rest of ServiceX. Use it to try a model or a change to the
prompt. Read the answers: with no tools, none may claim a lookup or call a name confirmed.
`scripts/cases_with_instructions.yaml` has two made-up failures with instructions to the
model inside the data; run those with `AGENT_LLM_SEND=full`.

```bash
LLM_BASE_URL=... LLM_MODEL=... LLM_API_KEY=... poetry run python scripts/ask.py \
  mc23_13TeV:mc23_13p6TeV.601229.sample.deriv.DAOD_PHYS.p1 --ask "Did you check that?"
```
