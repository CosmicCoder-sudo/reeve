# Reeve core — batch 8 work order (process safety, storage hardening, open doors)

Date: 2026-12-22. Reference core unchanged: commit `a6a7059`, built
2026-12-21. Batches 1–7 are implemented and green (610 tests; batch 7
found and fixed the sticky-interrupt bug live). This batch mines the
last unmined areas: process identity/supervision, terminal backends,
storage periphery, kanban machinery, evals, and the OpenAI-compatible
api surface. Selection rule unchanged: universality, offline tests,
mandatory guard (AGENTS.md).

Theme: the engine's lesson in these areas is that a local agent is a
long-lived process spawning other long-lived processes — children must
not outlive or murder, the database must fail honestly, and the agent
should accept clients it never designed for.

---

## 1. Process safety pack (reference: `hermes_cli/process_identity.py:838-960`,
`process_supervisor.sh`, `terminal_backends/process_registry*.py`,
`gateway/systemd_scope.py`, `terminal_backends/fd_wait.py`)

**Why.** Reeve spawns kanban workers, the code kernel, hooks and
background commands with `start_new_session=True` — nothing reaps them
if Reeve dies (an orphaned worker keeps burning API tokens for hours);
a recycled PID makes a later `kill()` murder an unrelated user process;
`select()` dies at fd 1024 in a long-lived server.

**Scope.**
- Owner-death supervisor: one tiny `sh` per spawned child holds a pipe;
  EOF (any parent death, incl. SIGKILL/OOM) → SIGTERM the registered
  pgid, 3 s grace, SIGKILL. Register/unregister lines from the parent;
  idle supervisor exits after 30 s.
- PID-reuse guard: record the kernel start time (`/proc/<pid>/stat`
  field 22) at spawn; every kill/adopt re-validates it before
  signalling — a recycled PID is never touched.
- systemd transient scope: background children launch under
  `systemd-run --user --scope` when available (probe cached), so a
  memory-heavy child cannot push the whole agent past MemoryMax.
- `selectors.DefaultSelector` instead of `select.select()` in every
  output drain (epoll/kqueue have no FD_SETSIZE ceiling).

**Acceptance.** Tests: supervisor reaps a child after a simulated
parent kill; a forged recycled-PID kill is refused; drains survive
1024+ open fds (loop-created sockets).

## 2. Storage hardening pack (reference: `sqlite_support.py:39,94-101,909-1076`,
`storage_errors.py:100-187`, `storage_space.py:23-75`)

**Why.** A long-lived agent's WAL keeps the high-water size of the
largest transaction ever; a rebuildable FTS index corrupts and reads as
total database loss; a full disk lies (statvfs, quota, snapshot fs).

**Scope.**
- `PRAGMA journal_size_limit` on every connection — WAL returns disk
  after checkpoints (one line; real benefit).
- FTS-scoped corruption classification: `SQLITE_CORRUPT_VTAB` or an
  error naming `messages_fts*` = index-only damage → rebuild path,
  never "database lost"; corruption checks run before the disk-full
  bucket ("malformed" contains "disk").
- DB-file hygiene: startup preflight refuses/repairs read-only
  db/-wal/-shm (chmod(2) only — open+close drops POSIX locks); a
  zeroed-file probe turns silent loss into guided recovery; never
  suggest deleting the -wal.
- Disk reserve refinements: probe fullness by writing a real 4 KiB
  block; arm only while 16× its size is free; random bytes (a
  compressing fs shrinks zeros); after release, re-probe and report
  honestly when deletion freed nothing (btrfs/ZFS snapshots).

**Acceptance.** Tests: WAL truncates after `journal_size_limit`; a
synthetic CORRUPT_VTAB classifies as fts-only; the reserve probe detects
a full tmpfs that statvfs under-reports.

## 3. Terminal continuity pack (reference: `terminal_backends/environment*.py`,
`environment_output.py:44-117`, `process_registry_checkpoint.py`,
`process_registry_output_log.py`)

**Why.** Every `run_command` starts a fresh shell (`cd`/`export` lost);
truncated output is unrecoverable; a background job's output dies with
the agent process.

**Scope.**
- Shell session snapshot: `export -p` captured once and re-sourced
  before each command (CWD persists via a temp-file marker);
  identity-shaped and secret-shaped names are excluded from the
  on-disk snapshot.
- Bounded head/tail capture: foreground output kept as a 40/60 window;
  once eviction begins the full stream tees to a spill file (5 M chars
  cap, 7-day GC) — «показан хвост; полный вывод: <файл>».
- Background checkpoint: a JSON checkpoint of running bg processes
  (pid + start time + command) written atomically; on startup each pid
  is probed (running/adopt/dead) and completed jobs leave bounded
  receipt files — «что стало с моим фоновым заданием, пока агента не
  было».

**Acceptance.** Tests: cd/export persist across two run_command calls;
a truncated read has a spill file; a checkpoint survives a simulated
agent restart and adopts a still-running sleep.

## 4. OpenAI-compatible endpoint (reference: `gateway/platforms/api_server.py:1516-1559`,
`api_server_openai_routes.py:888-1080`)

**Why.** Any OpenAI client (IDEs, Open WebUI, scripts) could drive the
local agent with zero client code; today only reeve's own desktop
speaks to it.

**Scope (non-streaming slice).**
- `POST /v1/chat/completions` on the existing HTTP server: Bearer auth
  (reuse the server token; refuse to boot with a weak/missing one),
  request validation, response in the OpenAI shape (`id`, `choices`,
  `usage` from the turn report).
- Session continuity: an `X-Reeve-Session-Id` header pins the dialog;
  header-less clients get a stable fingerprint-derived session id from
  (system prompt, first user message) so repeated chats resume the
  same dialog.
- `GET /v1/models` → the configured model list. Streaming SSE deferred
  (the desktop keeps its own poll channel).

**Acceptance.** Offline tests with a fake provider: an OpenAI-shaped
request drives one turn; the same fingerprinted client resumes the same
session; a wrong bearer is 401.

## 5. Kanban hardening (reference: `hermes_cli/kanban_db_respawn_guard.py`,
`kanban_db.py:2523-2760`, `kanban_workflow.py:31-142`, `kanban_db_schedule.py`)

**Why.** An autonomous board hammers a 429 forever or ships duplicate
PRs without a respawn decision; LLM failure modes (invented card ids,
empty «done») go straight to done.

**Scope.**
- Respawn guard: a priority-ordered "not now" decision before any auto
  claim — rate-limit cooldown, infrastructure cooldown (spawn_failed),
  blocker_auth (curated regex over the latest error), recent_success
  (1 h, with a re-queue exception), active-PR window; a manual unblock
  clears the stamp.
- Completion evidence gates in `complete_task`: phantom created-card
  ids, empty result/summary, and unresolvable task references refuse
  completion with auditable events.
- Workflow-as-data: columns + the manual-move matrix in one structure
  with `validate()`; every status enum derives from it.
- Scheduled park: `SCHEDULED_UNTIL=<ISO>` marker grammar (a near-miss
  spelling fails loudly), the dispatcher tick wakes due cards.

**Acceptance.** Tests: each guard reason blocks and unblocks per its
rule; a hallucinated card id refuses completion; a bad SCHEDULED_UNTIL
raises before any write.

## 6. Agent small pack (all S unless noted; reference paths)

- **Orphan tool-batch repair** (`session_rules/recovery.py:8-70`): after
  a crash mid tool-batch, synthetic tool rows make the transcript
  provider-valid — side-effect tools get «эффект неизвестен; проверь
  состояние», provably read-only ones a notice; classification via a
  static read-only set (unknown tools default to effect-capable).
- **Delegation fan-out caps** (`agent/subagents/config.py:81-110`):
  per-session children budget (default 2) + max concurrent (10), the
  refusal names the budget and tells the model to do the rest itself.
- **Preflight token estimate** (`agent/turn_context.py:58-106`): before
  the first call, if compression provably cannot shrink below the
  window, stop the turn before paying the doomed request.
- **Eval arm convention** (`evals/kanban_graph_identity.py:17-30` +
  the compaction judge rubric): `python validation/<x>.py <root> [arm]`
  A/B convention, scrubbed-env isolation, judge rubric 0/1/2 with gold
  answers — appended to the validation runner's docs.
- **Kernel iteration refund** (`agent/iteration_budget.py:26-67`):
  execute_code iterations refund so programmatic loops don't eat the
  conversation budget; one grace model call after the budget runs out
  so the model can say goodbye.

## 7. Explicitly deferred (re-confirmed)

- **/btw side question** (M, cache-parity fork) and **GoalContract +
  quality gates** (M) — the autonomy pack, after batch 7's heartbeat
  proved out; **wake receipts** ride with the Telegram round.
- **Batch runner with resume** (M), **skill trust scan + remote
  sources with provenance** (M/M), **kanban decomposition graph** (M),
  **notify subscriptions with cursors** (M), **PR/CI acceptance
  judging** (M, GitHub-bound), **secret hygiene contract** (S/M),
  **InterruptScope** (S), **shell sudo plumbing** (M), **config
  migrations** (M when needed), **staged updater** (heavy).
- Unchanged: browser, voice, ACP, plugins, profiles, OAuth, curator,
  email channel.

## Definition of done

- pytest fully green offline; new dependencies: none (systemd-run via
  subprocess probe; /proc via stdlib).
- Guard unchanged; token accounting and report shape unchanged.
- User-facing strings Russian and persona-neutral; commits `Core: …`,
  `Storage: …`, `Kanban: …`, `Server: …` etc.
- README + ARCHITECTURE.md updated for the process supervisor, the
  OpenAI endpoint and the terminal continuity pack.
