# Reeve core — batch 6 work order (reliability, memory depth, async completions)

Date: 2026-12-22. Reference core re-audited on the new revision: commit
`a6a7059`, built 2026-12-21 (the batches 1–5 orders cite `364f658`,
2026-12-18; nothing in the diff invalidates prior batches). Batches 1–5
status: §1 MCP and appendix items Z1–Z4 are implemented and tested;
batch 5 §2 polish and the §3 vision/email choice are still open — they
are folded into this batch.

Selection rule unchanged: Reeve is a general-purpose local agent for
everyone; items are judged by universality, and every new user-facing
string is persona-neutral Russian. Tests run offline (fake provider /
`httpx.MockTransport`); the approval guard stays mandatory on every
path; code and comments in English (AGENTS.md).

---

## 1. Provider reliability pack (reference: `agent/error_classifier.py`,
`agent/retry_utils.py`, `agent/fallback_cooldown.py`, `agent/turn_overflow.py`)

**Why.** A long-running local agent lives on imperfect endpoints: rate
limits, expired keys, context-length rejections, refusals that look like
successes. Today Reeve has a fallback provider and an empty-response
guard, but the loop still reacts to error *strings*, retries on a fixed
rhythm and dies when the provider rejects the prompt length mid-turn.

**Scope.**
- `reeve/providers/errors.py`: `classify_error(exc) -> ClassifiedError`
  with a verdict enum (`retry`, `rotate`, `fallback`, `compress`, `abort`)
  and structured fields (kind, retryable, retry_after). All provider
  exceptions funnel through it; no string matching in the loop.
- Jittered decorrelated backoff + `Retry-After` parsing; the cooldown
  budget shrinks when one attempt's input cost exceeds a threshold
  (cost-aware retry).
- Fallback chain upgrade: per-model cooldown with automatic restore of
  the primary after the window passes; a notice row in the run report
  when a failover happened.
- Server-side overflow recovery: when the provider rejects the prompt
  length after local compression already ran — compress harder and
  restart the turn once, then fail with an honest explanation. Per-kind
  attempt counters so one turn cannot loop on the same verdict.

**Acceptance.** Offline tests: each verdict class maps correctly from a
synthetic exception matrix; `Retry-After` honored (fake clock); cooldown
restore covered; overflow restart happens at most once per turn. Token
accounting unchanged (failed attempts still count in the report).

## 2. Memory write policy and store integrity (reference:
`tools/memory_tool_store.py`)

**Why.** Reeve's memory is a frozen snapshot with nudges and an
injection scan, but growth is unchecked: once memories accumulate, the
prompt layer bloats and the model retry-loops on failed writes.

**Scope.**
- Char budget for the memory store, enforced against the *final* state
  of a write: one call may free and add atomically (batch of
  add/patch/remove operations, applied all-or-nothing).
- Idempotent duplicate adds; over-budget error returns the live entries
  and the exact shortfall; per-turn consolidation-failure cap (3) so a
  retry loop cannot eat the turn; success responses are terminal for the
  model.
- Integrity guards: drift detection (an entry larger than the whole
  store refuses further writes with a `.bak` snapshot), unreadable-file
  refusal, order-preserving dedup, typography-folded old_text matching
  (curly quotes/em-dashes) with `closest_entries` hints on zero match,
  and the injection scan extended to replace poisoned entries with
  `[BLOCKED: …]` placeholders while keeping them on disk.

**Acceptance.** Unit tests for budget enforcement against final state,
idempotent duplicates, drift refusal + `.bak`, folded matching, failure
cap. Prompt layer keeps the frozen-snapshot behavior.

## 3. Async process completion → proactive channel notice (reference:
`tools/terminal_tool_background.py`, `tools/process_registry_wait_policy.py`,
`gateway/run_notifications.py`)

**Why.** Background processes exist (Z1), but the model must poll them;
a long build burns turns, and its result never proactively reaches the
owner in Telegram/desktop.

**Scope.**
- `start_process` gains `notify_on_complete` and `watch_patterns`
  (regex list): on process exit, or on a pattern match, a synthetic
  event is injected as a new turn into the loop that owns the process —
  for unattended sessions (scheduled/telegram) the notice is delivered
  to the originating channel.
- Poll-breaker: after 2 consecutive unchanged poll results the tool
  result tells the model to stop polling — the completion will arrive
  on its own.
- Delivery through the existing pending-approvals-safe path; guard
  rules unchanged (the notice is agent-side, no new approvals).

**Acceptance.** Offline test: a fake long process with `watch_patterns`
fires exactly one notice turn; the poll-breaker text appears on the
second unchanged poll; a completed process with notify produces the
terminal note without an extra poll.

## 4. Compression quality pack (reference: `agent/context_compressor.py`,
`agent/context_compressor_durable.py`)

**Why.** Reeve compresses by window estimate with a prose summary; after
compaction the model loses exact anchors (paths, names, the owner's
actual asks), and compression failure streaks reset on every restart.

**Scope.**
- Summary-grounding pack: the compressed middle carries (a) an anchor
  index of exact file paths/identifiers extracted from the middle, (b)
  a verbatim section of the user's own asks, (c) a footer naming the
  session region so the model can say what was elided. Plain string
  work, no extra model calls.
- Durable compression state: failure streaks and ineffective-compression
  counters persist on the session row (small `sessions` schema addition),
  so restarts resume backoff instead of repeating a failing cycle.

**Acceptance.** Tests: anchors/verbatim/footer present in a compressed
transcript; counters survive a storage round-trip; compaction threshold
behavior unchanged.

## 5. Small pack — batch 5 leftovers + reliability crumbs (all S)

Carried from batch 5 §2 (unchanged scope): `reeve compress`, prune
pressure-demote of one huge tool output inside the protected tail,
per-session turn lease (flock per session id, so scheduler, Telegram and
a CLI chat never run one session's turn concurrently), cron blueprints.

New S items from the re-audit (reference paths in parentheses):
- **Sleep-aware clock** for loop watchdogs/idle timers — a clock that
  pauses during system suspend, so wake-from-sleep does not false-fire
  timeouts (`agent/sleep_clock.py`).
- **Disk-full reserve**: pre-allocated reserve file unlinked on ENOSPC
  so the agent can still write the session row and explain the failure
  (`storage_space.py`).
- **ESTOP sentinel**: an optional sentinel file makes the scheduler and
  new turns skip new work while it exists; in-flight work is never
  killed (`agent/estop.py`).
- **Cron catch-up policy** per job (collapse to one catch-up run vs
  skip; missed slots booked as one `missed ×N` ledger row — complements
  spill rescue) (`cron/missed_runs.py`).
- **Cron failure incidents**: failures grouped by `(job, error
  signature)`; an acknowledged incident stays quiet until the error text
  changes (`cron/incidents.py`).
- **Doc sync**: `ARCHITECTURE.md` «Чего не делаем» still lists kanban and
  subagents as non-goals — both shipped; fix the section.

## 6. Vision vs email — still the owner's choice (unchanged batch 5 §3)

Recommendation: **vision first** — images in the dialog (multipart
`ChatMessage`, provider passthrough, desktop paste path, honest
degradation for text-only models) is the more universal feature; email
is narrower. Say which one (or both, in that order).

---

## Explicitly deferred (re-confirmed on `a6a7059`)

- **Channels hardening** (candidate batch 7): busy-session queueing with
  burst merge and text debounce, durable delivery ledger (replies
  survive a restart), pairing codes for unknown DM senders, channel
  directory + send-by-name, a 5-command slash subset (`/model`, `/new`,
  `/status`, …), event seq + replay for reconnecting desktop clients,
  desktop tray + native notifications.
- **Tool scaling** (when MCP servers accumulate): deferred-tool bridge
  (`tool_search`/`tool_describe`/`tool_call` over a coverage-ranked
  catalog), MCP lazy connect + failure cooldown + config reconcile, MCP
  resources/prompts handlers, elicitation, kernel-side tool RPC
  (programmatic tool calling).
- **Memory capture**: background review fork (post-turn daemon asks
  "save anything?" with staged unattended writes) — after §2 lands.
- **Sessions**: cross-session recall search (4-shape FTS recall),
  two-stage session titles, git-backed working-tree checkpoints for
  multi-turn rollback (Reeve has per-edit undo already).
- Unchanged deferrals: skill curator + usage ledger (until a real skill
  library), MCP OAuth/HTTP transports, browser subsystem (L, ~1 MB of
  code; `web_fetch` covers personal needs), voice pipeline (STT-only M,
  full stack L), ACP adapter, plugin systems, profiles, twenty platform
  adapters, webhook channels.

## Definition of done

- pytest fully green offline; new dependencies: none.
- Guard unchanged on every new path; token accounting and the JSON
  report shape unchanged.
- User-facing strings Russian and persona-neutral; code/comments
  English; commit subjects `Provider: …`, `Core: …`, `Memory: …`,
  `Scheduler: …` etc.
- README + ARCHITECTURE.md updated for the reliability pack, memory
  policy and the async notices.
