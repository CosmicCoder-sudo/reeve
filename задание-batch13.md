# Batch 13 — the proof pack (InterruptScope, PR/CI acceptance, config migrations)

Mined from the reference core (commit a6a7059). Explicitly deferred from
this batch: shell sudo plumbing — handling an owner's sudo password is
security-sensitive surface that deserves its own batch and an owner
decision on where the secret lives.

## 1. InterruptScope — a subtree dies with its parent

Reference: `agent/interrupt_scope.py` (scope = registry + latched
reason; cancel reaches late registrars), `interrupt_control.py`
(parent interrupt fans out to children).

- `InterruptScope` in `reeve/core/loop.py`: a registry of loops with a
  latched reason — not a flag. `cancel()` interrupts every tracked loop;
  a child that registers AFTER the cancel is interrupted immediately
  (the cancel never loses the race with a turn that has not started).
- Every loop owns a scope; `request_interrupt` fans out to the tracked
  children — a delegate subtree dies with the parent, and the reverse
  never happens: a child's flag is consumed by the child's own turn,
  the registration is undone when it finishes.
- The delegate tool resolves the parent loop from a `scope_box` (filled
  by `build_loop` after assembly), refuses to spawn into an already
  interrupted parent, and runs every child tracked in the parent's
  scope; an interrupted child is reported honestly
  («остановлена владельцем вместе с родительским ходом»).
- A pending parent stop lands on the parent's own next turn and is
  consumed exactly once (the batch-10 sticky-flag rule still holds).

**Acceptance (offline).** The latch interrupts a late child before its
first model call; a mid-turn parent stop reaches a tracked child via
the fan-out; the parent's pending stop lands once; an untracked loop
never feels a foreign cancel; the delegate wiring reports stops.

## 2. PR/CI acceptance — a card's «done» is proven by GitHub

Reference: `kanban_pr_acceptance.py` (exact-head discipline, decision
matrix, one gh seam), `kanban_pr_acceptance_store.py` (receipts on the
event log).

- A card declares a completion contract in its body: `ACCEPT=local-only`
  (no gate), `ACCEPT=owner/repo` (a PR is expected) or `ACCEPT=<full PR
  url>`; a malformed marker fails loudly instead of silently passing.
- `reeve/kanban/pr_acceptance.py`: pure decision matrix over fetched
  evidence — the PR must be open or merged, and every `[kanban]
  required_checks` name must conclude `success` on the CURRENT head;
  old-head successes never transfer (stale), pending/infra/missing all
  refuse. The transport is one `gh api` seam, injectable for tests.
- `KanbanStore.complete` runs the gate: the receipt lands on the card's
  event log either way; any non-success refuses the completion with the
  classification and a retry hint — the card stays in flight. A PR
  contract without a configured gh environment refuses with the setup
  path (never a silent pass).
- Wiring: `[kanban] required_checks` in config.toml; the runtime and
  the worker CLI bind the same gh runner onto their stores.

**Acceptance (offline).** Contract parsing (incl. the loud near-miss);
the full matrix (success/failure/pending/stale/closed/merged/missing);
the completion gate refuses and records, a green PR passes,
`ACCEPT=local-only` skips, no-environment refuses honestly; the gh seam
is monkeypatchable and failure-shaped honestly.

## 3. Config migrations — the stamp, the ladder, honest reporting

Reference: `hermes_cli/config_migrations.py` (versioned ladder,
partial-progress stamping, newer-stamp refusal), `doctor_config.py`
(deprecated-key reporting).

- `reeve/config_migrations.py`: `_config_version` stamp; `CONFIG_VERSION`
  = 1 (this schema). The ladder (ascending `(version, step)` pairs)
  runs on a deepcopy at every load — in memory, never a surprise
  write-back; a failing step stamps at the last good version and the
  tail re-runs next time. An unstamped file reads as current; a stamp
  newer than the build refuses with a warning (an old binary never
  rewrites a newer schema).
- The registry starts EMPTY — honest: no renames have happened yet;
  the value shipped today is the reporting: `unknown_config_keys` walks
  the raw TOML against the schema tree and names what `extra="ignore"`
  would silently drop (typos like `webs` or `web.providr` are now
  visible in `reeve doctor` instead of vanishing).
- `reeve doctor` shows unknown keys, due migrations, and the schema
  version state.

**Acceptance (offline).** Stamp semantics (unstamped reads current, a
newer stamp refuses); the ladder applies in order on a copy, skips
stale steps, stamps partial progress; unknown-key reporting names
typos at both levels and ignores service keys; the real load path is a
no-op with an empty registry.

## Definition of done

- pytest fully green offline; no new dependencies (gh is a system
  binary behind one injectable seam).
- The guard is untouched: the scope only routes stops, the PR gate only
  refuses, migrations only translate.
- Token accounting unchanged; PR receipts are events, not turns.
- README + ARCHITECTURE.md updated.
