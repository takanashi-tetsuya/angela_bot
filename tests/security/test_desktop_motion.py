from dataclasses import replace
import json

import pytest

from services.desktop_bridge import KWinBridge
from services.desktop_bridge.motion import Rect, Walk


@pytest.mark.parametrize("values", [[True, 2, 10, 20], [0, 0, 0, 2], [10**400, 0, 2, 2],
                                    [float("nan"), 0, 10, 10], [10, 10, 5]])
def test_rectangle_requires_finite_logical_coordinates(values):
    with pytest.raises(ValueError):
        Rect.parse(values)


def test_limits_walk_to_current_output_with_negative_origin_and_cooldown():
    area = Rect(-800, 20, 800, 580)
    frame = Rect(-103, 42, 100, 200)
    walk = Walk()
    assert walk.begin(frame, area, 0)
    for step in range(8):
        x = walk.advance(frame, area, step * .15)
        assert x == frame.x - 12
        frame = replace(frame, x=x)
        assert area.contains(frame)
        assert walk.advance(frame, area, step * .15 + .02) is None
    assert not walk.confirmed and walk.goal is None
    assert not walk.begin(frame, area, 4.999)
    assert walk.begin(frame, area, 5)
    assert walk.advance(frame, area, 5) == frame.x + 12


@pytest.mark.parametrize("change", ["move", "resize", "work_area", "timeout"])
def test_changes_to_actual_compositor_state_cancel_an_in_progress_walk(change):
    area = Rect(0, 0, 1000, 700)
    frame = Rect(70, 90, 200, 100)
    walk = Walk()
    assert walk.begin(frame, area, 5)
    frame = replace(frame, x=walk.advance(frame, area, 5))
    if change == "move":
        frame = replace(frame, y=frame.y + 1)
    if change == "resize":
        frame = replace(frame, w=frame.w + 1)
    if change == "work_area":
        area = replace(area, x=area.x + 1)
    assert walk.advance(frame, area, 8.1 if change == "timeout" else 5.15) is None
    assert not walk.confirmed and walk.goal is None


def test_only_bound_pid_and_literal_walk_are_accepted(tmp_path):
    bridge = KWinBridge()
    bridge._pid = 1
    bridge.directory = tmp_path
    frame = dict(pid=1, frame=[50, 50, 200, 200], area=[0, 0, 1200, 600])
    for pid in [True, 2]:
        with pytest.raises(ValueError):
            bridge._next(json.dumps(dict(frame, pid=pid)))
    (tmp_path / "walk").write_text("move 500,500")
    assert bridge._next(json.dumps(frame)) == ""
    (tmp_path / "walk").write_text("walk")
    assert json.loads(bridge._next(json.dumps(frame))) == 62
    (tmp_path / "cancel").touch()
    assert bridge._next(json.dumps(dict(frame, frame=[62, 50, 200, 200]))) == ""
    assert bridge._walk.goal is None


def test_short_walk_still_reports_confirmed_motion():
    walk = Walk()
    frame, area = Rect(0, 0, 200, 200), Rect(0, 0, 205, 200)
    assert walk.begin(frame, area, 0)
    assert walk.advance(frame, area, 0) == 5
    at_goal = replace(frame, x=5)
    assert walk.advance(at_goal, area, .15) is None and walk.confirmed
    assert walk.advance(at_goal, area, .30) is None and not walk.confirmed


def test_fractional_compositor_geometry_survives_binary_rounding():
    walk = Walk()
    area = Rect(-800, 0, 800, 600)
    frame = Rect.parse([-627.55555555555, 30, 100.00000000000001, 200])
    assert walk.begin(frame, area, 0)
    for step in range(8):
        x = walk.advance(frame, area, step * .15)
        assert x is not None
        frame = Rect.parse([x + 1e-11, 30.0, 99.99999999999998, 200.0])
    assert walk.advance(frame, area, 1.2) is None and walk.goal is None


def test_step_method_checks_unique_dbus_sender():
    from dbus_next import Message, MessageType
    bridge = KWinBridge()
    bridge._kwin, bridge._pid = ":1.42", 321
    msg = Message(path="/Motion", interface="org.angela.DesktopMotion", member="Step", sender=":1.43",
                  serial=1, signature="s", body=["{}"])
    result = bridge._message(msg)
    assert result.message_type == MessageType.ERROR and result.error_name == "org.angela.Denied"


def test_readonly_gaze_accepts_only_bound_relative_samples(tmp_path):
    from dbus_next import Message, MessageType
    from services.desktop_bridge import GazeBridge

    gaze = GazeBridge()
    gaze.directory, gaze._kwin, gaze._pid = tmp_path, ":1.42", 321
    def send(sender, pid, x, y):
        return gaze._message(Message(path="/Gaze", interface="org.angela.DesktopGaze", member="Observe",
            signature="s", sender=sender, serial=1, body=[f"{pid} {x} {y}"]))
    assert send(":1.43", 321, 0, 0).message_type == MessageType.ERROR
    assert send(":1.42", 322, 0, 0).message_type == MessageType.ERROR
    assert send(":1.42", 321, -32768, 0).message_type == MessageType.ERROR
    assert send(":1.42", 321, "NaN", 0).message_type == MessageType.ERROR
    assert send(":1.42", 321, 2, "20 extra").message_type == MessageType.ERROR
    assert not (tmp_path/"sample").exists()
    assert send(":1.42", 321, 2000, -300).message_type == MessageType.METHOD_RETURN
    assert (tmp_path/"sample").read_text() == "1 2000 -300"
    assert send(":1.42", 321, 1, 2).message_type == MessageType.METHOD_RETURN
    assert (tmp_path/"sample").read_text() == "1 2000 -300"
    motion = Message(path="/Motion", interface="org.angela.DesktopMotion", member="Step", sender=":1.42",
                     serial=1, signature="s", body=["{}"])
    assert gaze._message(motion) is None
