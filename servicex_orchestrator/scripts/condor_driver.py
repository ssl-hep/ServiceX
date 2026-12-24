"""Drives HTCondorBackend against a real schedd. Run by scripts/condor-e2e-test.sh in the
orchestrator's image; not a pytest module. The tests run side by side, each with a request
of its own."""

import asyncio
import dataclasses
import io
import logging
import os
import sys
import tempfile
import time
import traceback
import zipfile
from datetime import timedelta
from pathlib import Path

from minio import Minio
from temporalio import workflow
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from servicex_orchestrator.backends.condor_client import CondorClient, CondorError
from servicex_orchestrator.backends.condor_config import HTCondorPilotConfig
from servicex_orchestrator.backends.htcondor import (
    HTCondorBackend,
    build_submit,
    request_constraint,
    write_job_files,
)
from servicex_orchestrator.models import (
    FileRef,
    PoolSpec,
    TransformFileInput,
    TransformSpec,
)

RUN = os.environ["RUN"]
TEST_TIMEOUT_SECONDS = 180
CODE_ROOT = Path(tempfile.mkdtemp(prefix="code-"))
DATA = "/data/user.mtost.39696075._000001.newer_TCPT_version.root"
CONFIG = {
    "instance_name": "e2e",
    "temporal": {
        "address": f"{RUN}-nginx:443",
        "namespace": "default",
        "tls_dir": "/tls",
        "tls_ca_key": "ca.crt",
    },
    "sidecar": {"image": os.environ["SIDECAR_IMAGE"]},
    "x509_proxy_file": "/tls/x509up",
    "generated_code": {"root": str(CODE_ROOT)},
    "object_store": {"url": f"{RUN}-minio:9000", "encrypt": False},
    "pilot": {"idle_timeout_seconds": 10},
    "htcondor": {
        "collector": f"{RUN}-condor",
        "schedd": f"{RUN}-condor",
        "token_file": "/token",
        "image_template": "/images/{slug}.sif",
        "binds": ["/data:/data:ro"],
        "results_dir": "/home/submituser/results",
        "logs_dir": "/home/submituser/logs",
        "memory": "2GB",
        "disk": "1GB",
        # The pool's own: the images run there, emulated or not
        "arch": {"arm64": "aarch64", "aarch64": "aarch64"}.get(
            os.uname().machine, "X86_64"
        ),
        "termination_grace_period_seconds": 36,
    },
}
# Put in front of the transform: it runs as the user's code does
NO_CREDENTIALS = """
import glob, os
for _name in ("MINIO_ACCESS_KEY", "MINIO_SECRET_KEY", "TEMPORAL_ADDRESS", "TEMPORAL_TLS_KEY"):
    assert _name not in os.environ, _name
assert not glob.glob("/etc/temporal-tls/*")
for _pattern in ("/**/pilot.env", "/**/tls.key"):
    assert not glob.glob(_pattern), _pattern
assert os.path.exists(os.environ["X509_USER_PROXY"]), "no grid proxy"
"""

cfg = HTCondorPilotConfig.from_dict(CONFIG)
backend = HTCondorBackend(cfg)
minio = Minio(
    f"{RUN}-minio:9000",
    os.environ["MINIO_ACCESS_KEY"],
    os.environ["MINIO_SECRET_KEY"],
    secure=False,
)


class Messages(logging.Handler):
    """What the backend logs, for the request's log grid."""

    def __init__(self):
        super().__init__()
        self.by_request: dict[str, list[str]] = {}

    def emit(self, record: logging.LogRecord) -> None:
        request_id = getattr(record, "request_id", "")
        self.by_request.setdefault(request_id, []).append(record.getMessage())

    def find(self, request_id: str, text: str) -> str:
        found = [m for m in self.by_request.get(request_id, []) if text in m]
        assert len(found) == 1, (text, self.by_request.get(request_id))
        print(f"      logged: {found[0]}")
        return found[0]


messages = Messages()
logging.getLogger("servicex_orchestrator").addHandler(messages)
logging.getLogger("servicex_orchestrator").setLevel(logging.INFO)


@workflow.defn
class TransformOne:
    """transform_file for one file, as FileBatchWorkflow does it."""

    @workflow.run
    async def run(self, input: dict) -> dict:
        return await workflow.execute_activity(
            "transform_file",
            input,
            task_queue=f"transform-{input['spec']['request_id']}",
            start_to_close_timeout=timedelta(minutes=5),
            heartbeat_timeout=timedelta(minutes=3),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )


def request(name: str, prefix: str = "", padding: int = 0, **changes) -> PoolSpec:
    """A request with its generated code; `padding` bytes make the zip big."""
    code = CODE_ROOT / name
    code.mkdir()
    with zipfile.ZipFile(code / "generated.zip", "w") as z:
        for path in Path("/sample_code").glob("*.*"):
            text = path.read_text()
            if path.name == "transform_single_file.py":
                text = prefix + text
            z.writestr(path.name, text)
        if padding:
            z.writestr("padding", bytes(padding))
    return PoolSpec(
        **{
            "request_id": name,
            "image": os.environ["SCIENCE_IMAGE"],
            "generated_code_dir": name,
            "transformer_language": "python",
            "transformer_command": "/generated/transform_single_file.py",
            "result_destination": "object-store",
            "result_format": "root-file",
            **changes,
        }
    )


async def start_file(client: Client, spec: PoolSpec, file_id: int = 1):
    transform = TransformFileInput(
        spec=TransformSpec(
            spec.request_id, spec.result_destination, spec.result_format
        ),
        file=FileRef(file_id, f"e2e:file-{file_id}", [DATA]),
    )
    return await client.start_workflow(
        TransformOne.run,
        dataclasses.asdict(transform),
        id=f"one-{spec.request_id}-{file_id}",
        task_queue="e2e",
    )


async def jobs(request_id: str) -> list[dict]:
    return await backend.condor.query(
        request_constraint(request_id),
        [
            "ClusterId",
            "ProcId",
            "JobStatus",
            "StageInFinish",
            "ExitCode",
            "HoldReasonCode",
            "HoldReason",
        ],
    )


async def until(what: str, check, timeout: float = 120):
    """Wait for `check()` to return something true, and return it."""
    give_up = time.monotonic() + timeout
    while True:
        result = await check()
        if result:
            return result
        assert time.monotonic() < give_up, f"timed out waiting: {what}"
        await asyncio.sleep(1)


async def finished(request_id: str) -> list[dict]:
    """The request's jobs, once all of them completed."""

    async def check():
        found = await jobs(request_id)
        return all(job["JobStatus"] == 4 for job in found) and found

    return await until(f"{request_id}'s pilots to finish", check)


# ----- the tests --------------------------------------------------------------------


async def bad_token_is_refused_at_startup(client):
    await backend.check_access()
    for name, change in {
        "bad token": {"token_file": "/bad-token"},
        "unknown schedd": {"schedd": "nowhere"},
    }.items():
        wrong = HTCondorBackend(dataclasses.replace(cfg, **change))
        try:
            await wrong.check_access()
        except CondorError as err:
            print(f"      {name}: {str(err)[:300]}")
        else:
            raise AssertionError(f"{name}: accepted")


async def files_are_transformed_and_a_retry_adds_no_jobs(client):
    spec = request("files", NO_CREDENTIALS)
    minio.make_bucket("files")
    await backend.launch_pilots(spec, 2, 1)
    await backend.launch_pilots(spec, 2, 1)
    assert len(await jobs("files")) == 2
    assert await backend.count_live_pilots("files") == 2
    started = [await start_file(client, spec, n) for n in (1, 2)]
    results = [await handle.result() for handle in started]
    objects = {o.object_name: o.size for o in minio.list_objects("files")}
    assert {r["object_name"] for r in results} == objects.keys(), objects
    assert all(size > 1000 for size in objects.values()), objects
    done = await finished("files")
    assert [job["ExitCode"] for job in done] == [0, 0]
    assert await backend.count_live_pilots("files") == 0


async def the_volume_destination_writes_to_the_results_directory(client):
    # The script looks for the file
    spec = request("volume", result_destination="volume")
    await backend.launch_pilots(spec, 1, 1)
    result = await (await start_file(client, spec)).result()
    assert result["status"] == "success"


async def a_killed_spool_recovers(client):
    spec = request("killed", padding=1_500_000_000)

    async def in_the_queue():
        return await jobs("killed")

    launch = asyncio.create_task(backend.launch_pilots(spec, 2, 1))
    found = await until("the jobs to be submitted", in_the_queue)
    launch.cancel()
    await asyncio.wait([launch])
    print(f"      killed with the jobs at {found}")
    assert launch.cancelled(), "the spool was over before it was killed"
    # The retry sends a small zip, or this would take a while
    with zipfile.ZipFile(CODE_ROOT / "killed" / "generated.zip", "w") as z:
        z.writestr("nothing", "")
    await backend.launch_pilots(spec, 2, 1)
    found = [job for job in await jobs("killed") if job["JobStatus"] != 3]
    assert len(found) == 2, found
    await backend.delete_pool("killed")


async def jobs_that_never_got_their_files_are_replaced(client):
    spec = request("unspooled")
    broken = CondorClient(cfg.collector, cfg.schedd, cfg.token_file)
    broken.command = [
        sys.executable,
        "-c",
        "import sys\n"
        "from servicex_orchestrator.backends import condor_client\n"
        "configure = condor_client._configure\n"
        "def spool(*_): raise OSError('network is down')\n"
        "def configure_and_break(*args):\n"
        "    configure(*args)\n"
        "    import htcondor2\n"
        "    htcondor2.Schedd.spool = spool\n"
        "condor_client._configure = configure_and_break\n"
        "sys.exit(condor_client.main())\n",
    ]
    try:
        await HTCondorBackend(cfg, broken).launch_pilots(spec, 2, 1)
    except CondorError as err:
        assert "network is down" in str(err), err
    else:
        raise AssertionError("the spool didn't fail")
    left = await jobs("unspooled")
    print(f"      left behind: {left}")
    assert len(left) == 2
    assert await backend.count_live_pilots("unspooled") == 2
    await backend.launch_pilots(spec, 2, 1)
    found = [job for job in await jobs("unspooled") if job["JobStatus"] != 3]
    assert len(found) == 2, found
    assert {j["ClusterId"] for j in found}.isdisjoint({j["ClusterId"] for j in left})
    await backend.delete_pool("unspooled")
    await backend.delete_pool("unspooled")  # with nothing left to remove


async def condor_rm_gives_the_file_back(client):
    spec = request("removed", "import time; time.sleep(120)\n")
    minio.make_bucket("removed")
    await backend.launch_pilots(spec, 1, 1)
    handle = await start_file(client, spec)

    async def activity(check):
        async def pending():
            described = await handle.describe()
            return [a for a in described.raw_description.pending_activities if check(a)]

        [found] = await until("the activity", pending)
        return found

    await activity(lambda a: a.HasField("last_heartbeat_time"))
    await asyncio.sleep(5)
    removed_at = time.monotonic()
    await backend.delete_pool("removed")
    messages.find("removed", f"is running on {RUN}-condor")
    failed = await activity(lambda a: a.attempt > 1)
    given_back = time.monotonic() - removed_at
    assert "Pilot shut down" in failed.last_failure.message, failed.last_failure

    async def gone():
        return not await jobs("removed")

    await until("the job to leave the queue", gone)
    left = time.monotonic() - removed_at
    print(f"      file back after {given_back:.0f}s, job gone after {left:.0f}s")
    assert left < cfg.termination_grace_period_seconds, "it lingered until SIGKILL"
    await handle.terminate()


async def a_nearly_expired_proxy_exits_cleanly(client):
    # Too old to launch, so submit it as if it had waited in the queue since it was fine
    spec = request("expired")
    with tempfile.TemporaryDirectory() as job_dir:
        input_files, _ = write_job_files(Path(job_dir), spec, cfg)
        conf = Path(job_dir, "job.conf")
        soon = int(time.time()) + 1800
        conf.write_text(f"{conf.read_text()}PROXY_EXPIRES={soon}\n")
        submit = build_submit(spec, 1, cfg, job_dir, input_files)
        await backend.condor.submit(submit, 1)
    [job] = await finished("expired")
    assert job["ExitCode"] == 0


async def a_bad_image_is_pulled_then_held_and_removed(client):
    # alpine has no bash, so the science container can't start
    bad = dataclasses.replace(
        cfg,
        image_template="{image}",
        sidecar_image=cfg.image_source(cfg.sidecar_image),
        hold_seconds=10,
    )
    held = HTCondorBackend(bad)
    await held.launch_pilots(request("held", image="docker://alpine:3.20"), 1, 1)

    async def on_hold():
        # Not on hold while its files are sent, which it is at first
        return [
            j
            for j in await jobs("held")
            if j["JobStatus"] == 5 and j.get("HoldReasonCode") != 16
        ]

    [job] = await until("the pilot to go on hold", on_hold)
    print(f"      {job.get('HoldReason')}")
    assert await held.count_live_pilots("held") == 1
    warning = messages.find("held", "is on hold")
    assert f"last on {RUN}-condor: the pilot exited with code" in warning
    assert "/home/submituser/logs/held/transformer-held-1-" in warning

    async def gone():
        return await held.count_live_pilots("held") == 0

    await until("the held pilot to be removed", gone, 60)


TESTS = [
    bad_token_is_refused_at_startup,
    files_are_transformed_and_a_retry_adds_no_jobs,
    the_volume_destination_writes_to_the_results_directory,
    a_killed_spool_recovers,
    jobs_that_never_got_their_files_are_replaced,
    condor_rm_gives_the_file_back,
    a_nearly_expired_proxy_exits_cleanly,
    a_bad_image_is_pulled_then_held_and_removed,
]


async def main() -> int:
    client = await Client.connect(f"{RUN}-temporal:7233")
    failures = 0

    async def run(test) -> None:
        nonlocal failures
        name = test.__name__.replace("_", " ")
        started = time.monotonic()
        try:
            async with asyncio.timeout(TEST_TIMEOUT_SECONDS):
                await test(client)
        except (Exception, WorkflowFailureError):
            failures += 1
            text = io.StringIO()
            traceback.print_exc(file=text)
            print(f"FAIL  {name}\n{text.getvalue()}")
        else:
            print(f"ok    {name} ({time.monotonic() - started:.0f}s)")

    async with Worker(
        client,
        task_queue="e2e",
        workflows=[TransformOne],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await asyncio.gather(*(run(test) for test in TESTS))
    print(f"{len(TESTS) - failures} of {len(TESTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
