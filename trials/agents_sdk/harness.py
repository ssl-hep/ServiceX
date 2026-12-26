"""What check.py and the evaluation share: starting the worker, Temporal's callers and the
stubs, and reading traces back from MLflow."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

from trial.contract import ORCHESTRATOR_QUEUE, TurnInput, TurnResult
from trial.orchestrator import ParentWorkflow


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Processes:
    def __init__(self, out: Path) -> None:
        self.out = out  # where the logs go
        self.running: list[subprocess.Popen] = []

    def start(
        self, name: str, command: list[str], env: dict[str, str]
    ) -> subprocess.Popen:
        log = open(self.out / f"{name}.log", "a")
        process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
        self.running.append(process)
        return process

    def stop(self, process: subprocess.Popen, sig=signal.SIGTERM) -> None:
        process.send_signal(sig)
        try:
            process.wait(30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def stop_all(self) -> None:
        for process in reversed(self.running):
            if process.poll() is None:
                self.stop(process)


async def wait_for_port(port: int, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        await asyncio.sleep(0.2)
    raise TimeoutError(f"nothing answered on port {port}")


class Agent:
    """One agent worker with its own queue, so checks can run side by side."""

    def __init__(
        self,
        processes: Processes,
        client,
        env: dict[str, str],
        name: str,
        **changes: str | None,
    ) -> None:
        self.processes, self.client, self.queue = (
            processes,
            client,
            f"servicex-agent-{name}",
        )
        self.name = name
        self.env = {
            k: v
            for k, v in {
                **env,
                **changes,
                "TRIAL_SKIP_ENV_FILE": "1",
                "TRIAL_QUEUE": self.queue,
                "TRIAL_CONNECTION_LOG": str(processes.out / f"connections-{name}.log"),
            }.items()
            if v is not None
        }
        self.start_worker()

    def start_worker(self) -> None:
        command = [sys.executable, "-m", "trial.worker"]
        self.worker = self.processes.start(f"worker-{self.name}", command, self.env)

    async def start(self, message: str, **turn):
        turn = TurnInput(
            **{"request_id": str(uuid.uuid4()), "turn": 0, "message": message, **turn}
        )
        return await self.client.start_workflow(
            ParentWorkflow.run,
            args=[turn, self.queue],
            id=f"parent-{turn.request_id}-{turn.turn}",
            task_queue=ORCHESTRATOR_QUEUE,
        )

    async def ask(self, message: str, seconds: float = 240, **turn) -> TurnResult:
        return await asyncio.wait_for(
            (await self.start(message, **turn)).result(), seconds
        )


async def find_trace(env: dict[str, str], trace_id: str, seconds: float = 20):
    """The trace from MLflow, once its root span has arrived."""
    os.environ.update({k: v for k, v in env.items() if k.startswith("MLFLOW_")})
    from mlflow import MlflowClient

    client, deadline = MlflowClient(), time.monotonic() + seconds
    while True:
        try:
            trace = await asyncio.to_thread(client.get_trace, trace_id)
            if any(span.parent_id is None for span in trace.data.spans):
                await asyncio.sleep(1)  # the last batch
                return await asyncio.to_thread(client.get_trace, trace_id)
        except Exception as err:
            if time.monotonic() > deadline:
                raise err
        if time.monotonic() > deadline:
            raise TimeoutError(f"{trace_id} has no root span")
        await asyncio.sleep(1)


def gaps(spans, items: list[dict]) -> int:
    """How far a trace is from its own turn: tool calls missing or repeated, and spans whose
    parent never arrived. Unlike shape(), it works when the LLM's steps vary."""
    made = Counter(i["name"] for i in items if i.get("type") == "function_call")
    traced = Counter(span.name for span in spans if span.span_type == "TOOL")
    ids = {span.span_id for span in spans}
    orphans = sum(bool(s.parent_id) and s.parent_id not in ids for s in spans)
    return (made - traced).total() + (traced - made).total() + orphans


async def start_stubs(
    processes: Processes,
    env: dict[str, str],
    mlflow_bin: str | None,
    with_prompt: bool = True,
) -> None:
    out = processes.out.resolve()
    llm, gateway = free_port(), free_port()
    env.update(
        LLM_BASE_URL=f"http://127.0.0.1:{llm}/v1",
        LLM_MODEL="stub",
        LLM_API_KEY="llm-secret-1f0c",
        STUB_MCP_TOKEN="gateway-secret-77ab",
        STUB_LLM_LOG=str(out / "llm.jsonl"),
        STUB_MCP_LOG=str(out / "mcp.jsonl"),
        TRIAL_MCP_SERVERS=json.dumps(
            [
                {
                    "name": "facility",
                    "url": f"http://127.0.0.1:{gateway}/mcp",
                    "token_env": "STUB_MCP_TOKEN",
                    "allowed_tools": [
                        "rucio_list_dids",
                        "rucio_get_did",
                        "rucio_list_content",
                    ],
                }
            ]
        ),
    )
    processes.start("llm", [sys.executable, "-m", "stubs.llm", str(llm)], env)
    processes.start(
        "mcp", [sys.executable, "-m", "stubs.mcp_gateway", str(gateway)], env
    )
    ports = [llm, gateway]
    if mlflow_bin:
        backend, proxy = free_port(), free_port()
        env.update(
            MLFLOW_TRACKING_USERNAME="servicex-agent",
            MLFLOW_TRACKING_PASSWORD="mlflow-secret-93de",
            STUB_MLFLOW_BACKEND=f"http://127.0.0.1:{backend}",
        )
        clean = {k: v for k, v in env.items() if not k.startswith("MLFLOW_TRACKING_")}
        processes.start(
            "mlflow",
            [
                mlflow_bin,
                "server",
                "--port",
                str(backend),
                "--workers",
                "1",
                "--backend-store-uri",
                f"sqlite:///{out}/mlflow.db",
                "--artifacts-destination",
                str(out / "artifacts"),
            ],
            clean,
        )
        processes.start(
            "proxy", [sys.executable, "-m", "stubs.mlflow_token_proxy", str(proxy)], env
        )
        await wait_for_port(backend)
        ports.append(proxy)
        env["MLFLOW_TRACKING_URI"] = f"http://127.0.0.1:{proxy}"
    await asyncio.gather(*(wait_for_port(port) for port in ports))
    if mlflow_bin:
        await asyncio.to_thread(create_experiment, env)
        if with_prompt:
            await asyncio.to_thread(register_prompt)


def sign_in_to_mlflow(env: dict[str, str]) -> None:
    """Stop early if MLflow refuses the sign-in, or the experiment isn't there."""
    os.environ.update({k: v for k, v in env.items() if k.startswith("MLFLOW_")})
    from mlflow import MlflowClient

    try:
        MlflowClient().get_experiment(env.get("MLFLOW_EXPERIMENT_ID", "0"))
    except Exception as err:
        sys.exit(
            f"Can't read the MLflow experiment: {err}\nA token made in MLflow's own UI goes "
            "in MLFLOW_TRACKING_PASSWORD, with its account in MLFLOW_TRACKING_USERNAME."
        )


def create_experiment(env: dict[str, str]) -> None:
    os.environ.update({k: v for k, v in env.items() if k.startswith("MLFLOW_")})
    from mlflow import MlflowClient

    env["MLFLOW_EXPERIMENT_ID"] = MlflowClient().create_experiment(
        "servicex-agent-trial"
    )


def register_prompt() -> None:
    import mlflow

    prompt = mlflow.genai.register_prompt(
        "servicex-diagnosis", "Help with this dataset lookup."
    )
    mlflow.genai.set_prompt_alias("servicex-diagnosis", "production", prompt.version)
