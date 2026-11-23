"""Readable trace panes show real line breaks without changing stored JSON."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys
from unittest.mock import patch


def _viewer():
    wx_stub = ModuleType("wx")
    wx_stub.Frame = object
    wx_stub.TE_MULTILINE = 1
    wx_stub.TE_READONLY = 2
    wx_stub.TE_CHARWRAP = 4
    wx_stub.HSCROLL = 8

    class TextCtrl:
        def __init__(self, _parent: object = None, *, style: int = 0):
            self.style = style
            self.value = ""

        def SetValue(self, value: str) -> None:
            self.value = value

    wx_stub.TextCtrl = TextCtrl
    path = Path(__file__).resolve().parents[2] / "services/core/chatbot/trace/viewer.py"
    spec = importlib.util.spec_from_file_location("trace_readability_test_viewer", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"wx": wx_stub}):
        spec.loader.exec_module(module)
    return module, wx_stub


def test_readable_request_preserves_prompt_newlines_and_raw_json() -> None:
    viewer, wx_stub = _viewer()
    request = {
        "model": "Qwen",
        "messages": [
            {"role": "system", "content": "第一行\n第二行"},
            {"role": "user", "content": r"字面的\n符號"},
        ],
    }
    readable = viewer._readable(request)
    assert "content:\n      第一行\n      第二行" in readable
    assert r"字面的\n符號" in readable
    assert r"第一行\n第二行" not in readable
    assert r"第一行\n第二行" in viewer._pretty(request)

    field = viewer._detail_field(object())
    assert field.style & wx_stub.TE_CHARWRAP
    assert not field.style & wx_stub.HSCROLL


def test_visible_pages_are_readable_but_raw_event_is_exact_json() -> None:
    viewer, wx_stub = _viewer()
    pages = {name: wx_stub.TextCtrl() for name in
             ("概覽", "送出", "返回", "原始事件（JSON）")}
    frame = SimpleNamespace(pages=pages, _revealed=True)
    row = {
        "kind": "model_request",
        "data": {"request": {"messages": [
            {"role": "system", "content": "甲\n乙"}
        ]}},
        "reply": {"response": {"content": "丙\n丁"}},
    }
    viewer.TraceFrame._show(frame, row)
    assert "甲\n" in pages["送出"].value
    assert "丙\n" in pages["返回"].value
    assert r"甲\n乙" not in pages["送出"].value
    assert r"甲\n乙" in pages["原始事件（JSON）"].value
    assert pages["原始事件（JSON）"].value == viewer._pretty(row)
