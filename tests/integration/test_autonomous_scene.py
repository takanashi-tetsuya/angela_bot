"""Run the real Python scheduler and Godot pet together with a restored intention."""
import asyncio
from unittest.mock import Mock

import pytest
from services.autonomy.model import Decision
from services.autonomy.runtime import OWNER
from services.autonomy.store import AutonomyStore
from services.core.agent import DesktopAgent
from tests.integration.test_godot_desktop import desktop_project


@pytest.mark.parametrize("mode", ["legacy", "active"])
def test_unprompted_full_desktop_round_trip(desktop_project, tmp_path, monkeypatch, mode):
    cmd, env = desktop_project
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    store = AutonomyStore(tmp_path / "data/autonomy-mock/state.sqlite")
    store.set_settings(OWNER, daily_llm_budget=1 if mode == "active" else 0)
    if mode == "legacy":
        store.intend(OWNER, Decision(action="observe", attention="room", goal="survey", reason="look around",
                                    duration=5., next_evaluation=120., priority=48, interruptible=True, speak=False))

    async def consider(request):
        return {"note":{"text":"海の隣に月を置くと、どう見えるかしら。",
                        "links":[request["board"]["source"]], "activity":"observe"}, "revisit_after":3600.}

    async def exercise():
        agent = DesktopAgent("isolated-native-runtime", mock=True, gateway_factory=Mock,
                             mind_mode=mode, mind_provider=consider)
        try:
            port = await agent.start(0)
            child = await asyncio.create_subprocess_exec(*cmd, "--audio-driver", "Dummy",
                env={**env, "ANGELA_HOME":str(tmp_path), "ANGELA_DESKTOP_TOKEN":"isolated-native-runtime",
                     "ANGELA_DESKTOP_PORT":str(port)}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            try:
                async with asyncio.timeout(28):
                    while child.returncode is None:
                        state = store.snapshot(OWNER)
                        matched = [row for row in state["action_history"] if row["action"] == "observe" and row["verified"]]
                        if matched:
                            assert matched[0]["status"] == "completed" and matched[0]["detail"] == "duration_elapsed"
                            assert state["last_reflection"]["execution_id"] == matched[0]["id"]
                            if mode == "active":
                                execution = matched[0]["id"]
                                assert agent.mind.store.execution_status(execution) == "completed"
                                life = agent.mind.store.snapshot()
                                assert any(e.source_id == execution and e.links == [life.focus] for e in life.events)
                            break
                        await asyncio.sleep(.2)
                    else:
                        raise AssertionError("Godot exited before completion")
            finally:
                if child.returncode is None:
                    child.terminate()
                output, _ = await child.communicate()
                assert b"SCRIPT ERROR" not in output, output.decode(errors="replace")[-2000:]
        finally:
            await agent.close()
    asyncio.run(exercise())
