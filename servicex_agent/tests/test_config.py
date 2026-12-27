import json

import pytest

from servicex_agent.config import McpServer, Settings, SettingsError, TurnLimits

STUB = {"AGENT_STUB": "true"}


def test_defaults():
    assert Settings.from_env(STUB) == Settings(stub=True)
    # A chart value that is left empty
    assert Settings.from_env({**STUB, "AGENT_STUB_FAIL_ATTEMPTS": ""}) == Settings(
        stub=True
    )


def test_from_env():
    settings = Settings.from_env(
        {
            "TEMPORAL_ADDRESS": "temporal:7233",
            "TEMPORAL_NAMESPACE": "servicex",
            "LOG_LEVEL": "debug",
            "AGENT_STUB": "true",
            "AGENT_STUB_DELAY_SECONDS": "0",
            "AGENT_STUB_FAIL_ATTEMPTS": "2",
        }
    )
    assert settings == Settings(
        temporal_address="temporal:7233",
        temporal_namespace="servicex",
        log_level="DEBUG",
        stub=True,
        stub_delay_seconds=0.0,
        stub_fail_attempts=2,
    )


@pytest.mark.parametrize("env", [{}, {"AGENT_STUB": "false"}, {"AGENT_STUB": ""}])
def test_canned_answers_are_never_a_fallback(env):
    with pytest.raises(SettingsError, match="Nothing to answer with"):
        Settings.from_env(env)


LLM = {"LLM_BASE_URL": "https://llm.example.com/v1", "LLM_MODEL": "glm"}


def test_a_language_model():
    settings = Settings.from_env(
        {
            **LLM,
            "LLM_API_KEY": "sk-planted\n",
            "AGENT_LLM_SEND": "full",
            "AGENT_LLM_CALLS_PER_TURN": "5",
            "AGENT_TOKENS_PER_TURN": "50000",
            "AGENT_SECONDS_PER_TURN": "60",
        }
    )
    assert settings == Settings(
        llm_base_url="https://llm.example.com/v1",
        llm_model="glm",
        llm_api_key="sk-planted",
        llm_send="full",
        limits=TurnLimits(5, 50_000, 60),
    )
    assert "sk-planted" not in repr(settings)


def test_the_defaults_send_as_little_as_possible():
    settings = Settings.from_env(LLM)
    assert settings.llm_send == "minimal"
    assert settings.limits == TurnLimits(12, 100_000, 300)


@pytest.mark.parametrize(
    "env, says",
    [
        ({**LLM, **STUB}, "not both"),
        ({"LLM_MODEL": "glm"}, "Nothing to answer with"),
        ({"LLM_BASE_URL": "https://x/v1"}, "Nothing to answer with"),
        ({**LLM, "LLM_BASE_URL": "llm.example.com"}, "LLM_BASE_URL must be"),
        ({**LLM, "LLM_BASE_URL": "https://me:s3cret@x/v1"}, "must not contain a login"),
        ({**LLM, "LLM_API_KEY": "s3cret two"}, "LLM_API_KEY contains"),
        ({**LLM, "AGENT_LLM_SEND": "everything"}, "AGENT_LLM_SEND"),
        ({**LLM, "AGENT_LLM_CALLS_PER_TURN": "1"}, "at least 2"),
        ({**LLM, "AGENT_LLM_CALLS_PER_TURN": "many"}, "must be a number"),
        ({**LLM, "AGENT_TOKENS_PER_TURN": "1000"}, "at least 40000"),
        ({**LLM, "AGENT_SECONDS_PER_TURN": "900"}, "from 30 to 720"),
    ],
)
def test_settings_that_make_no_sense(env, says):
    with pytest.raises(SettingsError, match=says) as err:
        Settings.from_env(env)
    assert "s3cret" not in str(err.value)


def test_mlflow():
    env = {**LLM, "MLFLOW_TRACKING_URI": "https://mlflow.example.com"}
    settings = Settings.from_env(
        {
            **env,
            "MLFLOW_EXPERIMENT_ID": "7",
            "MLFLOW_TRACKING_USERNAME": "me",
            "MLFLOW_TRACKING_PASSWORD": "s3cret",
            "MLFLOW_TRACKING_TOKEN": "s3cret-too",
        }
    )
    assert settings.mlflow and settings.mlflow_experiment_id == "7"
    assert settings.mlflow_headers == {"Authorization": "Basic bWU6czNjcmV0"}
    assert "Basic" not in repr(settings) and "s3cret" not in repr(settings)
    token = Settings.from_env({**env, "MLFLOW_TRACKING_TOKEN": "t"})
    assert token.mlflow_headers == {"Authorization": "Bearer t"}
    assert not Settings.from_env(LLM).mlflow


@pytest.mark.parametrize(
    "env, says",
    [
        ({"MLFLOW_TRACKING_URI": "https://me:s3cret@x"}, "must not contain a login"),
        ({"MLFLOW_TRACKING_URI": "sqlite:///x"}, "must be a http"),
        (
            {"MLFLOW_TRACKING_URI": "http://x", "AGENT_PROMPT_NAME": "a" * 41},
            "AGENT_PROMPT_NAME",
        ),
    ],
)
def test_mlflow_settings_that_make_no_sense(env, says):
    with pytest.raises(SettingsError, match=says) as err:
        Settings.from_env({**LLM, **env})
    assert "s3cret" not in str(err.value)


def mcp(*changes, **env):
    """The settings with one MCP server for each dict of changes"""
    server = {
        "name": "facility",
        "url": "https://mcp.example.com/mcp",
        "token_env": "GATEWAY_TOKEN",
        "allowed_tools": ["rucio_get_did"],
    }
    return {
        **LLM,
        "GATEWAY_TOKEN": "s3cret-token\n",
        "AGENT_MCP_SERVERS": json.dumps([{**server, **c} for c in changes]),
        **env,
    }


def test_no_mcp_servers_by_default():
    assert Settings.from_env(LLM).mcp_servers == ()
    assert Settings.from_env({**LLM, "AGENT_MCP_SERVERS": "[]"}).mcp_servers == ()


def test_mcp_servers():
    other = {"name": "open", "token_env": "", "allowed_tools": ["ami_info", "x"]}
    settings = Settings.from_env(mcp({}, other, AGENT_TOOL_RESULT_CHARS="5000"))
    url = "https://mcp.example.com/mcp"
    assert settings.mcp_servers == (
        McpServer("facility", url, ("rucio_get_did",), "s3cret-token"),
        McpServer("open", url, ("ami_info", "x")),
    )
    assert settings.mcp_servers[0].host == "mcp.example.com"
    assert settings.limits.tool_result_chars == 5_000
    assert "s3cret" not in repr(settings)


@pytest.mark.parametrize(
    "env, says",
    [
        (mcp({"name": "a b"}), "The name of an MCP server"),
        (mcp({}, {"allowed_tools": ["x"]}), "facility is there twice"),
        (mcp({"url": "mcp.example.com"}), "must be a http or https URL"),
        (mcp({"url": "https://me:s3cret@x/mcp"}), "must not contain a login"),
        (mcp({"url": "https://x/mcp?token=s3cret"}), "without"),
        (mcp({"allowed_tools": []}), "no allowed tools"),
        (mcp({"allowed_tools": ["s3cret tool"]}), "a wrong name"),
        (mcp({"allowed_tools": "rucio_get_did"}), "must be a JSON list"),
        (mcp({}, {"name": "b"}), "rucio_get_did is allowed twice"),
        (mcp({}, GATEWAY_TOKEN=""), "needs a token in GATEWAY_TOKEN"),
        (mcp({}, GATEWAY_TOKEN="s3cret two"), "a token with spaces"),
        ({**LLM, "AGENT_MCP_SERVERS": "s3cret"}, "must be a JSON list"),
        ({**LLM, "AGENT_MCP_SERVERS": '["s3cret"]'}, "must be a JSON list"),
        ({**LLM, "AGENT_MCP_SERVERS": '{"name": "s3cret"}'}, "must be a JSON list"),
        ({**mcp({}), **STUB, "LLM_BASE_URL": "", "LLM_MODEL": ""}, "looks nothing up"),
        (mcp({}, AGENT_TOOL_RESULT_CHARS="10"), "AGENT_TOOL_RESULT_CHARS"),
    ],
)
def test_mcp_servers_that_make_no_sense(env, says):
    with pytest.raises(SettingsError, match=says) as raised:
        Settings.from_env(env)
    assert "s3cret" not in str(raised.value)
