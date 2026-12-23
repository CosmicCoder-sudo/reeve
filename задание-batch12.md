# Batch 12 — the hygiene and awareness pack (secret hygiene, /btw, skill trust, notify subs)

Mined from the reference core (commit a6a7059). Same shape as before:
minimal dependencies, one guarded core, honest Russian strings, offline
tests.

## 1. Secret hygiene — redaction on every persistence seam

Reference: `agent/redact.py` (prefix-shaped patterns, key-name
assignment rules, fail-closed egress), `agent/redact_vault_values.py`
(exact-value registry). Reeve keeps the contract small:

- `reeve/core/redact.py`: a per-process `Redactor` — known values from
  settings (`.env`-loaded keys, bot token) masked first, then
  credential shapes (sk-, ghp_, AKIA, AIza, JWT, telegram bot tokens,
  PEM headers, bearer auth, user:pass in URLs) and assignment rules
  whose key name carries a secret keyword (word-bounded: «tokenizer»
  and «Secretary» never match). No entropy heuristics — the reference
  is explicit about preferring provider-shaped rules.
- Seams: the tool-result boundary in the loop (the provider request and
  everything downstream sees scrubbed text), storage writes
  (`add_message`, `add_tool_event`), and the Telegram egress chokepoint
  — which FAILS CLOSED: if redaction ever breaks, the literal
  `[redaction-unavailable]` goes out instead of the text.
- `[security] allow` spares owner-declared non-secrets (test fixtures,
  doc samples).

**Acceptance (offline).** A tool echoing the .env key leaves
`[REDACTED]` in the transcript and the audit; direct storage writes are
clean; false positives stay readable; a broken redactor masks, never
leaks.

## 2. /btw — a side answer that touches nothing

Reference: `agent/side_question.py` + `background_review.py`
(`build_cache_parity_fork`): full transcript snapshot trimmed to end on
a completed assistant text, tools advertised but denied at dispatch,
persistence severed, 3-iteration budget, usage attributed to the
session without messages.

- `reeve/core/side_question.py`: `answer_side_question()` — a transient
  fork (`build_loop(..., transient=True)`): no session row, no lease,
  no persistence, no audit, not even a spill row. The snapshot trims
  its tail to the last assistant message (strict providers refuse a
  mid-turn cut; the warm prefix survives).
- Tools stay in the request array but a denying registry returns one
  honest hint — the fork reads the conversation, never mutates it.
- Surfaces: `chat.btw` RPC (usage lands in the session's turn
  accounting), `/btw <question>` in CLI chat, and the snapshot rides
  BESIDE a running turn — that is the point.

**Acceptance (offline).** The fork answers from context; the parent's
transcript, storage and audit gain nothing; a tool call inside the fork
is denied honestly; an empty dialog refuses.

## 3. Skill trust scan — a review aid between owner and skill

Reference: `tools/skills_guard.py` (structure + ~100 threat patterns,
verdict safe/caution/dangerous, dangerous project skills quarantined),
`skills_hub_*` (provenance, update checks, local-edit protection).
Reeve's version: one static scanner and honest gates.

- `reeve/skills/trust.py`: structural checks (symlink escapes, binaries,
  oversized files) + curated content patterns (exfiltration, prompt
  injection, destructive commands, persistence writes into agent
  configs, reverse shells, credential shapes, invisible unicode).
  Verdict: safe / caution / dangerous.
- Load gate: `dangerous` skills are NOT loaded (the refusal names the
  findings and the owner's override path); `caution` loads marked
  («⚠» in the index). `[skills] allow` = the owner reviewed it
  personally (loads a dangerous skill as caution); `[skills] block`
  refuses by name.
- `skill_manage` pre-write gate: a dangerous body is refused with the
  report — the agent retries without the flagged content.
- Provenance + CLI: `reeve skills install <git-url>` (clone → scan →
  promote; dangerous is refused always), `origin.json` records source,
  revision, checksum, verdict; `reeve skills update` re-fetches and
  protects local edits (`--force` overrides); `reeve skills list|scan`
  show verdicts.

**Acceptance (offline).** Verdicts for clean/risky/dangerous bodies;
symlink escape is dangerous; the load gate refuses and marks; owner
allow/block work; the local-git install/update cycle records
provenance and protects edits.

## 4. Notify subscriptions with cursors

Reference: `hermes_cli/kanban_db_notify.py` (`kanban_notify_subs` with
`last_event_id`, claim-advance in one transaction, rewind on failure,
new subs start caught up), `gateway/kanban_watchers_notifier.py`.
Reeve composes its existing pieces instead of a second stack:

- `reeve/notify.py`: `NotifyStore` (JSON next to jobs.json) —
  (topic, subject, chat) + cursor. Topics: `kanban` (a card or the
  board; the cursor is the task_events id, silent kinds advance it so a
  later `completed` cannot wedge behind noise) and `incidents` (new
  detected failures; a timestamp cursor, acknowledged ones stay quiet).
- `notify_tick(settings)` on the `reeve schedule` daemon: claims unseen
  events, formats short Russian texts and appends them to the SAME
  delivery ledger the Telegram bot's worker drains — one ledger, one
  worker, one honest duplicate marker. Cursor advances with the
  enqueue: at-least-once, never silent loss.
- The model keeps promises via `notify_subscribe` / `notify_list`
  (read-only guard class); the owner via `reeve notify list|add|rm|pending`.
  A card subscription catches its cursor up to the current tail — only
  FUTURE events notify.

**Acceptance (offline).** Idempotent subscribe, cursor semantics; the
kanban claim advances past silent kinds; a tick queues and advances,
a second tick sends nothing; incidents notify once; the tools persist
subscriptions.

## Definition of done

- pytest fully green offline; no new dependencies (git for install is a
  system binary, used the way systemd-run already is).
- The guard is untouched: /btw denies execution outright, notify tools
  are read-only, the trust scan is advisory code that only refuses.
- Token accounting: a /btw fork's spend lands in the session's turn
  history without messages; every other surface unchanged.
- README + ARCHITECTURE.md updated.
