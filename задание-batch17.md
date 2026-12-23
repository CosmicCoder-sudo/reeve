# Batch 17 — the last interface (ACP adapter) and the meter (usage report)

## 1. ACP adapter — the agent as an editor backend

Reference: `acp_adapter/server.py` (the method table, one prompt flow,
permission cards). Reeve implements the core surface by hand — line-
delimited JSON-RPC 2.0 over stdio, no SDK:

- `initialize` → protocol version 1 echoed, agent info, capabilities;
  `session/new {cwd}` → a guarded interactive loop bound to that
  folder; `session/prompt` → ONE turn, streamed
  (`agent_message_chunk` per delta) with `tool_call`/`tool_call_update`
  notifications per tool event, answered with `{stopReason, usage}`;
  `session/cancel` (notification) → interrupt → `stopReason:
  "cancelled"`. Unknown methods get `-32601`.
- The guard becomes a protocol card: a dangerous action mid-turn emits
  `session/request_permission` (allow_once / allow_always / deny) and
  blocks the worker until the editor's response arrives (the reader
  routes JSON-RPC responses to pending permission waits). `allow_always`
  is remembered per session for that card class; a cancelled card
  resolves as deny — silence never approves.
- `reeve acp` is the stdio runner: stdout carries JSON-RPC only.
- Deferred by design: session load/resume/fork, model pickers, slash
  commands over ACP, elicitation forms.

**Acceptance (offline).** initialize/session-new; a prompt streams
chunks and tool updates with a usage-carrying response; unknown
session refuses; an empty prompt ends the turn; image blocks become
image parts; the permission card flows (allow_once asks again,
allow_always remembered per session).

## 2. `reeve stats` — the meter

- `reeve/usage.py`: one query pass over the turns table — per-day
  token totals for the window, the top sessions by spend (with their
  titles), grand totals; with `[provider] *_price_per_mtokens` set, a
  labeled cost estimate (provider invoices are the truth). The CLI
  prints it offline — no model calls.

**Acceptance (offline).** The window drops out-of-period turns; top
sessions rank; the cost math; the empty period message; the missing-
prices note.

## Definition of done

- pytest fully green offline; no new dependencies.
- The guard is untouched: ACP permission cards ARE the gate's confirm
  callback, rendered by the editor.
- README + ARCHITECTURE.md updated.
