import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from services.autonomy.runtime import DesktopAutonomy, OWNER
from services.autonomy.store import AutonomyStore
from services.core.agent import DesktopAgent
from tests.integration.test_godot_desktop import desktop_project


async def exhibition(request):
    board = request["board"]
    if board["version"] != 1:
        return {"revisit_after": 3600.}
    return {"note": {"text":"月の前に海を置くと、余白がどう見えるのか試してみたい。",
                     "kind":"question", "links":[board["source"]], "audience":"shareable",
                     "activity":"observe"},
            "intent":{"capability":"board.reorder", "version":1, "order":["sea", "moon", "forest"]},
            "revisit_after":900.}


def test_character_work_reaches_godot_and_survives_human_edit(desktop_project, tmp_path, monkeypatch):
    cmd, env = desktop_project
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    AutonomyStore(tmp_path / "data/autonomy-mock/state.sqlite").set_settings(OWNER, daily_llm_budget=1)

    async def exercise():
        agent = DesktopAgent("board-test", mock=True, mind_mode="active", mind_provider=exhibition, gateway_factory=Mock)
        try:
            port = await agent.start(0)
            async with asyncio.timeout(3):
                while agent.mind.store.board().version < 2:
                    await asyncio.sleep(.01)
            # The model acted without any renderer and without a user turn.
            proc = await asyncio.create_subprocess_exec(*cmd, "--audio-driver", "Dummy", "--script",
                str(Path(__file__).with_name("godot_shared_board.gd")), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, env={**env, "ANGELA_DESKTOP_TOKEN":"board-test",
                                                        "ANGELA_DESKTOP_PORT":str(port)})
            try:
                async with asyncio.timeout(30):
                    output, _ = await proc.communicate()
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            assert proc.returncode == 0 and b"Shared board round trip passed" in output and b"ERROR:" not in output, output
            assert agent.mind.store.board().last_editor == "user"
        finally:
            await agent.close()
        agent = DesktopAgent("board-test", mock=True, mind_mode="active", gateway_factory=Mock)
        try:
            await agent.start(0)
            assert agent.mind.store.board().version == 3
            assert [row.links != [] for row in agent.mind.store.board_history()] == [False, True, False]
            assert len(agent.mind.store.snapshot().notes) == 1
        finally:
            await agent.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("private", [False, True], ids=["shared-note", "owner-utterance"])
def test_spontaneous_shared_note_reaches_player_and_journal(desktop_project, tmp_path, monkeypatch, private):
    from services.mind.store import MindStore
    from services.voice import desktop_audio
    stellar = private and os.getenv("ANGELA_TEST_VOICE_OUTPUT") == "stellar"
    if not stellar:
        try:
            desktop_audio._japanese_engine()
        except FileNotFoundError:
            pytest.skip("Requires the installed local Open JTalk Japanese voice")
    cmd, env = desktop_project
    home = tmp_path / "data/autonomy-mock"
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "stellar" if stellar else "system")
    if stellar:
        monkeypatch.setenv("ANGELA_STELLAR_MODEL_DIR", str(Path(__file__).resolve().parents[2] / "local_assets/voice/stellar"))
    AutonomyStore(home / "state.sqlite").set_settings(OWNER, daily_llm_budget=1, quiet_enabled=False)
    # Only the KDE availability signal is synthetic. The policy, lease, voice
    # adapter, player/caption on Main and confirmation all use production code.
    create_body = DesktopAutonomy.__init__
    def body(instance, *args, **kwargs):
        create_body(instance, *args, **kwargs, dnd=AsyncMock(return_value=False))
    monkeypatch.setattr(DesktopAutonomy, "__init__", body)
    line = "海を眺めていたいわ。"
    thought = "先ほどの二人の会話を手帳に留めておきたい。"
    if private:
        MindStore(home / "mind.sqlite").append_event("desktop.dialogue", "walk", "dialogue.delivered", "海辺を散歩したよ。")
    async def consider(request):
        note = {"text":line, "links":[request["board"]["source"]], "audience":"shareable", "speak":True}
        if private:
            source = next(s for s in request["sources"] if s["evidence_type"] == "user_report")
            note = {"text":thought, "links":[source["id"]], "utterance":line, "audience":"local"}
        return {"note":dict(note, emotion="relaxed"), "revisit_after":3600.}

    async def exercise():
        agent = DesktopAgent("shared-voice", mock=True, mind_mode="active", mind_provider=consider, gateway_factory=Mock)
        try:
            port = await agent.start(0)
            probe = Path(__file__).parents[1] / "perception/godot_visual_question.gd"
            proc = await asyncio.create_subprocess_exec(*cmd, "--audio-driver", "Dummy", "--script", str(probe),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env={**env, "ANGELA_DESKTOP_TOKEN":"shared-voice", "ANGELA_DESKTOP_PORT":str(port)})
            try:
                async with asyncio.timeout(150 if stellar else 30):
                    output, _ = await proc.communicate()
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            assert proc.returncode == 0 and line.encode() in output and b"ERROR:" not in output, output
            assert b"SPOKEN_EMOTION relaxed" in output, output
            async with asyncio.timeout(3):
                while not (receipts := [e for e in agent.mind.store.snapshot().events if e.kind == "speech.result"]):
                    await asyncio.sleep(.03)
            assert len(receipts) == 1 and receipts[0].text == "speak: completed"
            assert receipts[0].links == [agent.mind.store.snapshot().focus]
            if private:
                assert thought.encode() not in output and agent.mind.store.recent_shared_speech() is None
                assert agent.mind.store.snapshot().notes[0].text == thought
            else:
                assert agent.mind.store.recent_shared_speech()["text"] == line
        finally:
            await agent.close()
    asyncio.run(exercise())
