# Testing strategy

How Reeve is tested. Runtime dependencies stay minimal — every tool here
is a `dev` extra (`pip install -e .[dev]`).

## Layers

| Marker | What it covers | Where |
|---|---|---|
| `unit` | parsers and pure logic: config, cron, SKILL.md front-matter, provider wire parsing, file tools, job store, approval gate | `tests/test_config.py`, `test_provider.py`, `test_tools.py`, `test_approval.py`, `test_storage.py`, `test_skills.py`, `test_scheduler.py` (cron/store parts) |
| `integration` | the agent loop and the scheduler runner driven by the fake provider | `tests/test_loop.py`, runner tests in `test_scheduler.py` |
| `e2e` | the whole CLI via CliRunner (no network) | `tests/test_cli.py`, CLI tests in `test_scheduler.py` |
| `acceptance` | stage acceptance checks; skip when fixtures are absent | the 34-skill reference pack in `test_skills.py` |
| `property` | hypothesis invariants of pure functions | `tests/test_properties.py` |

Markers are assigned automatically per module in `tests/conftest.py`;
an explicit marker on a test always wins.

## Commands

```bash
pytest                       # everything — the suite never touches the network
pytest -m unit               # one layer (also: integration, e2e, acceptance, property)
pytest --cov=reeve           # coverage; the gate is fail_under = 90 (pyproject.toml)
mutmut run                   # mutation testing (see below)
```

## Coverage

Branch coverage over the `reeve` package with a hard gate at **90%**
(`[tool.coverage]` in `pyproject.toml`). The largest deliberate gap is
the interactive chat loop in `cli.py` — line-editing visuals are not
scriptable without a pty; everything else is covered.

## Mutation testing

`mutmut` (v3) mutates the source one operator at a time and checks that
the suite notices. Config lives in `[tool.mutmut]` in `pyproject.toml`;
mutated copies are generated into `mutants/` (gitignored).

```bash
mutmut run             # first run: stats pass, then mutations; resumable
mutmut show <mutant>   # diff of one surviving mutant
mutmut browse          # interactive TUI over all mutants
```

Policy: the nightly `mutation` CI job is **informational** — survivors do
not block merges yet. Aspirations: kill rate ≥ 80%, and every surviving
mutant either fixed (a missing assertion) or accepted deliberately
(logging wording, cosmetic strings). Known accepted survivors are noted
below.

## Deliberately not tested

- Real network/model calls: the provider is always faked
  (`httpx.MockTransport` or the scripted fake); checking a live endpoint
  is what `reeve doctor` is for, by hand.
- Interactive line-editing behaviour of the chat prompt.
