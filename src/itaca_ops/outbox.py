"""Transactional outbox: nothing is sent twice, and "I don't know" is a real state.

The hard case is not success or failure. It is a timeout after the request left: the family may
or may not have received the message. That row becomes UNCERTAIN and blocks its idempotency key
until somebody looks at the chat. It is never retried blindly.
"""

from __future__ import annotations

import sqlite3
from typing import Protocol

from .db import transaction

PENDING, SENDING, ACCEPTED = "PENDING", "SENDING", "ACCEPTED"
VERIFIED, FAILED_SAFE, UNCERTAIN = "VERIFIED", "FAILED_SAFE", "UNCERTAIN"

TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({SENDING, FAILED_SAFE}),
    SENDING: frozenset({ACCEPTED, FAILED_SAFE, UNCERTAIN}),
    ACCEPTED: frozenset({VERIFIED}),
    FAILED_SAFE: frozenset({SENDING}),
    UNCERTAIN: frozenset({VERIFIED, FAILED_SAFE}),  # only after looking at the evidence
    VERIFIED: frozenset(),
}
STUCK_AFTER = 900  # seconds in SENDING before we assume the process died


class NotSent(Exception):
    """The transport guarantees the message did not leave (refused connection, 4xx)."""


class Transport(Protocol):
    def send(self, chat_id: str, body: str) -> None: ...


def get(con: sqlite3.Connection, key: str) -> sqlite3.Row:
    return con.execute("SELECT * FROM outbox WHERE idempotency_key = ?", (key,)).fetchone()


def move(con: sqlite3.Connection, key: str, new: str, now: float, error: str | None = None) -> bool:
    """Compare-and-swap. Returns False if the current state does not allow the move."""
    sources = [s for s, nexts in TRANSITIONS.items() if new in nexts]
    marks = ",".join("?" * len(sources))
    cur = con.execute(
        f"UPDATE outbox SET state = ?, last_error = ?, updated_ts = ?, attempts = attempts + ? "
        f"WHERE idempotency_key = ? AND state IN ({marks})",
        (new, error, now, int(new == SENDING), key, *sources),
    )
    return cur.rowcount == 1


def send_once(
    con: sqlite3.Connection, transport: Transport, *, key: str, workflow: str,
    chat_id: str, body: str, now: float,
) -> tuple[str, bool]:  # fmt: skip
    """Send a message at most once per key. Returns (state, whether this call sent it)."""
    with transaction(con):
        con.execute(
            "INSERT OR IGNORE INTO outbox (idempotency_key, workflow, chat_id, body, updated_ts) "
            "VALUES (?, ?, ?, ?, ?)",
            (key, workflow, chat_id, body, now),
        )
        row = get(con, key)
        if (row["chat_id"], row["body"]) != (chat_id, body):
            raise ValueError(f"key {key!r} was already used for a different message")
        if not move(con, key, SENDING, now):
            return row["state"], False
        con.execute(
            "UPDATE outbox SET after_id = (SELECT COALESCE(MAX(id), 0) FROM messages) "
            "WHERE idempotency_key = ?",
            (key,),
        )
    # The network call happens outside the transaction. If the process dies here the row stays
    # in SENDING, which also blocks a resend and which the audit reports.
    try:
        transport.send(chat_id, body)
    except NotSent as exc:
        move(con, key, FAILED_SAFE, now, str(exc))
        return FAILED_SAFE, False
    except Exception as exc:  # noqa: BLE001 - anything else means we cannot tell
        move(con, key, UNCERTAIN, now, f"{type(exc).__name__}: {exc}")
        return UNCERTAIN, True
    move(con, key, ACCEPTED, now)
    return ACCEPTED, True


def reconcile(con: sqlite3.Connection, key: str, now: float, arrived: bool | None = None) -> str:
    """Settle an UNCERTAIN row by reading the chat, not by sending again.

    `arrived` is the word of a person who looked, for when the chat alone does not settle it.
    """
    with transaction(con):
        row = get(con, key)
        if row["state"] == SENDING and now - row["updated_ts"] >= STUCK_AFTER:
            move(con, key, UNCERTAIN, now, "the process died while sending")
            row = get(con, key)
        if row["state"] != UNCERTAIN:
            return row["state"]
        if arrived is None:
            # The same text may have been sent under other keys. Each of those explains one copy.
            copies, explained = con.execute(
                "SELECT (SELECT COUNT(*) FROM messages WHERE chat_id = :chat AND body = :body "
                "AND author = 'academy' AND id > :after), (SELECT COUNT(*) FROM outbox "
                "WHERE chat_id = :chat AND body = :body AND after_id >= :after "
                "AND idempotency_key != :key AND state NOT IN ('PENDING', 'FAILED_SAFE'))",
                {"chat": row["chat_id"], "body": row["body"], "after": row["after_id"], "key": key},
            ).fetchone()
            if copies <= explained:
                return UNCERTAIN  # not finding it proves nothing, so a person decides
            arrived = True
        state = VERIFIED if arrived else FAILED_SAFE
        move(con, key, state, now)
        return state
