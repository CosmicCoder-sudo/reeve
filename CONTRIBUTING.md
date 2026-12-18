# Contributing to Reeve

Thanks for your interest! Reeve is a small, readable codebase on purpose —
please keep it that way.

## Setup

```bash
git clone https://github.com/CosmicCoder-sudo/reeve.git
cd reeve
python3 -m venv .venv && source .venv/bin/activate
pip install -e .[dev]
pytest
```

## Ground rules

- **Commit messages: English**, short imperative subject lines
  (`Provider: ...`, `Core: ...`, `Skills: ...`). Small logical steps.
- **Code comments and docstrings: English.**
- **User-facing strings (CLI help, prompts, error messages): Russian** —
  that is the product language.
- **Identifiers in code: English.**
- Python 3.12+; paths via `pathlib`; minimal dependencies
  (`httpx`, `typer`, `rich`, `pydantic`) — no agent frameworks.
- Tests must never touch the network (scripted fake provider /
  `httpx.MockTransport`). Run `pytest` before committing.
- See [TESTING.md](TESTING.md) for the full strategy: test layers,
  the coverage gate and mutation testing.

## Non-negotiable architecture rules

- Secrets live only in `.env` (`REEVE_API_KEY`, `REEVE_BASE_URL`,
  `REEVE_MODEL`). Never commit them, never print them in full.
- **The approval guard is mandatory.** Do not add a flag, config option
  or code path that disables it. Refusals are returned to the model as
  explanations, not raised as errors.
- File tools are scoped to the working folder by default; anything
  outside it must go through the guard.
- Token accounting is not optional: every turn records usage, and the
  run-report fields must stay stable.

## Pull requests

1. Fork, create a branch, make small logical commits.
2. Make sure `pytest` passes.
3. Describe what changed and why; link related issues.
