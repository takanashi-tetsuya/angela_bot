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


def test_ticketed_walk_reports_compositor_displacement_and_yields_to_manual_drag(tmp_path, monkeypatch):
    from services.desktop_bridge import bridge as module

    now = 10.0
    monkeypatch.setattr(module, "monotonic", lambda: now)
    runtime = KWinBridge()
    runtime.directory, runtime._pid = tmp_path, 321
    data = dict(pid=321, frame=[48, 64, 350, 500], area=[0, 0, 1240, 810], dragging=False)
    (tmp_path / "walk").write_text("walk 9")
    assert json.loads(runtime._next(json.dumps(data))) == 60
    assert (tmp_path / "status").read_text() == "9 pending"
    now += .15
    data["frame"][0] = 60
    assert json.loads(runtime._next(json.dumps(data))) == 72
    assert (tmp_path / "status").read_text() == "9 walking"
    now += .15
    data["dragging"] = True
    assert runtime._next(json.dumps(data)) == ""
    assert (tmp_path / "status").read_text() == "9 interrupted"
    assert (tmp_path / "presence").read_text() == "dragging"
    data["dragging"] = False
    (tmp_path / "walk").write_text("walk 10")
    assert runtime._next(json.dumps(data)) == ""
    assert (tmp_path / "status").read_text() == "10 unavailable"  # cooldown still applies
    assert (tmp_path / "presence").read_text() == "ready"


def test_approach_revalidates_output_identity_and_rejects_unmapped_targets(tmp_path):
    runtime = KWinBridge()
    runtime.directory, runtime._pid = tmp_path, 321
    observation = dict(pid=321, frame=[-970, 80, 350, 500], area=[-1000, 0, 1000, 750],
                       output={"name":"DP-2", "geometry":[-1000, 0, 1000, 800]})
    def request(ticket, display, x):
        (tmp_path / "approach").write_text(json.dumps(dict(ticket=ticket, display=display, x=x, y=.9)))
        return runtime._next(json.dumps(observation))
    assert request(1, "HDMI-A-1", .8) == ""
    assert request(2, "DP-2", 1.01) == ""
    assert (tmp_path / "status").read_text() == "2 unavailable"
    target = json.loads(request(3, "DP-2", .8))
    assert target[0] > -970 and target[1] > 80
    observation["frame"][:2] = target
    observation["output"]["name"] = "another-output"
    assert runtime._next(json.dumps(observation)) == ""
    assert (tmp_path / "status").read_text() == "3 interrupted"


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


def test_approach_boxes_require_valid_finite_bounds_around_focus(tmp_path):
    bridge = KWinBridge()
    bridge.directory, bridge._pid = tmp_path, 113
    observation = json.dumps(dict(pid=113, frame=[10, 10, 350, 500], area=[0, 0, 1000, 800],
                                  output={"name":"DP-1", "geometry":[0, 0, 1000, 800]}))
    invalid = ([], [0, 0, 1], [-1, 0, 1, 1], [0, True, 1, 1], [0, 0, 1, float("nan")],
               [.6, .2, .59, .7], [0, 0, .49, .5], [0, 0, 1, 1.1])
    for ticket, bounds in enumerate(invalid, 1):
        (tmp_path / "approach").write_text(json.dumps(dict(ticket=ticket, display="DP-1", x=.5, y=.5, box=bounds)))
        assert bridge._next(observation) == ""
        assert (tmp_path / "status").read_text() == f"{ticket} unavailable"


def test_tight_side_prefers_the_whole_object_to_a_point():
    walk = Walk()
    frame, area = Rect(260, 10, 350, 500), Rect(0, 0, 900, 600)
    assert walk.begin(frame, area, 2., (480, 320), (358, 0, 900, 600))
    assert walk.clears_box
    assert walk.goal + frame.w <= 358 and 0 <= walk.goal < 9


def test_neighbor_masks_never_grant_movement_and_expire_on_separation(tmp_path):
    bridge = KWinBridge()
    bridge.directory, bridge._pid = tmp_path, 123
    data = dict(pid=123, frame=[-45, 40, 300, 420], area=[0,0,992,648],
                output={"name":"RIGHT", "geometry":[0,0,992,648]},
                masks=[["LEFT", .96,.1,1.,.6]])
    assert bridge._next(json.dumps(data)) == ""
    assert bridge.observed_surface()["masks"] == {"LEFT":(.96,.1,1.,.6)}
    assert "masks" not in json.loads((tmp_path / "surface").read_text())
    (tmp_path / "approach").write_text(json.dumps(dict(ticket=23, display="LEFT", x=.98,y=.32)))
    assert bridge._next(json.dumps(data)) == ""
    assert (tmp_path / "status").read_text() == "23 unavailable"
    for invalid in (["RIGHT",0,0,.5,.5], ["LEFT",-.1,0,1,.4], ["LEFT",.5,.5,.5,.6]):
        with pytest.raises(ValueError):
            bridge._next(json.dumps(dict(data,masks=[invalid])))
    bridge._next(json.dumps(dict(data,frame=[12,40,300,420],masks=[])))
    assert bridge.observed_surface()["masks"] == {}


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
