# Batch 11 — the conveyor pack (batch-runner, tool-search, MCP lazy, kanban decomposition)

Mined from the reference core (commit a6a7059). Every subsystem keeps
Reeve's shape: minimal dependencies, one guarded core, honest Russian
strings, offline tests.

## 1. Batch conveyor — `delegate_task(tasks=[...])`

Reference: `agent/subagents/batch.py` (`_run_children_parallel`,
`_execute_and_aggregate`), `tools/delegate_tool_tasks.py:67-105`
(normalization + `_validate_batch_tasks` quality gate),
`tools/delegate_task_tool.py:122-206` (schema). The reference's
durable/resumable conveyor is its kanban board — Reeve composes the
same way: the in-turn batch is `delegate_task`, the durable job queue
is the kanban board (see §4).

- `tasks: [{task, workdir?}]` — 2–4 independent goals fan out to
  parallel children (`ThreadPoolExecutor`, ≤3 concurrent child turns);
  the legacy single `task` shape stays.
- Quality gate before any spend: in a multi-task batch every goal must
  be ≥10 chars and not a placeholder (`тодо`, `task 2`, `{file}`,
  `<feature>`) — the honest refusal names the task index.
- Series budget: 6 children per tool instance (the closure is the
  budget); an overdrawn batch names what is left. Batch cap 4 per call.
- Results return per-task in input order: status (✓/✗), seconds,
  child session id, summary (bounded, `…(обрезано)` at 4000 chars);
  usage folds into the parent's turn via the shared sink.
- No dependencies inside a batch (reference: "if B needs A's output,
  dispatch B after A returns" — the schema text says the same).
- Children keep: unattended guard, no `delegate_task` (depth 1),
  their own iteration budget, own storage connection (the sibling
  guard keeps parallel connections on one DB safe).

**Acceptance (offline).** A 2-task batch runs both children and
reports in input order; placeholder goals are refused with zero
children built; a 5-task batch names the cap; the single-task shape
keeps its text; the budget tail refuses an overdrawn batch by name.

## 2. Tool-search bridge — one tool, full schemas, mid-turn unlock

Reference: `tools/deferral.py` (three bridge tools
`tool_search`/`tool_describe`/`tool_call`, deferral classification,
per-turn `SearchLedger` anti-loop), `tools/tool_search_catalog.py`
(IDF keyword scoring), `tools/schemas.py` (request assembly), core
tool sets in `tools/toolsets.py:33-58`.

Reeve simplifies the contract on purpose: ONE `tool_search` tool that
returns matches WITH their full JSON schemas and unlocks them by
appending to the live enabled list — the loop re-wires its request
tool array each iteration. The model sees the real schema before
calling, so no blind-call validation and no wrapper unwrap: the guard
and hooks always see the underlying tool.

- Classification (`classify_tools`): core tools never defer (even when
  listed in `[tools] defer`); every `mcp_*` tool defers; the
  configured cold set defers (default: session recall, memory_read,
  todo_read, web_fetch, skill_manage, kanban_list/show/unblock,
  poll_output). Unknown defer names are ignored.
- Activation: `[tools] tool_search = "auto"` (default) — on when
  anything defers; `"off"` restores the old always-full list.
- Search: keyword coverage (tokens of name + description + param
  names, stop-words dropped), coverage-ranked, deterministic
  tie-breaks; `queries` ≤7 per call, `limit` 1–10 (default 5).
- Anti-loop ledger: 3 consecutive searches with no new unlock inject
  «не переформулируйте запрос»; 6 → honest refusal.
- Unlocks append at the END of the enabled list — the request prefix
  stays byte-stable for provider prompt caches.

**Acceptance (offline).** MCP tools hide behind the bridge at
assembly; a search returns the schema and unlocks the tool mid-turn;
an unattended call to the unlocked tool is still refused by the guard;
the ledger hints then refuses; core tools ignore `defer`.

## 3. MCP lazy connect — schema snapshot, spawn on first call

Reference: `tools/mcp/manager.py` (`_resolve_server_lazy`,
`_ensure_lazy_server_connected`), `tools/mcp/schema.py`
(`mcp_schema_cache.json`, `config_fingerprint`, TTL), lazy fallback
"missing/stale entry → eager". Reeve's pain was the same mechanism at
smaller scale: every loop assembly spawned every configured server.

- `reeve/mcp/cache.py`: JSON snapshot next to the database, keyed by a
  config fingerprint (command + args + cwd); corrupt file → empty
  (rebuild); atomic replace.
- `[mcp.servers.<name>] lazy = true` by DEFAULT: with a fresh snapshot
  the tools register without spawning; the first actual call spawns
  the server and refreshes the snapshot once (write-through, best
  effort — a stale snapshot's phantom tools then fail honestly).
- Missing/stale snapshot → the ordinary eager connect of previous
  builds, writing the snapshot for the next assembly.
- The trust model is untouched: same guard, same confirm policy; the
  snapshot is cache data, never a trust decision.

**Acceptance (offline).** First assembly is eager and writes the
snapshot; the second builds without spawning (`client.alive` False)
and the first call spawns on demand; a stale fingerprint falls back
eager and rewrites the snapshot; a phantom snapshot tool refreshes to
the live list on first call.

## 4. Kanban decomposition — a DAG, bottom-up wake

Reference: `hermes_cli/kanban_db.py` (`task_links`, `_would_cycle`,
`recompute_ready`, `claim_task` parent gate), `kanban_db_graph.py`
(`_validate_children_graph`, "root waits for the whole graph"),
`tools/kanban_tools_schemas.py` (`kanban_create(parents=...)`).

- `task_links(parent_id, child_id)` table — a DAG, not a column; a
  child waits until every parent is `done`.
- `kanban_create(parents=[...])`: children land in `todo`; unknown
  parent, self-reference and (defense-in-depth) cycles are refused
  (`_would_cycle` walks UP from the parent; diamonds stay legal).
- `recompute_ready()`: todo cards whose parents are all done go
  `ready` — called after every completion, at each dispatch tick and
  in `kanban_list`, so wake-ups are visible immediately.
- The claim gate re-checks parents at claim time (the single
  enforcement point): a card never reaches a worker with an open
  parent, whichever writer set it ready — it parks back to `todo`
  with a `claim_rejected` event naming the blockers.
- `kanban_list` shows parent progress (`↑done/total`) and child
  counts; `kanban_show` renders the tree; `reeve kanban unlink P C`
  is the owner's repair of a wrong edge (the model cannot unlink).

**Acceptance (offline).** A child waits, wakes after the parent
closes, and dispatches on the next tick; fan-in wakes only when ALL
parents are done; the claim gate parks a rogue-ready child; the cycle
checker accepts diamonds and refuses real loops; unlink repairs.

## Definition of done

- pytest fully green offline; no new dependencies.
- The guard is untouched: the bridge only changes visibility, the
  gate still sees every underlying tool; batch children run behind the
  unattended guard; lazy MCP spawns the same guarded client.
- Token accounting unchanged: batch children fold into the parent's
  turn report; batch turns are honest turns in the audit trail.
- README + ARCHITECTURE.md updated.
