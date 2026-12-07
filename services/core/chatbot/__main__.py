import argparse
import asyncio
from contextlib import AsyncExitStack
from functools import partial
import os
from pathlib import Path
import signal

from services.core.chatbot.settings import PROJECT_ROOT, has_chat_configuration, load_environment, resource_path
from services.core.chatbot.adapter_registry import enabled_adapters, validate_enabled_adapters
from services.core.chatbot.process_lock import BotProcessLock
from services.core.chatbot.deployment import read_deployment


def bot_lock_path(project_root: Path) -> Path:
    configured = Path(os.getenv("BOT_LOCK_PATH", "data/bot.lock"))
    return configured if configured.is_absolute() else project_root / configured


async def run_adapters(*, check: bool = False, force_local: bool = False, shared_runtime=None) -> None:
    load_environment()
    force_local = force_local or read_deployment(PROJECT_ROOT).model_mode == "local"
    specs = enabled_adapters()
    validate_enabled_adapters(specs)
    from packages.protocol.contracts.personal_owner import PersonalOwner
    owner = PersonalOwner.configured()
    if owner and any(spec.name != "telegram" for spec in specs):
        raise ValueError("Single-owner Core currently accepts only the authenticated Telegram adapter")
    starters = [(spec, spec.load_starter()) for spec in specs]
    from services.core.chatbot.adapter_support import AdapterRuntime
    from services.core.chatbot.llm.engine import EngineFactory
    from services.core.chatbot.persona import angela_profile, load_persona, use_persona
    from services.core.chatbot.utils.logger import setup_logger
    from services.core.plugin_manager import load_memory

    logger = setup_logger(__name__)
    platforms = ", ".join(spec.name for spec in specs)
    built_in = angela_profile()
    profile = resource_path(os.environ["PERSONA_CONFIG_PATH"]) if not owner and os.getenv("PERSONA_CONFIG_PATH") else built_in

    async with AsyncExitStack() as cleanup:
        cleanup.enter_context(use_persona(profile))
        load_persona()  # Surface a missing or malformed override before connecting.
        engine_factory = EngineFactory.create
        local_model = None
        routing = "configured model routes"
        if shared_runtime is None and (force_local or not has_chat_configuration()):
            from services.perception.vision import LocalQwenVision

            local = LocalQwenVision(context_tokens=8192)
            if local.installed:
                local_model = local
                cleanup.push_async_callback(local.close)
                engine_factory = partial(EngineFactory.local, model=local)
                routing = "local Qwen3-VL-4B-Instruct"
            elif force_local:
                raise ValueError("Local Qwen3-VL is unavailable. Prepare it with ./start --setup-only or provide the installed files.")

        if check:
            for task in ("chat", "chat_fast", "vision"):
                engine_factory(task)
            print(f"Angela preflight passed for {platforms} using {routing}.")
            return

        logger.info("已通过适配器预检：%s (%s)", platforms, routing)
        life = None
        owner_id = os.getenv("ANGELA_TELEGRAM_MIND_USER_ID", "").strip()
        if shared_runtime is None and owner_id and any(spec.name == "telegram" for spec in specs):
            from services.core.chatbot.telegram_life import start_telegram_life
            life = await start_telegram_life(PROJECT_ROOT, owner_id)
            cleanup.push_async_callback(life.runtime.close)
        if shared_runtime is None:
            runtime = await AdapterRuntime.create(memory_factory=load_memory, engine_factory=engine_factory,
                                                  character_life=life)
            cleanup.push_async_callback(runtime.close)
        else:
            runtime = shared_runtime
            if not owner or getattr(runtime.character_life, "personal_owner", None) != owner:
                raise RuntimeError("Shared Core has no matching personal owner binding")
        if local_model is not None:
            from services.core.chatbot.qq_topic_review import QQTopicReviewer

            runtime.qq_topic_reviewer = QQTopicReviewer(local_model=local_model)

        async def run_adapter(name, starter) -> None:
            logger.info("正在启动 %s adapter", name)
            try:
                await starter(runtime)
            except Exception as error:
                # SDK exceptions may include authenticated request URLs.
                raise RuntimeError(f"{name} adapter failed ({type(error).__name__})") from None
            raise RuntimeError(f"{name} adapter stopped unexpectedly")

        async with asyncio.TaskGroup() as group:
            for spec, starter in starters:
                group.create_task(run_adapter(spec.name, starter), name=f"adapter:{spec.name}")


def argument_parser(*, prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="Run Angela on the configured messaging platforms.")
    parser.add_argument("--local-model", action="store_true", help="use the installed local Qwen3-VL model")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate local configuration without connecting")
    mode.add_argument(
        "-trace", "--trace", action="store_true",
        help="彈出 wxPython 即時路由與模型封包監看視窗",
    )
    return parser


def main(argv=None) -> int:
    parser = argument_parser()
    options = parser.parse_args(argv)

    async def serve() -> None:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        try:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        except NotImplementedError:
            await run_adapters(force_local=options.local_model)
            return
        try:
            await run_adapters(force_local=options.local_model)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)

    try:
        load_environment()
        if options.check:
            asyncio.run(run_adapters(check=True, force_local=options.local_model))
        else:
            with BotProcessLock(bot_lock_path(PROJECT_ROOT)):
                if options.trace:
                    from services.core.chatbot.trace.launcher import start_live_trace

                    start_live_trace(PROJECT_ROOT)
                asyncio.run(serve())
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        return 130
    except asyncio.CancelledError:
        return 128 + signal.SIGTERM
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
