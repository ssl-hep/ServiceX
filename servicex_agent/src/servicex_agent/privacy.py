"""Keeps the chat, the snapshot and the keys out of the log, and out of other people's
services. Import this before `agents`, `openai` or `mlflow`: they read some of their
switches while they are imported.
"""

import logging
import os

os.environ.update(
    {
        # The Agents SDK logs what goes to and comes from the LLM if these are off.
        "OPENAI_AGENTS_DONT_LOG_MODEL_DATA": "1",
        "OPENAI_AGENTS_DONT_LOG_TOOL_DATA": "1",
        # MLflow's client reports how it is used to mlflow-telemetry.io.
        "MLFLOW_DISABLE_TELEMETRY": "true",
        # It also retries for minutes, and a turn waits for its prompt.
        "MLFLOW_HTTP_REQUEST_MAX_RETRIES": "1",
        "MLFLOW_HTTP_REQUEST_TIMEOUT": "5",
    }
)
# `openai` logs whole requests at DEBUG, and takes this as an order to do so.
os.environ.pop("OPENAI_LOG", None)

# At DEBUG or INFO these log requests with their body, headers or address, or the results
# of activities. They stay at WARNING whatever LOG_LEVEL says.
CHATTY_LOGGERS = (
    "agents",
    "asyncio",
    "httpcore",
    "httpcore2",
    "httpx",
    "httpx2",
    "mlflow",
    "openai",
    "openinference",
    "opentelemetry",
    "requests",
    "temporalio",
    "urllib3",
)


# These log an answer they can't read, with a traceback, at WARNING and ERROR. gateway.py
# writes a line of its own for each failure. "client" is a part of `mcp`.
SILENT_LOGGERS = ("client", "mcp")


def configure_logging(level: str) -> None:
    """Log to stdout only. Records sent to the request's log grid can be read by every
    user."""
    logging.basicConfig(
        level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    for name in CHATTY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    for name in SILENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.CRITICAL)
    # Says why spans didn't get through in the server's words. record_trace fails then,
    # and that gets a line of our own.
    logging.getLogger("opentelemetry.exporter").setLevel(logging.CRITICAL)
