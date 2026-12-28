# Testing strategy

How Reeve is tested. Runtime dependencies stay minimal — every tool here
is a `dev` extra (`pip install -e .[dev]`).

## Layers

| Marker | What it covers | Where |
|---|---|---|
| `unit` | parsers and pure logic: config, cron, SKILL.md front-matter, provider wire parsing, file tools, job store, approval gate | `tests/test_config.py`, `test_provider.py`, `test_tools.py`, `test_approval.py`, `test_storage.py`, `test_skills.py`, `test_scheduler.py` (cron/store parts) |
| `integration` | the agent loop, context compression and the scheduler runner driven by the fake provider | `tests/test_loop.py`, `tests/test_context.py`, runner tests in `test_scheduler.py` |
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

### Current numbers (2026-12-18, suite of 147 tests)

| Run | Mutants | Killed | Score |
|---|---|---|---|
| All mutation types | 2885 | 1936 | **67%** |
| Logic only (`disable_mutation_types = ["string"]`) | 2102 | 1579 | **75%** |

The full-run score is dragged down by string-wording mutations: the
codebase's user/model-facing texts are in Russian, and the suite asserts
only their load-bearing substrings (asserting every message verbatim
would make tests brittle). The **logic-only score is the metric we
track**; target ≥ 80% over time.

### Accepted survivor categories

- **Equivalent mutants** — e.g. SQL keyword casing (`SELECT` → `select`),
  the `os.name == "nt"` branch on a Linux CI host, cosmetic default
  values that never change observable behaviour.
- **Message wording** — case/XX-wrapping mutations inside Russian error
  and explanation strings. Security-relevant texts (the guard's refusal
  contract) are asserted verbatim-by-substring in `test_approval.py`;
  the rest is accepted wording noise.
- **Interactive visuals** — the chat prompt loop's rendering code.

The nightly `mutation` CI job is **informational** — survivors do not
block merges yet. It can become a blocking gate once we adopt a
threshold on the logic-only score.

## Deliberately not tested

- Real network/model calls: the provider is always faked
  (`httpx.MockTransport` or the scripted fake); checking a live endpoint
  is what `reeve doctor` and `reeve selfcheck` are for — by hand, the
  latter runs the whole set of live probes (ping, plain call, stream,
  guard refusal, auditor) in one command.
- Interactive line-editing behaviour of the chat prompt.
