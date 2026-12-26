"""Which instructions the LLM gets.

There is one prompt per case. The one for a turn with tools orders lookups, so it must
never be used without them. In MLflow the one without tools has a name of its own,
`<prompt name>-no-tools`. The image has a copy of it, for when MLflow is off or down.
"""

import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path

import mlflow
from temporalio import activity

from servicex_agent.config import MINIMAL, Settings, TurnLimits

logger = logging.getLogger(__name__)

NO_TOOLS = "no-tools"
BUILT_IN = (Path(__file__).with_name("prompts") / "no_tools.md").read_text().strip()
BUILT_IN_VERSION = f"built-in-{hashlib.sha256(BUILT_IN.encode()).hexdigest()[:12]}"

# Goes under every prompt without tools, in case a site's own forgets to say so
NO_TOOLS_TAIL = (
    "In this turn you have no tools, and nothing was looked up for it. Don't say that you "
    "checked or confirmed anything in this turn, and call every name that you suggest a "
    "guess."
)


@dataclass
class TurnSetup:
    """What the workflow needs of the settings. It ends up in Temporal's history, so no
    keys and no addresses."""

    stub: bool = False
    model: str = ""
    send: str = MINIMAL
    limits: TurnLimits = field(default_factory=TurnLimits)
    prompt: str = ""
    # "<name in MLflow>/<version>", or "built-in-<hash>"
    prompt_version: str = ""
    mlflow: bool = False
    agent_version: str = ""


class Preparation:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.name = f"{settings.prompt_name}-{NO_TOOLS}"

    @activity.defn
    def prepare_turn(self, pinned: str | None) -> TurnSetup:
        """`pinned` is the prompt that the first answer of this chat used."""
        settings = self.settings
        if settings.stub:
            return TurnSetup(stub=True)
        prompt, version = self._prompt(pinned)
        return TurnSetup(
            model=settings.llm_model,
            send=settings.llm_send,
            limits=settings.limits,
            prompt=prompt,
            prompt_version=version,
            mlflow=settings.mlflow,
            agent_version=settings.agent_version,
        )

    def _prompt(self, pinned: str | None) -> tuple[str, str]:
        if not self.settings.mlflow or (pinned or "").startswith("built-in-"):
            return BUILT_IN, BUILT_IN_VERSION
        # A chat keeps its prompt when the alias moves. A pin on something else is from
        # before the settings changed.
        name, _, version = (pinned or "").rpartition("/")
        if name == self.name and version.isdecimal():
            uri = f"prompts:/{self.name}/{version}"
        else:
            uri = f"prompts:/{self.name}@{self.settings.prompt_alias}"
        try:
            prompt = mlflow.MlflowClient().load_prompt(uri)
            if isinstance(prompt.template, str) and prompt.template.strip():
                return prompt.template.strip(), f"{self.name}/{prompt.version}"
            reason = "it is not a text prompt"
        except Exception as err:
            # Without its text, which is whatever the server said
            reason = type(err).__name__
        logger.warning("Using the prompt in the image, not %s: %s", uri, reason)
        return BUILT_IN, BUILT_IN_VERSION
