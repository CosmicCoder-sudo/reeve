# Batch 18 — the window (browser over CDP) and the wire (websocket client)

## 1. Minimal websocket client (RFC 6455, stdlib only)

Reference: `tools/browser_cdp_tool.py` and the harness daemon — the
entire reference browser stack is CDP over a raw websocket with NO
Playwright/Puppeteer ("Playwright buys you nothing that ~500-800 lines
of Python doesn't"). Reeve takes that to heart: `reeve/ws.py` is a
blocking RFC 6455 client — handshake with Sec-WebSocket-Accept
verification, masked client frames, ping→pong, server close — one text
message in flight at a time. Tested against a real fixture server over
a socket (echo + a refusing-handshake case on its own server so the
refusal doesn't poison the shared fixture).

## 2. Browser tools — JS-rendered pages over CDP

Reference: `browser/launcher.py` (headless launch, `--remote-debugging-
port=0` + `DevToolsActivePort` = no port race), `browser_cdp_tool.py`
(the ~520-line raw-CDP passthrough), `browser_url_policy.py` (SSRF
floors).

- `[browser] enabled = true` + `executable_path` (optional; a system
  Chrome/Chromium is looked up otherwise). First call launches headless
  Chrome with an ephemeral user-data-dir, reads DevToolsActivePort,
  opens the browser-level websocket, creates its own tab and attaches
  (flatten) — the agent's tab is its own, reaped at process exit
  (atexit; the ephemeral profile dies with it — the owner's real
  profile is never touched).
- `browser_read url` → navigate (`Page.navigate`), poll
  `document.readyState`, return `document.title` +
  `document.body.innerText` (50k cap) — web_fetch for pages that need
  JavaScript.
- `browser_eval expr` → `Runtime.evaluate` returnByValue — the escape
  hatch. Both tools confirm like any action.
- The SSRF floor never turns off: non-http(s) schemes and
  private/loopback/link-local literals are refused before the browser
  is even consulted (and the refusal fires before a launch).
- Deferred: clicks/typing (the reference's fill recipes), AX-tree
  coordinate clicking, real-profile logins, vault, cloud backends,
  screenshots, dialogs.

**Acceptance (offline).** The websocket client against a real fixture
(echo + handshake refusal); the SSRF floor (IMDS, loopback, private,
bad scheme); tools registered only when enabled; a full-loop read with
a fake session; the refusal fires before any launch.

## Definition of done

- pytest fully green offline (the ws fixture is a local stdlib server;
  the live Chrome sweep was done manually on google-chrome-stable
  during development); no new dependencies.
- The guard unchanged: both browser tools build ApprovalNeeds like
  every other action.
- README + ARCHITECTURE.md updated.
