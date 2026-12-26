# ServiceX Agent

A [Temporal](https://temporal.io) worker that diagnoses failed ServiceX requests and
answers the user's questions about them. See section 8 of
[the migration plan](../docs/development/temporal-migration-plan.md).

**For now it only has a stub.** With `AGENT_STUB=true` every answer is canned: there is no
language model and there are no tools. Without it, the worker doesn't start.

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
that, and the chat is private.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TEMPORAL_ADDRESS` | `localhost:7233` | The Temporal frontend |
| `TEMPORAL_NAMESPACE` | `default` | The namespace. The chart uses `servicex` |
| `LOG_LEVEL` | `INFO` | |
| `AGENT_STUB` | `false` | Answer with canned text (`src/servicex_agent/stub.py`), for tests and for work on the page |
| `AGENT_STUB_DELAY_SECONDS` | `2` | How long the stub takes to answer |
| `AGENT_STUB_FAIL_ATTEMPTS` | `0` | How many attempts at each diagnosis fail before one works |

In the chat, `!slow` in a message adds 20 seconds, and `!fail` makes its first attempt fail.

## Development

```bash
poetry install --with test
poetry run pytest
poetry run flake8
```

The tests run on Temporal's time-skipping server, with the orchestrator's activities
replaced by an in-memory fake.
