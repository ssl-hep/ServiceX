"""The agent's copy of the shared dataclasses against the orchestrator's."""

import dataclasses
import importlib.util
import sys
from pathlib import Path

import pytest

from servicex_agent import contract

ORCHESTRATOR = Path(__file__).parents[2] / "servicex_orchestrator/src"


@pytest.fixture(scope="module")
def models():
    """The orchestrator's models.py on its own: its package isn't installed here."""
    path = ORCHESTRATOR / "servicex_orchestrator/models.py"
    spec = importlib.util.spec_from_file_location("orchestrator_models", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    del sys.modules[spec.name]


def _fields(cls):
    def plain(type_):
        return str(type_).replace(f"{cls.__module__}.", "")

    return {
        f.name: (plain(f.type), f.default, f.default_factory)
        for f in dataclasses.fields(cls)
    }


@pytest.mark.parametrize(
    "name", ["AgentTurnInput", "HistoryMessage", "TurnContext", "TurnReply"]
)
def test_dataclasses_match(models, name):
    assert _fields(getattr(contract, name)) == _fields(getattr(models, name))


@pytest.mark.parametrize("name", ["TURN_READY", "TURN_FAILED", "TURN_GONE"])
def test_constants_match(models, name):
    assert getattr(contract, name) == getattr(models, name)


@pytest.mark.parametrize("name", [contract.READ_TURN_CONTEXT, contract.RECORD_REPLY])
def test_the_orchestrator_has_the_activities(name):
    source = ORCHESTRATOR / "servicex_orchestrator/activities/diagnosis.py"
    assert f"async def {name}(" in source.read_text()
