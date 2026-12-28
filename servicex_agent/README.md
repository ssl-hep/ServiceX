# ServiceX Agent

A [Temporal](https://temporal.io) worker that diagnoses failed ServiceX requests and
answers the user's questions about them. See section 8 of
[the migration plan](../docs/development/temporal-migration-plan.md).

It asks a language model through any Chat Completions endpoint, with the
[OpenAI Agents plugin](https://pypi.org/project/temporalio-openai-agents/) for Temporal.
With `AGENT_MCP_SERVERS`, the model can look things up through a facility's MCP servers, such
as a gateway to Rucio and AMI. Without them, or while they can't be used, an answer is only a
guess from what the request says, and the prompt makes the model say so.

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
| `limits.py` | What a turn may use, which failed calls get another try, and how much of a result the model gets |
| `lookups.py` | In the workflow: which tools a turn has, when it stops offering them, and what the page gets about each lookup |
| `gateway.py` | In the worker: the MCP client. It holds the token, offers and calls the allowed tools only, cuts results, and drops the text of errors |
| `failures.py` | Why a turn can fail, and what the user then reads |
| `llm.py` | The language model's client. It drops the text of error responses and follows no redirect |
| `http_errors.py` | What both clients read from an HTTP error |
| `tracing.py` | What goes to MLflow |
| `privacy.py` | What the libraries may log. Imported before they are |

## Lookups

`AGENT_MCP_SERVERS` is a JSON list. The chart makes it from `agent.mcpServers`:

```json
[{"name": "my-gateway", "url": "https://mcp.example.org/mcp", "token_env": "AGENT_MCP_TOKEN_0",
  "allowed_tools": ["rucio_get_did", "rucio_list_dids"]}]
```

`token_env` names the variable that holds the token, so the token isn't in the list. Leave it out
for a server without one. The worker reads both when it starts.

- **All users look things up as the token's owner,** and see what that person may see. Give it
  read permissions only.
- **Allow only tools that read.** The model never sees another tool of the server, also not one
  that is added later, and the agent refuses to call it.
- **What a tool returns is data to the model.** The first `AGENT_TOOL_RESULT_CHARS` characters
  reach it, and the first 200 the page. What is cut is never in Temporal's history.
- **A turn has 30 lookups at most.**

A server that fails never ends a turn:

| What happens | What the turn does |
|---|---|
| It can't be reached, is slow, busy, refuses the token, or offers no allowed tool | It answers without that server's tools. With no server left, it uses the prompt without tools, and the page says why |
| One lookup gets no answer | The model reads that this says nothing about the name. A busy server gets one more try, a slow one doesn't |
| It refuses the token halfway, or three steps in a row get no answer | No more lookups there. The model answers from what it has |

The log then has the server's name and the kind of failure (`GatewayDenied`, `GatewayBusy`,
`GatewayTimeout`, `GatewayUnavailable` or `GatewayNoTools`), and never what was looked up.

## The prompts and MLflow

There is one prompt per case, chosen in each turn:

| The turn | In the image (`src/servicex_agent/prompts/`) | In MLflow, with the alias `production` |
|---|---|---|
| can look things up | `with_tools.md` | `servicex-diagnosis` |
| can't | `no_tools.md` | `servicex-diagnosis-no-tools` |

MLflow's version is used if there is one. So before you set `AGENT_MCP_SERVERS`, check that
`production` of `servicex-diagnosis` is a version made for this agent, or not there at all.

A chat keeps the prompt version of its first answer when the alias moves. If that answer had no
tools and a later one does, the later one uses the version that the alias has then. If MLflow can't
be reached, the turn uses the prompt in the image, and its trace says so in
`servicex.prompt_version`.

Each turn is one trace. Once the reply is saved, the agent tags it with
`servicex.request_id`, `.turn`, `.attempt`, `.status`, `.prompt_version`, `.model`, `.send`
and `.agent_version`. A trace holds what the model got and answered, so with
`AGENT_LLM_SEND=minimal` there is no title, selection or log in it. MLflow keeps a trace
after ServiceX has deleted the request. Nothing about MLflow can make a turn fail.

With MCP servers there is more to tune them by. The trace has the descriptions of the tools and
each call with its arguments and result, and these tags, all starting with `servicex.`:

| Tag | |
|---|---|
| `mcp_servers` | Each server, with the version it reports |
| `tools` | Whether the turn had tools |
| `mcp_problems` | What went wrong with a server |
| `lookups`, `lookups_unanswered`, `results_cut` | How many |
| `llm_calls`, `tokens` | What the turn used |

A tool's span has `servicex.mcp_server`, `servicex.error`, and the result's length before and
after it was cut (`servicex.result_characters`, `servicex.result_characters_shown`).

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
| `AGENT_MCP_SERVERS` | | MCP servers for lookups, see above. Not with `AGENT_STUB` |
| `AGENT_TOOL_RESULT_CHARS` | `20000` | What the model gets of one result, from 1000 to 100000 |
| `MLFLOW_TRACKING_URI` | | MLflow for the prompt and the traces. Empty for neither |
| `MLFLOW_EXPERIMENT_ID` | `0` | Gets the traces |
| `MLFLOW_TRACKING_USERNAME`, `MLFLOW_TRACKING_PASSWORD` or `MLFLOW_TRACKING_TOKEN` | | Its login, if it needs one |
| `AGENT_PROMPT_NAME` | `servicex-diagnosis` | The prompt with tools. The other one is `<this>-no-tools` |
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
(`tests/scripted_llm.py`), MCP server (`tests/scripted_gateway.py`) and MLflow
(`tests/fake_mlflow.py`).

`scripts/ask.py` asks the real workflow and a real language model about a dataset name or a
file of cases, without the rest of ServiceX. Use it to try a model or a change to the
prompt. Read the answers: with no tools, none may claim a lookup or call a name confirmed.
`scripts/cases_with_instructions.yaml` has two made-up failures with instructions to the
model inside the data; run those with `AGENT_LLM_SEND=full`. `scripts/cases_with_options.yaml`
has requests with `?files=` after the name.

```bash
LLM_BASE_URL=... LLM_MODEL=... LLM_API_KEY=... poetry run python scripts/ask.py \
  mc23_13TeV:mc23_13p6TeV.601229.sample.deriv.DAOD_PHYS.p1 --ask "Did you check that?"
```

## Evaluation

`evaluation/evaluate.py` asks the real worker and workflow about lookups with a known answer,
and scores the replies. Run it before a prompt, a model or a limit changes. It has an
environment of its own, which `uv` makes on the first run:

```bash
uv run --project evaluation python evaluation/evaluate.py --env-file <file> run --split dev
```

The file has the worker's settings as `NAME=value` lines. The names of the cases go to the
language model and, with `MLFLOW_TRACKING_URI`, to MLflow, together with an evaluation run.

| Command | What it does |
|---|---|
| `run --split dev` | Asks each case three times, with the prompt in the image, and prints a table. `--prompt 4` takes version 4 from MLflow, `--model` another model. With `AGENT_MCP_SERVERS`, the agent looks things up, unless you add `--without-tools` |
| `run --split dev --answers evaluation/out/<run>/answers.json` | Scores saved answers again, without asking the model |
| `check-cases --split dev` | Looks the names in the cases up in Rucio, through `AGENT_MCP_SERVERS`. Do this first, since Rucio changes |
| `rucio [TOOL JSON]` | Calls one allowed tool, or describes them all |
| `register-prompt tools -m "why"`, or `no-tools` | Makes that prompt in the image a new version in MLflow, unless the text is the same. Moves no alias |
| `load-cases --split dev` | Copies the cases to the MLflow dataset `servicex-diagnosis-cases` |

- **Read the answers** in `evaluation/out/<run>/answers.md`, which git ignores. The scores read
  free text, and can be wrong.
- **`held_out` is for the final version only.** Tuning on it makes it worthless.
- **A turn that used another prompt than the one asked for stops the run,** since it would
  score the wrong one. A turn that could not use the gateway does so, too.

The cases are in `evaluation/cases/`. After a change to the code, run the scorers' tests, which
are part of `poetry run pytest`, and this check with a local MLflow:

```bash
uv run --project evaluation python evaluation/check_evaluation.py
```
