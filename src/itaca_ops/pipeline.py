"""Glue: one chat message from the bus to its consequence."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from . import actions, approvals, ledger, outbox
from .bus import ConsumerBusy
from .classifier import Cascade, ModelsUnavailable, build_prompt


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
        a = self.con.execute(
            "SELECT * FROM assignments WHERE family_chat = ?", (m["chat_id"],)
        ).fetchone()
        if a is None:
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
        decision = actions.decide(self.con, m["chat_id"], found, today, ref)
        self.note(f"decision: {decision.verdict} ({decision.reason})")
        if decision.verdict == "apply":
            self._cancel(a, decision.session_id, found.day, ref)
        elif decision.verdict == "ask":
            self._ask(a, m, found, decision)

    def _cancel(self, a: sqlite3.Row, session_id: int, day: str, ref: str) -> None:
        self.con.execute(
            "UPDATE sessions SET state = 'CANCELLED', note = ? WHERE id = ?", (ref, session_id)
        )
        state, sent = outbox.send_once(
            self.con, self.transport, key=f"cancel:{session_id}:{ref}", workflow="cancellations",
            chat_id=a["tutor_chat"], now=self.now,
            body=f"{a['student']} can't make the {a['subject']} class on {spoken(day)}. "
            "It's cancelled.",
        )  # fmt: skip
        self.note(f"tutor notice: {state}{'' if sent else ' (not sent again)'}")

    def _ask(self, a: sqlite3.Row, m: dict, found, decision: actions.Decision) -> None:
        if found.intent == "payment" and found.amount:
            kind, payload = "confirm_payment", {"debtor": a["student"], "amount": found.amount}
            chat = m["chat_id"]
        elif found.intent == "payment":
            kind, chat = "send_draft", m["chat_id"]
            payload = {"body": "Thanks! How much did you send?"}
        elif found.intent == "reschedule":
            when = spoken(found.new_day) if found.new_day else "another day"
            kind, chat = "send_draft", m["chat_id"]
            payload = {"body": f"Got it, I'll check {when} with {a['tutor']}."}
        else:
            kind, chat = "send_draft", m["chat_id"]
            payload = {"body": "Just to be sure: which class do you mean?"}
        n = self.con.execute(
            "SELECT id FROM approvals WHERE json_extract(payload, '$.ref') = ?", (m["id"],)
        ).fetchone()
        if n:  # redelivered event: the question is already on the owner's list
            return
        i = approvals.request(self.con, kind, chat, payload | {"ref": m["id"]}, decision.reason,
                              self.now)  # fmt: skip
        self.note(f"question #{i} for the owner: {decision.reason}")
