"""How the worker reaches the language model: the OpenAI Agents plugin and its client."""

from datetime import timedelta

from agents import Model, ModelProvider
from temporalio.common import RetryPolicy
from temporalio.openai_agents import ModelActivityParameters, OpenAIAgentsPlugin

from servicex_agent.config import Settings

CALL_TIMEOUT = timedelta(seconds=120)


class NoModel(ModelProvider):
    """For the stub. Without a provider, the plugin would call api.openai.com."""

    def get_model(self, model_name: str | None) -> Model:
        raise RuntimeError("No language model is configured")


def build_plugin(settings: Settings) -> OpenAIAgentsPlugin:
    """The plugin runs each LLM call as an activity. It also gives the client a Pydantic
    data converter. The app and the orchestrator keep Temporal's default one, and the two
    agree on the plain dataclasses in contract.py."""
    return OpenAIAgentsPlugin(
        model_provider=NoModel(),
        model_params=ModelActivityParameters(
            start_to_close_timeout=CALL_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=1),
        ),
    )
