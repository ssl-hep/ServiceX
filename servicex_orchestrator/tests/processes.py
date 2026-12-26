"""The programs that the e2e tests run next to the orchestrator's worker."""

import contextlib
import os
import pathlib
import platform
import socket
import subprocess
import sys
import time


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_port(port: int, process: subprocess.Popen, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{process.args} exited with {process.returncode}")
        with contextlib.suppress(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        time.sleep(0.5)
    raise TimeoutError(f"nothing listening on {port}")


def native(args: list[str]) -> list[str]:
    """On an Apple Silicon Mac, a Python running under Rosetta starts its children as
    x86_64 too, which breaks another venv built for arm64. Run them natively."""
    if sys.platform == "darwin" and platform.machine() == "x86_64":
        translated = subprocess.run(
            ["sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True
        ).stdout.strip()
        if translated == "1":
            return ["arch", "-arm64", *args]
    return args


def wait_for_log(log: pathlib.Path, text: str, process, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.exists() and text in log.read_text():
            return
        if process.poll() is not None:
            raise RuntimeError(f"{process.args} exited:\n{log.read_text()}")
        time.sleep(0.5)
    raise TimeoutError(f"no {text!r} in {log}:\n{log.read_text()}")


@contextlib.contextmanager
def process(args, cwd, env, log: pathlib.Path):
    with open(log, "w") as out:
        # With ours in VIRTUAL_ENV, `poetry run` could pick it over the program's own
        inherited = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
        running = subprocess.Popen(
            args, cwd=cwd, env={**inherited, **env}, stdout=out, stderr=out
        )
        try:
            yield running
        finally:
            running.terminate()
            try:
                running.wait(timeout=20)
            except subprocess.TimeoutExpired:
                running.kill()


@contextlib.contextmanager
def servicex_app(app_dir: str, database_url: str, state_dir: pathlib.Path, **config):
    """The real app in Temporal mode. Yields its address."""
    port = free_port()
    # The environment can only override what the config file already has
    settings = {"ORCHESTRATOR": "temporal", **config}
    config_file = state_dir / "app.config"
    config_file.write_text(
        pathlib.Path(app_dir, "servicex_app_test/test.config").read_text()
        + "".join(f"\n{name} = {value!r}" for name, value in settings.items())
    )
    env = {
        "APP_CONFIG_FILE": str(config_file),
        "SQLALCHEMY_DATABASE_URI": database_url,
        "ALLOWED_IMAGE_PREFIXES": '["sslhep/"]',
        "FLASK_APP": "servicex_app/app.py",
    }
    args = ["poetry", "run", "flask", "run", "--port", str(port), "--no-reload"]
    with process(args, app_dir, env, state_dir / "app.log") as app:
        wait_for_port(port, app)
        yield f"http://127.0.0.1:{port}"
