"""How the worker reaches the language model: the OpenAI Agents plugin and its client.

Two layers keep the provider's own words out of Temporal's history, the traces and the
log. RedactingClient replaces what an error response says, before `openai` or the Agents
SDK see it. CheckedModel turns every failure into one of the kinds in failures.py.
"""

import asyncio
import json
import logging
import time
from contextvars import ContextVar
from datetime import timedelta
from email.utils import parsedate_to_datetime
from typing import Any, NoReturn

import httpx2
from agents import Model, ModelProvider, ModelResponse, OpenAIProvider
from agents.exceptions import ModelBehaviorError
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI
from openai.types.responses import (
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseReasoningItem,
)
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.openai_agents import ModelActivityParameters, OpenAIAgentsPlugin

from servicex_agent import failures
from servicex_agent.config import Settings

logger = logging.getLogger(__name__)

# Of the whole call. The activity's own timeout is a little longer, so that the call fails
# with a kind of ours first.
CALL_SECONDS = 110.0
CALL_TIMEOUT = timedelta(seconds=120)
CONNECT_SECONDS = 10.0

# What a provider may say in our history and log. Everything else it says is dropped.
KNOWN_CODES = frozenset(
    {
        "content_filter",
        "context_length_exceeded",
        "insufficient_quota",
        "invalid_api_key",
        "invalid_request_error",
        "model_not_found",
        "rate_limit_exceeded",
        "unsupported_parameter",
    }
)
# Headers that `openai` or CheckedModel need
KEPT_HEADERS = ("retry-after", "retry-after-ms")
# Set for a 200 that isn't an answer
NOT_AN_ANSWER = "not_an_answer"

# Why the model stopped, which the Agents SDK doesn't pass on
_finish_reasons: ContextVar[list[str] | None] = ContextVar(
    "finish_reasons", default=None
)


def _error_code(body: Any) -> str | None:
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        for value in (error.get("code"), error.get("type")):
            if isinstance(value, str) and value in KNOWN_CODES:
                return value
    return None


class RedactingClient(httpx2.AsyncClient):
    """Drops the text of error responses, and never follows a redirect: that could take
    the chat to another host."""

    async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        kwargs["follow_redirects"] = False
        try:
            response = await super().send(request, **kwargs)
            content = await response.aread()
        except httpx2.TimeoutException:
            raise httpx2.ReadTimeout("no answer in time", request=request) from None
        except httpx2.HTTPError as err:
            # Its text can quote a header, and with it the key.
            raise httpx2.ConnectError(type(err).__name__, request=request) from None
        try:
            body = json.loads(content)
        except ValueError:
            body = None
        status = response.status_code
        if response.is_success:
            choices = body.get("choices") if isinstance(body, dict) else None
            if choices and isinstance(choices, list):
                reasons = _finish_reasons.get()
                if reasons is not None and isinstance(choices[0], dict):
                    reasons.append(str(choices[0].get("finish_reason")))
                return response
            # Some providers answer 200 with an error in it, and a web page can come from
            # a wrong address.
            status = 502
        code = _error_code(body) or (NOT_AN_ANSWER if status == 502 else None)
        await response.aclose()
        return httpx2.Response(
            status,
            headers={
                k: response.headers[k] for k in KEPT_HEADERS if k in response.headers
            },
            json={"error": {"message": f"HTTP {response.status_code}", "code": code}},
            request=request,
        )


def _retry_after(headers: httpx2.Headers) -> timedelta | None:
    try:
        if (ms := headers.get("retry-after-ms")) is not None:
            return timedelta(milliseconds=max(float(ms), 0))
        if (value := headers.get("retry-after")) is None:
            return None
        if value.strip().replace(".", "", 1).isdecimal():
            return timedelta(seconds=float(value))
        seconds = parsedate_to_datetime(value).timestamp() - time.time()
        return timedelta(seconds=max(seconds, 0))
    except (OverflowError, TypeError, ValueError):
        return None


def _kind_of_status(status: int, code: str | None) -> str:
    if status in (401, 402, 403) or code in ("insufficient_quota", "invalid_api_key"):
        return failures.DENIED
    if status == 429:
        return failures.BUSY
    if status in (408, 409) or status >= 500:
        return failures.UNAVAILABLE
    return failures.REFUSED


def _fail(kind: str, detail: str, retry_after: timedelta | None = None) -> NoReturn:
    """Never retried by Temporal: the workflow decides that, and counts it."""
    logger.warning("LLM call failed: %s (%s)", kind, detail)
    raise ApplicationError(
        detail, type=kind, non_retryable=True, next_retry_delay=retry_after
    ) from None


def _check(response: ModelResponse, finish_reason: str | None) -> None:
    if finish_reason == "length":
        _fail(failures.CUT, "the answer was cut")
    for item in response.output:
        if isinstance(item, ResponseReasoningItem):
            continue
        if not isinstance(item, ResponseOutputMessage):
            return  # a tool call
        for part in item.content:
            if isinstance(part, ResponseOutputRefusal):
                _fail(failures.REFUSED, "the model declined")
            if isinstance(part, ResponseOutputText) and part.text.strip():
                return
    _fail(failures.EMPTY, "no text and no tool call")


class CheckedModel(Model):
    def __init__(self, model: Model):
        self._model = model

    async def get_response(self, *args: Any, **kwargs: Any) -> ModelResponse:
        reasons: list[str] = []
        token = _finish_reasons.set(reasons)
        try:
            async with asyncio.timeout(CALL_SECONDS):
                response = await self._model.get_response(*args, **kwargs)
        except APIStatusError as err:
            _fail(
                _kind_of_status(err.status_code, err.code),
                f"HTTP {err.status_code} {err.code or ''}".strip(),
                _retry_after(err.response.headers),
            )
        except (TimeoutError, APITimeoutError):
            _fail(failures.TIMEOUT, "no answer in time")
        except APIConnectionError as err:
            # RedactingClient has put the kind of error there
            _fail(failures.UNAVAILABLE, str(err.__cause__ or type(err).__name__))
        except ModelBehaviorError:
            cut = reasons[-1:] == ["length"]
            _fail(failures.CUT if cut else failures.EMPTY, "no usable answer")
        except Exception as err:
            _fail(failures.REFUSED, type(err).__name__)
        finally:
            _finish_reasons.reset(token)
        _check(response, reasons[-1] if reasons else None)
        return response

    def stream_response(self, *args: Any, **kwargs: Any):
        raise NotImplementedError("Answers aren't streamed")


class CheckedProvider(ModelProvider):
    def __init__(self, provider: ModelProvider):
        self._provider = provider

    def get_model(self, model_name: str | None) -> Model:
        return CheckedModel(self._provider.get_model(model_name))


class NoModel(ModelProvider):
    """For the stub. Without a provider, the plugin would call api.openai.com."""

    def get_model(self, model_name: str | None) -> Model:
        raise RuntimeError("No language model is configured")


def _provider(settings: Settings) -> ModelProvider:
    if settings.stub:
        return NoModel()
    client = AsyncOpenAI(
        base_url=settings.llm_base_url,
        # `openai` insists on one. An endpoint without a key ignores it.
        api_key=settings.llm_api_key or "none",
        max_retries=0,  # limits.TurnBudget decides about retries
        http_client=RedactingClient(
            timeout=httpx2.Timeout(CALL_SECONDS, connect=CONNECT_SECONDS)
        ),
    )
    return CheckedProvider(OpenAIProvider(openai_client=client, use_responses=False))


def build_plugin(settings: Settings) -> OpenAIAgentsPlugin:
    """The plugin runs each LLM call as an activity. It also gives the client a Pydantic
    data converter. The app and the orchestrator keep Temporal's default one, and the two
    agree on the plain dataclasses in contract.py."""
    return OpenAIAgentsPlugin(
        model_provider=_provider(settings),
        model_params=ModelActivityParameters(
            start_to_close_timeout=CALL_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=1),
        ),
        use_otel_instrumentation=settings.mlflow,
    )
