"""Glue: one chat message from the bus to its consequence."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from . import actions, approvals, ledger, outbox
from .bus import ConsumerBusy
from .classifier import Cascade, Detection, ModelsUnavailable, build_prompt
from .db import transaction


def spoken(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%A} {d.day} {d:%B}"


def euros(cents: int) -> str:
    return f"€{cents / 100:,.2f}"


@dataclass
class Pipeline:
    con: sqlite3.Connection
    transport: outbox.Transport
    cascade: Cascade
    now: float = 0
    notes: list[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        self.notes.append(text)

    def handle(self, event: dict) -> None:
        if (event["source"], event["event_type"]) == ("chat", "message"):
            self._message(event["payload"])
        elif (event["source"], event["event_type"]) == ("form", "class_taught"):
            p = event["payload"]
            family, commission = ledger.record_class(self.con, p["session_id"], p["minutes"])
            self.note(f"{p['minutes']} min taught: family {euros(family)}, fee {euros(commission)}")
        else:
            raise ValueError(f"no consumer for {event['source']}/{event['event_type']}")

    def _message(self, m: dict) -> None:
        wake, why = actions.needs_reading(m["author"], m["body"])
        self.note(f"dispatcher: {'read it' if wake else 'skip'} ({why})")
        if not wake:
            return
        known = self.con.execute(
            "SELECT 1 FROM assignments WHERE family_chat = ?", (m["chat_id"],)
        ).fetchone()
        if known is None:
            raise LookupError(f"unknown chat {m['chat_id']}")
        today = datetime.fromtimestamp(m["ts"], UTC).date().isoformat()
        thread = self.con.execute(
            "SELECT * FROM (SELECT * FROM messages WHERE chat_id = ? AND id <= ? "
            "ORDER BY id DESC LIMIT 20) ORDER BY id",
            (m["chat_id"], m["id"]),
        ).fetchall()
        days = [
            r["day"]
            for r in self.con.execute(
                "SELECT s.day FROM sessions s JOIN assignments a ON a.id = s.assignment_id "
                "WHERE a.family_chat = ? AND s.day >= ? ORDER BY s.day",
                (m["chat_id"], today),
            )
        ]
        prompt = build_prompt(m["chat_id"], [dict(r) for r in thread], m["id"], days)
        try:
            found, model = self.cascade.detect(prompt, m["chat_id"], self.now)
        except ModelsUnavailable as exc:
            self.note(f"no model available, message stays queued ({exc})")
            raise ConsumerBusy from exc
        for line in self.cascade.log:
            self.note(f"model: {line}")
        self.note(f"detected: {found.intent} ({found.confidence:.2f}) by {model}: {found.reason}")

        ref = f"message:{m['id']}"
        # The model call was slow, so everything it was based on may have changed. Decide and
        # write under one lock.
        with transaction(self.con):
            later = self.con.execute(
                "SELECT author, body FROM messages WHERE chat_id = ? AND id > ?",
                (m["chat_id"], m["id"]),
            ).fetchall()
            superseded = any(actions.needs_reading(r["author"], r["body"])[0] for r in later)
            decision = actions.decide(self.con, m["chat_id"], found, today, ref, superseded)
            self.note(f"decision: {decision.verdict} ({decision.reason})")
            if decision.verdict == "apply":
                self.con.execute(
                    "UPDATE sessions SET state = 'CANCELLED', note = ? WHERE id = ?",
                    (ref, decision.session_id),
                )
            elif decision.verdict == "ask":
                self._ask(m, found, decision)
        if decision.verdict == "apply":
            self._tell_tutor(decision.session_id, ref)

    def _tell_tutor(self, session_id: int, ref: str) -> None:
        s = self.con.execute(
            "SELECT a.*, s.day FROM sessions s JOIN assignments a ON a.id = s.assignment_id "
            "WHERE s.id = ?",
            (session_id,),
        ).fetchone()
        state, sent = outbox.send_once(
            self.con, self.transport, key=f"cancel:{session_id}:{ref}", workflow="cancellations",
            chat_id=s["tutor_chat"], now=self.now,
            body=f"{s['student']} can't make the {s['subject']} class on {spoken(s['day'])}. "
            "It's cancelled.",
        )  # fmt: skip
        self.note(f"tutor notice: {state}{'' if sent else ' (not sent again)'}")

    def _tutor(self, chat_id: str, session_id: int | None) -> str:
        """Name the tutor only when there is no doubt about which one it is."""
        rows = self.con.execute(
            "SELECT DISTINCT a.tutor FROM assignments a LEFT JOIN sessions s "
            "ON s.assignment_id = a.id WHERE a.family_chat = ? AND (? IS NULL OR s.id = ?)",
            (chat_id, session_id, session_id),
        ).fetchall()
        return rows[0]["tutor"] if len(rows) == 1 else "the tutor"

    def _ask(self, m: dict, found: Detection, decision: actions.Decision) -> None:
        if self.con.execute(
            "SELECT 1 FROM approvals WHERE json_extract(payload, '$.ref') = ?", (m["id"],)
        ).fetchone():  # redelivered event: the question is already on the owner's list
            return
        kind = "send_draft"
        if found.intent == "payment" and found.amount:
            kind, payload = "confirm_payment", {"debtor": m["chat_id"], "amount": found.amount}
        elif found.intent == "payment":
            payload = {"body": "Thanks! How much did you send?"}
        elif found.intent == "reschedule":
            when = spoken(found.new_day) if found.new_day else "another day"
            tutor = self._tutor(m["chat_id"], decision.session_id)
            payload = {"body": f"Got it, I'll check {when} with {tutor}."}
        else:
            payload = {"body": "Just to be sure: which class do you mean?"}
        i = approvals.request(
            self.con, kind, m["chat_id"], payload | {"ref": m["id"]}, decision.reason, self.now,
            read_up_to=m["id"],
        )  # fmt: skip
        self.note(f"question #{i} for the owner: {decision.reason}")
