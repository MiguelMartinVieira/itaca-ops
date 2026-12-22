"""Nightly audit: invariants checked in SQL, without a model."""

from __future__ import annotations

import sqlite3

from . import approvals, bus, ledger, outbox

CHECKS: dict[str, tuple[str, str]] = {
    "OUTBOX_UNCERTAIN": (
        "Message may or may not have arrived. Read the chat, do not resend.",
        f"SELECT idempotency_key AS subject, last_error AS detail FROM outbox "
        f"WHERE state = '{outbox.UNCERTAIN}'",
    ),
    "OUTBOX_STUCK": (
        "The process died between sending and recording.",
        f"SELECT idempotency_key AS subject, workflow AS detail FROM outbox "
        f"WHERE state = '{outbox.SENDING}' AND updated_ts < :now - {outbox.STUCK_AFTER}",
    ),
    "APPROVAL_STALE": (
        "A question has been open for more than a day.",
        f"SELECT 'approval ' || id AS subject, reason AS detail FROM approvals "
        f"WHERE state IN ('{approvals.PENDING}', '{approvals.RUNNING}', '{approvals.FAILED}') "
        "AND updated_ts < :now - 86400",
    ),
    "APPROVAL_BLOCKED": (
        "Approved too late: the conversation had moved on.",
        f"SELECT 'approval ' || id AS subject, reason AS detail FROM approvals "
        f"WHERE state = '{approvals.BLOCKED}'",
    ),
    "EVENT_EXHAUSTED": (
        "An event failed on every attempt and needs a person.",
        f"SELECT dedupe_key AS subject, last_error AS detail FROM inbox_events "
        f"WHERE state = 'ERROR' AND attempts >= {bus.MAX_ATTEMPTS}",
    ),
    "CLASS_UNRECORDED": (
        "A planned class is in the past and the tutor has not recorded it.",
        "SELECT a.student || ' ' || s.day AS subject, a.tutor AS detail FROM sessions s "
        "JOIN assignments a ON a.id = s.assignment_id "
        "WHERE s.state = 'PLANNED' AND s.day < date(:now, 'unixepoch')",
    ),
    "CANCELLED_BUT_BILLED": (
        "A cancelled class still has a debt.",
        "SELECT 'session ' || s.id AS subject, o.kind AS detail FROM sessions s "
        "JOIN obligations o ON o.session_id = s.id WHERE s.state = 'CANCELLED'",
    ),
}


def run(con: sqlite3.Connection, now: float) -> list[dict]:
    findings = [
        {"code": code, "meaning": meaning, "subject": r["subject"], "detail": r["detail"]}
        for code, (meaning, sql) in CHECKS.items()
        for r in con.execute(sql, {"now": now})
    ]
    if drift := ledger.trial_balance(con):
        findings.append(
            {"code": "LEDGER_UNBALANCED", "meaning": "Debits and credits differ.",
             "subject": "journal", "detail": f"{drift} cents"}
        )  # fmt: skip
    return findings
