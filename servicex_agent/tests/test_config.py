from servicex_agent.config import Settings


def test_defaults():
    assert Settings.from_env({}) == Settings()
    # A chart value that is left empty
    assert Settings.from_env({"AGENT_STUB_FAIL_ATTEMPTS": ""}) == Settings()


def test_from_env():
    settings = Settings.from_env(
        {
            "TEMPORAL_ADDRESS": "temporal:7233",
            "TEMPORAL_NAMESPACE": "servicex",
            "LOG_LEVEL": "debug",
            "AGENT_STUB_DELAY_SECONDS": "0",
            "AGENT_STUB_FAIL_ATTEMPTS": "2",
        }
    )
    assert settings == Settings("temporal:7233", "servicex", "DEBUG", 0.0, 2)
