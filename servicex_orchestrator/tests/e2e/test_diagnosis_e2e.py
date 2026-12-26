"""A diagnosis end to end on a real Postgres: a lookup fails, a user clicks, reads the
answer, asks again, has a turn fail and retries it, until the limits stop them.

The app, the orchestrator's worker and servicex-agent are the real ones, each with its own
Temporal client. The language model is the agent's scripted one, and the DID finder raises
the real finder's error. The user's requests are those of static/diagnosis.js; the script
itself isn't run. The request is put into the database, not submitted.

Run it with scripts/diagnosis-e2e-test.sh, which sets up the database and the env:
CONTRACT_ADMIN_URL, CONTRACT_ORCHESTRATOR_URL, E2E_APP_DIR (servicex_app) and
E2E_AGENT_DIR (servicex_agent).
"""

import asyncio
import http.cookiejar
import json
import os
import re
import time
import urllib.error
import urllib.request

import pytest
import pytest_asyncio
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from pg_seed import ADMIN_URL, ORCHESTRATOR_URL, Seeder, engine
from processes import free_port, process, servicex_app, wait_for_log, wait_for_port
from servicex_orchestrator.config import Settings, did_finder_task_queue
from servicex_orchestrator.models import LookupInput, TransformRequestInput
from servicex_orchestrator.worker import build_worker
from servicex_orchestrator.workflows import TransformRequestWorkflow

APP_DIR = os.environ.get("E2E_APP_DIR")
AGENT_DIR = os.environ.get("E2E_AGENT_DIR")

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not (ADMIN_URL and ORCHESTRATOR_URL and APP_DIR and AGENT_DIR),
        reason="run scripts/diagnosis-e2e-test.sh",
    ),
    pytest.mark.asyncio(loop_scope="module"),
]

DID = "mc23_13p6TeV:mc23_13p6TeV.801167.Py8EG_A14NNPDF23LO_jj_JZ2.deriv.DAOD_PHYSLITE"
SELECTION = "(planted (selection))"
KEY = "sk-planted-e2e-key"


@activity.defn(name="lookup_dataset")
async def lookup_dataset(input: LookupInput) -> None:
    """As the DID finder library reports a NoSuchDatasetException of the Rucio finder"""
    raise ApplicationError(
        f"NoSuchDatasetException: {input.did.removeprefix('rucio://')} not found",
        type="DatasetNotFound",
        non_retryable=True,
    )


class Browser:
    """What a user does on the request's page, as the page's script sends it"""

    def __init__(self, url):
        self.url = url
        cookies = urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        self._open = urllib.request.build_opener(cookies).open

    def _call(self, path, body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data, headers or {})
        try:
            with self._open(request, timeout=30) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode()

    async def open_page(self, request_id):
        status, page = await asyncio.to_thread(
            self._call, f"/transformation-request/{request_id}"
        )
        assert status == 200, page
        self.diagnosis = re.search(r'data-url="([^"]+)"', page)[1]
        self.token = re.search(r'data-csrf-token="([^"]+)"', page)[1]
        return " ".join(page.split())

    async def post(self, path="", **body):
        headers = {"Content-Type": "application/json", "X-CSRFToken": self.token}
        status, text = await asyncio.to_thread(
            self._call, self.diagnosis + path, body, headers
        )
        return status, json.loads(text)

    async def read(self):
        status, text = await asyncio.to_thread(self._call, self.diagnosis)
        assert status == 200, text
        return json.loads(text)

    async def wait_for_turn(self, turn, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            diagnosis = await self.read()
            assert diagnosis["turn"] == turn
            if diagnosis["state"] != "pending":
                return diagnosis
            await asyncio.sleep(0.2)
        raise TimeoutError(f"turn {turn} is still pending")


def last(diagnosis):
    message = diagnosis["messages"][-1]
    return diagnosis["state"], message["turn"], message["role"], message["content"]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def temporal():
    async with await WorkflowEnvironment.start_local() as env:
        yield env


@pytest.fixture(scope="module")
def state_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("diagnosis")


@pytest.fixture(scope="module")
def llm(state_dir):
    """The scripted language model. Yields its address and the file with what it got."""
    port, asked = free_port(), state_dir / "asked.jsonl"
    args = ["poetry", "run", "python", "tests/scripted_llm.py", str(port), str(asked)]
    with process(args, AGENT_DIR, {}, state_dir / "llm.log") as running:
        wait_for_port(port, running)
        yield f"http://127.0.0.1:{port}/v1", asked


@pytest.fixture(scope="module")
def agent(temporal, llm, state_dir):
    """servicex-agent as in its image. Yields its log."""
    env = {
        "PYTHONPATH": "src",
        "PYTHONUNBUFFERED": "1",
        "TEMPORAL_ADDRESS": temporal.client.service_client.config.target_host,
        "TEMPORAL_NAMESPACE": temporal.client.namespace,
        "LLM_BASE_URL": llm[0],
        "LLM_MODEL": "scripted",
        "LLM_API_KEY": KEY,
        # Whatever the developer's shell has set
        "MLFLOW_TRACKING_URI": "",
        "AGENT_STUB": "",
        "AGENT_LLM_SEND": "minimal",
    }
    args = ["poetry", "run", "python", "-m", "servicex_agent.worker"]
    log = state_dir / "agent.log"
    with process(args, AGENT_DIR, env, log) as running:
        wait_for_log(log, "Polling", running)
        yield log


@pytest.fixture(scope="module")
def app_url(temporal, state_dir):
    with servicex_app(
        APP_DIR,
        ADMIN_URL,
        state_dir,
        SECRET_KEY="e2e",
        LOGS_URL="http://localhost/logs",
        TEMPORAL_ADDRESS=temporal.client.service_client.config.target_host,
        TEMPORAL_NAMESPACE=temporal.client.namespace,
        AGENT_ENABLED=True,
        AGENT_LLM_MODEL="scripted",
        AGENT_LLM_OPERATOR="the e2e test",
        AGENT_LLM_SEND="minimal",
        AGENT_MESSAGES_PER_DIAGNOSIS=2,
        # The diagnosis and one retry
        AGENT_DIAGNOSES_PER_USER_PER_HOUR=2,
    ) as url:
        yield url


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def orchestrator(temporal):
    """The orchestrator's worker, and a Rucio finder that finds nothing."""
    database = engine(ORCHESTRATOR_URL)
    settings = Settings(
        temporal_address=temporal.client.service_client.config.target_host,
        temporal_namespace=temporal.client.namespace,
        task_queue="servicex-orchestrator",
        log_level="INFO",
    )
    async with (
        build_worker(temporal.client, settings, database),
        Worker(
            temporal.client,
            task_queue=did_finder_task_queue("rucio"),
            activities=[lookup_dataset],
        ),
    ):
        yield settings.task_queue
    await database.dispose()


@pytest_asyncio.fixture(loop_scope="module")
async def seed():
    admin = engine(ADMIN_URL)
    seeder = Seeder(admin)
    yield seeder
    await seeder.execute("DELETE FROM diagnosis_starts")
    await seeder.cleanup()
    await admin.dispose()


async def failed_request(temporal, queue, seed) -> str:
    """A request whose dataset the finder didn't find"""
    dataset_id = await seed.dataset("looking")
    request_id = await seed.request(dataset_id, status="lookup")
    await seed.execute(
        "UPDATE requests SET selection = :s, code_gen_image = :i WHERE request_id = :r",
        s=SELECTION,
        i="sslhep/servicex_code_gen_func_adl_uproot:e2e",
        r=request_id,
    )
    await temporal.client.execute_workflow(
        TransformRequestWorkflow.run,
        TransformRequestInput(
            request_id=request_id,
            did=f"rucio://{DID}",
            did_scheme="rucio",
            dataset_id=dataset_id,
            image="img",
            generated_code_dir="req-1",
            transformer_language="python",
            transformer_command="cmd",
            result_destination="object-store",
            result_format="parquet",
            max_workers=1,
        ),
        id=f"transform-{request_id}",
        task_queue=queue,
    )
    return request_id


async def request_row(seed, request_id):
    return await seed.row("SELECT * FROM requests WHERE request_id = :r", r=request_id)


async def test_a_diagnosis(temporal, orchestrator, agent, app_url, llm, seed):
    request_id = await failed_request(temporal, orchestrator, seed)
    before = await request_row(seed, request_id)
    assert f"{DID} not found" in before.failure_description

    user = Browser(app_url)
    page = await user.open_page(request_id)
    assert "<strong>scripted</strong>, run by <strong>the e2e test</strong>" in page
    diagnosis = await user.read()
    assert (diagnosis["state"], diagnosis["issue"]) == ("on_demand", "does_not_exist")

    # The click
    assert await user.post() == (202, {"turn": 0, "attempt": 1})
    answer = "A scripted answer, after {} earlier ones."
    diagnosis = await user.wait_for_turn(0)
    assert last(diagnosis) == ("ready", 0, "assistant", answer.format(0))
    assert diagnosis["messages"][0]["tools"] == []

    # A follow-up, which gets the chat so far
    status, _ = await user.post("/messages", message="Is it the tag?")
    assert status == 202
    diagnosis = await user.wait_for_turn(1)
    assert last(diagnosis) == ("ready", 1, "assistant", answer.format(1))

    # A turn that fails, and its retry
    status, _ = await user.post("/messages", message="Please !fail")
    assert status == 202
    diagnosis = await user.wait_for_turn(2)
    state, turn, role, content = last(diagnosis)
    assert (state, turn, role, diagnosis["can-retry"]) == (
        "failed",
        2,
        "assistant",
        True,
    )
    assert content.startswith("The language model refused this request.")
    assert await user.post("/messages", retry=True) == (202, {"turn": 2, "attempt": 2})
    diagnosis = await user.wait_for_turn(2)
    assert last(diagnosis) == ("ready", 2, "assistant", answer.format(2))
    assert [(m["turn"], m["role"]) for m in diagnosis["messages"]] == [
        (0, "assistant"),
        (1, "user"),
        (1, "assistant"),
        (2, "user"),
        (2, "assistant"),
    ]

    # The limits
    limit = "This chat has reached its limit of 2 messages."
    assert (diagnosis["can-reply"], diagnosis["chat-limit"]) == (False, limit)
    assert await user.post("/messages", message="More") == (409, {"message": limit})
    other = await failed_request(temporal, orchestrator, seed)
    await user.open_page(other)
    status, body = await user.post()
    assert status == 429 and "2 diagnoses and retries per hour" in body["message"]

    # What the language model got
    asked = [json.loads(line) for line in llm[1].read_text().splitlines()]
    assert len(asked) == 4
    text = json.dumps(asked)
    assert f"{DID} not found" in text
    assert SELECTION not in text
    final = [m["content"] for m in asked[-1]["messages"] if m["role"] != "system"]
    assert final[1:] == [
        answer.format(0),
        "Is it the tag?",
        answer.format(1),
        "Please !fail",
    ]

    # Nothing of it touches the request or the agent's log
    assert await request_row(seed, request_id) == before
    log = agent.read_text()
    for secret in (KEY, DID, "Is it the tag?", "A scripted answer"):
        assert secret not in log
