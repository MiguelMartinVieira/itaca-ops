"""itaca-ops demo | site | eval | mcp"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def demo() -> None:
    from .simulate import Simulation

    sim = Simulation().run()
    for s in sim.steps:
        print(f"\n\033[1m{s['when']}  {s['title']}\033[0m")
        if s["says"]:
            print(f"  {s['says']['from']}: {s['says']['body']!r}")
        for line in s["log"]:
            print(f"  · {line}")
        for m in s["sent"]:
            print(f"  → {m['to']}: {m['body']}")
    print("\n" + ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in sim.summary().items()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="itaca-ops", description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("demo", help="replay four days in the terminal")
    site = sub.add_parser("site", help="build the interactive HTML from a fresh run")
    site.add_argument("--out", type=Path, default=Path("docs"))
    ev = sub.add_parser("eval", help="score a model on the labelled cases")
    ev.add_argument("--model", default="rules", help="'rules' (offline) or a Gemini model name")
    ev.add_argument("--command", help="any CLI that reads the prompt on stdin, e.g. 'claude -p'")
    ev.add_argument("--save", type=Path, help="write the raw answers to this file")
    ev.add_argument("--cases", type=Path, default=Path("evals/cases.jsonl"))
    mcp = sub.add_parser("mcp", help="serve the state to an agent over stdio")
    mcp.add_argument("--db", type=Path, help="SQLite file (default: the simulated academy)")
    args = parser.parse_args(argv)

    if args.action == "demo":
        demo()
    elif args.action == "site":
        from .site import build

        for path in build(args.out):
            print(path)
    elif args.action == "eval":
        from .evals import main as run_evals

        return run_evals(args.cases, args.model, args.command, args.save)
    else:
        from .mcp_server import serve

        serve(args.db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
