"""Drive native Godot's negotiated action protocol and measure the actual joint pose."""
from concurrent.futures import Future
import json
from pathlib import Path
import re
import subprocess
from threading import Thread

from websockets.sync.server import serve
from tests.integration.test_godot_desktop import desktop_project


def test_headless_avatar_capabilities_interruptions_and_stretch(desktop_project):
    command, env = desktop_project
    checked = Future()
    def peer(ws):
        try:
            def receive(kind):
                while True:
                    frame = json.loads(ws.recv(timeout=8))
                    if frame["type"] == kind:
                        return frame["payload"]
            def send(kind, **payload):
                ws.send(json.dumps({"type": kind, "payload": payload}))
            def perform(i, action, duration=2, priority=20):
                send("autonomy.perform", id=f"{i:032x}", action=action, duration=duration,
                     target="room", priority=priority, interruptible=True)
            def receipt(i, status):
                row = receive("autonomy.result")
                assert (row["id"], row["status"]) == (f"{i:032x}", status), row
            assert "autonomy.v1" in ws.request.headers["X-Angela-Features"]
            assert receive("session.hello") == {"token": "test-autonomy"}
            send("session.ready")
            send("autonomy.supported")
            assert set(receive("autonomy.ready")["actions"]) == {"idle", "observe", "rest", "sit", "stretch"}
            perform(1, "walk")
            receipt(1, "unavailable")
            perform(2, "observe", duration=10)
            receipt(2, "started")
            perform(3, "stretch", priority=90)
            receipt(2, "interrupted")
            receipt(3, "started")
            receipt(3, "completed")
            perform(3, "stretch")  # A retransmitted command cannot start a second stretch.
            receipt(3, "completed")
            perform(4, "sit", duration=15)
            receipt(4, "started")
            send("autonomy.cancel", id=f"{4:032x}")
            receipt(4, "interrupted")
            perform(5, "rest")
            receipt(5, "started")
            checked.set_result(True)
        except Exception as error:
            checked.set_exception(error)

    with serve(peer, "127.0.0.1", 0) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        project_env = dict(env, ANGELA_DESKTOP_TOKEN="test-autonomy",
                           ANGELA_DESKTOP_PORT=str(server.socket.getsockname()[1]))
        probe = Path(__file__).with_name("godot_autonomy_motion_probe.gd")
        try:
            result = subprocess.run([*command, "--script", str(probe)], env=project_env, timeout=18,
                                    text=True, capture_output=True)
            assert checked.result(timeout=1)
            assert result.returncode == 0 and "ERROR:" not in result.stderr, result.stderr
            assert "OFFLINE_ACTIVE true" in result.stdout, result.stdout
            assert all(f"OFFLINE_TAP {i} {emotion}" in result.stdout for i, emotion in
                       enumerate(("curious","happy","confused"), start=1)), result.stdout
            assert "STRETCH_WITHOUT_ARM false" in result.stdout
            assert "NO_HEAD_FALLBACK true" in result.stdout
            assert "GAIT_SPEED_RATIO 2" in result.stdout
            angle = re.search(r"STRETCH_ARM_DEGREES (\S+)", result.stdout)
            assert angle and float(angle[1]) > 6, result.stdout
            print("measured upper arm excursion", angle[1], "degrees")
        finally:
            server.shutdown()
            worker.join(timeout=2)
