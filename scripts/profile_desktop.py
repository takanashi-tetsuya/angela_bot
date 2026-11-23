"""Measure the real Wayland desktop renderer. Outputs sampled RSS, FPS and per-client graphics-engine usage."""
import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import tempfile
from threading import Timer

from apps.desktop.wayland_input import prepare_input_region

ROOT = Path(__file__).resolve().parents[1]


def process_sample(pid):
    proc = Path(f"/proc/{pid}")
    rss_line = re.search(r"^VmRSS:\s+(\d+) kB", (proc / "status").read_text(), re.M)
    clients = {}
    for info in (proc / "fdinfo").iterdir():
        try:
            fields = dict(line.split(":", 1) for line in info.read_text().splitlines() if ":" in line)
        except FileNotFoundError:
            continue
        if "drm-client-id" in fields and "drm-engine-gfx" in fields:
            value = re.fullmatch(r"\s*(\d+) ns", fields["drm-engine-gfx"])
            if value:
                clients[(fields.get("drm-pdev"), fields["drm-client-id"])] = int(value[1])
    return int(rss_line[1]) / 1024, sum(clients.values()) if clients else None


def summary(samples):
    phases = defaultdict(list)
    for before, now in zip(samples, samples[1:]):
        if now["phase"] != before["phase"] or before["phase_ms"] < 1000:
            continue
        interval = now["ms"] - before["ms"]
        fps = (now["frames"] - before["frames"]) * 1000 / interval
        busy = None
        if now["gfx_ns"] is not None and before["gfx_ns"] is not None:
            busy = (now["gfx_ns"] - before["gfx_ns"]) / (interval * 10000)
        phases[now["phase"]].append((fps, busy))
    result = {}
    for phase, values in phases.items():
        busy = [v[1] for v in values if v[1] is not None]
        result[phase] = {"fps_median": round(median(v[0] for v in values), 2),
                         "gpu_gfx_percent_median": round(median(busy), 3) if busy else None}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--avatar", type=Path)
    parser.add_argument("--godot", type=Path, default=os.environ.get("GODOT_BIN") or ROOT / ".venv/bin/godot")
    parser.add_argument("--report", type=Path, help="save all samples and the summary as JSON")
    options = parser.parse_args()
    if options.seconds < 20:
        parser.error("--seconds must be at least 20")
    with tempfile.TemporaryDirectory(prefix="angela-render-") as directory:
        work = Path(directory)
        project = work / "project"
        shutil.copytree(ROOT / "apps/desktop", project, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
        shutil.copy2(Path(__file__).with_name("desktop_profile.gd"), project)
        env = os.environ.copy()
        for name in list(env):
            if name.startswith("ANGELA_") or name == "DISPLAY":
                del env[name]
        for name in ("DATA", "CONFIG", "STATE", "CACHE"):
            env[f"XDG_{name}_HOME"] = str(work / name.lower())
        env["ANGELA_PROFILE_SECONDS"] = str(options.seconds)
        if options.avatar:
            env["ANGELA_AVATAR_PATH"] = str(options.avatar.resolve(strict=True))
        engine = options.godot.resolve(strict=True)
        prepare_input_region(engine, project)
        env["GODOT_WAYLAND_DISABLE_LIBDECOR"] = "1"
        command = [str(engine), "--path", str(project)]
        subprocess.run([*command, "--headless", "--import"], env=env, check=True, stdout=subprocess.DEVNULL)
        samples = []
        device = None
        with subprocess.Popen([*command, "--single-window", "--display-driver", "wayland", "--audio-driver", "Dummy",
                               "--script", "res://desktop_profile.gd"], env=env, stdout=subprocess.PIPE,
                              text=True) as child:
            deadline = Timer(options.seconds + 45, child.kill)
            deadline.start()
            try:
                for line in child.stdout:
                    if line.startswith("DEVICE "):
                        device = line[7:].strip()
                    elif line.startswith("FRAME "):
                        sample = json.loads(line[6:])
                        sample["rss_mib"], sample["gfx_ns"] = process_sample(child.pid)
                        samples.append(sample)
            finally:
                deadline.cancel()
                if not samples or samples[-1]["ms"] < (options.seconds - 2) * 1000:
                    child.terminate()
            if child.wait() or not device or len(samples) < 4:
                raise RuntimeError("Godot did not complete the profiling run")
    first_warm = [s["rss_mib"] for s in samples if 15000 <= s["ms"] <= 30000]
    tail = [s["rss_mib"] for s in samples if s["ms"] >= samples[-1]["ms"] - 15000]
    report = {"device": device, "duration_s": options.seconds, "phases": summary(samples),
              "rss_peak_mib": max(s["rss_mib"] for s in samples),
              "rss_first_warm_median_mib": median(first_warm) if first_warm else None,
              "rss_last_15s_median_mib": median(tail)}
    print(json.dumps(report, indent=2))
    if options.report:
        options.report.write_text(json.dumps({**report, "samples": samples}, indent=2) + "\n")


if __name__ == "__main__":
    main()
