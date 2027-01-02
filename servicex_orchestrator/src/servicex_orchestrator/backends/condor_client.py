"""Calls to the HTCondor schedd, each in a short-lived process of its own.

The `htcondor2` bindings hold Python's GIL while they wait on the network: with a slow
schedd, a call in a thread stops the orchestrator's event loop and with it every
workflow. So `CondorClient` starts this module as a program for each call and kills it
if it overruns. Only the program imports `htcondor2`, which has no macOS wheels.

The program (`python -m servicex_orchestrator.backends.condor_client`) reads one JSON
request from stdin and answers with one JSON line on stdout: the result, or
`{"error": ...}` and exit status 1.
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

from servicex_orchestrator.backends.base import BackendUnavailable

# Under the 30 s the workflows allow count_live_pilots and delete_pool
CALL_TIMEOUT_SECONDS = 20.0
# Spools the input files too, perhaps over a WAN. The launch as a whole has its own
# deadline (htcondor.py).
SUBMIT_TIMEOUT_SECONDS = 240.0
# Each call is a Python process, so limit how many run at once. Submits are counted
# apart, or a few slow ones would hold up every pool's live count.
MAX_CALLS = 4
MAX_SUBMITS = 2
# What the program needs of our environment, which also holds the database's and the
# object store's credentials
CHILD_ENV = ("PATH", "PYTHONPATH", "LD_LIBRARY_PATH", "HOME", "LANG", "TZ")


class CondorError(BackendUnavailable):
    """The schedd refused a call, or didn't answer in time."""


# ----- in the orchestrator ----------------------------------------------------------


class CondorClient:
    def __init__(
        self,
        collector: str,
        schedd: str,
        token_file: str,
        command: Optional[list[str]] = None,
        call_timeout: float = CALL_TIMEOUT_SECONDS,
        submit_timeout: float = SUBMIT_TIMEOUT_SECONDS,
    ):
        self.pool = {
            "collector": collector,
            "schedd": schedd,
            "token_file": token_file,
        }
        self.command = command or [sys.executable, "-m", __name__]
        self.call_timeout = call_timeout
        self.submit_timeout = submit_timeout
        self._calls = asyncio.Semaphore(MAX_CALLS)
        self._submits = asyncio.Semaphore(MAX_SUBMITS)

    async def submit(self, description: dict[str, str], count: int) -> int:
        """Submit `count` jobs as one cluster and spool their input files. Returns the
        cluster's id. If the spool fails, the jobs stay behind, held and without
        StageInFinish."""
        async with self._submits:
            result = await self._call(
                self.submit_timeout, op="submit", submit=description, count=count
            )
        return result["cluster"]

    async def query(self, constraint: str, attributes: list[str]) -> list[dict]:
        """The attributes of the queued jobs that match; one a job lacks is left out."""
        async with self._calls:
            result = await self._call(
                self.call_timeout,
                op="query",
                constraint=constraint,
                attributes=attributes,
            )
        return result["jobs"]

    async def remove(self, constraint: str) -> int:
        """Remove the matching jobs. Returns how many; none is not an error."""
        async with self._calls:
            result = await self._call(
                self.call_timeout, op="remove", constraint=constraint
            )
        return result["removed"]

    async def _call(self, timeout: float, **request: Any) -> dict:
        op = request["op"]
        # Ours to delete, because we may kill the program that uses it
        with tempfile.TemporaryDirectory(prefix="condor-token-") as token_dir:
            process = await asyncio.create_subprocess_exec(
                *self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={k: os.environ[k] for k in CHILD_ENV if k in os.environ},
            )
            payload = json.dumps({**request, "pool": self.pool, "token_dir": token_dir})
            try:
                out, err = await asyncio.wait_for(
                    process.communicate(payload.encode()), timeout
                )
            except asyncio.TimeoutError:
                raise CondorError(
                    f"HTCondor {op}: no answer from {self.pool['schedd']} "
                    f"in {timeout:.0f}s"
                ) from None
            finally:
                if process.returncode is None:  # timed out, or we were canceled
                    process.kill()
                    await process.wait()
        try:
            result = json.loads(out.splitlines()[-1])
        except (IndexError, ValueError):
            raise CondorError(
                f"HTCondor {op}: the client exited with {process.returncode}: "
                f"{err.decode(errors='replace').strip()[-2000:]}"
            ) from None
        if "error" in result:
            raise CondorError(f"HTCondor {op}: {result['error']}")
        return result


# ----- the program ------------------------------------------------------------------


def _configure(token_file: str, token_dir: str) -> None:
    """Set HTCondor up for IDTOKENS and nothing else. Before htcondor2 is imported."""
    # HTCondor ignores a token others can read, and a mounted Secret is 0644
    token = Path(token_dir, "token")
    token.touch(mode=0o600)
    shutil.copyfile(token_file, token)
    os.environ.update(
        {
            "CONDOR_CONFIG": "/dev/null",
            "_CONDOR_SEC_TOKEN_DIRECTORY": token_dir,
            "_CONDOR_SEC_CLIENT_AUTHENTICATION": "REQUIRED",
            "_CONDOR_SEC_CLIENT_AUTHENTICATION_METHODS": "IDTOKENS",
            "_CONDOR_SEC_CLIENT_ENCRYPTION": "REQUIRED",
            "_CONDOR_SEC_CLIENT_INTEGRITY": "REQUIRED",
        }
    )


def _plain(value: Any) -> Any:
    return value if isinstance(value, (bool, int, float, str)) else str(value)


def _run(request: dict) -> dict:
    pool = request["pool"]
    _configure(pool["token_file"], request["token_dir"])
    import htcondor2

    schedd = htcondor2.Schedd(
        htcondor2.Collector(pool["collector"]).locate(
            htcondor2.DaemonType.Schedd, pool["schedd"]
        )
    )
    op = request["op"]
    if op == "submit":
        result = schedd.submit(
            htcondor2.Submit(request["submit"]), count=request["count"], spool=True
        )
        schedd.spool(result)
        return {"cluster": result.cluster()}
    if op == "query":
        names = request["attributes"]
        ads = schedd.query(request["constraint"], names)
        return {
            "jobs": [{n: _plain(ad[n]) for n in names if n in ad} for ad in ads],
        }
    if op == "remove":
        answer = schedd.act(htcondor2.JobAction.Remove, request["constraint"])
        return {"removed": int(answer.get("TotalSuccess", 0))}
    raise ValueError(f"Unknown operation {op!r}")


def main() -> int:
    try:
        result = _run(json.load(sys.stdin))
    except Exception as err:
        result = {"error": f"{type(err).__name__}: {err}"}
    print(json.dumps(result), flush=True)
    return 1 if "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
