"""What `test_llm_turn.py` doesn't show of the budget"""

import pytest
from agents import ModelResponse, RetryPolicyContext, Usage
from agents.retry import ModelRetryNormalizedError
from temporalio.exceptions import ApplicationError, TimeoutError, TimeoutType

from servicex_agent import failures
from servicex_agent.config import TurnLimits
from servicex_agent.limits import (
    MAX_OUTPUT_TOKENS,
    LimitReached,
    TurnBudget,
    failure_kind,
)


def failed(kind, attempt=1):
    return RetryPolicyContext(
        error=ApplicationError("x", type=kind),
        attempt=attempt,
        max_retries=2,
        stream=False,
        normalized=ModelRetryNormalizedError(),
    )


async def call(budget, text="x" * 300, used=0):
    await budget.on_llm_start(None, None, "", [text])
    usage = Usage(requests=1, total_tokens=used)
    response = ModelResponse(output=[], usage=usage, response_id=None)
    await budget.on_llm_end(None, None, response)


async def test_one_call_is_kept_for_wrapping_up():
    budget = TurnBudget(TurnLimits(llm_calls=3))
    await call(budget)
    await call(budget)
    with pytest.raises(LimitReached) as err:
        await call(budget)
    assert err.value.kind == failures.CALL_LIMIT
    budget.wrapping_up = True
    await call(budget)
    with pytest.raises(LimitReached):
        await call(budget)
    assert budget.calls == 3


async def test_tokens_are_kept_for_wrapping_up():
    budget = TurnBudget(TurnLimits(tokens=5 * MAX_OUTPUT_TOKENS))
    await call(budget, used=3 * MAX_OUTPUT_TOKENS)
    with pytest.raises(LimitReached) as err:
        await call(budget)
    assert err.value.kind == failures.TOKEN_LIMIT
    budget.wrapping_up = True
    await call(budget)


async def test_retries_have_a_delay_of_ours():
    budget = TurnBudget(TurnLimits())
    await budget.on_llm_start(None, None, "", [])
    decisions = [budget.may_retry(failed(failures.BUSY, n)) for n in (1, 2)]
    assert [(d.retry, d.delay) for d in decisions] == [(True, 5.0), (True, 20.0)]
    assert budget.calls == 3


async def test_a_timeout_costs_tokens_and_a_busy_provider_does_not():
    budget = TurnBudget(TurnLimits())
    await budget.on_llm_start(None, None, "x" * 3000, [])
    budget.may_retry(failed(failures.BUSY))
    assert budget.tokens == 0
    budget.may_retry(failed(failures.TIMEOUT))
    assert budget.tokens == 1000


@pytest.mark.parametrize(
    "type_, kind",
    [
        (TimeoutType.HEARTBEAT, failures.UNAVAILABLE),
        (TimeoutType.START_TO_CLOSE, failures.TIMEOUT),
    ],
)
def test_an_activity_that_timed_out(type_, kind):
    error = RuntimeError()
    error.__cause__ = TimeoutError("x", type=type_, last_heartbeat_details=[])
    assert failure_kind(error) == kind
    assert failure_kind(RuntimeError()) is None


def test_every_kind_has_its_own_message():
    kinds = [v for k, v in vars(failures).items() if k.isupper() and type(v) is str]
    kinds.remove(failures.OTHER)
    # The gateway's never end a turn. The page has its own words for them.
    kinds = [kind for kind in kinds if not kind.startswith("Gateway")]
    texts = {
        failures.user_message(k, request_id="r", calls=12, tokens=100_000, seconds=300)
        for k in kinds
    }
    assert len(texts) == len(kinds) == 10 and failures.OTHER not in texts
    assert any("5 minutes" in t for t in texts)
    assert any("100,000 tokens" in t for t in texts)
