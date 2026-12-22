"""Money: integer cents, one row per debt, double entry, FIFO partial payments.

In the academy the family pays the tutor, and the tutor owes the academy a commission. Each
taught class therefore creates two obligations.
"""

from __future__ import annotations

import sqlite3
from decimal import ROUND_HALF_UP, Decimal


def amount_for(rate_cents: int, minutes: int) -> int:
    """Price of a class. Decimal and explicit rounding: 0.1 + 0.2 has no place in an invoice."""
    if rate_cents <= 0 or minutes <= 0:
        raise ValueError("rate and minutes must be positive")
    exact = Decimal(rate_cents) * minutes / 60
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def record_class(con: sqlite3.Connection, session_id: int, minutes: int) -> tuple[int, int]:
    """Turn a taught class into debts. Recording it twice creates nothing new."""
    s = con.execute(
        "SELECT s.state, a.* FROM sessions s JOIN assignments a ON a.id = s.assignment_id "
        "WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if s is None:
        raise LookupError(f"no session {session_id}")
    if s["state"] == "CANCELLED":
        raise ValueError(f"session {session_id} was cancelled but arrived as taught")
    family = amount_for(s["family_rate"], minutes)
    commission = family - amount_for(s["tutor_rate"], minutes)
    if commission <= 0:
        raise ValueError(f"assignment {s['id']} has no margin")
    con.executemany(
        "INSERT OR IGNORE INTO obligations (session_id, kind, debtor, creditor, amount) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (session_id, "class", s["student"], s["tutor"], family),
            (session_id, "commission", s["tutor"], "academy", commission),
        ],
    )
    con.execute("UPDATE sessions SET state = 'TAUGHT' WHERE id = ?", (session_id,))
    return family, commission


def owed(con: sqlite3.Connection, debtor: str) -> int:
    return con.execute(
        "SELECT COALESCE(SUM(amount - paid), 0) FROM obligations WHERE debtor = ?", (debtor,)
    ).fetchone()[0]


def apply_payment(
    con: sqlite3.Connection, debtor: str, amount: int, ref: str, now: float
) -> list[tuple[int, int]]:
    """Allocate a payment to the oldest debts first. Must run inside a transaction.

    Overpayment is rejected instead of absorbed: it is always a question for a person.
    """
    if amount <= 0:
        raise ValueError("amount must be positive")
    if amount > owed(con, debtor):
        raise ValueError(f"{debtor} would overpay")
    left, allocated = amount, []
    received: dict[str, int] = {}
    for o in con.execute(
        "SELECT o.id, o.creditor, o.amount - o.paid AS due FROM obligations o JOIN sessions s "
        "ON s.id = o.session_id WHERE o.debtor = ? AND o.paid < o.amount ORDER BY s.day, o.id",
        (debtor,),
    ).fetchall():
        part = min(left, o["due"])
        con.execute("UPDATE obligations SET paid = paid + ? WHERE id = ?", (part, o["id"]))
        allocated.append((o["id"], part))
        received[o["creditor"]] = received.get(o["creditor"], 0) + part
        left -= part
        if not left:
            break
    con.executemany(
        "INSERT INTO postings (ref, account, debit, credit, ts) VALUES (?, ?, ?, ?, ?)",
        [(ref, f"cash:{creditor}", part, 0, now) for creditor, part in received.items()]
        + [(ref, f"receivable:{debtor}", 0, amount, now)],
    )
    return allocated


def trial_balance(con: sqlite3.Connection) -> int:
    """Total debits minus total credits. Anything but zero is a bug."""
    return con.execute("SELECT COALESCE(SUM(debit - credit), 0) FROM postings").fetchone()[0]
