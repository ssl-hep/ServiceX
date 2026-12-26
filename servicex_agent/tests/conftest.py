from servicex_agent.privacy import configure_logging  # isort: skip

import pytest
from temporalio.testing import WorkflowEnvironment

from servicex_agent.tracing import start_tracing
from servicex_agent.config import Settings


@pytest.fixture(scope="session", autouse=True)
def as_in_main():
    """What worker.main does first. Without it, the Agents SDK would upload its traces."""
    configure_logging("DEBUG")
    start_tracing(Settings(stub=True))


@pytest.fixture
async def env():
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env
