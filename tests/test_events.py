"""Agent event store: turns resume after a restart without repeating finished or started actions."""
import json
from datetime import timedelta

from angela.conversation.events import INTERRUPTED, Journal
from angela.domain import Identity, Inbound, Reply, ToolResult
from angela.infra import clock
from angela.tools import Tool
from angela.tools.base import params

from .conftest import FakeLLM, RecordingChannel, respond
from .helpers import build_app


class Inbox:
    def __init__(self):
        self.replies = []

    async def __call__(self, reply: Reply):
        self.replies.append(reply)


def add_tools(app, calls):
    async def lookup(args, context):
        calls.append(("lookup", args["q"]))
        return ToolResult("found " + args["q"])

    async def send_mail(args, context):
        calls.append(("send_mail", args["to"]))
        return ToolResult("sent")

    app.assistant.s.tools.add(Tool("lookup", "Look up.", params({"q": {"type": "string"}}), lookup))
    app.assistant.s.tools.add(Tool("send_mail", "Send.", params({"to": {"type": "string"}}), send_mail,
                                   side_effects=True))


def crashed_turn(app, text="明日の予定を調べてメールして", started_minutes_ago=1):
    """An owner turn as a crash leaves it: one model step with two tool calls, one started, none finished."""
    s = app.assistant.s
    turn = s.events.start("owner", "telegram", {"text": text, "stamp": "12-11 21:00", "images": 0})
    s.history.append("user", text, "telegram", turn_id=turn.id)
    started = clock.iso(clock.utcnow() - timedelta(minutes=started_minutes_ago))
    app.db.execute("UPDATE turns SET started_at = ? WHERE id = ?", (started, turn.id))
    journal = Journal(s.events, turn.id)
    journal.model({"role": "assistant", "content": None, "tool_calls": [
        {"id": "a", "type": "function", "function": {"name": "send_mail", "arguments": json.dumps({"to": "boss"})}},
        {"id": "b", "type": "function", "function": {"name": "lookup", "arguments": json.dumps({"q": "calendar"})}},
    ]})
    journal.tool_started("a", "send_mail")
    return turn


async def test_recent_turn_resumes_without_repeating_a_started_action(config, memory):
    llm = FakeLLM(respond("予定は見たよ。メールは送れたか分からないから、もう一度送る？"))
    app = build_app(config, llm, memory)
    calls = []
    add_tools(app, calls)
    turn = crashed_turn(app)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    resumable = app.assistant.resumable_turns(clock.utcnow())
    assert [t.id for t in resumable] == [turn.id]
    assert await app.assistant.resume(turn)
    # The read-only lookup ran again; the mail, which had started, did not.
    assert calls == [("lookup", "calendar")]
    tool_messages = [m for m in llm.requests[0]["messages"] if m["role"] == "tool"]
    assert tool_messages[0] == {"role": "tool", "tool_call_id": "a", "content": INTERRUPTED}
    assert tool_messages[1]["content"] == "found calendar"
    assert [r.text for r in inbox.replies] == ["予定は見たよ。メールは送れたか分からないから、もう一度送る？"]
    assert app.assistant.s.events.turn(turn.id).status == "completed"
    # A second resume finds the final answer in the log and asks the model nothing.
    assert app.assistant.s.events.replay(turn.id).final["text"].startswith("予定は見たよ")


async def test_old_cut_off_turn_is_reported_on_the_next_message(config, memory):
    llm = FakeLLM(respond("ごめん、さっきの返事が途中で止まってた。まだ必要？"), respond("うん"))
    app = build_app(config, llm, memory)
    add_tools(app, [])
    turn = crashed_turn(app, started_minutes_ago=90)
    assert app.assistant.resumable_turns(clock.utcnow()) == []
    assert app.assistant.s.events.turn(turn.id).status == "interrupted"
    await app.assistant.handle(Inbound(Identity("telegram", "42"), "おはよう"), RecordingChannel())
    system = llm.requests[0]["messages"][0]["content"]
    assert "cut off by a restart" in system and "send_mail" in system
    await app.assistant.handle(Inbound(Identity("telegram", "42"), "ありがとう"), RecordingChannel())
    assert "cut off by a restart" not in llm.requests[1]["messages"][0]["content"]


async def test_every_step_of_a_turn_is_recorded(config, memory):
    from .conftest import call

    llm = FakeLLM(call("note_add", text="likes tea", source="owner"), respond("覚えたよ"))
    app = build_app(config, llm, memory)
    await app.assistant.handle(Inbound(Identity("telegram", "42"), "紅茶が好き"), RecordingChannel())
    turn_id = app.db.one("SELECT id FROM turns")["id"]
    kinds = [row["type"] for row in app.db.all("SELECT type FROM events WHERE turn_id = ? ORDER BY id", (turn_id,))]
    assert kinds == ["model", "tool_start", "tool_result", "model", "final"]
    assert app.assistant.s.events.turn(turn_id).status == "completed"
