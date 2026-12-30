"""AgentTurnWorkflow against an in-memory orchestrator: which turn a reply belongs to, and
turns that nobody waits for. What the language model does is in test_llm_turn.py."""

from harness import REQUEST_ID, FakeOrchestrator, run_turn, settings_for
from scripted_llm import ScriptedLlm, Status

from servicex_agent.contract import TURN_FAILED, TURN_GONE, TURN_READY


async def run(env, orchestrator, llm, turn=0, attempt=1):
    settings = settings_for(env, llm_base_url=llm.url, llm_model="scripted")
    return await run_turn(env, orchestrator, settings, turn, attempt)


async def test_a_reply_says_which_attempt_it_is_from(env):
    orchestrator = FakeOrchestrator()
    with ScriptedLlm(Status(400), "Try mc23.") as llm:
        first = await run(env, orchestrator, llm, turn=1)
        second = await run(env, orchestrator, llm, turn=1, attempt=2)
    assert (first, second) == ({"status": TURN_FAILED}, {"status": TURN_READY})
    failed, reply = orchestrator.replies
    assert (failed.request_id, failed.turn, failed.attempt) == (REQUEST_ID, 1, 1)
    assert (failed.status, failed.tools, failed.items) == (TURN_FAILED, [], None)
    assert (reply.request_id, reply.turn, reply.attempt) == (REQUEST_ID, 1, 2)
    assert (reply.status, reply.content) == (TURN_READY, "Try mc23.")


async def test_a_turn_nobody_waits_for_does_nothing(env):
    orchestrator = FakeOrchestrator(gone=True)
    with ScriptedLlm("Never asked") as llm:
        assert await run(env, orchestrator, llm) == {"status": TURN_GONE}
    assert orchestrator.replies == [] and llm.requests == []


async def test_a_reply_nobody_waits_for_is_no_error(env):
    with ScriptedLlm("Too late.") as llm:
        result = await run(env, FakeOrchestrator(waits=False), llm)
    assert result == {"status": TURN_GONE}
