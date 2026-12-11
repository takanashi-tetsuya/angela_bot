"""Sandbox actions waiting for the owner's yes or no."""
from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from angela.infra import clock
from angela.infra.db import Database

EXPIRY = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class Approval:
    id: str
    tool: str
    arguments: dict[str, Any]
    reason: str
    review: str
    status: str


def _approval(row) -> Approval:
    return Approval(row["id"], row["tool"], json.loads(row["arguments"]), row["reason"], row["review"], row["status"])


class ApprovalStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(self, tool: str, arguments: dict[str, Any], reason: str, review: str) -> Approval:
        approval_id = secrets.token_hex(3)
        self.db.execute(
            "INSERT INTO approvals(id, tool, arguments, reason, review, status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (approval_id, tool, json.dumps(arguments, ensure_ascii=False), reason, review, clock.iso(clock.utcnow())))
        return self.get(approval_id)

    def get(self, approval_id: str) -> Approval | None:
        row = self.db.one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        return _approval(row) if row else None

    def pending(self) -> list[Approval]:
        self.expire()
        return [_approval(row) for row in self.db.all("SELECT * FROM approvals WHERE status = 'pending' ORDER BY created_at")]

    def claim(self, approval_id: str, approved: bool) -> Approval | None:
        """Mark a pending approval decided; returns it only for the first caller."""
        self.expire()
        cursor = self.db.execute(
            "UPDATE approvals SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
            ("approved" if approved else "denied", clock.iso(clock.utcnow()), approval_id))
        return self.get(approval_id) if cursor.rowcount else None

    def record_result(self, approval_id: str, result: str) -> None:
        self.db.execute("UPDATE approvals SET result = ? WHERE id = ?", (result, approval_id))

    def expire(self) -> None:
        self.db.execute("UPDATE approvals SET status = 'expired' WHERE status = 'pending' AND created_at < ?",
                        (clock.iso(clock.utcnow() - EXPIRY),))
