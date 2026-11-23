"""Replay Angela's production skeleton offline using fixed animation timesteps."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import resource
import shutil
from statistics import median
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CASES = ["A", "B", "C_early", "C", "C_late", "D", "E"]


def materialize(work, revision):
    if revision:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"], cwd=ROOT, text=True
        ).strip()
        source = subprocess.check_output(
            ["git", "archive", "--format=tar", commit, "--", "apps/desktop", "assets"], cwd=ROOT
        )
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(work, filter="data")
    else:
        shutil.copytree(ROOT / "apps/desktop", work / "apps/desktop", symlinks=True,
                        ignore=shutil.ignore_patterns(".godot", "__pycache__"))
        shutil.copytree(ROOT / "assets", work / "assets")
    project = work / "apps/desktop"
    # Only the observer and its input sequence are shared across releases.
    helpers = project / "playground/quality"
    helpers.mkdir(parents=True, exist_ok=True)
    for filename in ("PoseDiagnostics.gd", "QualitySequence.gd"):
        shutil.copyfile(ROOT / "apps/desktop/playground/quality" / filename, helpers / filename)
    return project


def production_fingerprint(project):
    files = [project / "project.godot", project / "scenes/Avatar.tscn", *project.glob("scripts/**/*.gd")]
    files.extend(path for path in (project / "assets/animations").iterdir() if path.suffix in {".json", ".gd"})
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.relative_to(project).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def run(command, env):
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=150)
    if result.returncode or "ERROR:" in result.stderr:
        raise RuntimeError(result.stderr + result.stdout[-3000:])
    return result.stdout


def cpu_seconds():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", help="production source from a local Git revision (default: working tree)")
    parser.add_argument("--godot", default=os.getenv("GODOT_BIN") or ROOT / ".venv/bin/godot")
    parser.add_argument("--avatar", type=Path, help="local VRM or GLB; default is the bundled public rig")
    parser.add_argument("--fps", nargs="+", type=int, choices=[30, 60, 144], default=[30, 60, 144])
    parser.add_argument("--cases", nargs="+", choices=CASES, default=CASES)
    parser.add_argument("--mode", choices=["inertial", "crossfade"], default="inertial")
    parser.add_argument("--repeats", type=int, choices=range(1, 11), default=1, help="report median process CPU over these independent runs")
    parser.add_argument("--trace-bone", default="", help="also export frame, time, angle, speed, upper clip/weight and transition time")
    parser.add_argument("--timing-only", action="store_true", help="measure process CPU with per-bone observation disabled")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.avatar and not args.avatar.is_file():
        parser.error("avatar file is missing")
    with tempfile.TemporaryDirectory(prefix="angela-motion-quality-") as tmp:
        work = Path(tmp)
        project = materialize(work, args.revision)
        command = [str(args.godot), "--headless", "--path", str(project)]
        env = dict(os.environ, XDG_DATA_HOME=str(work / "data"), XDG_CONFIG_HOME=str(work / "config"),
                   XDG_CACHE_HOME=str(work / "cache"), ANGELA_GAZE_DIR="", ANGELA_MOTION_LIBRARY_DIR="",
                   ANGELA_AVATAR_PATH=str(args.avatar.resolve()) if args.avatar else "",
                   ANGELA_QUALITY_MODE=args.mode, ANGELA_QUALITY_TRACE=args.trace_bone, ANGELA_QUALITY_TIMING_ONLY=str(int(args.timing_only)),
                   ANGELA_QUALITY_CASES=",".join(args.cases))
        run([*command, "--import"], env)
        report = {"revision": args.revision or "working tree", "requested_mode": args.mode,
                  "timing_only": args.timing_only, "production_sha256": production_fingerprint(project),
                  "avatar_sha256": hashlib.sha256((args.avatar or project / "assets/characters/placeholder/observatory.glb").read_bytes()).hexdigest(),
                  "engine": subprocess.check_output(
                      [str(args.godot), "--version"], text=True).strip(), "runs": {}}
        for fps in args.fps:
            timings = []
            for _ in range(args.repeats):
                start = cpu_seconds()
                output = run([*command, "--fixed-fps", str(fps), "--script",
                              str(ROOT / "tests/integration/godot_motion_quality_probe.gd")],
                             dict(env, ANGELA_QUALITY_FPS=str(fps)))
                cpu = cpu_seconds() - start
                result = json.loads(next(line.removeprefix("QUALITY_REPORT ") for line in output.splitlines()
                                         if line.startswith("QUALITY_REPORT ")))
                frames = sum(case["frames"] for case in result.values())
                if not args.timing_only and any(case["samples"] != case["frames"] for case in result.values()):
                    raise RuntimeError(f"Incomplete skeleton sampling at {fps} FPS: "
                                       + str({k: (v['samples'], v['frames']) for k, v in result.items()}))
                timings.append(1000 * cpu / frames)
            report["runs"][str(fps)] = {"cases": result, "process_cpu_ms_per_frame": median(timings),
                                        "cpu_samples_ms_per_frame": timings}
            print(f"{fps} FPS · {frames} simulation frames · {median(timings):.3f} ms process CPU/frame",
                  flush=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
