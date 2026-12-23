# Batch 14 — the reach pack (MCP over HTTP, skills lifecycle, profiles)

Mined from the reference core (commit a6a7059). Three subsystems, each
cut to the minimal useful subset the reference design itself implies.

## 1. MCP over HTTP — remote servers without OAuth

Reference: `tools/mcp/connection.py` (`_is_http()` — presence of `url`
is the transport switch), `tools/mcp/models.py` (auth_mode: none |
bearer | oauth), `transport.py` (`${VAR}` interpolation, fail-closed on
unresolved credentials). The reference explicitly works without any
OAuth code when static headers cover the server — and so does Reeve.

- `McpServerConfig` gains `url: str = ""` and `headers: dict[str, str]`
  — presence of `url` selects the HTTP transport (both `url` and
  `command` → warning, HTTP wins). Header values interpolate `${VAR}`
  from the environment at request time; an unresolved `${VAR}` fails
  closed with `missing credentials` text before any HTTP happens.
- `reeve/mcp/http_client.py`: same client surface as stdio
  (`list_tools` cached, `call_tool`, honest `McpError`s) over plain
  POST-per-request JSON-RPC — no SDK. The MCP session id response
  header is captured and replayed. 401/403 → an honest
  «доступ отвергнут — проверьте headers/токен» error, never a retry
  loop; a server that demands SSE returns an honest «SSE-транспорт пока
  не поддерживается».
- The schema snapshot cache works unchanged; the fingerprint now
  includes the URL, so a moved server invalidates its snapshot.
- Full OAuth (browser flows, PKCE, token stores) is explicitly
  deferred — the static-bearer subset covers the majority of remote
  servers.

**Acceptance (offline).** A local HTTP fixture speaks the dialect:
handshake, tools/list, tools/call, session-id replay; 401 refuses
honestly; `${VAR}` interpolation resolves and fails closed; a url
change invalidates the snapshot fingerprint.

## 2. Skills lifecycle — a deterministic curator, zero tokens

Reference: `agent/curator.py` (active → stale → archived by
inactivity; never delete, only archive; pinned bypasses; first-seen
seeds the clock; `_bounded_count` floors bad config), `curator_backup.py`.

- Usage tracking: every `load_skill` stamps `last_used` in a small
  `.usage.json` per skill folder (and `created_by: agent` is stamped by
  `skill_manage` — provenance as an opt-in flag, not inferred).
- `reeve/kanban`… no — `reeve/skills/curator.py`: `curator_pass(roots,
  *, stale_days=14, archive_days=30, now)` — deterministic
  transitions: unused past `stale_days` → marked stale (a note in the
  index), past `archive_days` → moved to `skills/.archive/<name>`
  (recoverable, never deleted). Exempt: pinned (`.pinned` marker),
  agent-created fresh skills, anything used within the window.
  First-seen seeding: a skill observed for the first time starts its
  clock now — a fresh install never mutates on its first tick.
- `[skills] curator = false` (default off), `stale_days`,
  `archive_days`, `_bounded_count` floors (a typo'd 0 or negative
  value falls back to the default — this runs unconfirmed).
- The trust-scan load gate skips `.archive/`; `reeve skills list`
  shows stale/archive marks; `reeve skills pin|restore <name>`; the
  whole archive directory is backed up before a pass moves anything.

**Acceptance (offline).** Transitions by timestamps with exemptions;
first-seen seeding; archive is a move with a backup; config floors;
the load path ignores the archive.

## 3. Profiles — «работа» vs «дом» as two homes

Reference: `hermes_cli/profiles.py` — a profile is a whole home
directory; resolution ~60 lines; one selection mechanism is enough for
a personal agent.

- `REEVE_PROFILE=<id>` (env) and `reeve --profile <id>` select a home:
  `~/.local/state/reeve/profiles/<id>/` holding its own `config.toml`,
  `.env`, `SOUL.md`, `skills/`, and everything state-scoped (sessions,
  memories, jobs — they all derive from the storage path, which derives
  from the home). The default profile stays exactly where it is today.
- `reeve profile list|use|create|show` — `use` writes the sticky
  `active_profile` file (atomic tmp+rename), `create` seeds a minimal
  home (config with the model block, empty SOUL.md, skills/). Name
  grammar `^[a-z0-9][a-z0-9_-]{0,63}$`, `default` reserved.
- Switching = next process, not hot swap (the reference's own
  semantics): one process, one profile. Secrets stay per-home by
  construction — each home reads its own `.env`.
- What is explicitly skipped: the multiplexed gateway, chat-id routing,
  kanban assignee profiles, delegation profile routes, alias wrappers.

**Acceptance (offline).** Resolution and validation; `--profile` and
`REEVE_PROFILE` select separate homes (separate storage, skills and
SOUL); `profile use` is sticky; `create` seeds a working home; the
default profile's paths are byte-identical to today's.

## Definition of done

- pytest fully green offline (the HTTP fixture is a local stdlib
  server); no new dependencies.
- The guard, token accounting and report shapes unchanged; OAuth,
  SSE-only servers and gateway multiplexing are documented deferrals.
- README + ARCHITECTURE.md updated.
