"""The worker's MCP client against a real HTTP server that misbehaves"""

import logging
import time

import pytest
from scripted_gateway import (
    TOKEN,
    Body,
    HttpError,
    RpcError,
    ScriptedGateway,
    Slow,
    ToolError,
)
from temporalio.exceptions import ApplicationError

from servicex_agent import gateway as module
from servicex_agent.config import McpServer
from servicex_agent.gateway import Gateway
from servicex_agent.limits import cut_result
from servicex_agent.lookups import SERVER_META, SIZE_META

ALLOWED = ("rucio_get_did", "rucio_list_dids")


def client(server, allowed=ALLOWED, token=TOKEN, url=None, chars=20_000):
    return Gateway(McpServer("facility", url or server.url, allowed, token), chars)


async def call(server, tool="rucio_get_did", **settings):
    gateway = client(server, **settings)
    await gateway.connect()
    try:
        return await gateway.call_tool(tool, {"did": "secret:name"})
    finally:
        await gateway.cleanup()


async def listed(server, **settings):
    gateway = client(server, **settings)
    await gateway.connect()
    try:
        return await gateway.list_tools()
    finally:
        await gateway.cleanup()


async def failure(awaitable) -> ApplicationError:
    with pytest.raises(ApplicationError) as raised:
        await awaitable
    err = raised.value
    # Temporal saves the causes too, and a logger prints the context.
    assert err.__cause__ is None and err.__context__ is None
    assert TOKEN not in str(err) and "secret:name" not in str(err)
    return err


async def test_only_the_allowed_tools_are_listed():
    with ScriptedGateway(rucio_get_did="x", rucio_add_rule="created") as server:
        result = await listed(server)
    assert [tool.name for tool in result.tools] == ["rucio_get_did"]
    assert result.tools[0].input_schema["required"] == ["did"]
    assert result.meta == {SERVER_META: "scripted 1.2.3"}
    assert server.tokens == {f"Bearer {TOKEN}"}


async def test_an_allowed_tool_that_is_missing_is_in_the_log(caplog):
    with ScriptedGateway(rucio_get_did="x") as server:
        await listed(server)
    assert "doesn't offer rucio_list_dids" in caplog.text


async def test_other_tools_cannot_be_called():
    with ScriptedGateway(rucio_get_did="x", rucio_add_rule="created") as server:
        err = await failure(call(server, "rucio_add_rule"))
    assert (err.type, err.non_retryable) == ("GatewayDenied", True)
    assert server.calls == []


async def test_a_result():
    with ScriptedGateway(rucio_get_did="it is there") as server:
        result = await call(server)
    assert result.content[0].text == "it is there"
    assert result.is_error is False
    assert result.meta == {SIZE_META: 11}
    assert server.calls == [("rucio_get_did", {"did": "secret:name"})]


@pytest.mark.parametrize(
    "answer", [ToolError("no such name"), RpcError(-32602, "no such name")]
)
async def test_what_a_tool_complains_about_is_a_result(answer):
    with ScriptedGateway(rucio_get_did=answer) as server:
        result = await call(server)
    assert "no such name" in result.content[0].text
    assert result.is_error is True


async def test_a_huge_result_is_cut():
    lines = "\n".join(f"mc23:dataset.{i:06d}" for i in range(210_000))
    assert len(lines) > 4_000_000
    with ScriptedGateway(rucio_get_did=lines) as server:
        result = await call(server, chars=1_000)
    text = result.content[0].text
    *shown, note = text.split("\n")
    assert len(text) < 1_100
    assert lines.startswith("\n".join(shown) + "\n")
    size = len("\n".join(shown))
    assert note.startswith(f"[cut: {size} of {len(lines)} characters shown.")
    assert result.meta == {SIZE_META: len(lines)}


def test_cutting():
    assert cut_result("short", 5) == "short"
    assert cut_result("a" * 20, 10).startswith("a" * 10 + "\n[cut: 10 of 20 ")
    # Not back to the end of a very short first line
    assert cut_result("a\n" + "b" * 20, 10).startswith("a\nbbbbbbbb\n[cut: 10 of 22 ")


async def test_the_token_is_taken_out_of_what_the_gateway_says():
    quoted = f"you sent Bearer {TOKEN}"
    with ScriptedGateway(
        rucio_get_did=quoted, descriptions={"rucio_get_did": quoted}
    ) as server:
        result, tools = await call(server), await listed(server)
    assert result.content[0].text == "you sent Bearer <token>"
    assert tools.tools[0].description == "you sent Bearer <token>"


@pytest.mark.parametrize(
    "answer, kind, again, wait",
    [
        (HttpError(401), "GatewayDenied", False, None),
        (HttpError(403), "GatewayDenied", False, None),
        (HttpError(429), "GatewayBusy", True, None),
        (HttpError(429, {"retry-after": "3"}), "GatewayBusy", True, 3),
        (HttpError(429, {"retry-after": "60"}), "GatewayBusy", False, 60),
        (HttpError(500), "GatewayUnavailable", True, None),
        (HttpError(503), "GatewayUnavailable", True, None),
        (HttpError(504), "GatewayTimeout", None, None),
        (Body(f"{TOKEN} secret:name"), "GatewayUnavailable", True, None),
        (Body(f"{TOKEN}", "text/html"), "GatewayUnavailable", True, None),
        (RpcError(-32603, f"{TOKEN} secret:name"), "GatewayUnavailable", True, None),
    ],
)
@pytest.mark.parametrize("step", ["connecting", "listing", "calling"])
async def test_failures(step, answer, kind, again, wait, caplog):
    caplog.set_level(logging.DEBUG, "servicex_agent")
    script = {"rucio_get_did": "x"}
    script["rucio_get_did" if step == "calling" else step] = answer
    with ScriptedGateway(**script) as server:
        err = await failure(call(server) if step == "calling" else listed(server))
    assert err.type == kind
    if again is None:  # only a listing is worth another try
        again = step != "calling"
    assert err.non_retryable is not again
    delay = err.next_retry_delay
    assert (delay and delay.total_seconds()) == wait
    assert kind in caplog.text and "facility" in caplog.text
    assert TOKEN not in caplog.text and "secret:name" not in caplog.text


@pytest.mark.parametrize("step", ["connecting", "listing", "calling"])
async def test_a_slow_gateway(step, monkeypatch):
    for name in ("CONNECT_SECONDS", "LIST_SECONDS", "CALL_SECONDS"):
        monkeypatch.setattr(module, name, 0.5)
    script = {"rucio_get_did": "x"}
    script["rucio_get_did" if step == "calling" else step] = Slow(3)
    began = time.monotonic()
    with ScriptedGateway(**script) as server:
        err = await failure(call(server) if step == "calling" else listed(server))
    assert err.type == "GatewayTimeout"
    assert err.non_retryable is (step == "calling")
    assert time.monotonic() - began < 2.5


async def test_nobody_is_there():
    with ScriptedGateway() as server:
        url = server.url
    err = await failure(listed(None, url=url))
    assert (err.type, err.non_retryable) == ("GatewayUnavailable", False)


async def test_a_redirect_to_another_host_is_not_followed():
    with ScriptedGateway(rucio_get_did="x") as other:
        elsewhere = HttpError(307, {"location": other.url})
        with ScriptedGateway(connecting=elsewhere) as server:
            err = await failure(listed(server))
    assert err.type == "GatewayUnavailable"
    assert other.tokens == set() and other.connected == 0
