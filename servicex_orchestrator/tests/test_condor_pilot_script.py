"""condor_pilot.sh with a stand-in for Apptainer that plays the containers."""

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
import atexit, json, os, signal, socket, subprocess, sys, time
args = sys.argv[1:]
here = os.environ["_CONDOR_SCRATCH_DIR"]
image = next(a for a in args if a.endswith(".sif"))
name = "unzip" if "zipfile" in args else os.path.basename(image)[:-4]
if args[0] == "pull":
    open(image, "w").close()
    name = "pull-" + name
with open(os.path.join(here, "calls-" + name), "w") as f:
    json.dump(args, f)
if name == "unzip":
    sys.exit(subprocess.call([sys.executable, *args[args.index("python") + 1:]]))
behavior = json.load(open(os.path.join(here, "behavior"))).get(name, "")
if args[0] == "pull":
    if behavior == "hangs":
        time.sleep(60)
    sys.exit(1 if behavior == "fails" else 0)
if name == "vector":
    SOCKET = "vector/run/vector.sock"
    def term(*_):
        if behavior == "ignores SIGTERM":
            return
        open("term-vector", "w").write(str(time.time()))
        open("vector-saw", "w").write(open("vector/log/condor_pilot.log").read())
        sys.exit(0)
    signal.signal(signal.SIGTERM, term)
    if behavior == "dies":
        sys.exit(0)
    if behavior != "no socket":
        # Fails if the file is there, as Vector does
        socket.socket(socket.AF_UNIX).bind(SOCKET)
    if behavior == "dies later":
        while not os.path.exists("calls-science"):
            time.sleep(0.05)
        time.sleep(0.5)
        sys.exit(0)
    while True:
        time.sleep(0.05)
# What this container could find of Vector's when it started
if os.path.isdir("vector"):
    with open("found-by-" + name, "w") as f:
        found = [os.path.exists("vector/run/vector.sock"), os.listdir("vector/tls")]
        json.dump(found, f)
atexit.register(lambda: open(os.path.join(here, "end-" + name), "w").write(str(time.time())))
if name == "sidecar" and behavior not in ("dies", "is never ready"):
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
if behavior in ("ends", "ends late"):
    time.sleep(1 if behavior == "ends" else 4)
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
# With Vector, and time limits that suit a test
VECTOR = {
    "VECTOR_IMAGE": "docker://timberio/vector:1",
    "VECTOR_COMMAND": ("vector", "--config", "/etc/vector/vector.yaml"),
    "VECTOR_PULL_SECONDS": 2,
    "VECTOR_START_SECONDS": 2,
    "VECTOR_DRAIN_SECONDS": 1,
    "VECTOR_STOP_BY": 31,
    "VECTOR_KILL_SECONDS": 1,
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
    for name in ("pilot.env", "science.env", "vector.env"):
        (scratch / name).write_text("LOG_LEVEL=INFO\n")
    for name in CONF["TLS_FILES"]:
        (scratch / name).write_text("PEM")
    processes = []

    def start(conf=None, **behavior):
        (scratch / "job.conf").write_text(_assignments({**CONF, **(conf or {})}))
        behavior = {name.replace("_", "-"): how for name, how in behavior.items()}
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


# ----- Vector -----------------------------------------------------------------------


def _binds(job, name) -> set[str]:
    args = _calls(job, name)
    binds = [args[i + 1] for i, arg in enumerate(args) if arg == "--bind"]
    return {bind.replace(f"{job.scratch}/", "") for bind in binds}


def _time(job, name) -> float:
    return float((job.scratch / name).read_text())


def _last_line_vector_saw(job) -> str:
    return (job.scratch / "vector-saw").read_text().splitlines()[-1]


def test_without_vector_there_is_no_trace_of_it(job):
    process = job(sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0
    assert "Vector" not in log
    assert not (job.scratch / "vector").exists()
    assert not [bind for bind in _binds(job, "sidecar") if "vector" in bind]


def test_vector_gets_less_time_when_htcondor_is_about_to_kill_the_job(job):
    process = job({**VECTOR, "VECTOR_DRAIN_SECONDS": 12, "VECTOR_STOP_BY": 2})
    _wait_for(job.scratch / "calls-science")
    time.sleep(0.5)
    told_to_stop = time.time()
    process.send_signal(signal.SIGTERM)
    log, _ = process.communicate(timeout=30)
    assert process.returncode == 0, log
    # SHUTDOWN_GRACE is 0 here
    assert 1 < _time(job, "term-vector") - told_to_stop < 10
    assert _last_line_vector_saw(job).endswith(" INFO the sidecar exited with 0")


def test_vector_starts_first_and_stops_last(job):
    process = job(VECTOR, sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    calls = ("pull-vector", "vector", "pull-sidecar", "sidecar", "science")
    times = [(job.scratch / f"calls-{name}").stat().st_mtime for name in calls]
    assert times == sorted(times)
    stopped = _time(job, "term-vector")
    assert stopped - _time(job, "end-sidecar") >= VECTOR["VECTOR_DRAIN_SECONDS"]
    assert stopped > _time(job, "end-science")

    # Its copy of the log is the wrapper's lines, all of them, with a level
    seen = (job.scratch / "vector-saw").read_text().splitlines()
    assert "INFO pilot-1 on " in seen[0]
    assert seen[-1].endswith(" INFO the sidecar exited with 0")
    lines = [line for line in log.splitlines() if line.startswith("[condor_pilot ")]
    assert len(seen) == len(lines)


def test_what_each_container_gets_of_vector(job):
    (job.scratch / "x509up").write_text("proxy")
    process = job(VECTOR, sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    vector = _calls(job, "vector")
    assert vector[-3:] == ["vector", "--config", "/etc/vector/vector.yaml"]
    assert vector[vector.index("--env-file") + 1] == "vector.env"
    assert "--containall" in vector
    assert "POD_NAME=pilot-1" in (job.scratch / "vector.env").read_text()
    # Neither the grid proxy nor pilot.env, which has the credentials
    assert _binds(job, "vector") == {
        "vector.yaml:/etc/vector/vector.yaml:ro",
        "vector/tls:/etc/temporal-tls:ro",
        "vector/log:/var/log/servicex:ro",
        "vector/run:/run/servicex-vector",
        "vector/data:/vector-data-dir",
        "shared:/servicex/output",
    }
    sidecar = [bind for bind in _binds(job, "sidecar") if "vector" in bind]
    assert sidecar == ["vector/run:/run/servicex-vector"]
    assert _binds(job, "science") == {
        "shared:/servicex/output",
        "tmp-science:/tmp",
        "generated:/generated:ro",
        "x509up:/etc/grid-security-ro/x509up:ro",
        "/cvmfs:/cvmfs:ro",
    }
    # The user's code can link to what Vector sees, so the key must be gone by then
    for name in ("sidecar", "science"):
        found = json.loads((job.scratch / f"found-by-{name}").read_text())
        assert found == [True, []], name
    # The sidecar's own is still there
    assert (job.scratch / "tls.key").exists()


def test_an_old_socket_file_is_deleted(job):
    (job.scratch / "vector" / "run").mkdir(parents=True)
    (job.scratch / "vector" / "run" / "vector.sock").touch()
    process = job(VECTOR, sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    assert "Vector ended" not in log
    assert (job.scratch / "term-vector").exists()


@pytest.mark.parametrize(
    "vector, says, sidecar, code",
    [
        ({"pull_vector": "fails"}, "going on without Vector", "dies", 3),
        ({"pull_vector": "hangs"}, "giving up after 2s", "pilot fails", 1),
        ({"vector": "no socket"}, "no socket after 2s", "dies", 3),
        ({"vector": "dies"}, "Vector ended with 0", "ends", 0),
        ({"vector": "dies later"}, "Vector ended with 0", "ends late", 0),
        ({"vector": "ignores SIGTERM"}, "the sidecar exited with", "pilot fails", 1),
    ],
)
def test_vector_never_changes_what_becomes_of_the_pilot(
    job, vector, says, sidecar, code
):
    process = job(VECTOR, sidecar=sidecar, **vector)
    log, _ = process.communicate(timeout=30)
    assert process.returncode == code, log
    assert says in log
    assert (job.scratch / "calls-sidecar").exists()
    # Also when Vector never got as far as reading it
    assert not (job.scratch / "vector" / "tls" / "tls.key").exists()


def test_a_missing_vector_image_is_not_fatal(job):
    process = job({**VECTOR, "VECTOR_IMAGE": "/images/none.sif"}, sidecar="ends")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    assert "no image at /images/none.sif" in log


@pytest.mark.parametrize(
    "conf, behavior, code, last_line",
    [
        ({}, {"pull_sidecar": "fails"}, 1, "ERROR could not pull docker://sslhep/s"),
        ({}, {"pull_science": "fails"}, 1, "ERROR could not pull docker://sslhep/s"),
        ({"SCIENCE_IMAGE": "/none.sif"}, {}, 1, "ERROR no image at /none.sif"),
        ({"PROXY_EXPIRES": 1}, {}, 0, "INFO the grid proxy is about to expire"),
        ({"bad zip": True}, {}, 1, "ERROR could not unzip the code"),
        ({"RESULTS_DIR": "/dev/null/x"}, {}, 1, "ERROR can't write to /dev/null/x"),
        ({}, {"sidecar": "dies"}, 3, "ERROR the sidecar exited with 3 before"),
        ({}, {"sidecar": "pilot fails"}, 1, "ERROR the sidecar exited with 1"),
    ],
)
def test_every_way_out_sends_its_last_line(job, conf, behavior, code, last_line):
    if conf.pop("bad zip", None):
        (job.scratch / "generated.zip").write_text("not a zip")
    process = job({**VECTOR, **conf}, **behavior)
    log, _ = process.communicate(timeout=20)
    assert process.returncode == code, log
    assert last_line in _last_line_vector_saw(job)


@pytest.mark.parametrize(
    "stage, behavior",
    [
        ("calls-pull-vector", {"pull_vector": "hangs"}),
        ("calls-pull-sidecar", {"pull_sidecar": "hangs"}),
        ("calls-pull-science", {"pull_science": "hangs"}),
        ("generated/transform_single_file.py", {"vector": "no socket"}),
        ("calls-sidecar", {"sidecar": "is never ready"}),
        ("calls-science", {}),
    ],
)
def test_sigterm_at_each_stage(job, stage, behavior):
    slow = {"VECTOR_PULL_SECONDS": 60, "VECTOR_START_SECONDS": 60}
    process = job({**VECTOR, **slow}, **behavior)
    _wait_for(job.scratch / stage)
    time.sleep(0.5)
    process.send_signal(signal.SIGTERM)
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 0, log
    assert "told to stop" in log
    if stage == "calls-pull-vector":
        assert not (job.scratch / "calls-vector").exists()
        return
    seen = (job.scratch / "vector-saw").read_text()
    assert " INFO told to stop" in seen
    last = "exited with 0" if stage.startswith("calls-s") else "stopped before"
    assert last in seen.splitlines()[-1]


def _chunks(job) -> list[str]:
    return sorted(p.name for p in (job.scratch / "shared" / "r1").iterdir())


@pytest.mark.parametrize("vector", ["dies later", ""])
def test_science_log_chunks_that_vector_does_not_delete(job, tmp_path, vector):
    chunks = [f"science.{n}.log" for n in (100, 200, 300)]
    for directory in (job.scratch / "shared" / "r1", tmp_path / "elsewhere"):
        directory.mkdir(parents=True)
        for name in (*chunks, "abc.log"):
            (directory / name).touch()
    # The user's code could make this one
    (job.scratch / "shared" / "a").symlink_to(tmp_path / "elsewhere")
    process = job(VECTOR, vector=vector)
    _wait_for(job.scratch / "calls-science")
    time.sleep(3)
    left = _chunks(job)
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=20)
    assert left == ["abc.log", *(chunks if vector == "" else chunks[-1:])]
    assert len(list((tmp_path / "elsewhere").iterdir())) == 4


def test_the_log_copy_has_the_end_of_vectors_output(job, tmp_path):
    process = job({**VECTOR, "LOGS_DIR": str(tmp_path / "logs")}, sidecar="dies")
    log, _ = process.communicate(timeout=20)
    assert process.returncode == 3  # neither tee's nor Vector's
    assert (tmp_path / "logs" / "pilot-1.log").read_text() == log
    assert (job.scratch / "term-vector").exists()
