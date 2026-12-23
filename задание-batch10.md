# Reeve core — batch 10 work order (autonomy: loop, goal, review fork)

Date: 2026-12-23. Reference core unchanged: commit `a6a7059`. Batches
1–9 are implemented and green (654 tests). This batch takes the
deferred autonomy pack — the biggest remaining user-visible jump: the
agent stops being purely reactive and can keep working between owner
messages, with verifiable stop conditions and budgets.

Surfaces: all three items are SERVER-side automation (TurnRunner
workers, armed via JSON-RPC `chat.loop` / `chat.goal`; the desktop UI
and Telegram wiring are follow-ups, not in this batch). The heartbeat
worker from batch 9 is the architectural template: CAS fire claims,
idle-only admission, budget backstops.

---

## 1. `/loop` — self-paced session wakeups (reference: `hermes_cli/loops.py`)

**Why.** Polling/watching tasks («следи за сборкой», «раз в минуту
проверяй лог») without burning cron slots; the agent keeps a task alive
across turns.

**Scope.**
- `chat.loop {session_key, seconds}` arms a recurring wakeup for the
  session (0 = disarm); the worker thread is shared with heartbeat.
- Self-paced delay: the wakeup interval doubles while the normalized
  digest of the wakeup reply is unchanged (nothing new happened) and
  snaps back on change; hard cap 15 min, floor = the armed interval.
- Stop conditions: the wakeup reply contains `LOOP_COMPLETE` on its own
  line → the loop disarms itself; the tick budget (default 100) exhausts
  → paused (disarmed, honest notice in the reply).
- Admission: a wakeup fires only into an idle session (no running
  turn); missed ticks coalesce to one fire; the fire is claimed via a
  compare-and-set stamp before the turn so a slow turn can't double-fire.
- A real owner message always wins and resets the idle clock.

**Acceptance.** Offline tests: unchanged digests double the delay;
`LOOP_COMPLETE` disarms; budget exhaustion pauses; a running turn
defers the fire.

## 2. `/goal` — contract + gates + judge (reference: `hermes_cli/goals/manager.py`,
`goal_command.py`, `session_rules/automation.py`)

**Why.** «Доведи до результата» with a verifiable definition of done —
not a vibe check: deterministic shell gates run BEFORE the LLM judge,
and the judge only sees the goal when the gates pass.

**Scope.**
- `chat.goal {session_key, outcome, verification, stop_when?, budget}`
  arms a goal for the session (budget 0 = disarm). `verification` is a
  shell command run at the turn boundary — its bounded output (3000
  chars) on failure BECOMES the continuation prompt (concrete evidence,
  not opinion).
- Verdict machine: when the gate passes, the aux provider judges one
  bounded verdict — `done` / `blocked` / `needs_user` / `continue` —
  against the contract fields; parse failures and transport failures
  are counted separately (a failing judge auto-pauses instead of
  burning the budget).
- Budget: judged continuations decrement; at 0 the goal pauses with an
  honest notice; the owner re-arms or raises the budget.
- After each turn of a goal-armed session (turn done event): gates →
  judge → the verdict drives the next step (a continuation turn, a
  disarm, or nothing). The goal worker never fires into a running
  turn; gates and judge run in the worker thread.
- The goal state is inspectable: `chat.goal` without `outcome` returns
  the current state.

**Acceptance.** Offline tests: failing gate short-circuits the judge and
continues with the gate output; a `done` verdict disarms; budget
exhaustion pauses; a blocked verdict stops without burning budget; the
judge auto-pauses on repeated transport errors.

## 3. Review fork — auto-capture to memory (reference: `agent/background_review.py`,
`agent/review_signals.py`, `tools/memory_tool.py:179`)

**Why.** Memory capture today is a per-turn nudge (the model must act
mid-turn); the fork captures durable facts after the turn without
polluting the live transcript or its prompt cache.

**Scope.**
- After every N completed turns (default 10) of a server session, a
  worker thread forks: a bounded transcript digest goes to the AUX
  provider with the question «какой стойкий факт стоит сохранить?».
- The fork may only ADD: it returns candidate facts (JSON list, each
  ≤500 chars), each passes the injection scan, and they land in
  MEMORY.md via the memory store's batch path. Patch/remove and skill
  writes are not available to the fork — the owner reviews the file.
- A failed fork is silent (logged); the counter resets only on success
  so a broken aux lane doesn't loop.

**Acceptance.** Offline tests: after the Nth turn the fork fires once,
valid facts land in MEMORY.md, injection payloads are refused, the
counter resets on success and not on failure.

## Definition of done

- pytest fully green offline; no new dependencies (judge = the aux
  provider; gates = subprocess shell).
- The guard is untouched: gate/judge/loop continuations run through the
  same guarded loop; unattended rules apply to all automation turns.
- Token accounting unchanged; automation turns are honest turns in the
  audit trail.
- README + ARCHITECTURE.md updated.
