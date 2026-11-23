"""Exercise the real 3D scene, its local preview and its WebSocket UI."""

from concurrent.futures import Future
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
from threading import Thread

import pytest
from websockets.sync.server import serve

from apps.desktop.launcher import find_godot

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


@pytest.fixture(scope="module")
def desktop_project(tmp_path_factory):
    engine = find_godot(os.environ.get("GODOT_BIN"))
    if not engine:
        pytest.skip("Set GODOT_BIN to the Godot 4.7.2 executable.")
    work = tmp_path_factory.mktemp("godot")
    project = work / "apps/desktop"
    shutil.copytree(ROOT / "apps/desktop", project, symlinks=True, ignore=shutil.ignore_patterns(".godot"))
    shutil.copytree(ROOT / "assets", work / "assets")
    command = [engine, "--headless", "--path", str(project)]
    env = {
        **os.environ,
        "XDG_DATA_HOME": str(work / "data"),
        "XDG_CONFIG_HOME": str(work / "config"),
        "XDG_CACHE_HOME": str(work / "cache"),
        "ANGELA_AVATAR_PATH": "",
        "ANGELA_DESKTOP_TOKEN": "",
        "ANGELA_MOTION_DIR": "",
    }
    result = subprocess.run([*command, "--import"], env=env, capture_output=True, timeout=60, text=True)
    assert result.returncode == 0 and "ERROR:" not in result.stderr, result.stderr
    return command, env


def test_godot_desktop_event_flow(desktop_project):
    command, env = desktop_project
    finished = Future()

    def peer(socket):
        def expect(kind, **payload):
            assert json.loads(socket.recv(timeout=10)) == {"type": kind, "payload": payload}

        def emit(kind, **payload):
            socket.send(json.dumps({"type": kind, "payload": payload}, ensure_ascii=False))

        try:
            expect("session.hello", token="integration-test-token")
            emit("session.ready")
            expect("chat.send", text="你好 Angela")
            emit("avatar.state", state="thinking")
            emit("avatar.action", action="walk")
            emit("avatar.state", state="speaking")
            emit("avatar.emotion", emotion="happy")
            emit("speech.start")
            emit("chat.reply", text="你好")
            emit("chat.reply", text="，我們去散步。")
            expect("tool.request", name="write_file", arguments={"path": "notes.md", "content": "line one\nline two"})
            docs = "https://docs.godotengine.org/en/stable/classes/class_skeleton3d.html"
            expect("tool.request", name="fetch_url", arguments={"url": docs})
            first = dict(request_id="first", name="write_file", level="L2",
                         argv=["write_file", "notes.md", "line one\nline two", "create"])
            emit("tool.approval_requested", **first)
            emit("tool.approval_requested", **first)
            network = dict(name="fetch_url", level="L2", argv=["GET", docs])
            emit("tool.approval_requested", request_id="second", **network)
            expect("tool.approval", request_id="first", approved=True)
            expect("tool.approval", request_id="second", approved=False)
            emit("speech.end")
            emit("avatar.state", state="idle")
            emit("tool.result", request_id="second", name="fetch_url", level="L2", status="denied", output="declined", exit_code=None)
            expect("tool.request", name="fetch_url", arguments={"url": "https://docs.python.org/3/library/unittest.html"})
            emit("tool.approval_requested", request_id="third", **network)
            expect("chat.send", text="disconnect")
        except Exception as error:
            finished.set_exception(error)
        else:
            finished.set_result(True)

    with serve(peer, "127.0.0.1", 0, compression=None, close_timeout=1) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            result = subprocess.run(
                [*command, "--script", str(HERE / "godot_desktop_probe.gd")],
                env={**env, "ANGELA_DESKTOP_TOKEN": "integration-test-token",
                     "ANGELA_DESKTOP_PORT": str(server.socket.getsockname()[1])},
                capture_output=True, text=True, timeout=25,
            )
            if finished.done():
                finished.result()
            assert result.returncode == 0 and "Desktop probe passed" in result.stdout, result.stderr
            finished.result(timeout=1)
            assert "ERROR:" not in result.stderr, result.stderr
        finally:
            server.shutdown()
            worker.join(timeout=3)


@pytest.mark.parametrize("private_model", [False, True], ids=["public-glb", "local-vrm"])
def test_standalone_avatar(desktop_project, private_model):
    command, env = desktop_project
    if private_model:
        source = Path(os.environ.get("ANGELA_TEST_VRM", ROOT / "local_assets/Angela-Balzac.vrm"))
        if not source.is_file():
            pytest.skip("Private VRM integration model is not installed.")
        env = {**env, "ANGELA_AVATAR_PATH": str(source.resolve())}
    result = subprocess.run(
        [*command, "--script", str(HERE / "godot_avatar_probe.gd"), "--", "--action=walk", "--emotion=happy"],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0 and "Avatar probe passed" in result.stdout, result.stderr
    assert "ERROR:" not in result.stderr, result.stderr


def test_local_motion_debug_panel(desktop_project):
    command, env = desktop_project
    run = subprocess.run([*command, "--script", str(HERE / "godot_motion_debug_probe.gd")],
                         env=env, capture_output=True, text=True, timeout=20)
    assert run.returncode == 0 and "Motion debug controls passed" in run.stdout, run.stderr
    assert "ERROR:" not in run.stderr, run.stderr


def test_invalid_avatar_attachments_fall_back(desktop_project, tmp_path):
    command, env = desktop_project
    glb = (ROOT / "assets/characters/placeholder/observatory.glb").read_bytes()
    json_end = 20 + struct.unpack_from("<I", glb, 12)[0]
    base = json.loads(glb[20:json_end])
    binary_chunk = glb[json_end:]
    by_name = {node["name"]: index for index, node in enumerate(base["nodes"])}
    # Add the hands and feet required by VRM to the small public GLB fixture.
    for side in ("left", "right"):
        for limb, tip in (("LowerArm", "Hand"), ("LowerLeg", "Foot")):
            index = len(base["nodes"])
            name = side + tip
            by_name[name] = index
            base["nodes"].append({"name": name})
            base["nodes"][by_name[side + limb]].setdefault("children", []).append(index)
            base["skins"][0]["joints"].append(index)
    del base["skins"][0]["inverseBindMatrices"]
    human = {name: {"node": index} for name, index in by_name.items() if name not in ("hair", "Observatory")}
    vrm = {
        "specVersion": "1.0", "humanoid": {"humanBones": human},
        "expressions": {"preset": {"happy": {
            "morphTargetBinds": [{"node": by_name["Observatory"], "index": 0, "weight": 1}],
        }}},
    }
    base["extensionsUsed"] = ["VRMC_vrm", "VRMC_springBone"]
    base["extensions"] = {
        "VRMC_vrm": vrm,
        "VRMC_springBone": {"specVersion": "1.0", "springs": [{"joints": [{"node": by_name["hair"]}]}]},
    }

    def write(name, document):
        metadata = json.dumps(document, separators=(",", ":")).encode()
        metadata += b" " * (-len(metadata) % 4)
        size = 20 + len(metadata) + len(binary_chunk)
        header = struct.pack("<4sIII4s", b"glTF", 2, size, len(metadata), b"JSON")
        destination = tmp_path / f"{name}.vrm"
        destination.write_bytes(header + metadata + binary_chunk)
        return str(destination)

    human_path = ("extensions", "VRMC_vrm", "humanoid", "humanBones")
    expression = ("extensions", "VRMC_vrm", "expressions", "preset", "happy")
    bind = (*expression, "morphTargetBinds", 0)
    spring = ("extensions", "VRMC_springBone", "springs", 0)
    cases = [
        ("external-buffer", ("buffers", 0, "uri"), "../outside.bin"),
        ("embedded-script", ("nodes", 0, "extras"), {"script": "unused"}),
        ("unknown-extension", ("nodes", 0, "extensions"), {"Other": {}}),
        ("bad-extension-object", ("extensions", "VRMC_vrm"), []),
        ("bad-humanoid", ("extensions", "VRMC_vrm", "humanoid"), []),
        ("missing-bones", human_path, {"hips": {"node": 0}}),
        ("fractional-bone", (*human_path, "hips", "node"), 0.5),
        ("negative-bone", (*human_path, "hips", "node"), -1),
        ("huge-bone", (*human_path, "hips", "node"), 2**80),
        ("wrong-bone-type", (*human_path, "hips", "node"), "0"),
        ("non-bone-node", (*human_path, "head", "node"), by_name["Observatory"]),
        ("repeated-bone", (*human_path, "head", "node"), by_name["hips"]),
        ("invalid-joint", ("skins", 0, "joints", 0), -1),
        ("cyclic-rig", ("nodes", by_name["head"], "children"), [by_name["hips"]]),
        ("bad-spring", (*spring, "joints"), {}),
        ("bad-spring-joint", (*spring, "joints", 0, "node"), -1),
        ("bad-expression", expression, []),
        ("missing-expression-mesh", (*bind, "node"), by_name["hips"]),
        ("huge-morph-index", (*bind, "index"), 2**80),
        ("negative-morph-index", (*bind, "index"), -1),
        ("invalid-morph-weight", (*bind, "weight"), "0.5"),
    ]
    paths = [write("control", base)]
    for name, keys, value in cases:
        document = deepcopy(base)
        target = document
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value
        paths.append(write(name, document))
    malformed = tmp_path / "unreadable-json.vrm"
    contents = bytearray(Path(paths[0]).read_bytes())
    contents[20] = ord("!")
    malformed.write_bytes(contents)
    paths.append(str(malformed))

    result = subprocess.run(
        [*command, "--script", str(HERE / "godot_avatar_fallback_probe.gd"), "--", *paths],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0 and "Avatar attachment checks passed" in result.stdout, result.stderr
    assert "ERROR:" not in result.stderr, result.stderr


def test_autonomous_task_approval_via_live_godot(desktop_project, tmp_path, monkeypatch):
    import asyncio
    import sys

    from services.core.agent import DesktopAgent
    from services.orchestrator.ipc import AgentUnavailable, request

    command, env = desktop_project
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("ANGELA_GUARDIAN_PORT", raising=False)

    async def exercise():
        service = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "services.orchestrator", "serve",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        agent = DesktopAgent("orchestration-test", mock=True)
        try:
            async with asyncio.timeout(10):
                while True:
                    if service.returncode is not None:
                        raise AssertionError((await service.stdout.read()).decode())
                    try:
                        await request("list")
                        break
                    except AgentUnavailable:
                        await asyncio.sleep(.05)
            port = await agent.start(0)
            child = await asyncio.create_subprocess_exec(*command, "--script", str(HERE / "godot_agent_probe.gd"),
                env={**env, "ANGELA_HOME": str(tmp_path), "ANGELA_DESKTOP_TOKEN": "orchestration-test",
                     "ANGELA_DESKTOP_PORT": str(port)}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            try:
                output, _ = await asyncio.wait_for(child.communicate(), timeout=43)
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            assert child.returncode == 0 and b"Autonomous task approved and completed" in output, output.decode()
            assert b"ERROR:" not in output, output.decode()
            assert (tmp_path / "tool_workspace/note.md").read_text() == "hello"
            task, = await request("list")
            assert task["state"] == "completed"
        finally:
            await agent.close()
            if service.returncode is None:
                service.terminate()
            await asyncio.wait_for(service.wait(), 10)
    asyncio.run(exercise())


@pytest.mark.parametrize("private_model", [False, True], ids=["public-glb", "local-vrm"])
def test_procedural_layers(desktop_project, private_model):
    command, env = desktop_project
    model = (Path(os.environ.get("ANGELA_TEST_VRM", ROOT / "local_assets/Angela-Balzac.vrm"))
             if private_model else ROOT / "assets/characters/placeholder/observatory.glb")
    if not model.exists():
        pytest.skip("The requested integration model is not installed")
    result = subprocess.run(
        [*command, "--script", str(HERE / "godot_procedural_probe.gd")],
        env={**env, "ANGELA_PROBE_RIG": str(model.resolve())},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0 and "Procedural layers passed" in result.stdout, result.stderr
    assert "ERROR:" not in result.stderr, result.stderr


@pytest.mark.parametrize("private_model", [False, True], ids=["source-glb", "source-vrm"])
def test_quaternius_anatomical_retarget(desktop_project, private_model):
    command, env = desktop_project
    if private_model:
        vrm = Path(os.getenv("ANGELA_TEST_VRM", ROOT / "local_assets/Angela-Balzac.vrm"))
        if not vrm.is_file():
            pytest.skip("Local VRM is unavailable")
        env = dict(env, ANGELA_AVATAR_PATH=str(vrm.resolve()))
    run = subprocess.run([*command, "--script", str(HERE / "godot_quaternius_probe.gd")],
                         env=env, capture_output=True, text=True, timeout=20)
    assert run.returncode == 0 and "Reference motions passed" in run.stdout and "ERROR:" not in run.stderr, run.stderr


def test_private_pigtails_settle_after_sitting(desktop_project):
    # This local fixture supplies long authored VRM spring chains and the seated retarget.
    model = ROOT / "local_assets/Angela-Balzac.vrm"
    if not model.is_file():
        pytest.skip("Private spring-rig fixture is not installed")
    command, env = desktop_project
    result = subprocess.run(
        [*command, "--fixed-fps", "24", "--quit-after", "500", "--script", str(HERE / "godot_spring_settle_probe.gd")],
        env={**env, "ANGELA_AVATAR_PATH": str(model)}, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0 and "Hair settled:" in result.stdout and "ERROR:" not in result.stderr, result.stderr
