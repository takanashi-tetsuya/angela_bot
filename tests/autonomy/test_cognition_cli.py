import json
import subprocess
import sys

from services.autonomy.store import AutonomyStore


def run(*arguments):
    return subprocess.run([sys.executable, "-m", "services.autonomy", *map(str,arguments)],
                          capture_output=True,text=True, timeout=8)


def test_read_only_cli_never_creates_missing_db_or_directories(tmp_path):
    missing = tmp_path / "missing" / "state.sqlite"
    result = run("--db",missing)
    assert result.returncode == 1 and "尚無" in result.stderr
    assert not missing.parent.exists()


def test_read_only_cli_inspects_owner_scoped_history_and_honors_limit(tmp_path):
    db = tmp_path / "state #1?.sqlite"
    store = AutonomyStore(db)
    owner = "desktop:local"
    store.start_action(owner,"observe",execution_id="one",context={"attention":"room"})
    store.finish_action(owner,"one","completed",verified=True)
    store.log_event("another", "private.note",data={"private":"not for this desktop"})
    stamp = db.stat().st_mtime_ns
    contents = db.read_bytes()
    log = run("log","--db",db,"--limit",1)
    assert log.returncode == 0, log.stderr
    rows = json.loads(log.stdout)
    assert len(rows) == 1 and rows[0]["kind"] == "action.completed"
    status = run("--db",db,"status","--limit",1)
    assert status.returncode == 0, status.stderr
    snapshot = json.loads(status.stdout)
    assert snapshot["last_reflection"]["action"] == "observe"
    assert snapshot["action_history"][0]["verified"] and snapshot["settings"]["enabled"]
    assert len(snapshot["recent_observations"]) == 1 and "private.note" not in status.stdout
    assert run("log","--limit",0,"--db",db).returncode == 2
    assert db.read_bytes() == contents and db.stat().st_mtime_ns == stamp
