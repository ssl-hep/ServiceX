"""What one turn may use: LLM calls, tokens and time.

All of it is counted in the workflow, so a worker that restarts goes on with the same
numbers. Every attempt of a call counts, also the ones that fail.
"""

import json
from collections.abc import Callable
from typing import Any

from agents import ModelResponse, RetryDecision, RetryPolicyContext, RunHooks
from agents.exceptions import AgentsException
from temporalio.exceptions import ApplicationError, TimeoutError as TemporalTimeout

from servicex_agent.config import TurnLimits
from servicex_agent.failures import (
    CALL_LIMIT,
    CHARGED,
    TIMEOUT,
    TOKEN_LIMIT,
    TRANSIENT,
    UNAVAILABLE,
)

# What an answer may have at most, with the model's own reasoning. Sent as `max_tokens`.
MAX_OUTPUT_TOKENS = 8_000
# Tries of one call
MAX_ATTEMPTS = 3
RETRY_DELAYS = (5.0, 20.0)
# If the provider wants us to wait longer than this, the user is told to come back later.
MAX_RETRY_DELAY = 30.0
# Dataset names and JSON have more tokens for their length than prose. Rather too many
# tokens than too few.
CHARS_PER_TOKEN = 3
# A result that has less room than this isn't worth its place.
MIN_RESULT_CHARS = 500


class LimitReached(AgentsException):
    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def failure_kind(error: BaseException | None) -> str | None:
    """The kind of a failed LLM call, from anywhere in the chain of causes."""
    while error is not None:
        if isinstance(error, ApplicationError):
            return error.type
        if isinstance(error, TemporalTimeout):
            # No heartbeat means that the worker died. Another one can take over.
            lost = error.type is not None and error.type.name == "HEARTBEAT"
            return UNAVAILABLE if lost else TIMEOUT
        error = error.__cause__
    return None


def _retry_after(error: BaseException | None) -> float | None:
    while error is not None:
        if isinstance(error, ApplicationError):
            delay = error.next_retry_delay
            return None if delay is None else delay.total_seconds()
        error = error.__cause__
    return None


NO_ROOM = "[left out: this turn has no room for more text. Answer from what you have.]"


def cut_result(text: str, limit: int) -> str:
    """The start of a result, up to the end of a line, and a note that it was cut"""
    if len(text) <= limit:
        return text
    shown = text[:limit]
    whole_lines = shown.rpartition("\n")[0]
    if len(whole_lines) > limit // 2:
        shown = whole_lines
    note = f"[cut: {len(shown)} of {len(text)} characters shown. Narrow the search.]"
    return f"{shown}\n{note}"


def estimate_tokens(*parts: Any) -> int:
    return (
        sum(
            len(
                p
                if isinstance(p, str)
                else json.dumps(p, ensure_ascii=False, default=str)
            )
            for p in parts
            if p
        )
        // CHARS_PER_TOKEN
    )


class TurnBudget(RunHooks):
    """Counts what the turn uses, and stops it in time.

    The Agents SDK calls the hooks around each LLM call, and `may_retry` when one fails.
    Until `wrapping_up` is set, there is always enough left for one more call, so that a
    turn that runs out can still say what it found. Results of lookups are cut for that.
    """

    def __init__(self, limits: TurnLimits):
        self.limits = limits
        self.calls = 0
        self.tokens = 0
        self.wrapping_up = False
        # May raise before a call, for other reasons than the limits
        self.gate: Callable[[], None] | None = None
        # The tools that go with each call
        self.definitions: list[Any] = []
        # What the last call was asked, for a turn that has to stop in the middle of a step
        self.last_input: list[Any] = []
        self._estimate = 0
        # What the next call will have at least: the last one, its answer, and the results
        self._context = 0

    async def on_llm_start(self, context, agent, system_prompt, input_items) -> None:
        if self.gate is not None and not self.wrapping_up:
            self.gate()
        self.last_input = list(input_items)
        self._estimate = estimate_tokens(system_prompt, input_items, self.definitions)
        if not self._calls_left():
            raise LimitReached(CALL_LIMIT)
        if not self._tokens_left():
            raise LimitReached(TOKEN_LIMIT)
        self.calls += 1

    async def on_llm_end(self, context, agent, response: ModelResponse) -> None:
        # Not every provider says what a call used.
        answer = estimate_tokens([item.model_dump() for item in response.output])
        self._context = self._estimate + answer
        self.tokens += response.usage.total_tokens or self._context

    def fit(self, result: str) -> str:
        """A lookup's result, cut so that one more call still fits after it"""
        room = self.limits.tokens - self.tokens - self._context - MAX_OUTPUT_TOKENS
        # A little less, for what is around the result
        chars = room * CHARS_PER_TOKEN - 1_000
        shown = cut_result(result, chars) if chars >= MIN_RESULT_CHARS else NO_ROOM
        self._context += estimate_tokens(shown)
        return shown

    def may_retry(self, context: RetryPolicyContext) -> RetryDecision:
        """The retry policy for LLM calls. The plugin's own retries are off, since they
        can't be counted."""
        kind = failure_kind(context.error)
        if kind in CHARGED:
            self.tokens += self._estimate
        if kind not in TRANSIENT or not self._calls_left() or not self._tokens_left():
            return RetryDecision(retry=False)
        delay = RETRY_DELAYS[min(context.attempt, len(RETRY_DELAYS)) - 1]
        asked = _retry_after(context.error)
        if asked is not None:
            if asked > MAX_RETRY_DELAY:
                return RetryDecision(retry=False)
            delay = max(asked, 1.0)
        self.calls += 1
        # Always with a delay: the SDK's own one is random, which a workflow can't replay.
        return RetryDecision(retry=True, delay=delay)

    def _calls_left(self) -> bool:
        return self.calls + (0 if self.wrapping_up else 1) < self.limits.llm_calls

    def _tokens_left(self) -> bool:
        needed = self._estimate + MAX_OUTPUT_TOKENS
        if not self.wrapping_up:
            needed *= 2
        return self.tokens + needed <= self.limits.tokens
