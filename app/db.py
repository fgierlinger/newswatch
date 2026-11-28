"""SQLite persistence: subscribers, seen articles and watcher state."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS subscribers (
    email            TEXT PRIMARY KEY,
    status           TEXT NOT NULL CHECK (status IN ('pending', 'active')),
    created_at       TEXT NOT NULL,
    confirmation_sent_at TEXT,
    confirmed_at     TEXT
);
CREATE TABLE IF NOT EXISTS seen_items (
    url        TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    first_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Subscriber:
    email: str
    status: str
    created_at: datetime
    confirmation_sent_at: datetime | None
    confirmed_at: datetime | None


def _row_to_subscriber(row: sqlite3.Row) -> Subscriber:
    def parse(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value) if value else None

    return Subscriber(
        email=row["email"],
        status=row["status"],
        created_at=parse(row["created_at"]),
        confirmation_sent_at=parse(row["confirmation_sent_at"]),
        confirmed_at=parse(row["confirmed_at"]),
    )


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:  # commits or rolls back
                yield conn
        finally:
            conn.close()

    # --- subscribers -------------------------------------------------------
    def get_subscriber(self, email: str) -> Subscriber | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM subscribers WHERE email = ?", (email,)).fetchone()
        return _row_to_subscriber(row) if row else None

    def add_pending(self, email: str) -> None:
        now = _iso(utcnow())
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO subscribers (email, status, created_at) VALUES (?, 'pending', ?)",
                (email, now),
            )

    def mark_confirmation_sent(self, email: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE subscribers SET confirmation_sent_at = ? WHERE email = ?",
                (_iso(utcnow()), email),
            )

    def activate(self, email: str) -> bool:
        """Activate a pending subscriber. Returns False if there is no such row."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE subscribers SET status = 'active', confirmed_at = COALESCE(confirmed_at, ?) "
                "WHERE email = ?",
                (_iso(utcnow()), email),
            )
        return cur.rowcount > 0

    def remove(self, email: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM subscribers WHERE email = ?", (email,))
        return cur.rowcount > 0

    def active_emails(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT email FROM subscribers WHERE status = 'active' ORDER BY email"
            ).fetchall()
        return [r["email"] for r in rows]

    def purge_stale_pending(self, max_age: timedelta) -> int:
        cutoff = _iso(utcnow() - max_age)
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM subscribers WHERE status = 'pending' AND created_at < ?", (cutoff,)
            )
        return cur.rowcount

    def count_by_status(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM subscribers GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    # --- seen items --------------------------------------------------------
    def seen_urls(self) -> set[str]:
        with self._connect() as conn:
            return {r["url"] for r in conn.execute("SELECT url FROM seen_items")}

    def add_seen(self, items: list[tuple[str, str]]) -> None:
        now = _iso(utcnow())
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO seen_items (url, title, first_seen) VALUES (?, ?, ?)",
                [(url, title, now) for url, title in items],
            )

    # --- key/value state ---------------------------------------------------
    def get_state(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
