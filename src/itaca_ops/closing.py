"""Saturday closing: tell each family what it owes, exactly once, and hold anything unclear."""

from __future__ import annotations

import sqlite3

from . import approvals, outbox
from .pipeline import euros

READY, HELD, SETTLED = "READY", "HELD", "SETTLED"


def build(con: sqlite3.Connection) -> list[dict]:
    """Classify every family before sending anything, so a person can check the whole batch."""
    items = []
    for a in con.execute("SELECT * FROM assignments ORDER BY student").fetchall():
        lines = [
            dict(r)
            for r in con.execute(
                "SELECT s.day, o.amount, o.paid FROM obligations o JOIN sessions s "
                "ON s.id = o.session_id WHERE s.assignment_id = ? AND o.kind = 'class' "
                "ORDER BY s.day",
                (a["id"],),
            )
        ]
        due = sum(r["amount"] - r["paid"] for r in lines)
        open_question = con.execute(
            "SELECT id, reason FROM approvals WHERE chat_id = ? AND state NOT IN (?, ?)",
            (a["family_chat"], *sorted(approvals.CLOSED)),
        ).fetchone()
        if not due:
            status, why = SETTLED, "nothing owed"
        elif open_question:
            status, why = HELD, f"question #{open_question['id']}: {open_question['reason']}"
        else:
            status, why = READY, f"{len(lines)} class{'es' if len(lines) != 1 else ''} recorded"
        items.append(
            {"id": a["id"], "student": a["student"], "tutor": a["tutor"], "subject": a["subject"],
             "chat": a["family_chat"], "due": due, "status": status, "why": why, "lines": lines}
        )  # fmt: skip
    return items


def key(day: str, item: dict) -> str:
    """One message per assignment and week. Names repeat, ids do not."""
    return f"closing:{day}:{item['id']}"


def send(
    con: sqlite3.Connection, transport: outbox.Transport, day: str, now: float
) -> list[tuple[str, str, bool]]:
    """Send every READY item. Safe to run again after a crash."""
    results = []
    for item in build(con):
        if item["status"] != READY:
            continue
        previous = outbox.get(con, key(day, item))
        body = (
            previous["body"]  # what we told them stands, even if the numbers moved since
            if previous
            else f"Hi! This week's {item['subject']} for {item['student']} comes to "
            f"{euros(item['due'])}, payable to {item['tutor']}."
        )
        state, sent = outbox.send_once(
            con, transport, key=key(day, item), workflow="closing", chat_id=item["chat"],
            body=body, now=now,
        )  # fmt: skip
        results.append((item["student"], state, sent))
    return results
