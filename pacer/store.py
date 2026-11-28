
"""Borrower + call-attempt store.

Production uses Postgres (RDS). The simulator uses SQLite in-memory with an
artificial await on every call to model network round-trips to the DB.
Timestamps are stored as ISO-8601 strings in IST.
"""
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional

from .clock import SimClock

DB_ROUNDTRIP_S = 0.02  # sim seconds per query (~20 ms)

SCHEMA = """
CREATE TABLE borrowers (
    id               INTEGER PRIMARY KEY,
    lender_id        TEXT NOT NULL,
    name             TEXT NOT NULL,
    phone            TEXT NOT NULL,
    amount_due       INTEGER NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending',   -- pending | queued | in_progress | done
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TEXT NOT NULL,
    last_outcome     TEXT,
    lease_expires_at TEXT
);
CREATE INDEX idx_borrowers_due ON borrowers(status, next_attempt_at, attempts, id);
CREATE INDEX idx_borrowers_lease ON borrowers(status, lease_expires_at);

CREATE TABLE call_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    borrower_id INTEGER NOT NULL,
    attempt_no  INTEGER NOT NULL,
    started_at  TEXT NOT NULL,
    ended_at    TEXT,
    outcome     TEXT
);
CREATE INDEX idx_attempts_borrower ON call_attempts(borrower_id);
"""


@dataclass
class Borrower:
    id: int
    lender_id: str
    name: str
    phone: str
    amount_due: int
    status: str
    attempts: int
    next_attempt_at: str
    last_outcome: Optional[str]
    lease_expires_at: Optional[str] = None


class Store:
    def __init__(self, clock: SimClock):
        self.clock = clock
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    async def _rt(self):
        await self.clock.sleep(DB_ROUNDTRIP_S)

    # ---- seeding -------------------------------------------------------
    def seed(self, rows: List[dict]) -> None:
        self.db.executemany(
            "INSERT INTO borrowers (id, lender_id, name, phone, amount_due, next_attempt_at)"
            " VALUES (:id, :lender_id, :name, :phone, :amount_due, :next_attempt_at)",
            rows,
        )
        self.db.commit()

    # ---- reads ---------------------------------------------------------
    async def get(self, borrower_id: int) -> Borrower:
        await self._rt()
        row = self.db.execute(
            "SELECT * FROM borrowers WHERE id = ?", (borrower_id,)
        ).fetchone()
        return Borrower(**dict(row))

    async def fetch_due(
        self, now: datetime, max_attempts: int, limit: int
    ) -> List[Borrower]:
        await self._rt()
        rows = self.db.execute(
            "SELECT * FROM borrowers WHERE status = 'pending' AND next_attempt_at <= ?"
            " AND attempts < ? ORDER BY next_attempt_at, id LIMIT ?",
            (now.isoformat(), max_attempts, limit),
        ).fetchall()
        return [Borrower(**dict(r)) for r in rows]

    # ---- atomic claims & lease recovery --------------------------------
    async def claim_due(
        self, now: datetime, max_attempts: int, limit: int, lease_s: int
    ) -> List[Borrower]:
        """Atomically claim due borrowers as 'queued' so multiple schedulers never overlap.

        Postgres production equivalent:
            UPDATE borrowers SET status = 'queued', lease_expires_at = $1
            WHERE id IN (
                SELECT id FROM borrowers
                WHERE status = 'pending' AND next_attempt_at <= $2 AND attempts < $3
                ORDER BY next_attempt_at, id LIMIT $4
                FOR UPDATE SKIP LOCKED
            ) RETURNING *;
        """
        await self._rt()
        if limit <= 0:
            return []

        now_iso = now.isoformat()
        lease_iso = (now + timedelta(seconds=lease_s)).isoformat()

        with self.db:
            rows = self.db.execute(
                "SELECT id FROM borrowers WHERE status = 'pending' AND next_attempt_at <= ?"
                " AND attempts < ? ORDER BY next_attempt_at, id LIMIT ?",
                (now_iso, max_attempts, limit),
            ).fetchall()

            if not rows:
                return []

            ids = [r["id"] for r in rows]
            placeholders = ",".join("?" for _ in ids)

            self.db.execute(
                f"UPDATE borrowers SET status = 'queued', lease_expires_at = ?"
                f" WHERE id IN ({placeholders}) AND status = 'pending'",
                [lease_iso, *ids],
            )

            claimed = self.db.execute(
                f"SELECT * FROM borrowers WHERE id IN ({placeholders})"
                " ORDER BY next_attempt_at, id",
                ids,
            ).fetchall()

        return [Borrower(**dict(r)) for r in claimed]

    async def try_claim_for_dial(
        self, borrower_id: int, now: datetime, max_attempts: int, lease_s: int
    ) -> Optional[Borrower]:
        """Atomically transition a borrower to 'in_progress' only if still eligible."""
        await self._rt()
        now_iso = now.isoformat()
        lease_iso = (now + timedelta(seconds=lease_s)).isoformat()

        with self.db:
            cur = self.db.execute(
                "UPDATE borrowers SET status = 'in_progress', lease_expires_at = ?"
                " WHERE id = ? AND status IN ('pending', 'queued')"
                " AND attempts < ? AND next_attempt_at <= ?",
                (lease_iso, borrower_id, max_attempts, now_iso),
            )

            if cur.rowcount != 1:
                return None

            row = self.db.execute(
                "SELECT * FROM borrowers WHERE id = ?", (borrower_id,)
            ).fetchone()

        return Borrower(**dict(row))

    async def release_claim(self, borrower_id: int, next_at: datetime) -> None:
        """Return a queued/claimed borrower to pending without burning an attempt."""
        await self._rt()
        with self.db:
            self.db.execute(
                "UPDATE borrowers SET status = 'pending', next_attempt_at = ?, lease_expires_at = NULL"
                " WHERE id = ? AND status IN ('queued', 'in_progress')",
                (next_at.isoformat(), borrower_id),
            )

    async def reap_expired_leases(
        self, now: datetime, max_attempts: int = 3
    ) -> int:
        """Recover expired leases without retrying borrowers at their attempt cap."""
        await self._rt()
        now_iso = now.isoformat()
        recovered = 0

        with self.db:
            # Recover expired queued borrowers.
            # Borrowers at the attempt cap are marked done.
            cur_q = self.db.execute(
                """
                UPDATE borrowers
                SET status = CASE
                        WHEN attempts >= ? THEN 'done'
                        ELSE 'pending'
                    END,
                    last_outcome = CASE
                        WHEN attempts >= ? THEN 'attempt_cap_reached'
                        ELSE last_outcome
                    END,
                    lease_expires_at = NULL
                WHERE status = 'queued'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (max_attempts, max_attempts, now_iso),
            )
            recovered += cur_q.rowcount

            # Find expired in-progress borrowers.
            expired_ip = self.db.execute(
                """
                SELECT id
                FROM borrowers
                WHERE status = 'in_progress'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (now_iso,),
            ).fetchall()

            if expired_ip:
                ids = [row["id"] for row in expired_ip]
                placeholders = ",".join("?" for _ in ids)

                # Close any unfinished call-attempt records.
                self.db.execute(
                    f"""
                    UPDATE call_attempts
                    SET ended_at = ?, outcome = 'lease_expired'
                    WHERE borrower_id IN ({placeholders})
                      AND ended_at IS NULL
                    """,
                    [now_iso, *ids],
                )

                # Retry only borrowers who still have attempts remaining.
                cur_ip = self.db.execute(
                    f"""
                    UPDATE borrowers
                    SET status = CASE
                            WHEN attempts >= ? THEN 'done'
                            ELSE 'pending'
                        END,
                        last_outcome = CASE
                            WHEN attempts >= ? THEN 'attempt_cap_reached'
                            ELSE 'lease_expired'
                        END,
                        lease_expires_at = NULL
                    WHERE id IN ({placeholders})
                    """,
                    [max_attempts, max_attempts, *ids],
                )
                recovered += cur_ip.rowcount

        return recovered

    # ---- writes --------------------------------------------------------
    async def mark_in_progress(self, borrower_id: int) -> None:
        await self._rt()
        self.db.execute(
            "UPDATE borrowers SET status = 'in_progress' WHERE id = ?",
            (borrower_id,),
        )
        self.db.commit()

    async def increment_attempts(self, borrower_id: int) -> int:
        await self._rt()
        with self.db:
            self.db.execute(
                "UPDATE borrowers SET attempts = attempts + 1 WHERE id = ?",
                (borrower_id,),
            )
            return self.db.execute(
                "SELECT attempts FROM borrowers WHERE id = ?", (borrower_id,)
            ).fetchone()[0]

    async def insert_attempt(
        self, borrower_id: int, attempt_no: int, started_at: datetime
    ) -> int:
        await self._rt()
        with self.db:
            cur = self.db.execute(
                "INSERT INTO call_attempts (borrower_id, attempt_no, started_at)"
                " VALUES (?, ?, ?)",
                (borrower_id, attempt_no, started_at.isoformat()),
            )
            return cur.lastrowid

    async def finish_attempt(
        self, attempt_id: int, ended_at: datetime, outcome: str
    ) -> None:
        await self._rt()
        with self.db:
            self.db.execute(
                "UPDATE call_attempts SET ended_at = ?, outcome = ? WHERE id = ?",
                (ended_at.isoformat(), outcome, attempt_id),
            )

    async def rollback_rate_limited(
        self, borrower_id: int, attempt_id: int, ended_at: datetime, retry_at: datetime
    ) -> None:
        """Undo attempt counter increment when vendor returns 429 (no call was placed)."""
        await self._rt()
        with self.db:
            self.db.execute(
                "UPDATE call_attempts SET ended_at = ?, outcome = 'rate_limited' WHERE id = ?",
                (ended_at.isoformat(), attempt_id),
            )
            self.db.execute(
                "UPDATE borrowers SET status = 'pending', attempts = MAX(attempts - 1, 0),"
                " next_attempt_at = ?, last_outcome = 'rate_limited', lease_expires_at = NULL"
                " WHERE id = ?",
                (retry_at.isoformat(), borrower_id),
            )

    async def schedule_retry(
        self, borrower_id: int, at: datetime, outcome: str
    ) -> None:
        await self._rt()
        with self.db:
            self.db.execute(
                "UPDATE borrowers SET status = 'pending', next_attempt_at = ?,"
                " last_outcome = ?, lease_expires_at = NULL WHERE id = ?",
                (at.isoformat(), outcome, borrower_id),
            )

    async def close(self, borrower_id: int, outcome: str) -> None:
        await self._rt()
        with self.db:
            self.db.execute(
                "UPDATE borrowers SET status = 'done', last_outcome = ?, lease_expires_at = NULL"
                " WHERE id = ?",
                (outcome, borrower_id),
            )

    # ---- reporting (sync, used by sim only) ----------------------------
    def snapshot(self) -> List[dict]:
        return [
            dict(r) for r in self.db.execute("SELECT * FROM borrowers").fetchall()
        ]

    def attempts_snapshot(self) -> List[dict]:
        return [
            dict(r) for r in self.db.execute("SELECT * FROM call_attempts").fetchall()
        ]
    def close_connection(self) -> None:
        """Close the underlying database connection during shutdown."""
        self.db.close()