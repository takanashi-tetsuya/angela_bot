import asyncio
import argparse
import os
from pathlib import Path
from services.core.chatbot.settings import PROJECT_ROOT, load_environment
from services.core.chatbot.adapter_registry import enabled_adapters, validate_enabled_adapters
from services.core.chatbot.process_lock import BotProcessLock
from services.core.chatbot.utils.logger import setup_logger
from services.core.chatbot.trace.launcher import start_live_trace

logger = setup_logger(__name__)

def bot_lock_path(project_root: Path) -> Path:
    configured = Path(os.getenv("BOT_LOCK_PATH", "data/bot.lock"))
    return configured if configured.is_absolute() else project_root / configured


async def run_adapters():
    load_environment()
    specs = enabled_adapters()
    validate_enabled_adapters(specs)
    starters = [(spec, spec.load_starter()) for spec in specs]
    logger.info("已通过适配器预检：%s", ", ".join(spec.name for spec in specs))

    from services.core.chatbot.adapter_support import AdapterRuntime

    runtime = await AdapterRuntime.create()

    async def run_adapter(name: str, starter) -> None:
        logger.info("正在启动 %s adapter", name)
        await starter(runtime)
        raise RuntimeError(f"{name} adapter stopped unexpectedly")

    try:
        async with asyncio.TaskGroup() as group:
            for spec, starter in starters:
                group.create_task(
                    run_adapter(spec.name, starter),
                    name=f"adapter:{spec.name}",
                )
    finally:
        await runtime.close()



def main(argv=None):
    parser = argparse.ArgumentParser(description="Aevnema chatbot")
    parser.add_argument(
        "-trace", "--trace", action="store_true",
        help="彈出 wxPython 即時路由與模型封包監看視窗",
    )
    options = parser.parse_args(argv)
    try:
        project_root = PROJECT_ROOT
        load_environment()
        with BotProcessLock(bot_lock_path(project_root)):
            if options.trace:
                start_live_trace(project_root)
            asyncio.run(run_adapters())
    except KeyboardInterrupt:
        logger.info("收到退出信号，正在关闭机器人...")


if __name__ == "__main__":
    main()
