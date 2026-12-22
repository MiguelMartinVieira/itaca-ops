"""Build docs/ from a fresh run and the saved eval answers."""

from __future__ import annotations

import json
from html import escape
from pathlib import Path

from . import closing, evals, outbox
from .classifier import RuleModel
from .pipeline import euros
from .simulate import Simulation

TEMPLATES = Path(__file__).parent / "templates"

# Counted on the production server, not computed here. Update both lines together.
PRODUCTION = {
    "figures": [
        ["1,373", "commits"],
        ["2,237", "Python test functions"],
        ["18", "scheduled jobs"],
        ["42,554", "chat messages stored"],
    ],
    "note": "Counted on the production repository and databases on 22 December 2026.",
}


def eval_table() -> dict:
    """The baseline is scored now. LLM rows are graded now, from answers saved in the repo."""
    cases = evals.load(evals.DIR / "cases.jsonl")
    runs = [{"model": "Keyword baseline", "answers": evals.answers(RuleModel(), cases)}]
    runs += [json.loads(p.read_text()) for p in sorted((evals.DIR / "results").glob("*.json"))]
    rows = []
    for run in runs:
        r = evals.grade(run["answers"], cases)
        rows.append(
            {"name": run["model"], "correct": r["correct"], "total": r["total"],
             "unsafe": len(r["unsafe"])}
        )  # fmt: skip
    return {"date": runs[-1].get("date", ""), "models": rows}


def _data(sim: Simulation, table: dict) -> str:
    raw = json.dumps(
        {"steps": sim.steps, "evals": table, "production": PRODUCTION}, ensure_ascii=False
    )
    return raw.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def render_closing(sim: Simulation, day: str) -> str:
    """The sheet a person checks before the weekly messages go out."""
    total = {s: sum(i["due"] for i in sim.batch if i["status"] == s) for s in ("READY", "HELD")}
    rows = []
    for item in sim.batch:
        row = outbox.get(sim.con, f"closing:{day}:{item['student']}")
        classes = "<br>".join(
            f"{line['day']}: {euros(line['amount'])}"
            + (f", {euros(line['paid'])} already paid" if line["paid"] else "")
            for line in item["lines"]
        )
        message = escape(row["body"]) if row else "Not written while it is held."
        rows.append(
            f"<tr class='{item['status'].lower()}'><td><h3>{escape(item['student'])}</h3>"
            f"{escape(item['subject'])} with {escape(item['tutor'])}</td><td>{classes}</td>"
            f"<td><strong>{euros(item['due'])}</strong></td>"
            f"<td><b class='st'>{item['status'].capitalize()}</b><br>{escape(item['why'])}</td>"
            f"<td>{message}</td></tr>"
        )
    html = (TEMPLATES / "closing.html").read_text()
    for key, value in {
        "/*BASE*/": (TEMPLATES / "base.css").read_text(),
        "{{ready}}": euros(total[closing.READY]),
        "{{held}}": euros(total[closing.HELD]),
        "{{rows}}": "\n".join(rows),
    }.items():
        html = html.replace(key, value)
    return html


def build(out: Path) -> list[Path]:
    sim = Simulation().run()
    table = eval_table()
    index = (TEMPLATES / "index.html").read_text()
    index = index.replace("/*BASE*/", (TEMPLATES / "base.css").read_text())
    index = index.replace("/*DATA*/", _data(sim, table))
    out.mkdir(parents=True, exist_ok=True)
    pages = {"index.html": index, "closing.html": render_closing(sim, "2026-11-14")}
    for name, html in pages.items():
        (out / name).write_text(html)
    return [out / name for name in pages]
