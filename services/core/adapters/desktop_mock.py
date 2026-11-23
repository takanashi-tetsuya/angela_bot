"""Offline chatbot for exercising the same WebSocket and avatar adapter as the real runtime."""
import asyncio

from packages.protocol.events import validate_event


class MockRuntime:
    async def process_message(self, *, text, send_text, on_presentation, **_kwargs) -> bool:
        command, _, value = text.strip().partition(" ")
        await asyncio.sleep(0.2)
        if command in {"/action", "/emotion"}:
            field = command[1:]
            try:
                validate_event({"type": f"avatar.{field}", "payload": {field: value}})
            except ValueError:
                await send_text("這個示範指令的參數無效。")
                return True
            await on_presentation(**{field: value})
            await send_text(f"已示範 {value}。")
        else:
            await on_presentation(emotion="happy")
            if any("ぁ" <= character <= "ヿ" for character in text):
                await send_text("こんにちは。こちらはアンジェラ。よく聞こえています。")
            else:
                await send_text("收到你的訊息了。這是本機桌寵的示範回覆。")
        await asyncio.sleep(0.6)
        return True

    async def close(self):
        pass


async def create_mock_runtime():
    return MockRuntime()
