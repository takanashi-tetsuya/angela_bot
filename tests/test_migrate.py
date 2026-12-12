"""angela migrate against databases in the old bot's schema."""
import json
import sqlite3
from datetime import timedelta

from angela.__main__ import main
from angela.infra import clock
from angela.infra.db import Database
from angela.migrate import migrate

from .conftest import make_config

SCOPE = "telegram:42:root:42"


def old_bot(home, *, now):
    data = home / "data"
    (data / "autonomy").mkdir(parents=True)
    t = now.timestamp()
    with sqlite3.connect(data / "recent_context.sqlite") as db:
        db.executescript("""
            CREATE TABLE recent_exchange (scope TEXT NOT NULL, source_id TEXT NOT NULL, reply_id TEXT NOT NULL,
                user_text TEXT NOT NULL, source_user_text TEXT, reply_text TEXT NOT NULL,
                delivered_at REAL NOT NULL, user_recorded_at REAL, PRIMARY KEY(scope, source_id));
            CREATE TABLE recent_clear (scope TEXT PRIMARY KEY, cleared_at REAL NOT NULL);
            CREATE TABLE agent_forgotten (scope TEXT NOT NULL, source_id TEXT NOT NULL, PRIMARY KEY(scope, source_id));
        """)
        rows = [
            (SCOPE, "1", "r1", "cleared away", None, "ok", t - 5000, None),
            (SCOPE, "2", "r2", "[ctx] 妹はミオ", "妹はミオ", "覚えたよ", t - 3000, t - 3001),
            (SCOPE, "3", "r3", "秘密の話", None, "うん", t - 2000, None),
            ("desktop:local:session:default", "4", "r4", "来週京都に行く", None, "いいね", t - 1000, None),
        ]
        db.executemany("INSERT INTO recent_exchange VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        db.execute("INSERT INTO recent_clear VALUES (?, ?)", (SCOPE, t - 4000))
        db.execute("INSERT INTO agent_forgotten VALUES (?, ?)", (SCOPE, "3"))
    with sqlite3.connect(data / "autonomy" / "scheduled-work.sqlite") as db:
        db.execute("""CREATE TABLE work (id TEXT PRIMARY KEY, goal TEXT NOT NULL, interval_seconds INTEGER NOT NULL,
            next_at REAL NOT NULL, status TEXT NOT NULL, checkpoint TEXT NOT NULL DEFAULT '',
            revision INTEGER NOT NULL DEFAULT 0, runs INTEGER NOT NULL DEFAULT 0, last_at REAL,
            kind TEXT NOT NULL DEFAULT 'research', origin TEXT NOT NULL DEFAULT 'owner')""")
        work = [
            ("w1", "歯医者の予約を思い出させる", 300, t + 3600, "active", "reminder", "owner"),
            ("w2", "期限切れのリマインダー", 0, t - 3600, "active", "dialogue_reminder", "self"),
            ("w3", "Check the Godot release notes", 86400, t + 600, "active", "research", "owner"),
            ("w4", "paused research", 86400, t + 600, "paused", "research", "owner"),
            ("w5", "finished", 86400, t + 600, "done", "research", "owner"),
        ]
        db.executemany("INSERT INTO work (id, goal, interval_seconds, next_at, status, kind, origin)"
                       " VALUES (?, ?, ?, ?, ?, ?, ?)", work)


def test_old_conversation_tasks_and_words_come_over_once(tmp_path):
    now = clock.utcnow()
    old = tmp_path / "old"
    old_bot(old, now=now)
    config = make_config(tmp_path / "new")

    dry = migrate(config, old, dry_run=True)
    assert (dry.messages, dry.tasks, dry.owner_words) == (4, 3, 2) and dry.backup is None
    assert not (config.data_dir / "backups").exists()

    report = migrate(config, old)
    assert report.problems == []
    assert (report.messages, report.tasks, report.owner_words) == (4, 3, 2)
    assert report.backup and report.backup.is_file()
    assert any("cleared" in item for item in report.skipped)
    assert any("forget" in item for item in report.skipped)
    assert any("passed" in item and "期限切れ" in item for item in report.skipped)

    db = Database(config.data_dir / "angela.sqlite")
    messages = [(r["role"], r["text"], r["platform"]) for r in db.all("SELECT * FROM messages ORDER BY id")]
    assert messages == [("user", "妹はミオ", "telegram"), ("assistant", "覚えたよ", "telegram"),
                        ("user", "来週京都に行く", "desktop"), ("assistant", "いいね", "desktop")]
    said_at = clock.parse(db.one("SELECT at FROM messages WHERE id = 1")["at"])
    assert abs((said_at - (now - timedelta(seconds=3001))).total_seconds()) < 1
    assert db.one("SELECT status FROM tasks WHERE text = 'paused research'")["status"] == "paused"
    tasks = {r["kind"]: r for r in db.all("SELECT * FROM tasks WHERE status = 'pending'")}
    assert tasks["reminder"]["text"] == "歯医者の予約を思い出させる" and tasks["reminder"]["interval_seconds"] is None
    assert tasks["research"]["interval_seconds"] == 86400 and tasks["research"]["status"] == "pending"
    queued = [json.loads(r["payload"]) for r in db.all("SELECT payload FROM memory_queue")]
    assert [q["text"] for q in queued] == ["妹はミオ", "来週京都に行く"]
    assert all(q["imported"] for q in queued)
    db.close()

    again = migrate(config, old)
    assert (again.messages, again.tasks, again.owner_words, again.already) == (0, 0, 0, 5)


def test_conversation_is_not_imported_after_newer_messages(tmp_path):
    now = clock.utcnow()
    old = tmp_path / "old"
    old_bot(old, now=now)
    config = make_config(tmp_path / "new")
    db = Database(config.data_dir / "angela.sqlite")
    db.execute("INSERT INTO messages (role, text, platform, at) VALUES ('user', 'new', 'telegram', ?)",
               (clock.iso(now),))
    db.close()
    report = migrate(config, old)
    assert report.messages == 0 and report.tasks == 3
    assert any("out of order" in problem for problem in report.problems)


def test_cli_reports_and_fails_without_old_data(tmp_path, capsys):
    home = tmp_path / "new"
    home.mkdir()
    (home / "config.toml").write_text(
        '[models.routes.main]\nbase_url = "http://model.invalid/v1"\nmodel = "m"\n[models.tasks]\nchat = ["main"]\n'
        '[memory.embedder]\nbase_url = "http://model.invalid/v1"\nmodel = "e"\ndims = 8\n', encoding="utf-8")
    assert main(["--home", str(home), "migrate", str(tmp_path / "missing"), "--dry-run"]) == 1
    assert "no old databases" in capsys.readouterr().out
