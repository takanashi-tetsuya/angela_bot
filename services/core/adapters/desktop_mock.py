"""Offline chatbot for exercising the same WebSocket and avatar adapter as the real runtime."""
import asyncio

from packages.protocol.events import validate_event
from services.core.chatbot.adapter_contract import AdapterDelivery, AdapterMessage


class MockRuntime:
    async def handle_message(self, message: AdapterMessage, delivery: AdapterDelivery) -> bool:
        command, _, value = message.text.strip().partition(" ")
        await asyncio.sleep(0.2)
        if command in {"/action", "/emotion"}:
            field = command[1:]
            try:
                validate_event({"type": f"avatar.{field}", "payload": {field: value}})
            except ValueError:
                await delivery.send_text("このコマンドの引数を確認してね。")
                return True
            if delivery.on_presentation:
                await delivery.on_presentation(**{field: value})
            await delivery.send_text(f"「{value}」を試してみたわ。")
        else:
            if delivery.on_presentation:
                await delivery.on_presentation(emotion="happy")
            await delivery.send_text("こんにちは。こちらはアンジェラ。よく聞こえています。")
        await asyncio.sleep(0.6)
        return True

    async def close(self):
        pass


async def create_mock_runtime():
    return MockRuntime()


async def mock_behavior_decision(request):
    from services.autonomy.behavior import BEHAVIORS
    from services.autonomy.model import Decision

    action = "idle" if "idle" in request["allowed"] else request["allowed"][0]
    rule = BEHAVIORS[action]
    return Decision(action=action, goal="keep_company", attention=rule.targets[0],
                    reason="Offline desktop rehearsal", priority=rule.priority,
                    duration=float(rule.duration[0]), interruptible=True, speak=False, next_evaluation=60.)
