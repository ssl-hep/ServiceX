"""Which instructions the LLM gets."""

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from temporalio import activity

from servicex_agent.config import MINIMAL, Settings, TurnLimits

# There is one prompt per case. The one for a turn with tools orders lookups, so it must
# never be used without them.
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
    prompt_version: str = ""


class Preparation:
    def __init__(self, settings: Settings):
        self.settings = settings

    @activity.defn
    def prepare_turn(self, prompt_version: str | None) -> TurnSetup:
        settings = self.settings
        if settings.stub:
            return TurnSetup(stub=True)
        return TurnSetup(
            model=settings.llm_model,
            send=settings.llm_send,
            limits=settings.limits,
            prompt=BUILT_IN,
            prompt_version=BUILT_IN_VERSION,
        )
