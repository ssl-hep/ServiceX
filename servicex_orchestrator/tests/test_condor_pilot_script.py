"""condor_pilot.sh with a stand-in for Apptainer that plays both containers."""

import json
import os
import signal
import subprocess
import time
import zipfile

import pytest

from servicex_orchestrator.backends.htcondor import WRAPPER, _assignments

# Writes its arguments to a file, then acts as the container it was asked for
APPTAINER = r"""#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
args = sys.argv[1:]
here = os.environ["_CONDOR_SCRATCH_DIR"]
image = next(a for a in args if a.endswith(".sif"))
name = "unzip" if "zipfile" in args else os.path.basename(image)[:-4]
if args[0] == "pull":
    open(image, "w").close()
    name = "pull-" + name
with open(os.path.join(here, "calls-" + name), "w") as f:
    json.dump(args, f)
if args[0] == "pull":
    sys.exit(0)
if name == "unzip":
    sys.exit(subprocess.call([sys.executable, *args[args.index("python") + 1:]]))
behavior = json.load(open(os.path.join(here, "behavior"))).get(name, "")
if name == "sidecar" and behavior != "dies":
    os.makedirs("shared/scripts", exist_ok=True)
    for script in ("watch.sh", "proxy-exporter.sh"):
        open("shared/scripts/" + script, "w").write("#")
def term(*_):
    open(os.path.join(here, "term-" + name), "w").write(str(time.time()))
    if behavior == "waits for science":
        while not os.path.exists("term-science"):
            time.sleep(0.05)
    sys.exit(0)
signal.signal(signal.SIGTERM, term)
if behavior == "dies":
    sys.exit(3)
if behavior == "ends":
    time.sleep(1)
    open("sidecar-done", "w").close()
    sys.exit(0)
if behavior == "pilot fails":
    sys.exit(1)
while not os.path.exists("sidecar-done"):
    time.sleep(0.05)
"""

CONF = {
    "SIDECAR_IMAGE": "docker://sslhep/sidecar:1",
    "SIDECAR_COMMAND": ("python", "pilot.py"),
    "SCIENCE_IMAGE": "docker://sslhep/science:1",
    "SCIENCE_COMMAND": "run $it 'now'",
    "SCIENCE_HOME": "/root",
    "SCIENCE_WORKDIR": "/servicex",
    "SCIENCE_OPTIONS": ("--fakeroot", "--no-home"),
    "SCIENCE_BINDS": ("/cvmfs:/cvmfs:ro",),
    "SHARED_MOUNT": "/servicex/output",
    "RESULTS_DIR": None,
    "LOGS_DIR": None,
    "TLS_FILES": ("tls.crt", "tls.key"),
    "MAX_LIFETIME": None,
    "PROXY_EXPIRES": None,
    "PROXY_MARGIN": 3600,
    "SHUTDOWN_GRACE": 0,
}


@pytest.fixture
def job(tmp_path):
    """Start the wrapper in a sandbox: job(conf changes, sidecar=..., science=...)"""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "apptainer").write_text(APPTAINER)
    (bin_dir / "apptainer").chmod(0o755)
    with zipfile.ZipFile(scratch / "generated.zip", "w") as z:
        z.writestr("transform_single_file.py", "code")
    for name in ("pilot.env", "science.env"):
        (scratch / name).write_text("LOG_LEVEL=INFO\n")
    processes = []

    def start(conf=None, **behavior):
        (scratch / "job.conf").write_text(_assignments({**CONF, **(conf or {})}))
        (scratch / "behavior").write_text(json.dumps(behavior))
        process = subprocess.Popen(
            ["bash", str(WRAPPER), "pilot-1"],
            env={
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "_CONDOR_SCRATCH_DIR": str(scratch),
            },
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        processes.append(process)
        return process

    start.scratch = scratch
    yield start
    for process in processes:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def _calls(job, name) -> list[str]:
    return json.loads((job.scratch / f"calls-{name}").read_text())


def _wait_for(path, timeout=15):
    give_up = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < give_up, f"no {path.name}"
        time.sleep(0.05)


def test_a_pilot_that_goes_idle(job):
    process = job(sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    assert "images ready after" in log
    assert _calls(job, "pull-sidecar")[-1] == "docker://sslhep/sidecar:1"
    assert (job.scratch / "generated" / "transform_single_file.py").exists()

    sidecar, science = _calls(job, "sidecar"), _calls(job, "science")
    assert sidecar[-2:] == ["python", "pilot.py"]
    assert "--fakeroot" not in sidecar
    assert "pilot.env" in sidecar
    # Or Apptainer expands a $ in the credentials
    assert "--no-eval" in sidecar and "--no-eval" in science
    assert f"{job.scratch}/tls.key:/etc/temporal-tls/tls.key:ro" in sidecar
    assert science[-5:] == ["HOME=/root", "bash", "--login", "-c", "run $it 'now'"]
    assert {"--fakeroot", "--no-home", "/cvmfs:/cvmfs:ro"} <= set(science)
    assert f"{job.scratch}/shared:/servicex/output" in science
    # The science container runs the user's code
    assert not [a for a in science if "pilot.env" in a or "tls" in a]
    assert "POD_NAME=pilot-1" in (job.scratch / "science.env").read_text()
    assert "MAX_LIFETIME" not in (job.scratch / "pilot.env").read_text()


def test_image_files_are_not_pulled(job, tmp_path):
    images = {}
    for name in ("sidecar", "science"):
        (tmp_path / f"{name}.sif").touch()
        images[f"{name.upper()}_IMAGE"] = str(tmp_path / f"{name}.sif")
    process = job(images, sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    assert not (job.scratch / "calls-pull-sidecar").exists()
    assert str(tmp_path / "science.sif") in _calls(job, "science")


def test_a_missing_image_fails_the_job(job):
    process = job({"SCIENCE_IMAGE": "/images/none.sif"})
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 1
    assert "no image at /images/none.sif" in log


def test_results_directory_and_proxy(job, tmp_path):
    (job.scratch / "x509up").write_text("proxy")
    results = tmp_path / "home" / "results"
    process = job({"RESULTS_DIR": str(results)}, sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    assert results.is_dir()
    assert f"{results}:/posix_volume" in _calls(job, "sidecar")
    science = _calls(job, "science")
    assert f"{job.scratch}/x509up:/etc/grid-security-ro/x509up:ro" in science
    assert f"{results}:/posix_volume" not in science


def test_a_copy_of_the_log_is_complete(job, tmp_path):
    logs = tmp_path / "home" / "logs" / "request-1"
    process = job({"LOGS_DIR": str(logs)}, sidecar="pilot fails")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 1  # not tee's
    copy = (logs / "pilot-1.log").read_text()
    assert copy == log
    assert "pilot-1 on " in copy
    assert copy.splitlines()[-1].endswith("exited with 1 before it was ready") or (
        copy.splitlines()[-1].endswith("the sidecar exited with 1")
    )


def test_a_copy_of_the_log_has_the_end_of_a_removed_pilot(job, tmp_path):
    process = job({"LOGS_DIR": str(tmp_path / "logs")})
    _wait_for(job.scratch / "calls-science")
    time.sleep(0.5)
    os.killpg(process.pid, signal.SIGTERM)  # tee gets it too
    log, _ = process.communicate(timeout=20)
    copy = (tmp_path / "logs" / "pilot-1.log").read_text()
    assert copy == log
    assert "told to stop" in copy
    assert "the sidecar exited with" in copy.splitlines()[-1]


def test_a_logs_directory_that_cannot_be_written_is_not_fatal(job, tmp_path):
    (tmp_path / "file").touch()
    process = job({"LOGS_DIR": str(tmp_path / "file" / "logs")}, sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    assert "can't write a copy of this log" in log


@pytest.mark.parametrize(
    "max_lifetime, proxy_left, expected",
    [(None, 7600, 4000), (100, 7600, 100), (9999, 7600, 4000), (100, None, 100)],
)
def test_lifetime_is_the_shorter_of_the_limit_and_the_proxy(
    job, max_lifetime, proxy_left, expected
):
    conf = {
        "MAX_LIFETIME": max_lifetime,
        "PROXY_EXPIRES": proxy_left and int(time.time()) + proxy_left,
    }
    process = job(conf, sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    last = (job.scratch / "pilot.env").read_text().splitlines()[-1]
    name, _, seconds = last.partition("=")
    assert name == "WORKER_MAX_LIFETIME_SECONDS"
    assert int(seconds) == pytest.approx(expected, abs=20)


def test_a_nearly_expired_proxy_exits_cleanly(job):
    process = job({"PROXY_EXPIRES": int(time.time()) + 3000})
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0
    assert "about to expire" in log
    assert not (job.scratch / "calls-pull-sidecar").exists()


def test_a_failed_pilot_fails_the_job(job):
    process = job(sidecar="pilot fails")
    process.communicate(timeout=20)
    assert process.returncode == 1


def test_a_sidecar_that_dies_at_once_fails_the_job(job):
    process = job(sidecar="dies")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 3
    assert "before it was ready" in log


def test_sigterm_reaches_the_sidecar_then_the_science_container(job):
    # The pilot can't exit while the science container is still busy with its file
    process = job(sidecar="waits for science")
    _wait_for(job.scratch / "calls-science")
    time.sleep(0.5)
    process.send_signal(signal.SIGTERM)
    log, _ = process.communicate(timeout=20)
    assert "told to stop" in log
    sidecar = float((job.scratch / "term-sidecar").read_text())
    science = float((job.scratch / "term-science").read_text())
    # SHUTDOWN_GRACE is 0 here, and the science container gets 5 s more
    assert 3 < science - sidecar < 9
