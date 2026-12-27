"""Which instructions the LLM gets.

There is one prompt per case. The one for a turn with tools orders lookups, so it must
never be used without them, and only the workflow learns whether there are any. So it gets
both. In MLflow they are `<prompt name>` and `<prompt name>-no-tools`. The image has a copy
of each, for when MLflow is off or down.
"""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import mlflow
from temporalio import activity

from servicex_agent.config import MINIMAL, Settings, TurnLimits

logger = logging.getLogger(__name__)

NO_TOOLS = "no-tools"


def _read(file: str) -> tuple[str, str]:
    """A prompt in the image, and its version"""
    text = (Path(__file__).with_name("prompts") / file).read_text().strip()
    return text, f"built-in-{hashlib.sha256(text.encode()).hexdigest()[:12]}"


BUILT_IN, BUILT_IN_VERSION = _read("no_tools.md")
BUILT_IN_WITH_TOOLS, BUILT_IN_WITH_TOOLS_VERSION = _read("with_tools.md")

# Goes under every prompt without tools, in case a site's own forgets to say so
NO_TOOLS_TAIL = (
    "In this turn you have no tools, and nothing was looked up for it. Don't say that you "
    "checked or confirmed anything in this turn, and call every name that you suggest a "
    "guess."
)
# The same for a chat with lookups in an earlier turn
NO_TOOLS_NOW_TAIL = (
    "In this turn you have no tools, and nothing was looked up for it. Earlier in this "
    "chat you did have tools. The lookups in the conversation were made, and what they show "
    "still counts, whatever is said above about knowing nothing of your own. Don't say that "
    "you checked or confirmed anything in this turn, and call every name that those lookups "
    "don't show a guess."
)
UNAVAILABLE_TAIL = (
    "This ServiceX has a lookup service, but it can't be used right now. Say so in one "
    "sentence of your answer."
)
# Under the prompt with tools
SOME_UNAVAILABLE_TAIL = (
    "Some lookup services can't be used right now: {}. If one of them would have helped, say "
    "what you could not check."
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
    # The MCP servers' names, and the prompt for when one of them can be used
    servers: list[str] = field(default_factory=list)
    tools_prompt: str = ""
    tools_prompt_version: str = ""
    mlflow: bool = False
    agent_version: str = ""


class Preparation:
    def __init__(self, settings: Settings):
        self.settings = settings

    @activity.defn
    def prepare_turn(self, pinned: str | None) -> TurnSetup:
        """`pinned` is the prompt that the first answer of this chat used."""
        settings = self.settings
        if settings.stub:
            return TurnSetup(stub=True)
        setup = TurnSetup(
            model=settings.llm_model,
            send=settings.llm_send,
            limits=settings.limits,
            mlflow=settings.mlflow,
            agent_version=settings.agent_version,
            servers=[server.name for server in settings.mcp_servers],
        )
        # At the same time, since a slow MLflow would hold up the turn twice
        with ThreadPoolExecutor(2) as pool:
            without = pool.submit(
                self._prompt,
                f"{settings.prompt_name}-{NO_TOOLS}",
                (BUILT_IN, BUILT_IN_VERSION),
                pinned,
            )
            if setup.servers:
                setup.tools_prompt, setup.tools_prompt_version = self._prompt(
                    settings.prompt_name,
                    (BUILT_IN_WITH_TOOLS, BUILT_IN_WITH_TOOLS_VERSION),
                    pinned,
                )
            setup.prompt, setup.prompt_version = without.result()
        return setup

    def _prompt(
        self, name: str, built_in: tuple[str, str], pinned: str | None
    ) -> tuple[str, str]:
        pinned = pinned or ""
        others = {BUILT_IN_VERSION, BUILT_IN_WITH_TOOLS_VERSION} - {built_in[1]}
        # A pin on the other prompt says nothing about this one.
        in_image = pinned.startswith("built-in-") and pinned not in others
        if not self.settings.mlflow or in_image:
            return built_in
        # A chat keeps its prompt when the alias moves. A pin on something else is from
        # before the settings changed, or from a turn with the other prompt.
        pinned_name, _, version = pinned.rpartition("/")
        if pinned_name == name and version.isdecimal():
            uri = f"prompts:/{name}/{version}"
        else:
            uri = f"prompts:/{name}@{self.settings.prompt_alias}"
        try:
            prompt = mlflow.MlflowClient().load_prompt(uri)
            if isinstance(prompt.template, str) and prompt.template.strip():
                return prompt.template.strip(), f"{name}/{prompt.version}"
            reason = "it is not a text prompt"
        except Exception as err:
            # Without its text, which is whatever the server said
            reason = type(err).__name__
        logger.warning("Using the prompt in the image, not %s: %s", uri, reason)
        return built_in
