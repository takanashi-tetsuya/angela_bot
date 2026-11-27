"""Build the desktop's native extension against the exact Godot executable in use."""
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


def prepare_input_region(engine, project: Path, *, experimental_microphone: bool = False) -> None:
    sources = Path(__file__).with_name("native")
    addon = project / "addons" / "angela_input"
    addon.mkdir(parents=True, exist_ok=True)
    compiler = shutil.which("c++")
    if not compiler:
        raise RuntimeError("The Wayland desktop needs a C++17 compiler and libwayland-dev.")
    # The official editor emits its own matching C ABI. No SDK checkout or network is needed.
    with TemporaryDirectory(prefix="angela-input-build-") as tmp:
        env = {**os.environ, "XDG_DATA_HOME": tmp, "XDG_CONFIG_HOME": tmp, "XDG_CACHE_HOME": tmp}
        subprocess.run([str(Path(engine).resolve()), "--headless", "--dump-gdextension-interface"],
                       cwd=tmp, env=env, check=True, stdout=subprocess.DEVNULL, timeout=30)
        microphone_flags = []
        if experimental_microphone:
            microphone_flags = ["-DANGELA_EXPERIMENTAL_MICROPHONE", str(sources / "speech_vad.cpp"), "-ldl"]
        subprocess.run([compiler, "-std=c++17", "-O2", "-fPIC", "-shared", "-fvisibility=hidden",
                        "-I", tmp, str(sources / "binding.cpp"), str(sources / "wayland_region.cpp"),
                        *microphone_flags, "-lwayland-client", "-o",
                        str(addon / "input_region.so")], check=True, timeout=60)
    shutil.copyfile(sources / "input_region.gdextension.in", addon / "input_region.gdextension")
    # Launches use a fresh project. Load the addon before the editor starts its import
    # pass, just as a previously imported project's extension list would. Hot-discovery
    # during the first headless import leaves 4.7.2's editor teardown with stale state.
    extensions = project / ".godot" / "extension_list.cfg"
    extensions.parent.mkdir(exist_ok=True)
    entries = extensions.read_text().splitlines() if extensions.exists() else []
    resource = "res://addons/angela_input/input_region.gdextension"
    if resource not in entries:
        extensions.write_text("\n".join([*entries, resource, ""]))
