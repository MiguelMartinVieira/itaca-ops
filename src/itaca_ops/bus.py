"""Durable event bus: push for speed, a cursor sweep for certainty.

The chat gateway pushes each message over loopback HTTP. Pushes get lost (restarts, timeouts),
so a sweep also reads the gateway's own store from the last known id. Both paths compute the
same dedupe key, so whichever arrives second is a no-op.

Delivery is at least once. Handlers must be idempotent, which is what the outbox is for.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from typing import Any

from .db import transaction

SOURCES = frozenset({"chat", "form", "system"})
MAX_ATTEMPTS = 3
MAX_KEY_LEN = 256
MAX_PAYLOAD_BYTES = 64 * 1024
MAX_BODY_CHARS = 8_000


class ConsumerBusy(Exception):
    """Another process holds the workflow. Defer without spending an attempt."""


def dedupe_key(source: str, event_type: str, ref: str) -> str:
    if source not in SOURCES:
        raise ValueError(f"unknown source: {source!r}")
    if not event_type.strip() or not str(ref).strip():
        raise ValueError("event_type and ref are required")

    def esc(text: str) -> str:
        return text.strip().replace("%", "%25").replace(":", "%3A")

    key = f"{esc(source)}:{esc(event_type)}:{esc(str(ref))}"
    if len(key) > MAX_KEY_LEN:  # "%#" never comes out of esc(), so no short key can match
        digest = hashlib.sha256(key.encode()).hexdigest()[:32]
        key = f"{key[: MAX_KEY_LEN - 34]}%#{digest}"
    return key


def publish(
    con: sqlite3.Connection, source: str, event_type: str, ref: str, payload: dict, now: float
) -> bool:
    """Store the event. Returns False if this exact event was already on the bus."""
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True)
    if len(raw.encode()) > MAX_PAYLOAD_BYTES:
        raise ValueError("payload too large")
    cur = con.execute(
        "INSERT OR IGNORE INTO inbox_events (source, event_type, dedupe_key, payload, created_ts) "
        "VALUES (?, ?, ?, ?, ?)",
        (source, event_type, dedupe_key(source, event_type, ref), raw, now),
    )
    return cur.rowcount == 1


def publish_message(con: sqlite3.Connection, row: sqlite3.Row | dict, now: float) -> bool:
    """Single place where a chat message becomes an event, shared by push and sweep.

    A huge message is trimmed in the event, or it would stop the sweep for everyone behind it.
    The full text stays in `messages`, which is what the model reads.
    """
    m = dict(row)
    if len(m["body"]) > MAX_BODY_CHARS:
        m["body"] = m["body"][:MAX_BODY_CHARS] + " [trimmed]"
    return publish(con, "chat", "message", f"{m['chat_id']}/{m['id']}", m, now)


def sweep(con: sqlite3.Connection, now: float, limit: int = 500) -> dict[str, int]:
    """Read messages past the cursor. Events and cursor move in the same transaction."""
    with transaction(con):
        row = con.execute("SELECT value FROM bus_cursors WHERE source = 'chat'").fetchone()
        cursor = row["value"] if row else 0
        rows = con.execute(
            "SELECT * FROM messages WHERE id > ? ORDER BY id LIMIT ?", (cursor, limit)
        ).fetchall()
        recovered = sum(publish_message(con, r, now) for r in rows)
        if rows:
            con.execute(
                "INSERT INTO bus_cursors VALUES ('chat', ?) "
                "ON CONFLICT (source) DO UPDATE SET value = excluded.value",
                (rows[-1]["id"],),
            )
    return {"read": len(rows), "recovered": recovered, "duplicates": len(rows) - recovered}


def drain(
    con: sqlite3.Connection, handler: Callable[[dict[str, Any]], Any], limit: int = 100
) -> dict[str, int]:
    """Process pending events. One bad event never blocks the ones behind it."""
    stats = {"done": 0, "failed": 0, "deferred": 0}
    rows = con.execute(
        "SELECT * FROM inbox_events WHERE state = 'PENDING' "
        "OR (state = 'ERROR' AND attempts < ?) ORDER BY id LIMIT ?",
        (MAX_ATTEMPTS, limit),
    ).fetchall()
    for row in rows:
        event = dict(row) | {"payload": json.loads(row["payload"])}
        try:
            handler(event)
        except ConsumerBusy:
            stats["deferred"] += 1
        except Exception as exc:  # noqa: BLE001 - recorded, retried, then surfaced by the audit
            con.execute(
                "UPDATE inbox_events SET state = 'ERROR', attempts = attempts + 1, "
                "last_error = ? WHERE id = ? AND state != 'DONE'",  # another worker may have won
                (f"{type(exc).__name__}: {exc}", row["id"]),
            )
            stats["failed"] += 1
        else:
            con.execute(
                "UPDATE inbox_events SET state = 'DONE', attempts = attempts + 1, "
                "last_error = NULL WHERE id = ? AND state != 'DONE'",
                (row["id"],),
            )
            stats["done"] += 1
    return stats
