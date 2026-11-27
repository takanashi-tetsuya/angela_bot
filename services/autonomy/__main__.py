"""Inspect the running desktop's persistent state and events without opening its writable store."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from packages.protocol.contracts.paths import application_home
from services.orchestrator.ipc import OWNER
from .model import Settings
from .store import read_events, read_snapshot, read_presentation


def main(argv=None):
    parser = argparse.ArgumentParser(description="唯讀檢視 Angela 的自主行為狀態與日誌。")
    parser.add_argument("command", nargs="?", default="status", choices=("status", "log"))
    parser.add_argument("--db", type=Path, default=application_home() / "data/autonomy/state.sqlite",
                        help="自主行為 SQLite 檔案")
    parser.add_argument("--limit", type=int, default=20, metavar="1..256", help="最近的動作或事件筆數")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 256:
        parser.error("--limit 必須介於 1 與 256")
    path = args.db.expanduser().resolve()
    if not path.is_file():
        parser.exit(1, f"尚無自主行為資料庫：{path}\n")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if args.command == "log":
                result = read_events(db, OWNER, args.limit)
            else:
                now = time.time()
                result = read_snapshot(db, OWNER, now, history_limit=args.limit, event_limit=args.limit)
                result["presentation"] = read_presentation(db, OWNER)
                raw = db.execute("SELECT settings FROM state WHERE owner=?", (OWNER,)).fetchone()[0]
                result["settings"] = Settings.model_validate_json(raw).model_dump()
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"無法讀取自主行為資料庫：{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
