from angela.conversation.agent import AgentLoop
from angela.domain import Action, Emotion, ToolResult
from angela.tools import Tool, ToolContext, ToolRegistry
from angela.tools.base import params

from .conftest import FakeLLM, call, respond


async def test_tool_then_respond():
    seen = []

    async def echo(args, context):
        seen.append(args["value"])
        return ToolResult("echoed " + args["value"])

    tools = ToolRegistry()
    tools.add(Tool("echo", "Echo.", params({"value": {"type": "string"}}), echo))
    llm = FakeLLM(call("echo", value="hi"), respond("できたよ", "happy", "work"))
    result = await AgentLoop(llm, tools, 4).run([{"role": "user", "content": "x"}], ToolContext("test", "x"))
    assert seen == ["hi"]
    assert result.reply.text == "できたよ"
    assert result.reply.emotion is Emotion.HAPPY and result.reply.action is Action.WORK
    tool_message = llm.requests[1]["messages"][-1]
    assert tool_message == {"role": "tool", "tool_call_id": "call_echo", "content": "echoed hi"}


async def test_background_runs_hide_foreground_tools():
    async def handler(args, context):
        return ToolResult("ran")

    tools = ToolRegistry()
    tools.add(Tool("danger", "x", params({}), handler, background=False))
    assert tools.schemas(background=True) == []
    result = await tools.call("danger", {}, ToolContext("mind", "", background=True))
    assert result.content.startswith("error")


async def test_missing_arguments_become_an_observation():
    async def handler(args, context):
        return ToolResult("ran")

    tools = ToolRegistry()
    tools.add(Tool("t", "x", params({"a": {"type": "string"}}), handler))
    assert "missing" in (await tools.call("t", {}, ToolContext("x", ""))).content


async def test_budget_forces_an_answer():
    llm = FakeLLM(call("nope"), call("nope"), respond("おしまい"))
    result = await AgentLoop(llm, ToolRegistry(), 2).run([], ToolContext("x", ""))
    assert result.reply.text == "おしまい"
    assert "respond" in llm.requests[-1]["messages"][-1]["content"]


async def test_respond_with_other_tools_runs_them_and_asks_again():
    """A `respond` mixed with other calls is not sent: the tools run, then the model answers with their results."""
    from angela.llm import Completion, ToolCall

    seen = []

    async def lookup(args, context):
        seen.append(args["q"])
        return ToolResult("the shop opens at 10")

    tools = ToolRegistry()
    tools.add(Tool("lookup", "Look up.", params({"q": {"type": "string"}}), lookup))
    mixed = Completion("", [ToolCall("c1", "lookup", {"q": "hours"}, '{"q": "hours"}'),
                            ToolCall("c2", "respond", {"text": "たぶん9時"}, '{"text": "たぶん9時"}')])
    llm = FakeLLM(mixed, respond("10時に開くよ"))
    result = await AgentLoop(llm, tools, 4).run([{"role": "user", "content": "x"}], ToolContext("test", "x"))
    assert seen == ["hours"]
    assert result.reply.text == "10時に開くよ"
    second = llm.requests[1]["messages"]
    assert second[-2] == {"role": "tool", "tool_call_id": "c1", "content": "the shop opens at 10"}
    assert second[-1]["tool_call_id"] == "c2" and second[-1]["content"].startswith("Not sent")
