"""KDE Plasma (KWin, Wayland) integration for the desktop overlay.

Each feature is one small KWin script bound to the launched Godot process:
- keep_above: keeps Angela's window above other windows.
- motion: lets Angela take short walks along the desktop; KWin moves the window
  only in steps this process confirms (see ``motion.Walk``).
- gaze: reports where the pointer is relative to Angela's window, so her eyes follow it.
"""
from .bridges import GazeBridge, KeepAbove, MotionBridge
from .script import BridgeUnavailable, KWinScript

__all__ = ["BridgeUnavailable", "GazeBridge", "KWinScript", "KeepAbove", "MotionBridge"]
