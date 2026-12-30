import asyncio
import dataclasses
import json
import logging
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from servicex_orchestrator.activities import build_backend
from servicex_orchestrator.backends import htcondor
from servicex_orchestrator.backends.condor_client import (
    CALL_TIMEOUT_SECONDS,
    SUBMIT_TIMEOUT_SECONDS,
    CondorError,
)
from servicex_orchestrator.backends.condor_config import (
    CondorVectorConfig,
    HTCondorPilotConfig,
)
from servicex_orchestrator.backends.htcondor import (
    HTCondorBackend,
    build_submit,
    proxy_expiry,
    request_constraint,
    write_job_files,
)
from servicex_orchestrator.backends.xcache import VPSConfig
from servicex_orchestrator.config import Settings
from servicex_orchestrator.models import PoolSpec
from servicex_orchestrator.workflows import common

REQUEST_ID = "0b2ad0c8-4e0e-4b5e-9d0c-6f4d8f3a1e2b"
SCIENCE_IMAGE = "sslhep/servicex_science_image_combined_root:5.7.4-6.38.04"
# Characters a shell would act on
ENV = {"MINIO_ACCESS_KEY": "miniouser", "MINIO_SECRET_KEY": "left'$foot \"1"}
SECRETS = ("left'$foot", "TLS-KEY", "miniouser")

FULL_CONFIG = {
    "instance_name": "servicex-test",
    "log_level": "debug",
    "temporal": {
        "address": "temporal.example.org:443",
        "namespace": "servicex",
        "tls_dir": "/etc/temporal-tls",
        "tls_ca_key": "ca.crt",
    },
    "sidecar": {"image": "sslhep/servicex_sidecar_transformer:develop"},
    "output_dir": "/servicex/output",
    "x509_proxy_file": "/etc/grid-security-ro/x509up",
    "generated_code": {"root": "/servicex/generated-code"},
    "cache_prefix": "xcache.example.org:1094",
    "cache_vps": {"site": None, "liveness_url": "https://vps.example.org"},
    "object_store": {"url": "minio.example.org", "encrypt": True},
    "pilot": {
        "idle_timeout_seconds": 90,
        "max_lifetime_seconds": 0,
        "active_deadline_seconds": 3600,
    },
    "htcondor": {
        "collector": "cm.example.org",
        "schedd": "schedd.example.org",
        "token_file": "/etc/servicex-htcondor/token",
        "image_template": "/images/{slug}.sif",
        "apptainer_options": ["--fakeroot", "--no-home"],
        "binds": ["/cvmfs:/cvmfs:ro"],
        "science_home": "/root",
        "science_workdir": "/servicex",
        "results_dir": None,
        "logs_dir": None,
        "cpus": 2,
        "memory": "6GB",
        "disk": "10GB",
        "arch": "X86_64",
        "requirements": "TARGET.HasCVMFS || TARGET.Fast",
        "submit": {"accounting_group": "group_servicex"},
        "hold_seconds": 120,
        "finished_seconds": 60,
        "termination_grace_period_seconds": 200,
    },
}


def _spec(**changes) -> PoolSpec:
    spec = PoolSpec(
        request_id=REQUEST_ID,
        image=SCIENCE_IMAGE,
        generated_code_dir=REQUEST_ID,
        transformer_language="python",
        transformer_command="/generated/transform_single_file.py",
        result_destination="object-store",
        result_format="parquet",
    )
    return dataclasses.replace(spec, **changes)


def _proxy(*lifetimes: timedelta) -> bytes:
    """A PEM chain, with the first certificate's key after it as in a grid proxy."""
    now = datetime.now(timezone.utc)
    pems = []
    for lifetime in lifetimes:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + lifetime)
            .sign(key, hashes.SHA256())
        )
        pems.append(certificate.public_bytes(serialization.Encoding.PEM))
        if len(pems) == 1:
            pems.append(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                )
            )
    return b"".join(pems)


@pytest.fixture
def cfg(tmp_path) -> HTCondorPilotConfig:
    """The config, with its files in tmp_path."""
    code = tmp_path / "code" / REQUEST_ID
    code.mkdir(parents=True)
    (code / "generated.zip").write_bytes(b"zip")
    tls = tmp_path / "tls"
    tls.mkdir()
    for name in ("tls.crt", "tls.key", "ca.crt"):
        (tls / name).write_text(name.replace(".", "-").upper())
    (tmp_path / "x509up").write_bytes(_proxy(timedelta(hours=8), timedelta(days=9)))
    return dataclasses.replace(
        HTCondorPilotConfig.from_dict(FULL_CONFIG, ENV),
        generated_code_root=str(tmp_path / "code"),
        temporal_tls_dir=str(tls),
        x509_proxy_file=str(tmp_path / "x509up"),
    )


class FakeCondor:
    """A schedd's queue. `submit` can fail before or after the jobs are in it."""

    def __init__(self):
        self.jobs = []
        self.submits = []
        self.removed = []
        self.fail_spool = False
        self.queries = 0
        # StageInFinish shows up after this many more queries
        self.lag = 0

    async def submit(self, description, count):
        self.submits.append((description, count))
        job_dir = Path(description["initialdir"])
        self.files = {p.name: p.read_bytes() for p in job_dir.iterdir()}
        self.modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in job_dir.iterdir()}
        self.dir_mode = stat.S_IMODE(job_dir.stat().st_mode)
        for proc in range(count):
            self.jobs.append(
                {
                    "ClusterId": len(self.submits),
                    "ProcId": proc,
                    "JobStatus": 5 if self.fail_spool else 1,
                    "generation": description["+ServiceXGeneration"],
                    **({} if self.fail_spool else {"StageInFinish": 1766000000}),
                }
            )
        if self.fail_spool:
            raise CondorError("spool failed")
        return len(self.submits)

    async def query(self, constraint, attributes):
        self.queries += 1
        jobs = [j for j in self.jobs if j["JobStatus"] != 3]
        if "ServiceXGeneration" in constraint:
            generation = constraint.split("ServiceXGeneration == ")[1].split()[0]
            jobs = [j for j in jobs if j["generation"] == generation]
        if self.lag:
            self.lag -= 1
            jobs = [{k: v for k, v in j.items() if k != "StageInFinish"} for j in jobs]
        return [{a: j[a] for a in attributes if a in j} for j in jobs]

    async def remove(self, constraint):
        self.removed.append(constraint)
        before = len(self.jobs)
        if "StageInFinish =?= undefined" in constraint:
            self.jobs = [j for j in self.jobs if "StageInFinish" in j]
        else:
            self.jobs = []
        return before - len(self.jobs)


@pytest.fixture
def condor():
    return FakeCondor()


@pytest.fixture
def backend(cfg, condor):
    return HTCondorBackend(cfg, condor, settle_seconds=0)


def _bash(files: dict, name: str, tmp_path, *variables) -> list[str]:
    """What bash makes of the file's assignments."""
    path = tmp_path / name
    path.write_bytes(files[name])
    script = f'. "{path}"; ' + "; ".join(
        f"printf '%s\\n' \"${{{v}}}\"" for v in variables
    )
    out = subprocess.run(["bash", "-c", script], capture_output=True, check=True)
    return out.stdout.decode().splitlines()


# ----- config ---------------------------------------------------------------------


def test_config_from_file(tmp_path):
    path = tmp_path / "transformer.json"
    path.write_text(json.dumps(FULL_CONFIG))
    cfg = HTCondorPilotConfig.from_file(str(path), ENV)
    assert cfg.schedd == "schedd.example.org"
    assert cfg.cpus == "2"
    assert cfg.binds == ("/cvmfs:/cvmfs:ro",)
    assert cfg.log_level == "DEBUG"
    assert cfg.cache_vps is None  # no site
    assert cfg.max_lifetime_seconds is None  # 0 is no limit
    assert cfg.vector is None
    assert cfg.idle_timeout_seconds == 90
    assert cfg.object_store.secret_key == ENV["MINIO_SECRET_KEY"]
    assert ENV["MINIO_SECRET_KEY"] not in repr(cfg)


def test_vector_config():
    vector = {
        "image": "timberio/vector:0.48.0-alpine",
        "config_file": "/etc/servicex-orchestrator/vector.yaml",
        "log_level": "info",
        "threads": 3,
    }
    cfg = HTCondorPilotConfig.from_dict({**FULL_CONFIG, "vector": vector}, ENV)
    assert cfg.vector == CondorVectorConfig(**vector)
    vector.update(log_level=None, threads=None)
    cfg = HTCondorPilotConfig.from_dict({**FULL_CONFIG, "vector": vector}, ENV)
    assert (cfg.vector.log_level, cfg.vector.threads) == ("warn", 2)


def test_config_defaults():
    cfg = HTCondorPilotConfig.from_dict(
        {
            "temporal": {"address": "t:443", "namespace": "servicex"},
            "sidecar": {"image": "sidecar:1"},
            "cache_vps": {"site": "MWT2"},
            "pilot": {"max_lifetime_seconds": 7200},
            # Null in the values file means the default
            "htcondor": {
                "collector": "cm",
                "schedd": "s",
                "token_file": "/t",
                "memory": None,
                "binds": None,
            },
        },
        {},
    )
    assert cfg.image_source("sslhep/a:1") == "docker://sslhep/a:1"
    assert cfg.apptainer_options == ("--fakeroot", "--no-home")
    assert cfg.arch == "X86_64"
    assert cfg.memory == "4GB"
    assert cfg.binds == ()
    assert cfg.x509_proxy_file is None
    assert cfg.object_store is None
    assert cfg.cache_vps == VPSConfig(site="MWT2")
    assert cfg.max_lifetime_seconds == 7200


@pytest.mark.parametrize(
    "template, source",
    [
        ("/sif/{slug}.sif", "/sif/reg.io_a_b_1.2.sif"),
        ("/cvmfs/unpacked.cern.ch/{image}", "/cvmfs/unpacked.cern.ch/reg.io/a/b:1.2"),
    ],
)
def test_image_template(cfg, template, source):
    cfg = dataclasses.replace(cfg, image_template=template)
    assert cfg.image_source("reg.io/a/b:1.2") == source


def test_bad_config_is_refused(cfg):
    with pytest.raises(ValueError, match="image template"):
        dataclasses.replace(cfg, image_template="docker://always/the/same")
    with pytest.raises(ValueError, match="Requirements"):
        dataclasses.replace(cfg, submit={"Requirements": "true", "nice_user": "true"})


def test_build_backend(tmp_path):
    with pytest.raises(ValueError, match="TRANSFORMER_CONFIG_FILE"):
        build_backend(Settings.from_env({"WORKER_BACKEND": "htcondor"}))
    path = tmp_path / "transformer.json"
    path.write_text(json.dumps(FULL_CONFIG))
    backend = build_backend(
        Settings.from_env(
            {"WORKER_BACKEND": "htcondor", "TRANSFORMER_CONFIG_FILE": str(path)}
        )
    )
    assert isinstance(backend, HTCondorBackend)


# ----- the submit description -------------------------------------------------------


def test_submit_description(cfg):
    submit = build_submit(_spec(), 7, cfg, "/tmp/job", ["/code/g.zip", "job.conf"])
    assert submit["executable"] == "/tmp/job/condor_pilot.sh"
    assert submit["arguments"] == (f"transformer-{REQUEST_ID}-7-$(ClusterId)-$(ProcId)")
    assert submit["transfer_input_files"] == "/code/g.zip, job.conf"
    assert submit["transfer_output_files"] == '""'
    # Arch and OpSys always, or the bindings ask for the orchestrator's own
    assert submit["requirements"] == (
        '(TARGET.Arch == "X86_64") && (TARGET.OpSys == "LINUX") && '
        "(TARGET.HasCVMFS || TARGET.Fast)"
    )
    assert submit["request_cpus"] == "2"
    assert submit["request_memory"] == "6GB"
    assert submit["request_disk"] == "10GB"
    assert submit["job_max_vacate_time"] == "200"
    assert submit["accounting_group"] == "group_servicex"
    assert submit["on_exit_hold"] == "ExitCode =!= 0"
    assert submit["leave_in_queue"] == (
        "JobStatus == 4 && (time() - CompletionDate) < 60"
    )
    assert submit["+ServiceXRequestId"] == f'"{REQUEST_ID}"'
    assert submit["+ServiceXGeneration"] == "7"
    remove = submit["periodic_remove"]
    assert "ifThenElse(HoldReasonCode =?= 16, 900, 120)" in remove
    assert "JobStatus == 2 && (time() - EnteredCurrentStatus) > 3600" in remove
    assert "JobStatus == 1" not in remove  # no proxy


def test_idle_jobs_are_removed_before_their_proxy_expires(cfg):
    submit = build_submit(_spec(), 7, cfg, "/tmp/job", [], proxy_expires=1_000_000)
    assert "(JobStatus == 1 && time() > 996400)" in submit["periodic_remove"]


async def test_no_secrets_in_the_submit_description(backend, condor):
    await backend.launch_pilots(_spec(), 1, 1)
    [(description, _)] = condor.submits
    text = json.dumps(description)
    assert "environment" not in description
    for secret in SECRETS:
        assert secret not in text


def test_proxy_expiry_is_the_first_in_the_chain():
    expiry = proxy_expiry(_proxy(timedelta(hours=12), timedelta(hours=5)))
    assert expiry == pytest.approx(time.time() + 5 * 3600, abs=5)


def test_a_request_id_cannot_change_the_constraint():
    with pytest.raises(ValueError):
        request_constraint('x" || true || "')


# ----- the job's files --------------------------------------------------------------


async def test_job_files(backend, condor, tmp_path):
    await backend.launch_pilots(_spec(), 2, 1)
    [(description, count)] = condor.submits
    assert count == 2
    files = condor.files
    sent = description["transfer_input_files"].split(", ")
    assert sent[0] == f"{tmp_path}/code/{REQUEST_ID}/generated.zip"
    assert set(sent[1:]) == files.keys() - {"condor_pilot.sh"}
    assert set(sent[1:]) == {
        "x509up",
        "tls.crt",
        "tls.key",
        "ca.crt",
        "pilot.env",
        "science.env",
        "job.conf",
    }
    assert condor.dir_mode == 0o700
    assert condor.modes.pop("condor_pilot.sh") == 0o755
    assert set(condor.modes.values()) == {0o600}
    assert not Path(description["initialdir"]).exists()  # deleted afterwards

    assert _bash(
        files,
        "pilot.env",
        tmp_path,
        "MINIO_SECRET_KEY",
        "MINIO_URL",
        "MINIO_ENCRYPT",
        "TEMPORAL_ADDRESS",
        "TEMPORAL_TASK_QUEUE",
        "TEMPORAL_TLS_KEY",
        "TEMPORAL_TLS_CA",
        "WORKER_GRACEFUL_SHUTDOWN_SECONDS",
        "CACHE_PREFIX",
        "OUTPUT_DIR",
    ) == [
        ENV["MINIO_SECRET_KEY"],
        "minio.example.org",
        "True",
        "temporal.example.org:443",
        f"transform-{REQUEST_ID}",
        "/etc/temporal-tls/tls.key",
        "/etc/temporal-tls/ca.crt",
        "170",
        "xcache.example.org:1094",
        "",
    ]
    assert _bash(
        files,
        "job.conf",
        tmp_path,
        "SCIENCE_IMAGE",
        "SIDECAR_IMAGE",
        "SCIENCE_OPTIONS[1]",
        "SCIENCE_BINDS[0]",
        "TLS_FILES[2]",
        "SIDECAR_COMMAND[0]",
        "SHUTDOWN_GRACE",
        "RESULTS_DIR",
        "MAX_LIFETIME",
    ) == [
        "/images/sslhep_servicex_science_image_combined_root_5.7.4-6.38.04.sif",
        "/images/sslhep_servicex_sidecar_transformer_develop.sif",
        "--no-home",
        "/cvmfs:/cvmfs:ro",
        "ca.crt",
        "bash",
        "170",
        "",
        "",
    ]
    [command] = _bash(files, "job.conf", tmp_path, "SCIENCE_COMMAND")
    assert "proxy-exporter.sh" in command
    assert command.endswith("/servicex/output/sidecar.sock")


async def test_the_science_container_gets_no_credentials(backend, condor, tmp_path):
    await backend.launch_pilots(_spec(), 1, 1)
    science = condor.files["science.env"].decode()
    assert "MINIO" not in science
    assert "TEMPORAL" not in science
    assert _bash(
        condor.files, "science.env", tmp_path, "SCIENCE_LOG_CHUNKS", "LOG_LEVEL"
    ) == ["0", "DEBUG"]


async def test_without_vector_the_job_has_nothing_of_it(backend, condor):
    await backend.launch_pilots(_spec(), 1, 1)
    for name in condor.files.keys() - {"condor_pilot.sh"}:
        assert b"VECTOR" not in condor.files[name], name
        assert "vector" not in name


async def test_vector_in_the_job(cfg, condor, tmp_path):
    config = tmp_path / "vector.yaml"
    config.write_text("sinks: {}")
    vector = CondorVectorConfig("timberio/vector:1", str(config), "info", 3)
    backend = HTCondorBackend(
        dataclasses.replace(cfg, vector=vector), condor, settle_seconds=0
    )
    await backend.launch_pilots(_spec(), 1, 1)
    files = condor.files
    [(description, _)] = condor.submits
    sent = description["transfer_input_files"].split(", ")
    assert {"vector.yaml", "vector.env"} <= set(sent)
    assert files["vector.yaml"] == b"sinks: {}"
    # All of it: no credentials
    assert files["vector.env"].decode() == f"REQUEST_ID={REQUEST_ID}\nVECTOR_LOG=info\n"

    socket = "/run/servicex-vector/vector.sock"
    assert _bash(
        files,
        "pilot.env",
        tmp_path,
        "VECTOR_SOCKET",
        "SCIENCE_LOG_CHUNKS",
        "WORKER_GRACEFUL_SHUTDOWN_SECONDS",
    ) == [socket, "", "160"]
    science = files["science.env"].decode()
    assert "VECTOR" not in science and "SCIENCE_LOG_CHUNKS" not in science
    assert _bash(
        files,
        "job.conf",
        tmp_path,
        "VECTOR_IMAGE",
        "VECTOR_COMMAND[*]",
        "SHUTDOWN_GRACE",
    ) == [
        "/images/timberio_vector_1.sif",
        "vector --config /etc/vector/vector.yaml --threads 3 "
        "--graceful-shutdown-limit-secs 5",
        "160",
    ]


def test_vector_has_time_to_read_the_last_lines():
    # It tries a quiet file every 10 s, and sleeps up to 2.048 s between two rounds
    assert htcondor.VECTOR_DRAIN_SECONDS > 10 + 2.048
    # condor_pilot.sh gives up on a stuck sidecar after 15 s, and on a stuck science
    # container after 9 s. Either leaves Vector all its time, and both leave some.
    left = htcondor.VECTOR_STOP_BY_SECONDS - 15
    assert left >= htcondor.VECTOR_DRAIN_SECONDS
    assert left - 9 > 5


def test_the_shutdown_margin_covers_stopping_vector():
    slowest = htcondor.VECTOR_STOP_BY_SECONDS + htcondor.VECTOR_KILL_SECONDS
    assert slowest < htcondor.VECTOR_SHUTDOWN_MARGIN_SECONDS == 40
    assert htcondor.SHUTDOWN_MARGIN_SECONDS == 30  # shared with Kubernetes


def test_results_directory(cfg, tmp_path):
    spec = _spec(result_destination="volume")
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    with pytest.raises(ValueError, match="resultsDir"):
        write_job_files(job_dir, spec, cfg)

    cfg = dataclasses.replace(cfg, results_dir="/home/me/results")
    write_job_files(job_dir, spec, cfg)
    files = {p.name: p.read_bytes() for p in job_dir.iterdir()}
    # Each request in a directory of its own
    assert _bash(files, "pilot.env", tmp_path, "OUTPUT_DIR", "MINIO_URL") == [
        f"/posix_volume/{REQUEST_ID}",
        "",
    ]
    assert _bash(files, "job.conf", tmp_path, "RESULTS_DIR") == ["/home/me/results"]


async def test_an_expiring_proxy_is_not_launched(backend, condor, cfg):
    Path(cfg.x509_proxy_file).write_bytes(_proxy(timedelta(minutes=50)))
    with pytest.raises(CondorError, match="less than 60 minutes left"):
        await backend.launch_pilots(_spec(), 1, 1)
    assert condor.submits == []


# ----- launching --------------------------------------------------------------------


async def test_retry_after_a_full_launch_adds_nothing(backend, condor):
    await backend.launch_pilots(_spec(), 3, 4)
    await backend.launch_pilots(_spec(), 3, 4)
    assert [count for _, count in condor.submits] == [3]
    # The next generation is another launch
    await backend.launch_pilots(_spec(), 1, 5)
    assert [count for _, count in condor.submits] == [3, 1]


async def test_retry_after_a_failed_spool_starts_over(backend, condor):
    condor.fail_spool = True
    with pytest.raises(CondorError):
        await backend.launch_pilots(_spec(), 3, 4)
    condor.fail_spool = False
    await backend.launch_pilots(_spec(), 3, 4)
    [removed] = condor.removed
    assert "StageInFinish =?= undefined" in removed
    assert "ServiceXGeneration == 4" in removed
    assert len(condor.jobs) == 3
    assert all("StageInFinish" in job for job in condor.jobs)


async def test_retry_after_a_partial_launch_submits_the_rest(backend, condor):
    await backend.launch_pilots(_spec(), 3, 4)
    for job in condor.jobs[1:]:
        del job["StageInFinish"]
    await backend.launch_pilots(_spec(), 3, 4)
    assert [count for _, count in condor.submits] == [3, 2]
    assert len(condor.jobs) == 3


async def test_a_finished_spool_may_show_up_late(cfg, condor):
    backend = HTCondorBackend(cfg, condor, settle_seconds=30)
    await backend.launch_pilots(_spec(), 2, 4)
    condor.lag = 1
    await backend.launch_pilots(_spec(), 2, 4)
    assert len(condor.submits) == 1
    assert condor.removed == []


async def test_a_launch_that_overruns_is_given_up(backend, condor, monkeypatch):
    monkeypatch.setattr(htcondor, "LAUNCH_DEADLINE_SECONDS", 0.05)
    backend.settle_seconds = 30
    condor.fail_spool = True
    with pytest.raises(CondorError):
        await backend.launch_pilots(_spec(), 1, 1)
    with pytest.raises(TimeoutError):
        await backend.launch_pilots(_spec(), 1, 1)


# ----- the other methods ------------------------------------------------------------


@pytest.mark.parametrize(
    "status, live",
    [(1, 1), (2, 1), (3, 0), (4, 0), (5, 1), (6, 1), (7, 1)],
)
async def test_live_pilots_by_job_status(backend, condor, status, live):
    async def query(constraint, attributes):
        assert constraint == f'ServiceXRequestId == "{REQUEST_ID}"'
        return [{"JobStatus": status}]

    condor.query = query
    assert await backend.count_live_pilots(REQUEST_ID) == live


async def test_delete_with_nothing_there_and_cleanup(backend, condor, cfg):
    await backend.delete_pool(REQUEST_ID)
    assert condor.removed == [f'ServiceXRequestId == "{REQUEST_ID}"']
    code = Path(cfg.generated_code_root, REQUEST_ID)
    await backend.cleanup_request(REQUEST_ID)
    assert not code.exists()
    await backend.cleanup_request(REQUEST_ID)
    assert len(condor.removed) == 3


async def test_a_last_look_logs_where_the_pilots_of_a_short_request_ran(
    backend, condor, caplog
):
    caplog.set_level(logging.INFO)
    await backend.launch_pilots(_spec(), 1, 1)
    condor.jobs[0].update(JobStatus=2, RemoteHost="slot1@worker7")
    await backend.delete_pool(REQUEST_ID)
    [record] = [r for r in caplog.records if "is running on" in r.getMessage()]
    assert record.getMessage() == "Pilot 1.0 is running on worker7"
    assert record.request_id == REQUEST_ID
    # A count that was already under way
    caplog.clear()
    await backend.count_live_pilots(REQUEST_ID)
    assert not caplog.records


@pytest.mark.parametrize("problem", ["fails", "hangs"])
async def test_the_pilots_are_removed_even_without_a_last_look(
    backend, condor, monkeypatch, problem
):
    monkeypatch.setattr(htcondor, "LAST_LOOK_SECONDS", 0.05)

    async def query(constraint, attributes):
        if problem == "hangs":
            await asyncio.sleep(60)
        raise CondorError("no answer")

    condor.query = query
    await backend.delete_pool(REQUEST_ID)
    assert len(condor.removed) == 1


async def test_logs_directory(cfg, tmp_path):
    spec = _spec()
    for logs_dir, expected in (
        (None, ""),
        ("/home/me/logs", f"/home/me/logs/{REQUEST_ID}"),
    ):
        job_dir = tmp_path / f"job{bool(logs_dir)}"
        job_dir.mkdir()
        write_job_files(job_dir, spec, dataclasses.replace(cfg, logs_dir=logs_dir))
        files = {"job.conf": (job_dir / "job.conf").read_bytes()}
        assert _bash(files, "job.conf", tmp_path, "LOGS_DIR") == [expected]


async def test_check_access_uses_a_call_that_needs_write(backend, condor):
    async def refuse(constraint):
        assert constraint == 'ServiceXRequestId == "startup-check"'
        raise CondorError("denied")

    condor.remove = refuse
    with pytest.raises(CondorError):
        await backend.check_access()
    assert condor.queries == 0


def test_the_deadlines_fit_in_the_activity_timeouts():
    """An attempt is over, its client process killed, before Temporal starts the next."""
    launch = common.LAUNCH_TIMEOUT.total_seconds()
    assert SUBMIT_TIMEOUT_SECONDS < htcondor.LAUNCH_DEADLINE_SECONDS < launch
    delete_pool = htcondor.LAST_LOOK_SECONDS + CALL_TIMEOUT_SECONDS
    assert delete_pool < common.ORCHESTRATOR_TIMEOUT.total_seconds()
