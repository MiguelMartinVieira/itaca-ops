"""One SQLite file holds all operational state.

Amounts are integer cents. Timestamps are Unix seconds passed in by the caller, never read
from the clock here, so a whole week can be replayed deterministically.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (          -- what the chat gateway stored
  id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL, author TEXT NOT NULL,
  body TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inbox_events (      -- durable bus
  id INTEGER PRIMARY KEY, source TEXT NOT NULL, event_type TEXT NOT NULL,
  dedupe_key TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT, created_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS bus_cursors (source TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (            -- every message that leaves the building
  id INTEGER PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, workflow TEXT NOT NULL,
  chat_id TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'PENDING',
  after_id INTEGER NOT NULL DEFAULT 0,         -- last message stored before we tried to send
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, updated_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (         -- what a human must decide
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, chat_id TEXT NOT NULL, payload TEXT NOT NULL,
  reason TEXT NOT NULL, seen_id INTEGER NOT NULL, seen_hash TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'PENDING', decided_by TEXT, updated_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS assignments (       -- a tutor teaching a student
  id INTEGER PRIMARY KEY, student TEXT NOT NULL, tutor TEXT NOT NULL, subject TEXT NOT NULL,
  family_chat TEXT NOT NULL, tutor_chat TEXT NOT NULL,
  family_rate INTEGER NOT NULL CHECK (typeof(family_rate) = 'integer'),
  tutor_rate INTEGER NOT NULL CHECK (typeof(tutor_rate) = 'integer'));
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY, assignment_id INTEGER NOT NULL REFERENCES assignments(id),
  day TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'PLANNED', note TEXT);
CREATE TABLE IF NOT EXISTS obligations (       -- who owes what to whom, one row per debt
  id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions(id),
  kind TEXT NOT NULL, debtor TEXT NOT NULL, creditor TEXT NOT NULL,
  amount INTEGER NOT NULL CHECK (typeof(amount) = 'integer' AND amount > 0),
  paid INTEGER NOT NULL DEFAULT 0
    CHECK (typeof(paid) = 'integer' AND paid BETWEEN 0 AND amount),
  UNIQUE (session_id, kind));
CREATE TABLE IF NOT EXISTS postings (          -- double-entry journal, append-only
  id INTEGER PRIMARY KEY, ref TEXT NOT NULL, account TEXT NOT NULL,
  debit INTEGER NOT NULL DEFAULT 0 CHECK (typeof(debit) = 'integer'),
  credit INTEGER NOT NULL DEFAULT 0 CHECK (typeof(credit) = 'integer'), ts REAL NOT NULL,
  UNIQUE (ref, account));
"""


def connect(path: str | Path = ":memory:") -> sqlite3.Connection:
    con = sqlite3.connect(path, isolation_level=None, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)
    return con


@contextmanager
def transaction(con: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Take the write lock up front, so read-check-write sequences cannot interleave.

    Inside another transaction it becomes a savepoint: all or nothing either way.
    """
    if con.in_transaction:
        con.execute("SAVEPOINT nested")
        try:
            yield con
        except BaseException:
            con.execute("ROLLBACK TO nested")
            con.execute("RELEASE nested")
            raise
        con.execute("RELEASE nested")
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")
