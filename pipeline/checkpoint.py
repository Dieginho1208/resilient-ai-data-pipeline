"""SQLite checkpoint store (`state.db`).

The guarantees, and how each one is enforced:

* **No duplicates.** Every work item has a stable key (`<source_id>:<locator>`)
  that is the PRIMARY KEY of `items`, and `records.item_key` is a PRIMARY KEY
  too. Discovery uses INSERT OR IGNORE, so crawling the same catalog twice
  queues nothing new.
* **Exactly-once completion.** Writing the clean record and flipping the item
  to COMPLETED happen in one transaction, guarded by `status = 'PENDING'`.
  A crash before COMMIT leaves the item PENDING with no record. A crash after
  COMMIT leaves it COMPLETED with its record. There's no in-between state.
* **Exact resume.** Pending items are always read in discovery order
  (`position`), so a resumed run picks up at the first item that wasn't
  confirmed, never skips one, and never redoes a confirmed one.
* **One writer.** A lock row holds the PID of the running pipeline, so two
  processes can't work the same state file at once. A lock left by a killed
  process is detected and taken over.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .schemas import ItemStatus, ProductRecord, SourceType

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    source_id    TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL CHECK (status IN ('RUNNING','COMPLETED','INTERRUPTED','CRASHED','FAILED')),
    ai_mode      TEXT NOT NULL,
    stats_json   TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS items (
    item_key       TEXT PRIMARY KEY,
    source_id      TEXT NOT NULL,
    source_type    TEXT NOT NULL,
    locator        TEXT NOT NULL,
    position       INTEGER NOT NULL UNIQUE,
    status         TEXT NOT NULL CHECK (status IN ('PENDING','COMPLETED','FAILED')),
    attempts       INTEGER NOT NULL DEFAULT 0,
    retryable      INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT,
    content_hash   TEXT,
    discovered_run TEXT NOT NULL,
    completed_run  TEXT,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_items_source_status ON items (source_id, status, position);

CREATE TABLE IF NOT EXISTS records (
    item_key     TEXT PRIMARY KEY REFERENCES items(item_key) ON DELETE CASCADE,
    source_id    TEXT NOT NULL,
    sku          TEXT NOT NULL,
    data_json    TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    written_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_records_source ON records (source_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    run_id     TEXT,
    item_key   TEXT,
    level      TEXT NOT NULL CHECK (level IN ('INFO','WARNING','ERROR')),
    event      TEXT NOT NULL,
    message    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_run ON audit_log (run_id, id);
"""


class StateConflict(RuntimeError):
    """An item was not in the state the caller expected (e.g. already completed)."""


class StateLocked(RuntimeError):
    """Another live process owns this state file."""


@dataclass(frozen=True)
class WorkItem:
    item_key: str
    source_id: str
    source_type: SourceType
    locator: str
    position: int
    status: ItemStatus
    attempts: int
    last_error: str | None = None


@dataclass(frozen=True)
class DiscoveredItem:
    locator: str  # stable, source-relative (URL path or file name)
    source_type: SourceType


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists, owned by someone else
        return True
    except OSError:  # pragma: no cover - platform specific
        return False
    return True


class CheckpointStore:
    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: we control transactions explicitly with BEGIN IMMEDIATE.
        self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")  # durability over speed: a confirmed item stays confirmed
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        with self.transaction():
            self.conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
        self._owns_lock = False

    # -- plumbing ------------------------------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def close(self) -> None:
        if self._owns_lock:
            self.release_lock()
        self.conn.close()

    def __enter__(self) -> CheckpointStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- single-writer lock ----------------------------------------------------
    def acquire_lock(self) -> None:
        me = {"pid": os.getpid(), "host": socket.gethostname(), "since": utcnow()}
        with self.transaction() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'lock'").fetchone()
            if row:
                holder = json.loads(row["value"])
                same_host = holder.get("host") == me["host"]
                if holder.get("pid") != me["pid"] and (not same_host or _pid_alive(int(holder["pid"]))):
                    raise StateLocked(
                        f"{self.path} is in use by PID {holder.get('pid')} on {holder.get('host')} "
                        f"since {holder.get('since')}"
                    )
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('lock', ?)", (json.dumps(me),))
        self._owns_lock = True

    def release_lock(self) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM meta WHERE key = 'lock'")
        self._owns_lock = False

    # -- runs ------------------------------------------------------------------
    def start_run(self, source_id: str, ai_mode: str) -> tuple[str, list[str]]:
        """Open a run. Any run still marked RUNNING was killed mid-flight: mark it CRASHED."""
        run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
        with self.transaction() as conn:
            crashed = [r["run_id"] for r in conn.execute("SELECT run_id FROM runs WHERE status = 'RUNNING'")]
            if crashed:
                conn.execute(
                    "UPDATE runs SET status = 'CRASHED', finished_at = COALESCE(finished_at, ?) "
                    "WHERE status = 'RUNNING'",
                    (utcnow(),),
                )
            conn.execute(
                "INSERT INTO runs (run_id, source_id, started_at, status, ai_mode) VALUES (?, ?, ?, 'RUNNING', ?)",
                (run_id, source_id, utcnow(), ai_mode),
            )
        for old in crashed:
            self.log(run_id, None, "WARNING", "RUN_CRASH_DETECTED", f"Run {old} ended without closing; resuming.")
        return run_id, crashed

    def finish_run(self, run_id: str, status: str, stats: dict) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE runs SET status = ?, finished_at = ?, stats_json = ? WHERE run_id = ?",
                (status, utcnow(), json.dumps(stats, default=str), run_id),
            )

    def get_run(self, run_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        out = dict(row)
        out["stats"] = json.loads(out.pop("stats_json") or "{}")
        return out

    def last_run(self, source_id: str | None = None) -> dict | None:
        query = "SELECT run_id FROM runs"
        params: tuple = ()
        if source_id:
            query += " WHERE source_id = ?"
            params = (source_id,)
        row = self.conn.execute(query + " ORDER BY started_at DESC, rowid DESC LIMIT 1", params).fetchone()
        return self.get_run(row["run_id"]) if row else None

    def runs(self, limit: int = 10) -> list[dict]:
        rows = self.conn.execute("SELECT run_id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,))
        return [self.get_run(r["run_id"]) for r in rows.fetchall()]

    # -- items -----------------------------------------------------------------
    @staticmethod
    def make_key(source_id: str, locator: str) -> str:
        return f"{source_id}:{locator}"

    def enqueue(self, source_id: str, items: Iterable[DiscoveredItem], run_id: str) -> tuple[int, int]:
        """Queue discovered items. Returns (new, already_known). Safe to call any number of times."""
        new = known = 0
        with self.transaction() as conn:
            next_pos = conn.execute("SELECT COALESCE(MAX(position), 0) FROM items").fetchone()[0] + 1
            for item in items:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO items (item_key, source_id, source_type, locator, position, status, "
                    "discovered_run, updated_at) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)",
                    (
                        self.make_key(source_id, item.locator),
                        source_id,
                        item.source_type.value,
                        item.locator,
                        next_pos,
                        run_id,
                        utcnow(),
                    ),
                )
                if cur.rowcount:
                    new += 1
                    next_pos += 1
                else:
                    known += 1
        return new, known

    def _to_item(self, row: sqlite3.Row) -> WorkItem:
        return WorkItem(
            item_key=row["item_key"],
            source_id=row["source_id"],
            source_type=SourceType(row["source_type"]),
            locator=row["locator"],
            position=row["position"],
            status=ItemStatus(row["status"]),
            attempts=row["attempts"],
            last_error=row["last_error"],
        )

    def next_batch(self, source_id: str, limit: int, after_position: int = 0) -> list[WorkItem]:
        """The next `limit` PENDING items in discovery order, after `after_position`."""
        rows = self.conn.execute(
            "SELECT * FROM items WHERE source_id = ? AND status = 'PENDING' AND position > ? ORDER BY position LIMIT ?",
            (source_id, after_position, limit),
        ).fetchall()
        return [self._to_item(r) for r in rows]

    def get_item(self, item_key: str) -> WorkItem:
        row = self.conn.execute("SELECT * FROM items WHERE item_key = ?", (item_key,)).fetchone()
        if row is None:
            raise KeyError(item_key)
        return self._to_item(row)

    def items(self, source_id: str, status: ItemStatus | None = None) -> list[WorkItem]:
        query, params = "SELECT * FROM items WHERE source_id = ?", [source_id]
        if status:
            query += " AND status = ?"
            params.append(status.value)
        return [self._to_item(r) for r in self.conn.execute(query + " ORDER BY position", params)]

    def mark_completed(self, item: WorkItem, record: ProductRecord, run_id: str, content_hash: str) -> None:
        """Store the record and confirm the item in ONE transaction."""
        if record.item_key != item.item_key:
            raise ValueError("record does not belong to this item")
        now = utcnow()
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE items SET status = 'COMPLETED', attempts = attempts + 1, last_error = NULL, retryable = 0, "
                "content_hash = ?, completed_run = ?, updated_at = ? WHERE item_key = ? AND status = 'PENDING'",
                (content_hash, run_id, now, item.item_key),
            )
            if cur.rowcount != 1:
                raise StateConflict(f"{item.item_key} is not PENDING; refusing to write a second record")
            conn.execute(
                "INSERT INTO records (item_key, source_id, sku, data_json, run_id, written_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (item.item_key, item.source_id, record.sku, record.model_dump_json(), run_id, now),
            )
            conn.execute(
                "INSERT INTO audit_log (ts, run_id, item_key, level, event, message) VALUES (?, ?, ?, 'INFO', ?, ?)",
                (
                    now,
                    run_id,
                    item.item_key,
                    "ITEM_COMPLETED",
                    f"SKU {record.sku} saved ({record.extraction_mode}, {len(record.anomalies)} flags)",
                ),
            )

    def mark_failed(self, item: WorkItem, error: str, retryable: bool, run_id: str) -> None:
        now = utcnow()
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE items SET status = 'FAILED', attempts = attempts + 1, last_error = ?, retryable = ?, "
                "updated_at = ? WHERE item_key = ? AND status = 'PENDING'",
                (error[:1000], int(retryable), now, item.item_key),
            )
            if cur.rowcount != 1:
                raise StateConflict(f"{item.item_key} is not PENDING")
            conn.execute(
                "INSERT INTO audit_log (ts, run_id, item_key, level, event, message) VALUES (?, ?, ?, 'ERROR', ?, ?)",
                (
                    now,
                    run_id,
                    item.item_key,
                    "ITEM_FAILED_RETRYABLE" if retryable else "ITEM_FAILED",
                    error[:1000],
                ),
            )

    def requeue_failed(self, source_id: str, run_id: str, max_attempts: int, include_permanent: bool = False) -> int:
        """Move FAILED items back to PENDING. By default only retryable ones under the attempt cap."""
        with self.transaction() as conn:
            if include_permanent:
                rows = conn.execute(
                    "SELECT item_key FROM items WHERE source_id = ? AND status = 'FAILED'", (source_id,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT item_key FROM items WHERE source_id = ? AND status = 'FAILED' AND retryable = 1 "
                    "AND attempts < ?",
                    (source_id, max_attempts),
                ).fetchall()
            keys = [r["item_key"] for r in rows]
            for key in keys:
                conn.execute(
                    "UPDATE items SET status = 'PENDING', updated_at = ? WHERE item_key = ? AND status = 'FAILED'",
                    (utcnow(), key),
                )
                conn.execute(
                    "INSERT INTO audit_log (ts, run_id, item_key, level, event, message) "
                    "VALUES (?, ?, ?, 'INFO', 'ITEM_REQUEUED', 'Failed item queued again')",
                    (utcnow(), run_id, key),
                )
        return len(keys)

    def counts(self, source_id: str) -> dict[str, int]:
        out = {s.value: 0 for s in ItemStatus}
        for row in self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM items WHERE source_id = ? GROUP BY status", (source_id,)
        ):
            out[row["status"]] = row["n"]
        out["TOTAL"] = sum(out[s.value] for s in ItemStatus)
        return out

    def sources(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT DISTINCT source_id FROM items ORDER BY source_id")]

    # -- records -----------------------------------------------------------------
    def records(self, source_id: str) -> list[ProductRecord]:
        rows = self.conn.execute(
            "SELECT r.data_json FROM records r JOIN items i USING (item_key) WHERE r.source_id = ? ORDER BY i.position",
            (source_id,),
        )
        return [ProductRecord.model_validate_json(r["data_json"]) for r in rows]

    def record_count(self, source_id: str) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM records WHERE source_id = ?", (source_id,)).fetchone()[0]

    # -- audit -------------------------------------------------------------------
    def log(self, run_id: str | None, item_key: str | None, level: str, event: str, message: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_log (ts, run_id, item_key, level, event, message) VALUES (?, ?, ?, ?, ?, ?)",
                (utcnow(), run_id, item_key, level, event, message[:2000]),
            )

    def audit(self, source_id: str | None = None, limit: int = 5000) -> list[dict]:
        if source_id is None:
            rows = self.conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = self.conn.execute(
                "SELECT a.* FROM audit_log a LEFT JOIN runs r USING (run_id) "
                "WHERE r.source_id = ? OR (a.run_id IS NULL AND a.item_key LIKE ?) ORDER BY a.id DESC LIMIT ?",
                (source_id, f"{source_id}:%", limit),
            )
        return [dict(r) for r in reversed(rows.fetchall())]
