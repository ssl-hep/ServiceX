import pytest

from servicex_agent.config import Settings, SettingsError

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
    assert settings == Settings("temporal:7233", "servicex", "DEBUG", True, 0.0, 2)


@pytest.mark.parametrize("env", [{}, {"AGENT_STUB": "false"}, {"AGENT_STUB": ""}])
def test_canned_answers_are_never_a_fallback(env):
    with pytest.raises(SettingsError, match="Nothing to answer with"):
        Settings.from_env(env)
