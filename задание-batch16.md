# Batch 16 — the control surfaces (OAuth device flow, steer everywhere)

## 1. MCP OAuth device flow (RFC 8628) — headless login for remote servers

Reference: `tools/mcp/auth/{flows,storage}.py`. The device grant is the
one flow that works without a browser on this machine — the owner opens
the verification URL anywhere and types the code.

- `reeve/mcp/oauth.py`: RFC 8414 discovery (well-known metadata →
  device/token endpoints, honest refusal when the provider has no
  device grant), the interactive login (device code → poll with
  authorization_pending/slow_down honored, 5-minute deadline, the
  verification URL + code printed), refresh with the old refresh token
  carried through rotation, and a 0600 JSON token store next to the
  database (corrupt/missing → empty, a login is due).
- `ensure_bearer_token`: valid → from the store; expired + refresh
  token → refreshed in place; absent → an honest «выполните reeve mcp
  login» error. `[mcp.servers.<name>] oauth_client_id/oauth_scope`
  turn it on; the HTTP client attaches the Bearer automatically.
- `reeve mcp login <name>`: the interactive CLI login.
- Deferred: PKCE browser flow, dynamic client registration, CIMD.

**Acceptance (offline).** Discovery (found + missing-grant refusal);
the poll ladder (pending, pending, token) with the prompt showing URL
and code; refresh carrying the old token through rotation; store
round-trip with 0600; ensure_bearer_token's three paths (absent →
hint, expired → refresh, valid → no HTTP).

## 2. Steer surfaces — Telegram and desktop

Reference: `gateway/run_inbound.py` (`_hm_busy_steer` — a busy
platform text becomes a steer) and the steer report's surface notes.

- Telegram: a text arriving while a turn runs becomes `loop.steer()`
  with an honest «↪ Руль принят» ack — the turn is not stopped or
  queued; photos keep queueing (steering is text-only).
- Desktop: the composer while a turn streams sends `chat.steer`; the
  accepted guidance renders as a `↪ Руль:` note in the feed; a
  rejection (idle) falls back to the message queue.

**Acceptance (offline).** Covered by the batch-15 steer tests plus the
gateway wiring being a thin call into `loop.steer`/`chat.steer`; the
live sweep exercises the Telegram path on the real bot… deferred to a
bot-enabled session (the standing «бот попозже»).

## Definition of done

- pytest fully green offline; no new dependencies (httpx was already
  in).
- The guard, token accounting and report shapes unchanged; the OAuth
  client is transport-side only (the tool calls still pass the same
  gate).
- README + ARCHITECTURE.md updated.
