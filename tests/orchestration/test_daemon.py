"""Exercise the installed service and CLI as separate processes using a disposable operator home."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGENT = [sys.executable, "-m", "services.orchestrator"]


class Daemon:
    def __init__(self, home, runtime):
        self.home = home
        self.env = {"PATH": os.defpath, "LC_ALL": "C.UTF-8", "TMPDIR": runtime,
                    "ANGELA_HOME": str(home), "PYTHON_DOTENV_DISABLED": "1"}
        self.process = None
        self.workspace = home / "tool_workspace"
        self.workspace.mkdir(mode=0o700)
        self.log = (home / "daemon.log").open("ab")

    def start(self):
        self.process = subprocess.Popen([*AGENT, "serve"], env=self.env, cwd=ROOT, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=self.log)
        readable, _, _ = select.select([self.process.stdout], [], [], 20)
        assert readable and b"agent ready:" in self.process.stdout.readline(), (self.home / "daemon.log").read_text()

    def stop(self, *, crash=False):
        if self.process is not None:
            if self.process.poll() is None:
                if crash:
                    self.process.kill()
                else:
                    self.process.terminate()
                try:
                    self.process.wait(10)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(5)
                    raise
            self.process.stdout.close()
            self.process = None

    def command(self, *args, reject=False):
        run = subprocess.run([*AGENT, *args], env=self.env, cwd=ROOT, capture_output=True, text=True, timeout=15)
        if reject:
            assert run.returncode != 0, run.stdout
            return run.stderr
        assert run.returncode == 0, run.stderr
        return json.loads(run.stdout)

    def wait_for(self, task_id, state):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            task = self.command("show", task_id)
            if task["state"] == state:
                return task
            assert task["state"] not in {"failed", "cancelled", "completed"}, task
            time.sleep(0.08)
        pytest.fail(f"Task did not reach {state}: {task}")


@pytest.fixture
def daemon(tmp_path):
    # Keep the AF_UNIX control socket short even if pytest's directory names are long.
    with tempfile.TemporaryDirectory(prefix="angela-ipc-", dir="/tmp") as runtime:
        instance = Daemon(tmp_path, runtime)
        try:
            instance.start()
            yield instance
        finally:
            instance.stop()
            instance.log.close()


def test_verified_memory_delivery_recovers_when_plugin_was_unavailable(daemon):
    d = daemon
    source = d.workspace / "release.md"
    source.write_text("READY. The source makes an unverified claim.")
    # A temporary conflict at the plugin's data path prevents graph writes.
    graph = d.home / "data" / "orchestrator" / "experience"
    graph.write_text("occupied")
    task_id = d.command("create", "Record the verified release check", "--read", source.name,
                        "--until-text", "READY", "--remember-result")["task_id"]
    d.wait_for(task_id, "completed")
    note, = d.command("notes", task_id)
    assert note["memory_id"] is None
    d.stop(crash=True)
    graph.unlink()
    source.write_text("A later observation would see a different source.")
    d.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        restored, = d.command("notes", task_id)
        if restored["memory_id"]:
            break
        time.sleep(0.15)
    assert restored["memory_id"] == "run:" + note["note_id"]
    remembered = d.command("recall", task_id, note["note_id"])
    assert remembered["receipt"]["digest"] == note["digest"]
    assert "unverified claim" not in json.dumps(remembered)
    assert d.command("show", task_id)["attempts"] == 1


def test_timer_recovers_after_sigkill_and_only_changes_make_notes(daemon):
    d = daemon
    watched = d.workspace / "release.md"
    watched.write_text("release candidate one", encoding="utf-8")
    (d.workspace / "second.md").write_text("separate source", encoding="utf-8")
    task_id = d.command("create", "Track release", "--watch", "release.md", "--every", "3",
                        "--runs", "3", "--on", "release.changed")["task_id"]
    other = d.command("create", "Read second", "--read", "second.md")["task_id"]
    follower = d.command("create", "Read related notes after release changes", "--read", "second.md",
                         "--on", "change:" + task_id)["task_id"]
    assert {t["id"] for t in d.command("list")} == {task_id, other, follower}
    assert d.command("feedback", task_id, "changes_only") is None
    d.command("feedback", task_id, "allow_network", reject=True)
    assert d.command("wake", "release.changed", "delivery-1")["woken"] == 1
    d.wait_for(other, "completed")
    assert d.wait_for(task_id, "sleeping")["run"] == 2
    assert d.command("show", follower)["state"] == "waiting"
    baseline, = d.command("notes", task_id)
    assert baseline["transition"] == "baseline" and baseline["source"] == "workspace:release.md"
    d.stop(crash=True)
    watched.write_text("release candidate two", encoding="utf-8")
    d.start()
    # Polling the CLI only observes state. No chat message, wake command or approval drives these cycles.
    final = d.wait_for(task_id, "completed")
    assert final["run"] == 3 and final["attempts"] == 3
    assert d.wait_for(follower, "completed")["attempts"] == 1
    update, first = d.command("notes", task_id)
    assert update["transition"] == "changed" and update["digest"] != first["digest"]
    assert baseline["execution_id"] == first["execution_id"] != update["execution_id"]
    other_note, = d.command("notes", other)
    assert other_note["source"] == "workspace:second.md"
    assert d.command("remember", task_id, update["note_id"])
    memory = d.command("recall", task_id, update["note_id"])
    assert update["digest"] in json.dumps(memory)
    d.command("recall", other, update["note_id"], reject=True)
    notices = [e["notify"] for e in d.command("events") if e["task_id"] == task_id and e["type"] == "agent.task_completed"]
    assert notices == [False, True, False]


def test_pending_write_survives_restart_and_consumes_only_its_own_decision(daemon):
    d = daemon
    def new_write(name):
        task = d.command("create", "Write an approved note", "--write", name, "content")["task_id"]
        step, = d.wait_for(task, "awaiting_approval")["steps"]
        return task, step["execution_id"], step["preview"]["request_id"]

    rejected = new_write("rejected.md")
    accepted = new_write("approved.md")
    assert not (d.workspace / "approved.md").exists()
    d.stop(crash=True)
    d.start()
    d.command("approve", accepted[0], accepted[1], rejected[2], reject=True)
    assert d.command("show", accepted[0])["steps"][0]["preview"]["request_id"] == accepted[2]
    d.command("deny", *rejected)
    assert d.wait_for(rejected[0], "failed")["error"]
    assert not (d.workspace / "rejected.md").exists()
    d.command("approve", *accepted)
    assert d.wait_for(accepted[0], "completed")["steps"][0]["result"]["verified"]
    artifact = d.workspace / "approved.md"
    assert artifact.read_text() == "content"
    mtime = artifact.stat().st_mtime_ns
    d.stop(crash=True)
    d.start()
    d.command("approve", *accepted, reject=True)
    assert artifact.stat().st_mtime_ns == mtime
    only, = d.command("notes", accepted[0])
    assert only["execution_id"] == accepted[1]

    cancelled = new_write("cancelled.md")
    d.command("pause", cancelled[0])
    d.command("approve", *cancelled, reject=True)
    d.command("resume", cancelled[0])
    new_step, = d.wait_for(cancelled[0], "awaiting_approval")["steps"]
    assert new_step["execution_id"] == cancelled[1] and new_step["preview"]["request_id"] != cancelled[2]
    d.command("cancel", cancelled[0])
    d.command("approve", cancelled[0], cancelled[1], new_step["preview"]["request_id"], reject=True)
    assert d.command("show", cancelled[0])["state"] == "cancelled" and not (d.workspace / "cancelled.md").exists()


def test_literal_goal_uses_receipt_evidence_and_preserves_last_unsuccessful_observation(daemon):
    d = daemon
    path = d.workspace / "build.md"
    path.write_text("Release is queued")
    waiting = d.command("create", "Report a released build", "--watch", "build.md", "--until-text", "Build 42 released",
                        "--every", "1", "--runs", "5", "--on", "build.changes")["task_id"]
    d.command("wake", "build.changes", "initial")
    assert d.wait_for(waiting, "sleeping")["last_result"]["goal_met"] is False
    path.write_text("Build 42 released")
    matched = d.wait_for(waiting, "completed")
    assert matched["run"] < matched["max_runs"] and matched["last_result"]["goal_met"] is True

    missed = d.command("create", "Collect proof of deployment", "--read", "build.md", "--until-text", "deployed")["task_id"]
    exhausted = d.wait_for(missed, "failed")
    assert exhausted["last_result"]["verified"] and exhausted["last_result"]["goal_met"] is False
    assert exhausted["last_result"]["source"] == "workspace:build.md"
    page, = d.command("list", "--limit", "1")
    remaining, = d.command("list", "--limit", "1", "--after", page["id"])
    assert [page["id"], remaining["id"]] == [missed, waiting]


def test_concurrent_cli_retries_across_restart_do_not_create_a_second_task(daemon):
    from concurrent.futures import ThreadPoolExecutor

    d = daemon
    command = ["create", "Read on delivery", "--read", "notes.md", "--on", "mail",
               "--request-id", "stable-input-1", "--ttl", "600"]
    # Each client is a real CLI process. All submit the same user intent before any wake event.
    with ThreadPoolExecutor(max_workers=5) as pool:
        receipts = list(pool.map(lambda _: d.command(*command), range(5)))
    assert len({r["task_id"] for r in receipts}) == 1
    assert {r["request_id"] for r in receipts} == {"stable-input-1"}
    task_id = receipts[0]["task_id"]
    deadline = d.command("show", task_id)["expires_at"]
    d.stop(crash=True)
    d.start()
    assert d.command(*command)["task_id"] == task_id
    d.command(*command[:-1], "900", reject=True)
    assert [r["id"] for r in d.command("list")] == [task_id]
    assert d.command("show", task_id)["expires_at"] == deadline


def test_committed_model_task_can_replay_after_model_is_deconfigured(daemon):
    d = daemon
    d.stop()
    d.env["ANGELA_AGENT_MODEL_PORT"] = "12345"
    d.start()
    args = ["create", "Review code after delivery", "--review", "source.py", "--use-model", "--on", "mail",
            "--request-id", "durable-model-task"]
    receipt = d.command(*args)
    before = d.command("show", receipt["task_id"])
    assert before["state"] == "waiting" and before["use_model"]
    d.stop(crash=True)
    del d.env["ANGELA_AGENT_MODEL_PORT"]
    d.start()
    assert d.command(*args) == receipt
    assert d.command("show", receipt["task_id"]) == before
    assert "different request" in d.command(*args, "--ttl", "123", reject=True)
    assert "configured local server" in d.command(*args[:-1], "new-model-task", reject=True)
    assert [r["id"] for r in d.command("list")] == [receipt["task_id"]]
