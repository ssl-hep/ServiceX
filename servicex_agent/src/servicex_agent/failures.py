"""Why a turn can end without an answer, and what the user then reads.

The kinds of failed LLM calls are also the types of the ApplicationError that the activity
fails with (llm.py), so they are in Temporal's history. The provider's own words never are:
they can quote the key or the chat.
"""

# The LLM call
DENIED = "LlmDenied"
BUSY = "LlmBusy"
UNAVAILABLE = "LlmUnavailable"
TIMEOUT = "LlmTimeout"
REFUSED = "LlmRefused"
EMPTY = "LlmEmpty"
CUT = "LlmCut"

# A facility's MCP server, called the gateway. None of these ends a turn.
GATEWAY_DENIED = "GatewayDenied"
GATEWAY_BUSY = "GatewayBusy"
GATEWAY_TIMEOUT = "GatewayTimeout"
GATEWAY_UNAVAILABLE = "GatewayUnavailable"
# It answers, but has none of the allowed tools
GATEWAY_NO_TOOLS = "GatewayNoTools"

# The turn's own limits
CALL_LIMIT = "CallLimit"
TOKEN_LIMIT = "TokenLimit"
TIME_LIMIT = "TimeLimit"

# Worth another attempt within the turn
TRANSIENT = frozenset({BUSY, UNAVAILABLE, TIMEOUT, EMPTY})
# The provider may charge for these, although no answer came out of them
CHARGED = frozenset({TIMEOUT, EMPTY, CUT})

OTHER = "I couldn't finish this answer. Please try again in a few minutes."

_MESSAGES = {
    DENIED: (
        "The language model service doesn't accept requests from this ServiceX: there is a "
        "problem with its key or its quota. Trying again won't help until the ServiceX "
        "admins fix that. Please tell them, and give them the request ID {request_id}."
    ),
    BUSY: (
        "The language model is busy and takes no more requests right now. Please try again "
        "in a few minutes."
    ),
    UNAVAILABLE: (
        "The language model can't be reached right now. Please try again in a few minutes."
    ),
    TIMEOUT: (
        "The language model took too long to answer. Please try again in a few minutes."
    ),
    REFUSED: (
        "The language model refused this request. You can try again, or word your message "
        "differently. If it keeps happening, please tell the ServiceX admins, and give "
        "them the request ID {request_id}."
    ),
    EMPTY: (
        "The language model sent back an empty answer. Please try again. If it keeps "
        "happening, please tell the ServiceX admins, and give them the request ID "
        "{request_id}."
    ),
    CUT: (
        "The language model's answer was cut off because it got too long. Please try again, "
        "or ask for something more specific."
    ),
    CALL_LIMIT: (
        "I stopped, because this answer needed more than the {calls} calls to the language "
        "model that one answer may use. Please try again, or ask for something more specific."
    ),
    TOKEN_LIMIT: (
        "I stopped, because this answer needed more text than the {tokens:,} tokens that "
        "one answer may use. Please try again, or ask for something more specific."
    ),
    TIME_LIMIT: (
        "I stopped, because this answer took longer than the {duration} that one answer may "
        "take. Please try again in a few minutes."
    ),
}


def _duration(seconds: int) -> str:
    if seconds % 60:
        return f"{seconds} seconds"
    minutes = seconds // 60
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


def user_message(
    kind: str | None, *, request_id: str, calls: int, tokens: int, seconds: int
) -> str:
    return _MESSAGES.get(kind, OTHER).format(
        request_id=request_id, calls=calls, tokens=tokens, duration=_duration(seconds)
    )
