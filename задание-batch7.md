# Reeve core — batch 7 work order (live channels: telegram UX, delivery, desktop liveness)

Date: 2026-12-22. Reference core unchanged from the batch-6 audit: commit
`a6a7059`, built 2026-12-21. Batch 6 is implemented and green (555
tests). This batch mines three areas the earlier rounds passed over:
the Telegram adapter's per-channel discipline, the desktop/gateway
liveness mechanics, and the storage/CLI periphery. Selection rule
unchanged: universality first, persona-neutral Russian strings, offline
tests, mandatory guard on every path (AGENTS.md).

Theme: today Reeve answers every message separately, loses answers sent
right before a restart, loses poll gaps silently, and has no native
presence (tray/notifications). Batch 7 makes the channels feel alive
and survive restarts.

---

## 1. Telegram UX pack (reference: `gateway/platforms/base.py:3575-3674`,
`plugins/platforms/telegram/adapter.py:451-544`, `telegram_text_photo_pairing.py`,
`gateway/platforms/base.py:3162-3205`)

**Why.** The owner types a thought across three short messages while a
turn runs and gets three dumber answers; a "what's this?" followed by a
screenshot is answered without the image; a 30-second silent turn looks
broken.

**Scope.**
- Busy-turn text debounce: while a turn runs, follow-up texts from the
  same owner merge into ONE queued turn. Window
  `min(last_ts + 0.35s, first_ts + 1.0s)`, re-armed per message;
  `/stop`-class commands flush immediately and discard; overflow beyond
  the pending slot drains in order.
- Idle-time batching: rapid texts batch even with no turn running —
  quiet window scales with length (0.18 s ≤320 chars, 0.24 s ≤1024,
  1.5 s default, 2.0 s when a split is present).
- Text-then-photo pairing: a photo handler claims the pending text batch
  (same sender) into one captioned event; the claim waits ≤8 s for the
  download. Album items debounce on `media_group_id` with sibling
  tracking; captions merge with exact-match dedupe.
- Typing keep-alive: `sendChatAction` refreshed every 2.0 s for the
  turn's duration, stopped before the final delivery, skipped during an
  approval wait or flood window.

**Acceptance.** Offline tests with a fake Telegram client: three rapid
texts mid-turn → one merged turn; photo after a text → one turn with
both; typing actions bounded and stopped at the answer.

## 2. Telegram flood discipline (reference: `telegram_flood_cooldown.py`,
`adapter.py:3294-3332,5115-5140`, `telegram_send_errors.py`,
`telegram_typing_gate.py`)

**Why.** One burst of chunked replies trips a 429 penalty Telegram then
lengthens on every hit; a send that times out may have landed and must
never be resent.

**Scope.**
- Per-chat flood-cooldown window: a 429 arms a local window (cap 300 s)
  during which sends/edits/typing fail closed locally with the canonical
  `flood_control:<wait>` result — zero API calls into the penalty;
  persisted to a JSON file (wall-clock deadline, clamped on clock jumps).
- Send policy: flood wait ≤5 s sleeps inline and retries (max 3 attempts,
  1/2 s network backoff); a longer wait returns `flood_control:<wait>`
  and never pins the worker.
- Send-outcome classifier: REFUSED / FLOOD / UNSENT / SERVER_ERROR /
  LOST / LOCAL. LOST (timeout, 504, reset after write) = "may have
  delivered" → reported ambiguous, never resent; 5xx repeats the SAME
  request with 2^attempt backoff; an accepted send without `message_id`
  is `delivery_uncertain`, never "success".
- Outbound pacing slot per chat (≈1 msg/s; sends and edits share one
  allowance): interim edits are skipped, the final is never gated.

**Acceptance.** Fake-client tests: 429 arms the window and blocks sends
locally; LOST timeout → ambiguous, no second send; pacing slot skips an
interim edit but delivers the final.

## 3. Delivery ledger + restart recovery (reference: `gateway/delivery_ledger.py`,
`gateway/run_restored_delivery.py`, `gateway/shutdown_flush.py`)

**Why.** The bot restarts (crash, config change) and silently loses the
answer generated a second before; the follow-up typed mid-turn dies with
the process.

**Scope.**
- Ledger every final reply before send: `pending → attempting →
  delivered | failed | abandoned`, max 3 attempts, stale after 24 h;
  ambiguous sends never finalize.
- Boot sweep: rows owned by dead pids are claimed atomically and
  redelivered with an honest duplicate marker («восстановленный ответ —
  возможен повтор»); `pending_resume_sessions()` stops a new turn from
  generating a SECOND answer while recovery still owes the first.
- Shutdown flush: the inbound pending slot + queue become atomic 0600
  JSON payloads under `pending_messages/`; replayed at boot in arrival
  order, file deleted only on success, DB-rejected rows quarantined.

**Acceptance.** Tests: crash between generation and send → redelivery
with the marker on the next boot; typed-during-turn message survives a
simulated restart; no double answer.

## 4. Server event seq + replay (reference: `tui_gateway/event_replay.py:26-132,
198-221`, `tui_gateway/server_requests.py:402-407`, `methods_session.py:2170-2185`)

**Why.** The desktop polls; a dropped poll loses deltas silently, and an
approval question dies with a client restart.

**Scope.**
- Every event frame gets a per-session monotonic `seq` at the single
  append point (reeve's live events list); serialized bytes frozen
  outside the lock. A restart bumps an `epoch` (uuid) — clients reset
  watermarks when it changes.
- Bounded ring per session (512 events, few sessions, ~4 MiB cap —
  oldest FIFO); oversized frames skip the ring but raise the watermark.
- `chat.poll` returns `latest_seq` + `epoch`; new `chat.events.since
  {session_key, last_seen}` → `{events, latest_seq, truncated, epoch,
  open_requests}`; `truncated:true` means "refetch, don't paint a
  hole-y tail".
- Open-request replay: unanswered guard approvals / clarify questions
  are returned as `open_requests` snapshots on reconnect; a withdrawn
  question emits one `request.cancel {id, reason}`; secret-bearing
  requests are never replayed; string `srq-` ids never collide with
  client ids.
- Client rules (renderer): per-session watermark, ignore `seq <=
  watermark`, park live frames during a replay flight, skip truncated
  windows, drop cursors on `not_found`.

**Acceptance.** Tests: missed events are recovered by `since`;
`truncated` forces refetch; an approval pending at disconnect is offered
again on reconnect and cancels cleanly on timeout.

## 5. Desktop native pack (reference: `apps/desktop/electron/notification-linux.ts:
230-306`, `notification-ipc.ts:109-163`, `minimize-to-tray.ts`, `tray-host.ts`,
`stream-throttle.ts`, `window-state.ts`, `singleton-lock.ts`)

**Why.** A personal agent runs long turns away from the desk: it needs
presence (tray), attention (toasts), and crash-proof start.

**Scope.**
- Native notifications with actions: «Ход завершён» / «Ждёт подтверждение»
  toasts; click focuses the window and routes to the session; Linux via
  async D-Bus gated on `GetCapabilities` (never sync libnotify on the
  main thread); action registry with a 10-min TTL; coalesce-key dedupe.
- Minimize-to-tray: hide on minimize/close with per-platform recovery —
  Linux never destroys the Tray object; a lost tray host restores all
  windows (stock GNOME has no tray); tray Quit goes through ordinary
  quit; the pref is written atomically.
- Stream-aware throttling: `backgroundThrottling(false)` only on the
  visible non-minimized window while a turn is in flight; restore 5 s
  after the last turn.
- Window-state persistence: size+position+maximized with garbage
  rejection, 48 px visible-overlap work-area matching, listen to
  `move`/`resize` (not the win/mac-only names).
- Stale single-instance recovery: parse Chromium's SingletonLock
  `<host>-<pid>`, check `/proc/<pid>/stat` for zombie `Z` (never
  `kill(pid,0)`), hostname guard, remove only provably dead owners.

**Acceptance.** Manual smoke on X11 + unit-testable helpers (window-state
math, zombie detection, TTL registry) offline.

## 6. Session hygiene pack (reference: `persistence/housekeeping/maintenance.py:55-77,
472-474`, `session_retention.py:25,137-303`)

**Why.** A crashed scheduled run leaves an open session row forever;
hundreds of idle dialogs bury the working set; a VACUUM can wedge
concurrent writers.

**Scope.**
- Stale-open reconciliation at startup: open sessions idle > 24 h with
  no live owner are closed (scheduled/scheduled-fork sources; CLI/chat
  excluded — a live loop owns an open row between turns); prunable per
  retention like any ended row.
- Idle auto-archive: sessions idle ≥ N days (default 3, pinned excluded)
  archived at most once per 24 h; un-hidden automatically on resume.
- VACUUM hardening: run only when (a) the prune pass actually freed
  rows, (b) ≥30 days since the last one, (c) freelist ratio > 0.25,
  (d) no other process holds the store (a lightweight holder probe);
  the throttle stamp is written only when the pass completed.

**Acceptance.** Tests: orphaned open row is closed and then prunable;
auto-archive respects pinned and the 24 h throttle; VACUUM refuses while
a holder probe reports a live writer.

## 7. Small pack (all S; reference paths)

- **Exit-code taxonomy for `reeve run`**: 0 completed, 1 failure, 130
  interrupted, dedicated codes for transient provider walls (retryable:
  rate limit/timeout — wrappers may requeue) vs terminal ones (auth,
  model gone); the JSON report gains `exit_class`
  (`hermes_cli/turn_exit.py:7-59`).
- **`/heartbeat` in-session wakeups**: a plain user-role re-entry prompt
  injected on idle, 60 s floor, fire recorded before the turn runs
  (compare-and-set so gateway+viewer polls can't double-fire), missed
  ticks coalesce to now, a real user message always wins
  (`hermes_cli/heartbeat.py:20-27,230-268`).
- **`!cmd` shell mode in chat**: composer lines starting with `!` run
  locally — no model turn, no history entry, the terminal tool's guard
  still decides, 120 s cap (`hermes_cli/bang_shell.py:16-141`).
- **`reeve approvals test`**: dry-run verdict of the guard stack for a
  given action (allow/ask/deny + why) without executing — debuggable
  policy, and the scheduler can pre-screen its own commands
  (`hermes_cli/approvals_test.py:19-166`).
- **`reeve doctor`: shell-vs-.env credential mismatch**: flags keys
  exported in the login shell but absent from `.env` — the exact trap
  that makes `serve`/telegram run keyless while the terminal works
  (`hermes_cli/dump.py:21-31,271-285`).

## 8. Explicitly deferred (re-confirmed)

- **Autonomy loops**: `/goal` judged continuation (L — verdict judge,
  completion contract, quality gates, wait barriers) and `/loop`
  self-paced wakeups (M — unchanged-output backoff) — do together after
  batch 7; heartbeat alone covers the cheap half.
- **Git working-tree checkpoints** (L): shared bare git store + agent
  write ledger protecting manual edits from rollback — worth it when
  Reeve grows real coding workloads.
- **Foreign session import** (M): Claude Code / Codex JSONL with
  alternation invariants and re-import dedup — onboarding nicety.
- **Tool scaling** (from batch 6): tool-search bridge over MCP, MCP lazy
  connect + cooldown, MCP resources/prompts + elicitation, kernel-side
  tool RPC.
- **Email channel** (the unchosen batch-6 §6 alternative).
- Unchanged: curator, MCP OAuth, browser, voice, ACP, plugins, profiles,
  updater (its three invariants — update gate, pinned artifact hash,
  relaunch lock release — are noted for the day an updater lands).

## Definition of done

- pytest fully green offline; new dependencies: none (D-Bus via
  subprocess + stdlib; `/proc` via stdlib).
- Guard unchanged on every new path; token accounting and the JSON
  report shape unchanged except the additive `exit_class`/`failovers`
  keys.
- User-facing strings Russian and persona-neutral; commits
  `Telegram: …`, `Desktop: …`, `Storage: …`, `Core: …` etc.
- README + ARCHITECTURE.md updated for the delivery ledger, replay and
  the session hygiene passes.
