"""What to do with a detection. Plain rules, no model: this is where authority lives.

An action runs unattended only if it is unambiguous, reversible with another message, and moves
no money. Everything else becomes a question for the owner.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from .classifier import Detection

APPLY_FROM = 0.85
ASK_FROM = 0.50

_COURTESY = re.compile(
    r"^\W*(?:ok(?:ay)?|thanks?(?: you)?(?: so much| a lot)?|perfect|great|got it|see you|bye)"
    r"(?:\W+(?:ok(?:ay)?|thanks?(?: you)?|perfect|great|see you|bye))*\W*$",
    re.I,
)


@dataclass(frozen=True)
class Decision:
    verdict: str  # apply | ask | ignore
    reason: str
    session_id: int | None = None


def needs_reading(author: str, body: str) -> tuple[bool, str]:
    """The dispatcher's gate. Deciding whether to wake a model must not cost a model call."""
    if author == "academy":
        return False, "our own message"
    if _COURTESY.match(body):
        return False, "courtesy, nothing to do"
    return True, "may contain a request"


def decide(
    con: sqlite3.Connection, chat_id: str, d: Detection, today: str, ref: str,
    superseded: bool = False,
) -> Decision:  # fmt: skip
    """`superseded` means the family has written again since the message behind this detection."""
    if d.intent == "none" or d.confidence < ASK_FROM:
        return Decision("ignore", d.reason or "nothing to act on")
    if d.intent == "payment":
        if d.amount is None:
            return Decision("ask", "says they paid, but not how much")
        return Decision("ask", "money never moves without a person")

    rows = con.execute(
        "SELECT s.id, s.state, s.note FROM sessions s JOIN assignments a ON a.id = s.assignment_id "
        "WHERE a.family_chat = ? AND s.day = ?",
        (chat_id, d.day),
    ).fetchall()
    mine = [r for r in rows if r["note"] == ref]
    if len(mine) == 1:  # this same message was half-processed before a crash: finish the job
        return Decision("apply", "resuming", mine[0]["id"])
    planned = [r for r in rows if r["state"] == "PLANNED"]
    if len(planned) != 1:
        return Decision("ask", f"{len(planned)} planned classes match {d.day}")
    if d.intent == "reschedule":
        return Decision("ask", "the tutor has to agree to the new day", planned[0]["id"])
    if d.day < today:
        return Decision("ask", "the class is already in the past", planned[0]["id"])
    if d.confidence < APPLY_FROM:
        return Decision("ask", f"confidence {d.confidence:.2f} < {APPLY_FROM}", planned[0]["id"])
    if superseded:
        return Decision("ask", "the family wrote again before this was read", planned[0]["id"])
    return Decision("apply", "one matching class, clear request", planned[0]["id"])
