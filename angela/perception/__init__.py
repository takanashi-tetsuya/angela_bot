"""Optional screen awareness: a screenshot is described once by a vision model and kept only as text."""
from . import screen
from .screen import ScreenReader, build_screen_reader, screen_tools

__all__ = ["ScreenReader", "screen", "build_screen_reader", "screen_tools"]
