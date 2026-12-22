"""Human approval bound to what the human (and the agent) had actually seen.

A draft is written against a specific state of the conversation. If the family writes again
before the owner says "ok", that "ok" answers a question that no longer exists. So every
approval stores the last message it saw, and execution re-reads the chat first.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from . import outbox
from .db import transaction

PENDING, RUNNING, DONE = "PENDING", "RUNNING", "DONE"
BLOCKED, DISCARDED, FAILED, UNCERTAIN = "BLOCKED_NEW_MESSAGE", "DISCARDED", "FAILED", "UNCERTAIN"
KINDS = frozenset({"send_draft", "confirm_payment"})
OWNERS = frozenset({"miguel", "partner"})
CLOSED = frozenset({DONE, DISCARDED})
OUTCOMES = {outbox.ACCEPTED: DONE, outbox.VERIFIED: DONE, outbox.FAILED_SAFE: FAILED}


def _last_seen(con: sqlite3.Connection, chat_id: str, up_to: int | None = None) -> tuple[int, str]:
    row = con.execute(
        "SELECT id, chat_id, author, body, ts FROM messages WHERE chat_id = :chat "
        "AND (:up_to IS NULL OR id <= :up_to) ORDER BY id DESC LIMIT 1",
        {"chat": chat_id, "up_to": up_to},
    ).fetchone()
    raw = json.dumps(tuple(row) if row else None, ensure_ascii=False)
    return (row["id"] if row else 0), hashlib.sha256(raw.encode()).hexdigest()


def request(
    con: sqlite3.Connection, kind: str, chat_id: str, payload: dict, reason: str, now: float,
    read_up_to: int | None = None,
) -> int:  # fmt: skip
    """Ask the owner. `read_up_to` is the last message the asker read, by default the newest.

    If something newer is already in the chat, the approval is born stale and will be blocked.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown approval kind: {kind!r}")
    if kind == "send_draft" and not str(payload.get("body") or "").strip():
        raise ValueError("send_draft needs a body")
    if kind == "confirm_payment":
        amount = payload.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise ValueError("confirm_payment needs a positive amount in cents")
    seen_id, seen_hash = _last_seen(con, chat_id, read_up_to)
    cur = con.execute(
        "INSERT INTO approvals (kind, chat_id, payload, reason, seen_id, seen_hash, updated_ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (kind, chat_id, json.dumps(payload, ensure_ascii=False), reason, seen_id, seen_hash, now),
    )
    return int(cur.lastrowid)


def _set(con: sqlite3.Connection, approval_id: int, state: str, now: float) -> str:
    con.execute(
        "UPDATE approvals SET state = ?, updated_ts = ? WHERE id = ?", (state, now, approval_id)
    )
    return state


def discard(con: sqlite3.Connection, approval_id: int, by: str, now: float) -> bool:
    if by not in OWNERS:
        raise PermissionError(f"{by!r} cannot decide approvals")
    cur = con.execute(
        "UPDATE approvals SET state = ?, decided_by = ?, updated_ts = ? "
        "WHERE id = ? AND state IN (?, ?, ?)",
        (DISCARDED, by, now, approval_id, PENDING, BLOCKED, FAILED),
    )
    return cur.rowcount == 1


def approve(
    con: sqlite3.Connection, transport: outbox.Transport, approval_id: int, by: str, now: float
) -> str:
    """Execute an approval exactly once. Returns its resulting state."""
    from . import ledger

    if by not in OWNERS:
        raise PermissionError(f"{by!r} cannot decide approvals")
    with transaction(con):
        row = con.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        if row is None:
            raise LookupError(f"no approval {approval_id}")
        if row["state"] != PENDING:
            return row["state"]
        con.execute("UPDATE approvals SET decided_by = ? WHERE id = ?", (by, approval_id))
        if _last_seen(con, row["chat_id"]) != (row["seen_id"], row["seen_hash"]):
            return _set(con, approval_id, BLOCKED, now)
        payload = json.loads(row["payload"])
        if row["kind"] == "confirm_payment":
            # Money and state commit together: no half-applied payment is possible.
            ledger.apply_payment(
                con, payload["debtor"], payload["amount"], f"approval-{approval_id}", now
            )
            return _set(con, approval_id, DONE, now)
        _set(con, approval_id, RUNNING, now)
    state, _ = outbox.send_once(
        con, transport, key=f"approval:{approval_id}", workflow="approvals",
        chat_id=row["chat_id"], body=payload["body"], now=now,
    )  # fmt: skip
    return _set(con, approval_id, OUTCOMES.get(state, UNCERTAIN), now)


def settle(
    con: sqlite3.Connection, approval_id: int, by: str, now: float, arrived: bool | None = None
) -> str:
    """Close an approval whose send timed out or died midway. It never sends anything.

    The chat is the evidence. If it is not enough, the owner says whether the message `arrived`.
    """
    if by not in OWNERS:
        raise PermissionError(f"{by!r} cannot decide approvals")
    with transaction(con):
        row = con.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        if row is None:
            raise LookupError(f"no approval {approval_id}")
        if row["state"] not in (RUNNING, UNCERTAIN):
            return row["state"]
        key = f"approval:{approval_id}"
        if outbox.get(con, key):
            state = outbox.reconcile(con, key, now, arrived)
        elif now - row["updated_ts"] >= outbox.STUCK_AFTER:
            state = outbox.FAILED_SAFE  # died before reaching the outbox: nothing left
        else:
            return row["state"]
        if state == outbox.SENDING:
            return row["state"]  # still in flight
        return _set(con, approval_id, OUTCOMES.get(state, UNCERTAIN), now)
