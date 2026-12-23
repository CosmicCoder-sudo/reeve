# Reeve core — batch 4 work order (hooks, proactive prune, execute_code)

Date: 2026-12-22. Source: fresh deep-dive into Hermes 1.0.7 (`/opt/hermes-agent`)
— hooks (`agent/shell_hooks.py`, `gateway/hooks.py`), programmatic tool calling
(`tools/code_execution_tool.py`, `tools/code_kernel.py`), deterministic pruning
(`agent/context_compressor_prune.py`), curator and kanban (assessed, deferred).
Batches 1–3 are implemented and pushed to all three remotes (407 tests green).

Three items for this batch, in implementation order. Everything offline in
tests; the guard stays mandatory and gains a new layer (hooks run *before*
the gate, so a hook block and a guard refusal compose); token accounting
keeps its report shape; user-facing strings Russian, code English.

---

## 1. Proactive prune — deterministic tool-result trimming, no LLM

**Why.** Our compression fires at a token threshold and spends a model call.
Hermes additionally prunes *cheaply and deterministically* before that
(`context_compressor_prune.py`): old bulky tool results become one-line stubs,
originals stay on disk. For a cost-disciplined agent this is the highest
value-per-line subsystem in this batch.

**Scope.**
- New `reeve/core/prune.py`: pure functions over the transcript
  (`list[ChatMessage]`).
- Passes, in Hermes order: (1) dedup byte-identical tool results — every
  duplicate after the first becomes a pointer stub; (2) tool results older
  than the tail (`keep_recent` messages) and larger than
  `prune_min_result_chars` (default 8000) become a one-line stub:
  `[tool] name → exit/статус, N строк, last: … — полный результат: <путь>`.
- Lossless: the full original is written to
  `<storage dir>/pruned/<sha256>.txt` *before* replacement; a failed write
  leaves the message untouched. The storage audit trail is never pruned —
  only the live transcript (same contract as compression).
- Hysteresis gate: commit only if estimated reclaim ≥ `prune_min_reclaim`
  tokens (default 300) — otherwise the transcript is untouched and the
  prompt cache stays intact.
- Never touches: system prompt, the last `keep_recent` messages, tool
  results of the current turn.
- Wiring: `run()` calls it before `_cycle` (turn preflight), after
  compression on the previous turn — no interaction with the LLM pass.
- Config `[context]`: `prune_tokens` (estimated transcript tokens above
  which pruning may run; **0 = off** — explicit opt-in, like Hermes),
  `prune_min_result_chars`, `prune_min_reclaim`.

**Acceptance.** Offline tests: dedup stubs, size threshold, tail protection,
archive file roundtrip (stub path → original content), hysteresis no-op when
reclaim is small, audit trail untouched, estimate uses the shared
chars-per-token.

## 2. Shell hooks — pre_llm_call / pre_tool_call / post_tool_call

**Why.** Hermes' shell hooks (`agent/shell_hooks.py`) give the owner program
hooks on the agent's own actions — the enforcement layer *above* the guard.
Reeve's philosophy-compatible subset: three events, fail-open by default,
per-(event, command) consent.

**Scope.**
- New `reeve/core/hooks.py`: parse config
  `[hooks.<event>]` — list of tables `{command, matcher?, timeout? = 60,
  fail_closed? = false}` (TOML array-of-tables `[[hooks.pre_tool_call]]`);
  `matcher` (regex fullmatch on tool name) only on tool events; malformed
  entries warn-and-skip, and a broken config must never unregister live
  hooks.
- Registry + `invoke_hook(event, **payload)`: each hook runs as
  `subprocess.Popen(argv, shell=False, stdin/stdout/stderr pipes)`, JSON
  payload on stdin: `{"hook_event_name", "tool_name", "tool_input",
  "session_id", "cwd", "extra"}`. Timeout (default 60, clamp ≤300) kills
  the process tree. Non-JSON stdout = no-op (block if `fail_closed`).
- Response dialects: Hermes `{"action": "block"|"modify", "message",
  "args"}` and Claude-Code `{"decision": ..., "reason", "tool_input"}`;
  exit code 2 on `pre_tool_call` = block (stderr → message, 400 chars).
- Events and placement in `reeve/core/loop.py`:
  - `pre_llm_call` — once per turn, before `_cycle` (payload:
    `user_message`, `session_id`, `model`, `platform`); `{"context": …}` is
    appended to the user message; block → veto the turn before any model
    call.
  - `pre_tool_call` — in `_execute_call` before the guard evaluates the
    call; block → refusal text as the tool result; modify → shallow-merge
    args, the **guard then evaluates the modified args**; `fail_closed` →
    hook failure blocks. Hook `{"action":"approve"}` escalation is a
    follow-up, not in this batch.
  - `post_tool_call` — after execution (`result`, `duration_ms`);
    fire-and-forget.
- Consent: allowlist JSON (`state.json` sibling
  `shell-hooks-allowlist.json`), key = exact `(event, command)` pair;
  first use prompts `[y/N]` only when `sys.stdin.isatty()` and mode is
  interactive; opt-outs: `--accept-hooks` CLI flag, `REEVE_ACCEPT_HOOKS=1`,
  `[hooks] auto_accept = true`. Unapproved hook = skip with warning, never
  silent-approve.
- Failure semantics: every hook error is warn-and-continue; nothing a hook
  does can crash the turn; the guard is untouched and runs after
  `pre_tool_call` on (possibly modified) args.

**Acceptance.** Offline tests: parser (malformed entries skipped, live-hook
preservation), payload shape, block/modify in both dialects, exit-2 block,
timeout kill, fail-open vs fail-closed, consent prompt/skip matrix,
`pre_llm_call` context injection and veto, guard sees modified args.

## 3. `execute_code` — programmatic tool calling (PTC), guarded

**Why.** Multi-step tool chains collapse into one model call: the model
writes Python that calls tools itself (`tools/code_kernel.py`). With
`delegate_task` in place this is the second big inference-economy lever.
Token savings only count if the guard survives — so tool calls from the
script go through the **same registry and gate** as normal calls.

**Scope.**
- New `reeve/tools/code_exec.py` + `reeve/core/kernel.py`:
  - Persistent kernel: one child `python` process per loop (keyed by
    session), started lazily on first `execute_code` call; cells are JSON
    lines `{"id", "code"}` on stdin, framed JSON result on stdout;
    `exec()` into persistent `GLOBALS` — variables/import survive between
    calls (the main PTC win).
  - Generated stub module injected into the child: `reeve_tools.py` with
    one function per whitelisted tool (first version: `read_file`,
    `search_files`, `list_files`, `web_search`, `web_fetch`), each doing a
    newline-JSON RPC to the parent over a `socket.SocketIO` pair; the
    parent executes through `registry.execute` **after the guard** (the
    tool builds the ApprovalNeed as usual).
  - Limits: per-cell timeout (default 300 s, kill the process tree), max
    tool calls per cell (default 50 — exceeded → error text to the model),
    stdout cap 50 KB (head 40% / tail 60%), stderr appended under a
    marker; result JSON to the model: `{status, output, tool_calls_made,
    duration_seconds, kernel_reused}`.
  - Env scrub for the child: no names matching KEY/TOKEN/SECRET, no
    `REEVE_*` except exact allowlist — the script must not read secrets.
  - Guard: the `execute_code` tool itself builds an `ApprovalNeed` on every
    call (same class as `run_command` — confirmation in dialog, refusal in
    unattended). Config gate `[tools] code_execution = false` (default off,
    like the terminal). Kernel dies when the loop closes (atexit/closing).
  - Depth: `delegate_task` children do not get `execute_code` (their
    enabled list already excludes nothing new — add it to the exclusion).
- Not in scope: remote/file-RPC transports, spill mechanics, CellAuthority
  lifecycle, Windows special-casing, kernel LRU across loops (one kernel
  per loop, killed with it).

**Acceptance.** Offline (local subprocess, no network): a cell that calls a
tool stub twice and reuses a variable from the previous cell; tool calls
pass the guard (denied in oneshot, confirmed via callback in interactive);
timeout kill; tool-call counter; stdout cap; env scrub; kernel killed with
loop close.

---

## Deferred, with reasons

- **Kanban** — a coordination layer for multi-agent fan-out; Reeve has one
  agent + `delegate_task`. Revisit if a real multi-worker scenario appears.
  (If ever: 3 tables, CAS on complete, heartbeat reclaim — per the report.)
- **Skill curator** — the full orchestrator is 1200+ lines for a small
  library; even the deterministic staleness pass has low value until the
  skill library actually grows. Revisit after `skill_manage` accumulates
  real usage.
- **Hook events beyond the three** (pre_verify, subagent_*, gateway:*),
  hook `approve` escalation, plugin-hook API — follow-ups once shell hooks
  prove themselves.

## Definition of done

- All items with tests; pytest fully green offline; compileall clean.
- New config keys documented (`[context] prune_*`, `[hooks]`,
  `[tools] code_execution`, `[agent]` if touched) in README/.env.example.
- Report shape unchanged; prune never touches storage; hooks cannot crash
  the turn; every `execute_code` tool call passes the guard.
