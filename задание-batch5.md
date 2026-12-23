# Reeve core — batch 5 work order (MCP connectors, core polish, vision or email)

Date: 2026-12-22. Engine: Hermes 1.0.7 (unchanged — commit `364f658`).
Batches 1–4 are implemented, tested live, committed and pushed (446 tests).

**Positioning note.** Reeve is a general-purpose local agent for everyone —
not the business-persona assistant of the reference distro. Item selection
below is judged by universality (what any owner benefits from), and every
new user-facing string stays persona-neutral. The reference engine is a
source of *mechanics*, not of positioning.

---

## 1. MCP connectors — the universal tool ecosystem

**Why.** MCP is the open protocol for external tools: filesystems, git,
browsers, databases, home automation, whatever is published as a server.
A general agent that speaks MCP inherits that whole ecosystem instead of
hand-writing every integration. The reference engine ships a full MCP
subsystem (`tools/mcp/`: manager, runtime, auth/OAuth, elicitation,
discovery, per-server toolsets `mcp-<server>`); Reeve has none. MCP is a
protocol — a stdio client is JSON-RPC over pipes, plain stdlib — so the
no-frameworks rule holds.

**Scope (MVP — stdio servers only).**
- New `reeve/mcp/`: client (spawn the server command, initialize
  handshake, tools/list, tools/call), one `Tool` adapter per remote tool
  registered into the same `ToolRegistry` — **every call passes the same
  approval guard** as a native tool; nothing from an MCP server is
  auto-trusted.
- Config `[mcp]`:
  ```toml
  [mcp.servers.filesystem]
  command = "npx"
  args = ["-y", "@modelcontextprotocol/server-filesystem", "/tmp/data"]
  ```
  servers start lazily with the loop; a dead server → honest error text
  to the model, reconnect on the next call.
- Tool naming `mcp_<server>_<tool>`; schemas from tools/list map onto
  `json_object_schema`.
- Health: tools are enabled only when the server answers tools/list at
  assembly; a failing server logs a warning and simply contributes no
  tools.
- Out of scope: OAuth/HTTP/SSE transports, elicitation, resources.

**Acceptance.** An in-repo stdio MCP server fixture (stdlib) exposes an
echo tool; the tool appears in wire schemas, is refused in unattended
modes and confirmed in interactive ones; server death mid-call yields
honest tool-text and reconnects.

## 2. Core polish (small, universal)

- **Prune pressure-demote**: one huge tool result *inside the protected
  tail* (e.g. 500 КБ) defeats pruning today — demote all but a 600+600
  char head/tail excerpt, keeping the archive-copy safety.
- **`reeve compress`**: manual compression of the current session with
  the loop's own policy.
- **Turn lease**: per-session flock so the scheduler, Telegram and a CLI
  chat never run one session's turn concurrently.
- **Cron blueprints**: a small catalog of persona-neutral ready jobs
  (morning digest of a folder, weekly overview, reminder batches)
  listed by `reeve jobs blueprints` and installed by name.

**Acceptance.** Unit tests per item; the lease test simulates two
processes claiming one session.

## 3. Third item — owner's choice between two directions

**3a. Vision: images in the dialog.** Anyone drops a screenshot or photo
into a chat. Needs multipart `ChatMessage` content (text + image parts),
provider passthrough, a desktop paste/file-attach path, size/format
limits, and honest degradation for text-only models. Bigger protocol
step, high universal value.

**3b. Email channel.** A personal mailbox as a second channel: poll
IMAP INBOX → a letter becomes a turn (digest with the injection caveat —
letter text is untrusted data) → reply via SMTP; approval confirmations
as replies; seen-id persistence for idempotency. Both imaplib and smtplib
are stdlib. Cheaper than vision, narrower audience.

Both fit the guard and token-accounting rules; say which one — or both,
in that order.

## 4. Explicitly deferred

Curator (wait for a real skill library), kanban extensions (notify subs,
goal-judge), MCP OAuth/HTTP transports/elicitation, profiles, ACP
adapter, speech, parallel dialogs per session, desktop tray/notifications
/updater. Business-domain connectors and skill packs are the reference
distro's territory, not Reeve's default content.

## Definition of done

- pytest fully green offline; new deps: none.
- Guard unchanged: MCP tools pass the same gate; letter text (if 3b) is
  untrusted data.
- Token accounting/report shape unchanged; user-facing strings
  persona-neutral and Russian.
- README + `.env.example` updated for `[mcp]` and the chosen third item.

---

## Appendix: additions from the ZCode core audit

A second reference core was audited (ZCode — the harness this session runs
in: Electron app, per-project state under `~/.zcode/cli`, SQLite schema
with sessions/messages/parts/permissions/todos/workflows/usage, a full
multi-channel tool surface). Four of its concepts are cheap for Reeve and
universally valuable; they join this batch:

- **Z1. Background processes** (both reference cores have it; Reeve does
  not): `start_process` → handle, `poll_output(handle)`, `kill(handle)` —
  long builds, dev servers, watches without blocking the turn or the
  600s terminal timeout. Same guard class as run_command (every start
  confirmed); output capped; a registry per loop; handles die with the
  loop.
- **Z2. Tool-call telemetry upgrade**: tool_events gain `duration_ms`,
  `output_bytes`, `truncated` and a declared action class
  (`read_only` / `destructive` / `side_effect_scope`) — the classification
  ZCode puts in its tool registry and uses for the permission system and
  reports. Cheap columns; better audit, better steering.
- **Z3. Session-scoped undo of file edits** (ZCode-distinctive): every
  write_file/edit_file that *changes* an existing file journals the
  previous content (same archive mechanics as prune); `reeve undo` (and
  a chat tool) restores the last version — the trust feature for «агент
  испортил файл». Never touches files the turn only read.
- **Z4. Project instruction file**: `AGENTS.md`/`PROJECT.md` in the
  working folder joins the system prompt as a «Проект» layer (per-project
  context on top of the global SOUL) — the mechanism this harness uses
  for repo instructions.

Also confirmed by the audit, already covered: MCP as the integration
backbone (batch 5 §1), multipart messages as the vision path (§3a),
auto-compaction (have), skills (have), persisted approvals for hooks
(batch 4 consent allowlist — the generalization to «always allow this
command» is a small follow-up, deferred with the rest).

Worktree-per-delegation and cross-session messaging stay on the shelf.
