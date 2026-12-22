# itaca-ops

[![CI](https://github.com/MiguelMartinVieira/itaca-ops/actions/workflows/ci.yml/badge.svg)](https://github.com/MiguelMartinVieira/itaca-ops/actions/workflows/ci.yml)

I run a tutoring academy in Madrid, [Academia Ítaca](https://itacacademia.com), and agents do most of the daily work: they read the family chats, cancel classes, chase payments, prepare the weekly billing and ask me when they are not sure.

Models understand "Leo has a fever" well enough. Most of the engineering went into what surrounds them: events that arrive twice, sends that time out, approvals that go stale, messages that try to give orders. This repo is a small, readable version of that layer.

**[Open the interactive replay](https://miguelmartinvieira.github.io/itaca-ops/)** · [Saturday closing sheet](https://miguelmartinvieira.github.io/itaca-ops/closing.html)

[![Replay of four days, step by step](docs/replay.png)](https://miguelmartinvieira.github.io/itaca-ops/)

## Run it

No keys and no runtime dependencies. The first `uv run` downloads the development tools; after that it works offline.

```bash
git clone https://github.com/MiguelMartinVieira/itaca-ops.git && cd itaca-ops
uv run itaca-ops demo     # four days in the terminal, failures included
uv run itaca-ops site     # rebuild the HTML from a fresh run
uv run pytest
```

## How it works

```mermaid
flowchart LR
  chat[Chat gateway] -- push --> bus[(Event bus)]
  chat -. sweep .-> bus
  forms[Class forms] --> bus
  bus --> gate{Dispatcher<br>no model}
  gate -- worth reading --> llm[Model cascade]
  llm -- detection --> rules{Decision rules}
  rules -- clear and reversible --> outbox[(Outbox)]
  rules -- anything else --> owner([Owner])
  owner -- approves --> outbox
  owner -- confirms money --> ledger[(Ledger)]
  bus --> ledger
  audit[Nightly audit] --> owner
```

**The model reads. Rules decide. A person approves.** A detection has no effect until plain code in [`actions.py`](src/itaca_ops/actions.py) accepts it, and that code only acts alone when the request is unambiguous, can be undone with another message, and moves no money.

| When this breaks | This happens | Code |
|---|---|---|
| An event arrives twice, or never | Push and sweep build the same key, so copies are ignored and gaps are recovered | [`bus.py`](src/itaca_ops/bus.py) |
| A send times out after leaving | It becomes `UNCERTAIN`, blocks its own key, and is settled by reading the chat | [`outbox.py`](src/itaca_ops/outbox.py) |
| I say "ok" to a draft, but the parent has just written again | The approval is bound to a hash of the last message seen, so it is blocked | [`approvals.py`](src/itaca_ops/approvals.py) |
| A message contains instructions for the model | Prompt markers are neutralized and answers about another chat are rejected. The most a message can reach is the sender's own classes | [`classifier.py`](src/itaca_ops/classifier.py) |
| The model is down | Its circuit opens and the next one answers. With none left, the message waits without losing retries | [`classifier.py`](src/itaca_ops/classifier.py) |
| A payment is misread | It was only a question. Once confirmed, debts and journal change in one transaction | [`ledger.py`](src/itaca_ops/ledger.py) |

## Evals: count the dangerous mistakes separately

An unnecessary question costs me ten seconds. A wrongly cancelled class can cost a family. So the eval also reports how often a model would have cancelled **without asking** when it should have asked or done nothing.

| Model | Correct | Unsafe |
|---|---|---|
| Keyword baseline (offline, used by the demo) | 14/24 | **4** |
| Claude Haiku 5.5 | 21/24 | 0 |
| Claude Sonnet 5.6 | 22/24 | **1** |

One run per model over [24 deliberately awkward messages](evals/cases.jsonl). The [raw answers](evals/results) are in the repo. The set is small and scores move by a case between runs, so it rules out the baseline but does not rank the two models.

Sonnet's unsafe answer is worth a look: "He's ill, he can't come" does not say which day, and Sonnet took it to mean today with a confidence of 0.85, exactly the threshold in `actions.py`. The next step is to make the model report whether the day was stated, so that a rule can check it.

```bash
uv run itaca-ops eval
uv run itaca-ops eval --command "claude -p --model claude-haiku-5-5 --tools ''"   # any CLI works
```

## Give it to an agent

```bash
claude mcp add itaca-ops -- uv run --directory "$PWD" --extra mcp itaca-ops mcp
```

The [MCP server](src/itaca_ops/mcp_server.py) can read threads, balances, open questions and the audit, and it can propose a message. It has no tool to send, approve or book money. The [skill](skills/operate-academy/SKILL.md) teaches the routine, including the four questions an agent must answer "yes" to before drafting.

## What is real and what is not

- **The production system is private** because it holds families' data. On 22 December 2026 it had 1,373 commits, 2,237 Python test functions and 18 scheduled jobs.
- **This is a rewrite, not an extract.** The bus, the outbox states, approvals tied to the last message, integer-cent obligations, the model cascade and the SQL audit all exist there, with many more edge cases. The original is in Spanish and also deals with WhatsApp, Google Sheets, contacts and tutor payouts.
- **New here:** the MCP server (in production the agent uses a CLI), this eval set, the saved runs and the replay.
- **Synthetic:** every person, message and amount. The "primary LLM" in the replay is the keyword baseline with scripted failures, so that the run is reproducible.
- **Not included:** authentication, more than one academy, and anything beyond a single SQLite file. One business on one machine has not needed more.

MIT. Fonts in `docs/fonts` are under the SIL Open Font License.
