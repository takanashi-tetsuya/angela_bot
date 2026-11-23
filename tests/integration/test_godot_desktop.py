"""Run the actual Godot scene against a local, scripted event peer."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess

import pytest

from apps.desktop.launcher import find_godot

ROOT = Path(__file__).resolve().parents[2]


def test_godot_desktop_event_flow(tmp_path):
    engine = find_godot(os.environ.get("GODOT_BIN"))
    if not engine:
        pytest.skip("Set GODOT_BIN to a Godot 4 executable to run the desktop integration test.")
    project = tmp_path / "apps" / "desktop"
    shutil.copytree(ROOT / "apps/desktop", project, symlinks=True, ignore=shutil.ignore_patterns(".godot"))
    shutil.copytree(ROOT / "assets", tmp_path / "assets")
    custom_avatar = tmp_path / "private-avatar.png"
    shutil.copyfile(tmp_path / "assets/characters/placeholder/neutral.png", custom_avatar)
    command = [engine, "--headless", "--path", str(project)]
    env = {
        **os.environ,
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "ANGELA_AVATAR_PATH": str(custom_avatar),
        "ANGELA_DESKTOP_TOKEN": "integration-test-token",
    }
    imported = subprocess.run([*command, "--import"], env=env, capture_output=True, timeout=50, text=True)
    assert imported.returncode == 0 and "ERROR:" not in imported.stderr, imported.stderr

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(12)
        env["ANGELA_DESKTOP_PORT"] = str(listener.getsockname()[1])
        probe = Path(__file__).with_name("godot_desktop_probe.gd")
        process = subprocess.Popen(
            [*command, "--script", str(probe)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            connection, _ = listener.accept()
            with connection, connection.makefile("rb") as stream:
                connection.settimeout(10)

                def expect(kind, **payload):
                    line = stream.readline()
                    assert line, "Godot closed the stream before " + kind
                    assert json.loads(line) == {"type": kind, "payload": payload}

                def frame(kind, **payload):
                    return (json.dumps({"type": kind, "payload": payload}, ensure_ascii=False) + "\n").encode()

                expect("session.hello", token=env["ANGELA_DESKTOP_TOKEN"])
                connection.sendall(frame("session.ready"))
                expect("chat.send", text="你好 Angela")
                reply = frame("chat.reply", text="你好")
                split = reply.index("你".encode()) + 1
                connection.sendall(reply[:split])
                connection.sendall(reply[split:] + frame("chat.reply", text="，我們去散步。")
                                   + frame("avatar.state", expression="happy", animation="talk", mouth_open=0.5)
                                   + frame("avatar.state", expression="neutral", animation="idle", mouth_open=0))
                expect("tool.request", name="system_name")
                expect("tool.request", name="utc_time")
                first = frame("tool.approval_requested", request_id="first", name="system_name", argv=["uname"])
                second = frame("tool.approval_requested", request_id="second", name="utc_time", argv=["date", "-u"])
                connection.sendall(first + first + second)
                expect("tool.approval", request_id="first", approved=True)
                expect("tool.approval", request_id="second", approved=False)
                connection.sendall(frame("tool.result", request_id="second", name="utc_time", status="denied", output="declined"))
                expect("tool.request", name="system_name")
                connection.sendall(frame("tool.approval_requested", request_id="third", name="system_name", argv=["uname"]))
                expect("chat.send", text="disconnect")
            output, _ = process.communicate(timeout=12)
            assert process.returncode == 0 and "Desktop probe passed" in output, output
            assert "ERROR:" not in output, output
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
