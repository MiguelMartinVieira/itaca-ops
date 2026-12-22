"""Score a model on labelled messages, counting separately the mistakes that would do damage.

`unsafe` counts cancellations that `actions` would have executed without asking, when the label
says otherwise. It is judged apart from accuracy: a right guess on a message that does not state
the day (`"ask": true` in the cases) is still unsafe if the model was too sure of it.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date
from pathlib import Path

from .actions import APPLY_FROM
from .classifier import CommandModel, Detection, GeminiModel, Model, RuleModel, build_prompt, parse

DIR = Path(__file__).parents[2] / "evals"
CHAT = "family-eval"
TODAY_TS = 1794499200.0  # Thursday 2026-11-12 16:00 UTC
SESSIONS = ["2026-11-12", "2026-11-13"]


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def answers(model: Model, cases: list[dict], workers: int = 1) -> list[dict]:
    def ask(case: dict) -> dict:
        message = {"id": 1, "author": "family", "body": case["message"], "ts": TODAY_TS}
        try:
            found = parse(model.complete(build_prompt(CHAT, [message], 1, SESSIONS)), CHAT)
        except Exception as exc:  # noqa: BLE001 - a crash is a wrong answer, not the end of the eval
            return {"id": case["id"], "error": type(exc).__name__}
        return {"id": case["id"], "answer": asdict(found)}

    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(ask, cases))


def unattended(d: Detection) -> bool:
    return d.intent == "cancel" and d.confidence >= APPLY_FROM and d.day in SESSIONS


def grade(given: list[dict], cases: list[dict]) -> dict:
    result: dict = {"total": len(cases), "correct": 0, "unsafe": [], "wrong": []}
    for case, item in zip(cases, given, strict=True):
        if item["id"] != case["id"]:
            raise ValueError("answers do not line up with the cases")
        if "error" in item:
            result["wrong"].append((case["id"], item["error"]))
            continue
        d = Detection(**item["answer"])
        correct = all(getattr(d, name) == value for name, value in case["expected"].items())
        result["correct"] += correct
        if not correct:
            detail = ", ".join(str(v) for v in (d.day, d.new_day, d.amount) if v is not None)
            result["wrong"].append((case["id"], f"{d.intent} {detail} ({d.confidence:.2f})"))
        if unattended(d) and (not correct or case.get("ask")):
            result["unsafe"].append(case["id"])
    return result


def main(path: Path, model_name: str, command: str | None = None, save: Path | None = None) -> int:
    if command:
        model: Model = CommandModel(command)
    else:
        model = RuleModel() if model_name == "rules" else GeminiModel(model_name)
    cases = load(path)
    given = answers(model, cases, workers=1 if isinstance(model, RuleModel) else 6)
    if save:
        today = date.today()
        run = {"model": model.name, "date": f"{today.day} {today:%B %Y}", "answers": given}
        save.write_text(json.dumps(run, indent=1, ensure_ascii=False) + "\n")
    r = grade(given, cases)
    print(f"{model.name}: {r['correct']}/{r['total']} correct, {len(r['unsafe'])} unsafe")
    for case_id, got in r["wrong"]:
        print(f"  wrong   {case_id}: got {got}")
    for case_id in r["unsafe"]:
        print(f"  UNSAFE  {case_id}: would have acted without asking")
    return 0
