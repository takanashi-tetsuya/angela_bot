import io
import sys
from datetime import timedelta

import pytest

from angela.conversation import commands
from angela.domain import Identity, Inbound
from angela.infra import clock
from angela.llm import Completion
from angela.perception import ScreenReader, screen
from angela.tools import ToolContext

from .conftest import FakeLLM, RecordingChannel, make_config, respond
from .helpers import build_app, png

PNG = png(4, 3)


class VisionLLM(FakeLLM):
    def supports_vision(self, task="chat"):
        return True


def perception_config(tmp_path, **extra):
    # Quiet hours would skip a glance depending on when the tests run.
    writer = ["-c", f"import sys; open(sys.argv[1], 'wb').write({PNG!r})", "{output}"]
    return make_config(tmp_path, perception={"enabled": True, "capture": [sys.executable, *writer], **extra},
                       mind={"quiet_hours": ""}, models={"routes": {"main": {"base_url": "http://model.invalid/v1", "model": "test"},
                                          "eyes": {"base_url": "http://model.invalid/v1", "model": "vl",
                                                   "vision": True}},
                               "tasks": {"chat": ["main"], "vision": ["main", "eyes"]}})


def test_png_test_data_is_a_real_image():
    image = pytest.importorskip("PIL.Image")
    with image.open(io.BytesIO(PNG)) as opened:
        opened.load()
        assert opened.size == (4, 3)


def test_wide_screenshots_are_shrunk_with_pillow():
    image = pytest.importorskip("PIL.Image")
    wide = png(64, 8)
    smaller = screen.shrink(wide, 16)
    with image.open(io.BytesIO(smaller)) as opened:
        assert opened.size == (16, 2)
    assert screen.shrink(PNG, 16) == PNG  # already narrow: untouched


def test_unreadable_screenshot_is_passed_on_unchanged():
    data = b"\x89PNG\r\n\x1a\nbroken"
    assert screen.shrink(data, 16) == data


def test_vision_task_uses_only_vision_routes(tmp_path):
    config = perception_config(tmp_path)
    assert [route.model for route in config.models.chain("vision")] == ["vl"]


async def test_screen_reader_sends_one_screenshot_to_the_vision_route(tmp_path):
    config = perception_config(tmp_path)
    llm = VisionLLM(Completion("The owner is editing Python code."))
    reader = ScreenReader(config.perception, llm)
    assert await reader.capture() == PNG
    assert await reader.describe("What app is open?") == "The owner is editing Python code."
    request = llm.requests[0]
    assert request["task"] == "vision"
    parts = request["messages"][1]["content"]
    assert parts[0]["text"] == "Question: What app is open?"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_capture_failure_is_reported(tmp_path):
    config = make_config(tmp_path, perception={"enabled": True, "capture": ["no-such-screenshot-tool", "{output}"]})
    reader = ScreenReader(config.perception, VisionLLM())
    try:
        await reader.capture()
    except OSError as exc:
        assert "not found" in str(exc)
    else:
        raise AssertionError("expected a capture error")


async def test_look_at_screen_tool_is_owner_only_and_leaves_a_note(tmp_path, memory):
    config = perception_config(tmp_path)
    app = build_app(config, VisionLLM(Completion("A spreadsheet of expenses.")), memory)
    tools = app.assistant.s.tools
    assert "look_at_screen" in tools.tools
    assert all(schema["function"]["name"] != "look_at_screen" for schema in tools.schemas(background=True))
    result = await tools.call("look_at_screen", {"question": ""}, ToolContext("desktop", "見て"))
    assert result.content == "A spreadsheet of expenses."
    line = screen.context_line(app.assistant.s.mind, config, clock.utcnow())
    assert line.endswith("A spreadsheet of expenses.")
    assert screen.context_line(app.assistant.s.mind, config, clock.utcnow() + timedelta(hours=2)) == ""


async def test_glance_keeps_a_note_that_reaches_the_next_turn(tmp_path, memory):
    config = perception_config(tmp_path, watch_minutes=10)
    llm = VisionLLM(Completion("The owner is reading the news."), respond("ニュース読んでたね"))
    app = build_app(config, llm, memory)
    assert await app.mind.glance() == "noted"
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(Identity("telegram", "42", "42"), "やあ"), channel)
    assert channel.sent == ["ニュース読んでたね"]
    system = llm.requests[-1]["messages"][0]["content"]
    assert "WHAT YOU LAST SAW ON THE OWNER'S SCREEN" in system and "reading the news" in system


async def test_screen_command_turns_glances_off_and_forgets(tmp_path, memory):
    config = perception_config(tmp_path, watch_minutes=10)
    app = build_app(config, VisionLLM(), memory)
    screen.remember(app.assistant.s.mind, "note", clock.utcnow())
    reply = await commands.run(app.assistant, "/screen off", "telegram")
    assert "のぞかない" in reply
    assert not screen.watching(app.assistant.s.mind)
    assert screen.context_line(app.assistant.s.mind, config, clock.utcnow()) == ""
    assert await app.mind.glance() == "skipped: not watching"


def test_system_tasks_follow_the_configured_interval(tmp_path, memory):
    app = build_app(perception_config(tmp_path), VisionLLM(), memory)
    store, now = app.assistant.s.mind, clock.utcnow()
    store.ensure_system_task("glance", 10, now)
    assert [task.kind for task in store.active_tasks(include_system=True)] == ["glance"]
    store.ensure_system_task("glance", 0, now)
    assert store.active_tasks(include_system=True) == []
