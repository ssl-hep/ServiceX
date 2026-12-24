"""The orchestrator's side of the schedd client, with stand-ins for the program, and
the program with a stand-in for the bindings."""

import json
import os
import stat
import sys
from types import SimpleNamespace

import pytest

from servicex_orchestrator.backends import condor_client
from servicex_orchestrator.backends.condor_client import CondorClient, CondorError


def _client(tmp_path, program: str, **kwargs) -> CondorClient:
    token = tmp_path / "token"
    token.write_text("the-token")
    return CondorClient(
        "cm.example.org",
        "schedd.example.org",
        str(token),
        command=[sys.executable, "-c", program],
        **kwargs,
    )


async def test_the_program_gets_the_request_and_not_our_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("MINIO_SECRET_KEY", "leftfoot1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://...")
    seen = tmp_path / "seen.json"
    client = _client(
        tmp_path,
        "import json, os, sys\n"
        "request = json.load(sys.stdin)\n"
        "request['env'] = sorted(os.environ)\n"
        f"json.dump(request, open({str(seen)!r}, 'w'))\n"
        "print('noise from a library')\n"
        'print(\'{"jobs": [{"JobStatus": 2}]}\')\n',
    )
    assert await client.query("true", ["JobStatus"]) == [{"JobStatus": 2}]
    request = json.loads(seen.read_text())
    assert request["op"] == "query"
    assert request["constraint"] == "true"
    assert request["pool"]["schedd"] == "schedd.example.org"
    assert "MINIO_SECRET_KEY" not in request["env"]
    assert "DATABASE_URL" not in request["env"]
    assert not os.path.exists(request["token_dir"])  # deleted afterwards


async def test_a_reported_error_is_a_condor_error(tmp_path):
    client = _client(tmp_path, 'print(\'{"error": "OSError: denied"}\'); exit(1)')
    with pytest.raises(CondorError, match="remove: OSError: denied"):
        await client.remove("true")


async def test_a_crash_is_a_condor_error_with_its_stderr(tmp_path):
    client = _client(tmp_path, "raise SystemExit('segfault or so')")
    with pytest.raises(CondorError, match="segfault or so"):
        await client.remove("true")


async def test_an_overrunning_call_is_killed(tmp_path):
    started = tmp_path / "pid"
    client = _client(
        tmp_path,
        "import os, sys, time\n"
        "sys.stdin.read()\n"
        f"open({str(started)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n",
        call_timeout=2,
    )
    with pytest.raises(CondorError, match="no answer from schedd.example.org in 2s"):
        await client.remove("true")
    with pytest.raises(ProcessLookupError):
        os.kill(int(started.read_text()), 0)


# ----- the program ------------------------------------------------------------------


class FakeSchedd:
    def __init__(self, ad):
        self.ad = ad
        self.calls = []

    def submit(self, submit, count, spool):
        self.calls.append(("submit", submit, count, spool))
        return SimpleNamespace(cluster=lambda: 42)

    def spool(self, result):
        self.calls.append(("spool", result.cluster()))

    def query(self, constraint, projection):
        self.calls.append(("query", constraint, projection))
        return [{"JobStatus": 1, "Requirements": object()}]

    def act(self, action, constraint):
        self.calls.append(("act", action, constraint))
        return {"TotalSuccess": 3}


@pytest.fixture
def bindings(monkeypatch):
    schedds = []

    def schedd(ad):
        schedds.append(FakeSchedd(ad))
        return schedds[-1]

    fake = SimpleNamespace(
        Collector=lambda address: SimpleNamespace(
            locate=lambda daemon, name: (address, daemon, name)
        ),
        DaemonType=SimpleNamespace(Schedd="schedd"),
        JobAction=SimpleNamespace(Remove="remove"),
        Submit=dict,
        Schedd=schedd,
        schedds=schedds,
    )
    monkeypatch.setitem(sys.modules, "htcondor2", fake)
    # _configure sets HTCondor's settings in the environment
    monkeypatch.setattr(os, "environ", dict(os.environ))
    return fake


def _request(tmp_path, **request) -> dict:
    (tmp_path / "secret").write_text("the-token")
    (tmp_path / "secret").chmod(0o644)
    (tmp_path / "tokens").mkdir(mode=0o700)
    return {
        "pool": {
            "collector": "cm.example.org",
            "schedd": "schedd.example.org",
            "token_file": str(tmp_path / "secret"),
        },
        "token_dir": str(tmp_path / "tokens"),
        **request,
    }


def test_submit_spools_the_files(bindings, tmp_path):
    result = condor_client._run(
        _request(tmp_path, op="submit", submit={"executable": "/x"}, count=2)
    )
    assert result == {"cluster": 42}
    [schedd] = bindings.schedds
    assert schedd.ad == ("cm.example.org", "schedd", "schedd.example.org")
    assert schedd.calls == [("submit", {"executable": "/x"}, 2, True), ("spool", 42)]


def test_the_token_is_private_and_the_only_way_in(bindings, tmp_path):
    condor_client._run(_request(tmp_path, op="remove", constraint="true"))
    token = tmp_path / "tokens" / "token"
    assert token.read_text() == "the-token"
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert os.environ["_CONDOR_SEC_TOKEN_DIRECTORY"] == str(tmp_path / "tokens")
    assert os.environ["_CONDOR_SEC_CLIENT_AUTHENTICATION_METHODS"] == "IDTOKENS"
    for setting in ("AUTHENTICATION", "ENCRYPTION", "INTEGRITY"):
        assert os.environ[f"_CONDOR_SEC_CLIENT_{setting}"] == "REQUIRED"


def test_query_and_remove(bindings, tmp_path):
    request = _request(
        tmp_path,
        op="query",
        constraint="true",
        attributes=["JobStatus", "Requirements", "StageInFinish"],
    )
    [job] = condor_client._run(request)["jobs"]
    # What the job lacks is left out, and an expression becomes text
    assert job.keys() == {"JobStatus", "Requirements"}
    json.dumps(job)
    request = {**request, "op": "remove"}
    assert condor_client._run(request) == {"removed": 3}
    with pytest.raises(ValueError):
        condor_client._run({**request, "op": "hold"})
