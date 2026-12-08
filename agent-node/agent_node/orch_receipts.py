"""Durable local claim and last receipt for each automatic worktree dispatch."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from time import time


class DispatchJournal:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5.0)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS worktree_dispatches (
                    scope TEXT NOT NULL, dispatch_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    phase TEXT NOT NULL, receipt TEXT, updated_at REAL NOT NULL,
                    PRIMARY KEY (scope, dispatch_id)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS worktree_terminal_reports (
                    scope TEXT NOT NULL, dispatch_id TEXT NOT NULL, report TEXT NOT NULL,
                    PRIMARY KEY (scope, dispatch_id)
                )
            """)
            yield db

    def read(self, scope: str, dispatch_id: str) -> tuple[str, dict] | None:
        # Recovery may not create or alter a journal, including after a clean install.
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)) as db:
            row = db.execute(
                "SELECT phase, receipt FROM worktree_dispatches WHERE scope=? AND dispatch_id=?",
                (scope, dispatch_id),
            ).fetchone()
        if row is None or not row[1]:
            return None
        receipt = json.loads(row[1])
        return (row[0], receipt) if isinstance(receipt, dict) else None

    def has_registered_session(self, scope: str, session_id: str) -> bool:
        if not self.path.is_file() or not session_id:
            return False
        with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)) as db:
            return db.execute(
                """SELECT 1 FROM worktree_dispatches WHERE scope = ?
                   AND json_type(receipt, '$.devWorkspaceId') = 'text'
                   AND json_extract(receipt, '$.sessionId') = ? LIMIT 1""", (scope, session_id),
            ).fetchone() is not None

    def reserve(self, scope: str, dispatch_id: str, fingerprint: str) -> tuple[str, dict | None]:
        with self._db() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO worktree_dispatches VALUES (?, ?, ?, 'preparing', NULL, ?)",
                (scope, dispatch_id, fingerprint, time()),
            )
            if inserted.rowcount == 1:
                return "new", None
            saved, phase, receipt, stamped = db.execute(
                "SELECT fingerprint, phase, receipt, updated_at FROM worktree_dispatches "
                "WHERE scope=? AND dispatch_id=?", (scope, dispatch_id),
            ).fetchone()
            if saved != fingerprint:
                return "conflict", None
            if phase == "preparing" and time() - stamped > 120:
                return "recovery_required", None
            return phase, json.loads(receipt) if receipt else None

    def update(self, scope: str, dispatch_id: str, before: str, after: str, receipt: dict | None = None) -> bool:
        with self._db() as db:
            result = db.execute(
                "UPDATE worktree_dispatches SET phase=?, receipt=coalesce(?, receipt), updated_at=? "
                "WHERE scope=? AND dispatch_id=? AND phase=?",
                (after, json.dumps(receipt) if receipt is not None else None, time(), scope, dispatch_id, before),
            )
            return result.rowcount == 1

    def save_report(self, scope: str, dispatch_id: str, report: dict) -> None:
        with self._db() as db:
            db.execute(
                "INSERT OR IGNORE INTO worktree_terminal_reports VALUES (?, ?, ?)",
                (scope, dispatch_id, json.dumps(report)),
            )

    def clear_report(self, scope: str, dispatch_id: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM worktree_terminal_reports WHERE scope=? AND dispatch_id=?", (scope, dispatch_id))

    def pending_reports(self, scope: str) -> list[tuple[str, dict]]:
        if not self.path.exists():
            return []
        with self._db() as db:
            return [(op, json.loads(report)) for op, report in db.execute(
                "SELECT dispatch_id, report FROM worktree_terminal_reports WHERE scope=? ORDER BY dispatch_id",
                (scope,),
            )]
