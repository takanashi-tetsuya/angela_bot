import json
import logging
from logging.handlers import TimedRotatingFileHandler
import os
from pathlib import Path
from threading import Lock
from services.core.chatbot.settings import PROJECT_ROOT, load_environment
import colorlog
from datetime import datetime, timezone

# Load the project configuration before any module-level logger is constructed.
load_environment()

_TRANSCRIPT_LOCK = Lock()


def _truthy_env(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().casefold() in {"true", "1", "yes", "on"}


def full_llm_logging_enabled() -> bool:
    return _truthy_env("ANGELA_LOG_ALL_LLM", "false")


def _resolved_log_dir() -> Path:
    configured_log_path = Path(os.getenv("LOG_FILE_PATH", "logs/bot.log")).expanduser()
    log_file_path = (
        configured_log_path
        if configured_log_path.is_absolute()
        else PROJECT_ROOT / configured_log_path
    )
    return log_file_path.parent


def record_llm_transcript(
    source: str,
    *,
    model: str = "",
    endpoint: str = "",
    messages: object = None,
    tools: object = None,
    request_options: object = None,
    response: object = None,
    tool_calls: object = None,
    finish_reason: str = "",
    usage: object = None,
    error: str = "",
    duration_ms: int | None = None,
    extra: dict[str, object] | None = None,
) -> None:
    """Append one full local LLM prompt/response record to logs/llm_transcripts/YYYY-MM-DD.jsonl (0600)."""
    if not full_llm_logging_enabled():
        if not _truthy_env("ENABLE_TRACE_CONTENT_LOGGING", "false"):
            return
        try:
            from services.core.chatbot.trace.live import private_request
            if private_request():
                return
        except Exception:
            pass
    try:
        transcript_dir = _resolved_log_dir() / "llm_transcripts"
        transcript_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).astimezone()
        path = transcript_dir / f"{now.strftime('%Y-%m-%d')}.jsonl"
        entry: dict[str, object] = {
            "timestamp": now.isoformat(),
            "source": source,
            "model": model,
            "endpoint": endpoint,
            "messages": messages,
            "tools": tools,
            "request_options": request_options,
            "response": response,
            "tool_calls": tool_calls,
            "finish_reason": finish_reason,
            "usage": usage,
            "error": error,
            "duration_ms": duration_ms,
        }
        if extra:
            entry["extra"] = extra
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        with _TRANSCRIPT_LOCK:
            fd = os.open(str(path), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                os.chmod(path, 0o600)
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
    except Exception:
        # Local transcript logging must never interrupt model inference.
        pass


class PrivateTimedRotatingFileHandler(TimedRotatingFileHandler):
    """Keep full model transcripts private across initial opens and rotations."""

    def _open(self):
        stream = super()._open()
        os.chmod(self.baseFilename, 0o600)
        return stream

def setup_logger(name: str) -> logging.Logger:
    """
    统一的日志获取与配置工厂。
    使用示例: logger = setup_logger(__name__)
    """
    logger = logging.getLogger(name)

    # 如果已经配置过，防止重复添加 Handler
    if logger.handlers:
        return logger

    # 从环境变量读取日志配置
    log_level_str = os.getenv("LOG_LEVEL", "INFO").upper()
    log_level = getattr(logging, log_level_str, logging.INFO)
    trace_requested = any(
        os.getenv(name, "false").strip().casefold() in {"true", "1", "yes", "on"}
        for name in ("ENABLE_TRACE_LOGGING", "ENABLE_TRACE_CONTENT_LOGGING", "ANGELA_LOG_ALL_LLM")
    )
    # An explicit trace switch must not be hidden by LOG_LEVEL=WARNING/ERROR.
    if trace_requested:
        log_level = min(log_level, logging.INFO)
    logger.setLevel(log_level)

    # 文件日志格式 (纯文本)
    file_formatter = logging.Formatter(
        '%(asctime)s - [%(levelname)s] - %(name)s - %(message)s'
    )

    # 控制台彩色日志格式
    console_formatter = colorlog.ColoredFormatter(
        '%(log_color)s%(asctime)s - [%(levelname)s] - %(name)s - %(message)s',
        log_colors={
            'DEBUG':    'cyan',
            'INFO':     'green',
            'WARNING':  'yellow',
            'ERROR':    'red',
            'CRITICAL': 'bold_red',
        }
    )

    # 1. 控制台输出
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)

    # 2. 文件持久化与轮转
    configured_log_path = Path(os.getenv("LOG_FILE_PATH", "logs/bot.log")).expanduser()
    log_file_path = (
        configured_log_path
        if configured_log_path.is_absolute()
        else PROJECT_ROOT / configured_log_path
    )

    # 将后缀明确为带日期的格式
    base_dir = os.path.dirname(log_file_path)
    if base_dir and not os.path.exists(base_dir):
        os.makedirs(base_dir, exist_ok=True)

    retention_days = int(os.getenv("LOG_RETENTION_DAYS", "30"))

    try:
        # 3. 文件输出 (按天生成独立日志文件，例如 2026-08-18.log)
        today_str = datetime.now().strftime("%Y-%m-%d")
        log_dir = os.path.dirname(log_file_path)
        os.makedirs(log_dir, exist_ok=True)
        daily_log_file = os.path.join(log_dir, f"{today_str}.log")

        file_handler = PrivateTimedRotatingFileHandler(
            filename=daily_log_file,
            when="midnight",
            interval=1,
            backupCount=retention_days,
            encoding="utf-8"
        )
        file_handler.setLevel(log_level)
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)
    except Exception as e:
        print(f"初始化日志文件失败: {e}")

    # 防止日志向上传播导致重复输出
    logger.propagate = False

    return logger
