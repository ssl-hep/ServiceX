"""A stand-in for the agent: canned answers, no LLM and no tools.

It exists so that the page, the API and the workflow around it can be built and tried
first. Step 4 of the plan (§8.10) replaces this module and keeps the rest.

To see the page wait or fail, set AGENT_STUB_DELAY_SECONDS and AGENT_STUB_FAIL_ATTEMPTS,
or write `!slow` or `!fail` in a message. A `!fail` works when it is retried.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any, Optional

from temporalio import activity
from temporalio.exceptions import ApplicationError

from servicex_agent.config import Settings
from servicex_agent.contract import TurnContext

SLOW_SECONDS = 20.0
PROMPT_VERSION = "stub"


@dataclass
class AnswerInput:
    context: TurnContext
    attempt: int


@dataclass
class Answer:
    content: str
    tools: list[dict[str, Any]] = field(default_factory=list)
    items: Optional[list[Any]] = None
    prompt_version: Optional[str] = None
    trace_id: Optional[str] = None


def canned_answer(context: TurnContext) -> Answer:
    note = "This is a canned reply. No language model is connected yet."
    did = context.snapshot.get("did") or "the dataset"
    if context.message is None:
        error = context.snapshot.get("error") or "no reason given"
        content = (
            f"{note}\n\nThe dataset lookup failed with:\n\n    {error}\n\n"
            "A real answer would look the name up, say what is wrong with it and suggest "
            "one that exists."
        )
    else:
        earlier = sum(1 for m in context.history if m.role == "assistant")
        content = (
            f"{note}\n\nYou wrote:\n\n    {context.message}\n\n"
            f"I have {earlier} earlier {'reply' if earlier == 1 else 'replies'} to go on."
        )
    return Answer(
        content=content,
        tools=[{"name": "stub_lookup", "input": did, "ok": True}],
        items=[{"role": "assistant", "content": content}],
        prompt_version=PROMPT_VERSION,
    )


class StubAgent:
    def __init__(self, settings: Settings):
        self.settings = settings

    @activity.defn
    async def answer(self, input: AnswerInput) -> Answer:
        message = input.context.message
        delay = self.settings.stub_delay_seconds
        fails = input.attempt <= self.settings.stub_fail_attempts
        if message is not None:
            fails = "!fail" in message and input.attempt == 1
            if "!slow" in message:
                delay += SLOW_SECONDS
        await asyncio.sleep(delay)
        if fails:
            raise ApplicationError("The stub was told to fail", non_retryable=True)
        return canned_answer(input.context)
