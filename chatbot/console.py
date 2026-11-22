"""Run the existing Aevnema conversation runtime without platform connections."""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--social", action=argparse.BooleanOptionalAction, default=None,
                       help="Enable roleplay reactions and persistent character relationship state")
    value.add_argument("--user-id", default="local")
    value.add_argument("--session", default="default")
    value.add_argument("--data-dir", type=Path, default=Path("data/console"))
    value.add_argument("--memory-dir", type=Path, help="Store private two-layer conversation memory here")
    value.add_argument("--credential-config", type=Path)
    value.add_argument("--credential-provider")
    value.add_argument("--message", action="append",
                       help="Process one message; repeat for a short scripted conversation")
    return value


def configure_environment(options) -> None:
    from chatbot.settings import PROJECT_ROOT, load_environment

    project_root = PROJECT_ROOT
    load_environment()
    if options.social is not None:
        os.environ["AEVNEMA_SOCIAL_REASONING"] = str(options.social).lower()
    if options.credential_config is not None:
        os.environ["AEVNEMA_CREDENTIAL_CONFIG"] = str(options.credential_config.resolve())
    if options.credential_provider is not None:
        os.environ["AEVNEMA_CREDENTIAL_PROVIDER"] = options.credential_provider
    # The console owns a separate outbox/event lock, even when a platform bot
    # exists. It cannot consume or resend that bot's pending deliveries.
    directory = options.data_dir
    if not directory.is_absolute():
        directory = project_root / directory
    if options.memory_dir is None:
        os.environ.setdefault("AEVNEMA_DIALOG_DIR", str(directory / "dialog"))
    else:
        memory_dir = options.memory_dir
        os.environ["AEVNEMA_DIALOG_DIR"] = str(memory_dir if memory_dir.is_absolute() else project_root / memory_dir)
    os.environ.setdefault("AEVNEMA_ROLE_STATE_PATH", str(directory / "role_state.sqlite"))
    for name, suffix in {
        "ADAPTER_EVENT_DB_PATH": "events.sqlite",
        "ADAPTER_DELIVERY_DB_PATH": "delivery.sqlite",
        "CONVERSATION_INBOX_DIR": "conversation_inbox",
        "USER_MODEL_SETTINGS_PATH": "model_settings.json",
    }.items():
        os.environ[name] = str(directory / suffix)


async def run_console(options, *, input_function=input, output_function=print) -> int:
    configure_environment(options)
    from chatbot.runtime import AdapterRuntime
    from plugin_api.identity import PlatformIdentity

    identity = PlatformIdentity("console", options.user_id)
    session = f"{identity.key}:session:{options.session}"
    runtime = await AdapterRuntime.create()

    async def send(text: str) -> None:
        output_function(text)

    try:
        if options.message is not None:
            for message in options.message:
                if not await runtime.process_message(
                    identity=identity, text=message, conversation_key=session, send_text=send,
                ):
                    return 1
            return 0
        output_function("Aevnema console. /quit 離開；/memory_status 查看記憶狀態。")
        while True:
            try:
                message = await asyncio.to_thread(input_function, "> ")
            except EOFError:
                return 0
            if message.strip().casefold() in {"/quit", "/exit"}:
                return 0
            await runtime.process_message(
                identity=identity, text=message, conversation_key=session, send_text=send,
            )
    finally:
        await runtime.close()


def main(argv=None) -> int:
    options = parser().parse_args(argv)
    try:
        return asyncio.run(run_console(options))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
