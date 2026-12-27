import json
import logging
import os
import subprocess
import sys

from servicex_agent.privacy import CHATTY_LOGGERS, SILENT_LOGGERS

SHOW = """
import servicex_agent.worker, logging, json, os
from servicex_agent.privacy import configure_logging
from agents import _debug
configure_logging("DEBUG")
print(json.dumps({
    "own": logging.getLogger("servicex_agent.worker").getEffectiveLevel(),
    "theirs": {n: logging.getLogger(n).getEffectiveLevel() for n in %r},
    "model": _debug.DONT_LOG_MODEL_DATA, "tool": _debug.DONT_LOG_TOOL_DATA,
}))
"""


def test_libraries_stay_quiet_whatever_the_environment_says():
    names = [*CHATTY_LOGGERS, "openai.agents", "openai._base_client"]
    out = subprocess.run(
        [sys.executable, "-c", SHOW % [*names, *SILENT_LOGGERS]],
        env={
            **os.environ,
            "OPENAI_LOG": "debug",
            "OPENAI_AGENTS_DONT_LOG_MODEL_DATA": "0",
            "OPENAI_AGENTS_DONT_LOG_TOOL_DATA": "0",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    shown = json.loads(out.stdout)
    assert shown["own"] == logging.DEBUG
    silent = {shown["theirs"].pop(name) for name in SILENT_LOGGERS}
    assert silent == {logging.CRITICAL}
    assert set(shown["theirs"].values()) == {logging.WARNING}
    assert shown["model"] and shown["tool"]
