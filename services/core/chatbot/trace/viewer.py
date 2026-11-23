"""wxPython live viewer for one append-only conversation trace."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any

import wx


def _pretty(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _readable(value: Any) -> str:
    """Render nested trace data without JSON-escaping prompt line breaks.

    The JSONL log, raw-event page, and Markdown export still use ``_pretty``.
    This view only changes presentation; it never decodes a literal ``\\n``
    in model content into a line break or edits the recorded payload.
    """
    lines: list[str] = []

    def append(item: Any, indent: int = 0, name: str | None = None) -> None:
        prefix = "  " * indent
        if isinstance(item, dict):
            if name is not None:
                lines.append(f"{prefix}{name}:")
                indent += 1
            if not item:
                lines.append(f"{'  ' * indent}{{}}")
            for key, child in item.items():
                append(child, indent, str(key))
        elif isinstance(item, list):
            if name is not None:
                lines.append(f"{prefix}{name} ({len(item)}):")
                indent += 1
            if not item:
                lines.append(f"{'  ' * indent}[]")
            for index, child in enumerate(item, start=1):
                append(child, indent, f"[{index}]")
        elif isinstance(item, str):
            if "\n" in item:
                if name is not None:
                    lines.append(f"{prefix}{name}:")
                    prefix += "  "
                lines.extend(prefix + line for line in item.split("\n"))
            elif name is not None:
                lines.append(f"{prefix}{name}: {item}")
            else:
                lines.append(prefix + item)
        else:
            value_text = json.dumps(item, ensure_ascii=False, default=str)
            lines.append(f"{prefix}{name}: {value_text}" if name is not None
                         else prefix + value_text)

    if value is not None:
        append(value)
    return "\n".join(lines)


def _detail_field(parent: wx.Window) -> wx.TextCtrl:
    # Character wrapping handles long Chinese prompts without spaces. The raw
    # event tab remains available for exact JSON copying and Markdown export.
    wrap = getattr(wx, "TE_CHARWRAP", getattr(wx, "TE_WORDWRAP", 0))
    return wx.TextCtrl(parent, style=wx.TE_MULTILINE | wx.TE_READONLY | wrap)


def _display_events(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Combine one model's send/return events into one updating hop."""
    rows: list[dict[str, Any]] = []
    calls: dict[str, dict[str, Any]] = {}
    for event in records:
        call_id = event.get("call_id") or ""
        kind = event.get("kind")
        if call_id and kind in {"model_response", "model_error"} and call_id in calls:
            row = calls[call_id]
            row["status"] = event.get("status", "completed")
            row["reply"] = event.get("data")
            row["finished"] = event
            continue
        row = dict(event)
        if call_id and kind == "model_request":
            calls[call_id] = row
        rows.append(row)
    return rows


def _message_text(value: Any) -> str:
    """Read both the current text-only and newer per-message turn records."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "content", "caption"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return item
        if value.get("image_count"):
            return "[圖片訊息]"
    return ""


def _conversation_entries(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One selectable row per real user message; all rows retain their turn ID.

    Older traces only stored a combined ``text`` field. Their turn remains one
    selectable row, so opening past recordings does not require migration.
    """
    order: list[str] = []
    first_event: dict[str, dict[str, Any]] = {}
    starts: dict[str, dict[str, Any]] = {}
    for event in records:
        turn_id = str(event.get("turn_id") or "system")
        if turn_id not in first_event:
            order.append(turn_id)
            first_event[turn_id] = event
        if event.get("kind") == "turn" and event.get("status") == "started":
            starts.setdefault(turn_id, event)

    entries: list[dict[str, Any]] = []
    turn_number = 0
    for turn_id in order:
        if turn_id == "system":
            entries.append({
                "key": (turn_id, -1), "turn_id": turn_id,
                "kind": "system", "label": "⚙ 系統事件",
            })
            continue
        turn_number += 1
        start = starts.get(turn_id, first_event[turn_id])
        data = start.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        supplied = data.get("messages")
        messages = (
            [_message_text(item) for item in supplied]
            if isinstance(supplied, list) else []
        )
        if not messages:
            messages = [_message_text(data.get("text")) or str(start.get("label") or "使用者訊息")]
        count = len(messages)
        for index, message in enumerate(messages):
            summary = " ".join(message.split()) or "[空白訊息]"
            entries.append({
                "key": (turn_id, index), "turn_id": turn_id,
                "kind": "message", "message_index": index,
                "label": f"#{turn_number} · {index + 1}/{count}  {summary[:46]}",
            })
    return entries


def _latest_entry(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Follow the newest user message, without system events stealing focus."""
    return next((entry for entry in reversed(entries) if entry["kind"] == "message"),
                entries[-1] if entries else None)


def _selected_entry(
    entries: list[dict[str, Any]],
    selected_key: tuple[str, int] | None,
    follow_latest: bool,
) -> dict[str, Any] | None:
    if follow_latest or selected_key is None:
        return _latest_entry(entries)
    return next((entry for entry in entries if entry["key"] == selected_key),
                _latest_entry(entries))


class TraceFrame(wx.Frame):
    def __init__(self, path: Path, *, parent_pid: int | None = None):
        super().__init__(None, title="Aevnema TRACE — 即時路由", size=(1460, 850))
        self.path = path
        self.parent_pid = parent_pid
        self.records: list[dict[str, Any]] = []
        self.message_rows: list[dict[str, Any]] = []
        self.selected_message_key: tuple[str, int] | None = None
        self._follow_latest = True
        self.selected_turn = ""
        self._displayed_turn = ""
        self.visible_rows: list[dict[str, Any]] = []
        self._offset = 0
        self._revealed = False
        self._build()
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_timer, self.timer)
        self.timer.Start(120)
        self._read_new()

    def _build(self) -> None:
        root = wx.Panel(self)
        layout = wx.BoxSizer(wx.VERTICAL)
        bar = wx.BoxSizer(wx.HORIZONTAL)
        self.live_label = wx.StaticText(root, label="● 即時監看")
        bar.Add(self.live_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 18)
        bar.Add(wx.StaticText(root, label="篩選："), 0, wx.ALIGN_CENTER_VERTICAL)
        self.search = wx.SearchCtrl(root, style=wx.TE_PROCESS_ENTER)
        bar.Add(self.search, 1, wx.RIGHT, 10)
        self.search.Bind(wx.EVT_TEXT, self._on_search)
        open_button = wx.Button(root, label="開啟紀錄")
        open_button.Bind(wx.EVT_BUTTON, self._open_file)
        bar.Add(open_button, 0, wx.RIGHT, 8)
        export_button = wx.Button(root, label="匯出本輪 Markdown")
        export_button.Bind(wx.EVT_BUTTON, self._export)
        bar.Add(export_button)
        layout.Add(bar, 0, wx.EXPAND | wx.ALL, 10)

        main = wx.SplitterWindow(root, style=wx.SP_LIVE_UPDATE)
        left = wx.Panel(main)
        left_sizer = wx.BoxSizer(wx.VERTICAL)
        left_sizer.Add(wx.StaticText(left, label="訊息（選擇後查看所屬輪次）"), 0, wx.ALL, 6)
        self.turn_list = wx.ListBox(left)
        self.turn_list.Bind(wx.EVT_LISTBOX, self._select_turn)
        left_sizer.Add(self.turn_list, 1, wx.EXPAND)
        left.SetSizer(left_sizer)

        details_split = wx.SplitterWindow(main, style=wx.SP_LIVE_UPDATE)
        middle = wx.Panel(details_split)
        middle_sizer = wx.BoxSizer(wx.VERTICAL)
        middle_sizer.Add(wx.StaticText(middle, label="路由跳點（按實際發生時間）"), 0, wx.ALL, 6)
        self.hops = wx.ListCtrl(
            middle, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.BORDER_SUNKEN
        )
        for index, (name, width) in enumerate(
            (("#", 52), ("+秒", 85), ("狀態", 100), ("路由／呼叫", 390))
        ):
            self.hops.InsertColumn(index, name, width=width)
        self.hops.Bind(wx.EVT_LIST_ITEM_SELECTED, self._select_hop)
        middle_sizer.Add(self.hops, 1, wx.EXPAND)
        middle.SetSizer(middle_sizer)

        right = wx.Panel(details_split)
        right_sizer = wx.BoxSizer(wx.VERTICAL)
        header = wx.BoxSizer(wx.HORIZONTAL)
        header.Add(wx.StaticText(right, label="所選步驟"), 1, wx.ALIGN_CENTER_VERTICAL)
        self.reveal_button = wx.Button(right, label="顯示正文")
        self.reveal_button.Bind(wx.EVT_BUTTON, self._toggle_reveal)
        header.Add(self.reveal_button, 0)
        right_sizer.Add(header, 0, wx.EXPAND | wx.ALL, 6)
        notebook = wx.Notebook(right)
        self.pages: dict[str, wx.TextCtrl] = {}
        for name in ("概覽", "送出", "返回", "原始事件（JSON）"):
            field = _detail_field(notebook)
            notebook.AddPage(field, name)
            self.pages[name] = field
        right_sizer.Add(notebook, 1, wx.EXPAND)
        right.SetSizer(right_sizer)
        details_split.SplitVertically(middle, right, 580)
        main.SplitVertically(left, details_split, 250)
        layout.Add(main, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        self.footer = wx.StaticText(root, label="等待對話…")
        layout.Add(self.footer, 0, wx.ALL, 10)
        root.SetSizer(layout)
        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _on_timer(self, _event: wx.Event) -> None:
        # A trace opened by the chatbot closes when its parent exits, even
        # after an abrupt stop. Manually opened trace files have no parent PID.
        if self.parent_pid is not None and os.getppid() != self.parent_pid:
            self.Close()
            return
        self._read_new()
        for index, row in enumerate(self.visible_rows):
            if row.get("kind") != "model_request" or row.get("finished"):
                continue
            try:
                started = datetime.fromisoformat(str(row["timestamp"]))
                waiting = (datetime.now(timezone.utc) - started).total_seconds()
                self.hops.SetItem(index, 2, f"等待 {max(0.0, waiting):.1f}s")
            except (KeyError, TypeError, ValueError):
                continue

    def _read_new(self) -> None:
        try:
            with self.path.open("r", encoding="utf-8") as stream:
                stream.seek(self._offset)
                changed = False
                while True:
                    position = stream.tell()
                    line = stream.readline()
                    if not line:
                        break
                    if not line.endswith("\n"):
                        stream.seek(position)
                        break
                    self._offset = stream.tell()
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        self.live_label.SetLabel("● 紀錄缺口：無效事件")
                        continue
                    self.records.append(event)
                    changed = True
            if changed:
                self._sync_messages()
                self._refresh()
        except FileNotFoundError:
            self.live_label.SetLabel("● 等待 trace 檔案")
        except OSError as error:
            self.live_label.SetLabel(f"● 讀取失敗：{type(error).__name__}")

    def _sync_messages(self) -> None:
        entries = _conversation_entries(self.records)
        if entries == self.message_rows:
            return
        self.message_rows = entries
        selected = _selected_entry(entries, self.selected_message_key, self._follow_latest)
        self.selected_message_key = selected["key"] if selected else None
        self.selected_turn = selected["turn_id"] if selected else ""
        self.turn_list.Freeze()
        self.turn_list.Clear()
        for entry in entries:
            self.turn_list.Append(entry["label"])
        if selected:
            index = next(index for index, entry in enumerate(entries) if entry["key"] == selected["key"])
            self.turn_list.SetSelection(index)
            if self._follow_latest:
                self.turn_list.EnsureVisible(index)
        self.turn_list.Thaw()

    def _refresh(self) -> None:
        selected = self.hops.GetFirstSelected()
        selected_row = (
            self.visible_rows[selected]
            if self._displayed_turn == self.selected_turn
            and 0 <= selected < len(self.visible_rows) else None
        )
        current_call = selected_row.get("call_id") if selected_row else ""
        current_sequence = selected_row.get("sequence") if selected_row else None
        raw = [
            record for record in self.records
            if (record.get("turn_id") or "system") == self.selected_turn
        ]
        query = self.search.GetValue().casefold().strip()
        self.visible_rows = [
            row for row in _display_events(raw)
            if not query or query in json.dumps(row, ensure_ascii=False).casefold()
        ]
        self._displayed_turn = self.selected_turn
        self.hops.Freeze()
        self.hops.DeleteAllItems()
        for index, row in enumerate(self.visible_rows):
            elapsed = row.get("elapsed_seconds")
            self.hops.InsertItem(index, str(row.get("sequence", "")))
            self.hops.SetItem(index, 1, f"{elapsed:.3f}" if isinstance(elapsed, (float, int)) else "")
            self.hops.SetItem(index, 2, str(row.get("status") or ""))
            self.hops.SetItem(index, 3, str(row.get("label") or ""))
            status = str(row.get("status") or "")
            if status in {"completed", "succeeded"}:
                self.hops.SetItemTextColour(index, wx.Colour(22, 120, 59))
            elif status in {"error", "timeout", "late_discarded"}:
                self.hops.SetItemTextColour(index, wx.Colour(180, 42, 42))
            elif status in {"sending", "started", "retry"}:
                self.hops.SetItemTextColour(index, wx.Colour(160, 106, 0))
            elif status in {"skipped", "cached"}:
                self.hops.SetItemTextColour(index, wx.Colour(110, 110, 110))
        self.hops.Thaw()
        selected_index = next((
            index for index, row in enumerate(self.visible_rows)
            if (current_call and row.get("call_id") == current_call)
            or (current_sequence is not None and row.get("sequence") == current_sequence)
        ), None)
        if selected_index is None and self.visible_rows:
            selected_index = len(self.visible_rows) - 1
        if selected_index is not None:
            self.hops.Select(selected_index)
            self.hops.EnsureVisible(selected_index)
            self._show(self.visible_rows[selected_index])
        calls = sum(row.get("kind") == "model_request" for row in self.visible_rows)
        failures = sum(row.get("status") in {"error", "timeout"} for row in self.visible_rows)
        selected_message = next((
            entry for entry in self.message_rows
            if entry["key"] == self.selected_message_key
        ), None)
        same_turn_messages = sum(
            entry["kind"] == "message" and entry["turn_id"] == self.selected_turn
            for entry in self.message_rows
        )
        message_position = (
            f"第 {selected_message['message_index'] + 1}/{same_turn_messages} 則訊息｜"
            if selected_message and selected_message["kind"] == "message" else ""
        )
        self.footer.SetLabel(
            f"{message_position}本輪 {len(self.visible_rows)} 跳｜模型呼叫 {calls}｜失敗 {failures}"
            f"｜路徑 {self.path}"
        )

    def _show(self, row: dict[str, Any]) -> None:
        data = row.get("data") or {}
        reply = row.get("reply") or {}
        summary = {
            key: value for key, value in row.items()
            if key not in {"data", "reply", "finished"}
        }
        if row.get("finished"):
            summary["completed_at"] = row["finished"].get("timestamp")
        self.pages["概覽"].SetValue(_readable(summary))
        if self._revealed:
            request = data.get("request", data)
            response = reply.get("response", reply) if isinstance(reply, dict) else reply
            self.pages["送出"].SetValue(_readable(request))
            self.pages["返回"].SetValue(_readable(response))
            self.pages["原始事件（JSON）"].SetValue(_pretty(row))
        else:
            for name in ("送出", "返回", "原始事件（JSON）"):
                self.pages[name].SetValue("內容已收起；按右上角「顯示正文」查看。")

    def _select_turn(self, _event: wx.Event) -> None:
        index = self.turn_list.GetSelection()
        if 0 <= index < len(self.message_rows):
            selected = self.message_rows[index]
            self.selected_message_key = selected["key"]
            self.selected_turn = selected["turn_id"]
            newest = _latest_entry(self.message_rows)
            self._follow_latest = newest is not None and selected["key"] == newest["key"]
            self._refresh()
            # Debounced messages intentionally share one route, but focus the
            # received-message hop so choosing another row has a visible cue.
            if selected["kind"] == "message":
                expected = selected["message_index"] + 1
                for hop_index, row in enumerate(self.visible_rows):
                    data = row.get("data") or {}
                    if row.get("kind") == "message_received" and data.get("index") == expected:
                        self.hops.Select(hop_index)
                        self.hops.EnsureVisible(hop_index)
                        self._show(row)
                        break

    def _select_hop(self, event: wx.ListEvent) -> None:
        if 0 <= event.GetIndex() < len(self.visible_rows):
            self._show(self.visible_rows[event.GetIndex()])

    def _on_search(self, _event: wx.Event) -> None:
        self._refresh()

    def _toggle_reveal(self, _event: wx.Event) -> None:
        self._revealed = not self._revealed
        self.reveal_button.SetLabel("收起正文" if self._revealed else "顯示正文")
        index = self.hops.GetFirstSelected()
        if 0 <= index < len(self.visible_rows):
            self._show(self.visible_rows[index])

    def _open_file(self, _event: wx.Event) -> None:
        with wx.FileDialog(
            self, "開啟 trace", wildcard="JSONL (*.jsonl)|*.jsonl",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dialog:
            if dialog.ShowModal() == wx.ID_OK:
                self.path = Path(dialog.GetPath())
                self._offset = 0
                self.records.clear()
                self.message_rows.clear()
                self.selected_message_key = None
                self._follow_latest = True
                self.selected_turn = ""
                self._displayed_turn = ""
                self.turn_list.Clear()
                self._read_new()

    def _export(self, _event: wx.Event) -> None:
        if not self.selected_turn:
            return
        with wx.FileDialog(
            self, "匯出本輪", wildcard="Markdown (*.md)|*.md",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
        ) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            lines = ["# Aevnema 對話 trace", ""]
            for row in self.records:
                if (row.get("turn_id") or "system") != self.selected_turn:
                    continue
                lines.extend([
                    f"## #{row.get('sequence')} {row.get('label')} [{row.get('status')}]",
                    "",
                    f"時間：{row.get('timestamp')}；相對秒數：{row.get('elapsed_seconds')}",
                    "",
                    "```json",
                    _pretty(row.get("data")),
                    "```",
                    "",
                ])
            Path(dialog.GetPath()).write_text("\n".join(lines), encoding="utf-8")

    def _on_close(self, event: wx.CloseEvent) -> None:
        self.timer.Stop()
        event.Skip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watch Aevnema trace events live")
    parser.add_argument("path", type=Path)
    parser.add_argument("--parent-pid", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--smoke", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    app = wx.App(False)
    frame = TraceFrame(options.path, parent_pid=options.parent_pid)
    frame.Show()
    if options.smoke:
        wx.CallLater(700, frame.Close)
    app.MainLoop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
