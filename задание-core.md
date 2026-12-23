# Reeve core — batch 3 work order (Emelya/Hermes core comparison)

Date: 2026-12-22. Engine compared: Hermes Agent 1.0.7, commit `364f658`,
built 2026-12-18 (`/opt/hermes-agent`, read-only reference via the Emelya
distro). Batches 1–2 are already implemented and green (383 tests):
web_fetch, edit_file, memory nudges + injection scan, `reeve prune`,
schedule phrases + script jobs, fallback provider + empty-response guard,
skill_manage, FTS query syntax, per-job model/context_from, housekeeping +
spill rescue, window-based compression, guarded `run_command`.

This document is the work order for batch 3. Each item names the Hermes
source it is modeled on, the scope for Reeve, and the acceptance criteria.
Everything runs offline in tests (fake provider / `httpx.MockTransport`);
the approval guard stays mandatory in every path; user-facing strings are
Russian, code and comments are English (AGENTS.md).

---

## 1. Per-platform tool filters (Emelya: `platform_toolsets`)

**Why.** Emelya's `config.yaml` gives each entry point its own toolset:
`cli: [web, file, skills, todo]`, `telegram: [web, file, skills, todo]`.
Hermes resolves toolsets per platform (`tools/toolsets.py`,
`hermes_cli/toolset_validation.py`). Reeve currently has one global
`[tools] enabled` list for every entry point — the desktop, the CLI and
the Telegram bot all expose the same surface.

**Scope.**
- `build_loop(..., platform: str = "chat")`; known platforms: `chat`,
  `run` (CLI one-shot), `server` (desktop), `telegram`, `scheduled`.
- Config: optional per-platform overrides under `[tools]`:
  `[tools.telegram] enabled = [...]`, `[tools.scheduled] enabled = [...]`,
  etc. An override replaces the global list for that entry point (the
  runtime-registered tools — memory, sessions, todos, schedule_job,
  skill_manage, load_skill — are added to whatever list applies, exactly
  as today). No override → global `enabled`.
- Call sites pass the platform: telegram gateway → `telegram`,
  `run_job` → `scheduled`, server → `server`, CLI chat/run → `chat`/`run`.
- `reeve doctor` prints the effective tool list per platform.

**Acceptance.**
- A tool enabled globally but not in the `telegram` override does not
  appear in the wire schemas of a telegram-built loop; the `scheduled`
  platform can be locked down to a minimal set in tests.
- Existing configs without overrides behave exactly as before (regression
  tests in `test_config.py` / `test_runtime` wiring).

## 2. `reeve model` — switch the default model from the CLI

**Why.** `emelya model` is one of the three advertised commands of the
distro (`bin/emelya` help); Hermes implements it as a config-section
editor (`hermes_cli/cli_model_switch_mixin.py`,
`config_model_section.py`). Reeve has a desktop model menu but no CLI
equivalent.

**Scope.**
- No TOML writer in the stdlib — do not hand-rewrite `config.toml`.
  The override lives in `state.json` next to the SQLite database
  (non-secret; add a small `StateStore` with atomic writes, same pattern
  as `JobStore`).
- Precedence: `REEVE_MODEL` env/.env (unchanged) **>** `state.json`
  override **>** `config.toml` default. `Settings` gains
  `effective_model` and `models_available` helpers.
- Commands: `reeve model` (show current + available), `reeve model
  <name>` (set; validated against `[models] available` when that list is
  non-empty), `reeve model --reset`. `reeve doctor` reports which source
  the current model came from.
- Desktop `models.list` / `chat.model` keep working; they now see the
  same override.

**Acceptance.**
- Offline tests for precedence (env beats state beats config) and for
  `--reset`; `reeve model x` with a name outside `available` is refused
  with a Russian message listing the options.
- Honest limitation documented in the command help: running daemons pick
  up a new model on restart; fresh CLI sessions apply it immediately.

## 3. `ask_owner` — the clarify primitive (Hermes: `tools/clarify_tool.py`)

**Why.** Hermes lets the model ask the owner structured questions mid-turn
(up to 5 questions, ≤4 choices + "Other"), with the UI living in platform
callbacks; in contexts where nobody can answer the tool honestly reports
unavailability (`_UNAVAILABLE`). Reeve has confirmation buttons but no
question primitive — in scheduled runs the model must guess.

**Scope (MVP).**
- Tool `ask_owner(question, choices?)`: 1 question per call, ≤4 choices
  (schema-level caps, Russian errors on violation); the model may mark
  the recommended choice first — the label is stripped from the answer.
- Per mode:
  - `chat` (interactive): the entry point supplies an `ask` callback —
    the console shows the question + numbered choices, free text allowed;
    the answer becomes the tool result.
  - `telegram`: reuse the inline-button box machinery (same flow as the
    approval buttons; timeout → "владелец не ответил").
  - `oneshot` / `scheduled`: honest refusal text — nobody can answer,
    decide autonomously and continue.
  - `server`/desktop: `ask` callback absent → honest "unavailable here"
    (same contract as Hermes); real UI is a follow-up, not in this batch.
- The tool never blocks the guard: asking is a free action class.

**Acceptance.**
- Offline tests per mode: interactive answer round-trips through a fake
  callback; unattended refusal mentions "некого спросить"; telegram path
  reuses the box and honors its timeout; choice-cap violations are
  Russian tool errors, not crashes.

## 4. `delegate_task` — in-process subagent MVP (Hermes: `agent/subagents/`)

**Why.** The largest remaining engine capability: a fresh-context child
agent for a bounded sub-task (research, bulk file work) without polluting
the parent transcript. Hermes spawns child AIAgents with parent toolsets
minus child-blocked tools and a separate iteration budget
(`agent/iteration_budget.py`). An in-process MVP covers the 80% case.

**Scope.**
- Tool `delegate_task(task, workdir?)`: builds a fresh loop via
  `build_loop(settings, Mode.SCHEDULED, platform="scheduled")` — the
  child runs behind the unattended guard, safe by construction.
- The child registry excludes `delegate_task` itself (depth 1, no
  recursion). The parent's `enabled` list minus `delegate_task` applies
  (so a `scheduled` platform filter also constrains the child).
- Budget: child iterations limit from a new `[agent]
  delegation_iterations_limit` (default 8); the parent's own limit is
  untouched.
- Result: the child's `final_text` (truncated to fit a tool result) is
  returned to the parent; on `iterations_limit`/`provider_error` the
  parent gets the honest exit reason. Child usage folds into the parent
  turn (`usage.add`, `api_calls +=`) — token accounting stays complete.
- Only available in `chat`/`server`/`telegram` platforms (not
  `scheduled` — a scheduled job has no owner to benefit from delegation
  and should spend tokens on itself).

**Acceptance.**
- Offline tests: a parent that delegates and finishes; a child hitting
  the delegation budget returns the honest reason; the child never sees
  `delegate_task` in its wire schemas; usage accounting sums both sides.

## 5. `reeve backup` — WAL-safe backups, auto before destructive prune

**Why.** Hermes keeps zip backups with auto pre-update / pre-migration
copies (`hermes_cli/backup.py`). Reeve has prune (destructive) and no
undo.

**Scope.**
- `reeve backup [--keep N]`: zip to `<storage dir>/backups/reeve-backup-
  <ts>.zip` containing: the SQLite database taken via the sqlite3 backup
  API into a temp copy (WAL-safe — never copy the live `*.sqlite3` bytes
  directly), `jobs.json`, and the memory folder. Secrets are not included
  beyond what those files already contain (the `.env` is never backed up).
- `--keep N` prunes old backups (default 10).
- `reeve prune` takes an automatic backup first when it would delete any
  session; `--no-backup` opts out. The backup path is printed.

**Acceptance.**
- Offline test: create sessions/jobs/memory → `reeve backup` → unzip in
  a temp dir → the copied DB opens and holds the sessions; prune moves a
  zip into `backups/` first; `--keep` keeps the newest N.

---

## Non-goals for this batch (decided, with reasons)

- Telemetry — breaks local-first (never).
- Agent frameworks — break the auditable core (AGENTS.md, never).
- computer_use, video_gen, desktop_ui toolset, profiles, ACP adapter,
  vision/speech modalities — no owner scenario yet; seams exist to add
  them later as gated tools.
- Hooks (`pre/post_tool_call`), kanban, extra channels (discord/email/
  whatsapp), skill curator — candidates for batch 4, after this batch
  lands.

## Definition of done

- All items with tests, pytest fully green offline, `compileall` clean.
- New config keys documented in `.env.example`/README where applicable.
- Token accounting unchanged in shape (`model, provider, input_tokens,
  output_tokens, total_tokens, api_calls, completed, seconds, ...`) —
  delegation folds into the same report fields.
- The guard path is untouched: new tools either free by action class
  (`ask_owner`, `delegate_task` creation) or always-gated (`run_command`
  stays the only shell surface).
