"""Private, per-launch KWin integration for Angela's own Wayland surface."""
from .bridge import KWinBridge
from .gaze import GazeBridge
from .kwin_script import BridgeUnavailable, KeepAbove

__all__ = ["BridgeUnavailable", "GazeBridge", "KeepAbove", "KWinBridge"]
