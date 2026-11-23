"""Start the optional wxPython monitor without owning the chatbot's event loop."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime

from .live import configure, emit


def _viewer_env(project_root: Path) -> dict[str, str]:
    env = os.environ.copy()
    runtime = project_root / ".venv" / "wx-runtime"
    python_path = runtime / "python"
    library_path = runtime / "lib"
    if python_path.is_dir():
        env["PYTHONPATH"] = os.pathsep.join(
            [str(python_path), str(project_root), env.get("PYTHONPATH", "")]
        )
    if library_path.is_dir():
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            [str(library_path), env.get("LD_LIBRARY_PATH", "")]
        )
    return env


def start_live_trace(project_root: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = project_root / "logs" / "traces" / f"trace-{stamp}-{os.getpid()}.jsonl"
    configure(path)
    emit("system", "即時 trace 已啟動", data={"path": str(path)})
    if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        print(f"[TRACE] 沒有圖形桌面；紀錄仍保存至 {path}", file=sys.stderr)
        return path
    env = _viewer_env(project_root)
    try:
        check = subprocess.run(
            [sys.executable, "-c", "import wx"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(
            f"[TRACE] wxPython 檢查失敗（{type(error).__name__}）；"
            f"紀錄仍保存至 {path}",
            file=sys.stderr,
        )
        return path
    if check.returncode:
        print(
            "[TRACE] wxPython 不可用，無法彈出視窗；"
            f"紀錄仍保存至 {path}。{check.stderr.strip()[:300]}",
            file=sys.stderr,
        )
        return path
    try:
        subprocess.Popen(
            [sys.executable, "-m", "services.core.chatbot.trace.viewer", str(path),
             "--parent-pid", str(os.getpid())],
            cwd=project_root,
            env=env,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as error:
        print(
            f"[TRACE] 視窗啟動失敗（{error}）；紀錄仍保存至 {path}",
            file=sys.stderr,
        )
    else:
        print(f"[TRACE] 即時視窗已啟動；紀錄：{path}", file=sys.stderr)
    return path
