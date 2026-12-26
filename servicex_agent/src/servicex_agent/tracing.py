import os

from agents import set_trace_processors


def start_tracing() -> None:
    """Trace nothing.

    The Agents SDK uploads its traces to OpenAI, whatever LLM is used. Its own switch,
    set_tracing_disabled(True), has no effect here, because the plugin installs a trace
    provider that ignores it. So take out the uploader, and set the variable that the
    plugin does respect.
    """
    set_trace_processors([])
    os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = "1"
