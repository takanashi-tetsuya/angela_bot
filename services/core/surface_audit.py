"""Read-only integration readiness audit across Angela's personal surfaces.

Reports factual local availability without leaking credentials, tokens, or
private user identifiers, and never fabricates readiness when an optional
surface or binary is absent.
"""
from __future__ import annotations

import importlib
import os
from pathlib import Path
import shutil

from packages.protocol.contracts.paths import application_home


def _find_godot_binary(home: Path) -> Path | None:
    env_bin = os.getenv("GODOT_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    for pattern in (".cache/bootstrap/godot-*/godot", ".venv/bin/godot"):
        for match in sorted(home.glob(pattern)):
            if match.is_file() and os.access(match, os.X_OK):
                return match
    system = shutil.which("godot") or shutil.which("godot4")
    return Path(system) if system else None


def audit_surfaces(home: Path | None = None) -> dict[str, dict[str, object]]:
    """Inspect Godot desktop, Telegram, Qwen3-TTS, psychology, motion, and sandbox helper readiness."""
    root = Path(home).resolve() if home is not None else application_home().resolve()

    # 1. Godot Desktop
    godot_bin = _find_godot_binary(root)
    project_file = root / "apps/desktop/project.godot"
    godot_ready = godot_bin is not None and project_file.is_file()

    # 2. Telegram Adapter & Single-Owner Binding
    tg_pkg = importlib.util.find_spec("telegram") is not None
    tg_adapter = importlib.util.find_spec("services.core.adapters.telegram") is not None
    tg_life = importlib.util.find_spec("services.core.chatbot.telegram_life") is not None
    from packages.protocol.contracts.personal_owner import PersonalOwner
    owner_bound = PersonalOwner.configured() is not None

    # 3. Qwen3-TTS
    from services.voice.qwen import assets_ready, trained_luna_speaker
    qwen_ready = assets_ready()
    luna_speaker_installed = trained_luna_speaker().is_file()

    # 4. Psychology (Emotion & Relationship Reasoning)
    psych_ready = True
    try:
        from packages.plugins.psychology import PsychologyPlugin, RoleStateStore, SocialReasoner
        assert PsychologyPlugin and RoleStateStore and SocialReasoner
    except Exception:
        psych_ready = False

    # 5. Desktop Motion & Gaze
    motion_ready = True
    try:
        from services.desktop_bridge.bridge import KWinBridge
        from services.desktop_bridge.gaze import GazeBridge
        from services.desktop_bridge.motion import Rect, Walk
        assert KWinBridge and GazeBridge and Rect and Walk
    except Exception:
        motion_ready = False

    # 6. Codex Sandbox Helper (strict fail-closed production check)
    sandbox_ready = False
    sandbox_detail = ""
    try:
        from services.tool_gateway.codex_sandbox import CodexSandboxConfig, CodexSandboxRunner
        verified = CodexSandboxRunner(CodexSandboxConfig.from_env()).verify()
        sandbox_ready = True
        sandbox_detail = f"verified:{verified.sha256[:12]}"
    except Exception as exc:
        sandbox_detail = type(exc).__name__

    return {
        "godot_desktop": {
            "ready": godot_ready,
            "godot_binary_found": godot_bin is not None,
            "project_present": project_file.is_file(),
        },
        "telegram": {
            "ready": tg_pkg and tg_adapter and tg_life,
            "sdk_installed": tg_pkg,
            "adapter_present": tg_adapter,
            "character_life_present": tg_life,
            "personal_owner_configured": owner_bound,
        },
        "qwen3_tts": {
            "ready": qwen_ready,
            "base_assets_ready": qwen_ready,
            "custom_luna_speaker_installed": luna_speaker_installed,
        },
        "psychology": {
            "ready": psych_ready,
        },
        "motion": {
            "ready": motion_ready,
        },
        "sandbox_helper": {
            "ready": sandbox_ready,
            "detail": sandbox_detail,
        },
    }
