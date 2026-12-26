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
| `privacy.py` | What the libraries may log. Imported before they are |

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
(`tests/scripted_llm.py`).
