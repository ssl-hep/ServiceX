from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def capabilities(monkeypatch):
    path = Path(__file__).parent.parent / "transformer_capabilities.json"
    monkeypatch.setenv("CAPABILITIES_PATH", str(path))
