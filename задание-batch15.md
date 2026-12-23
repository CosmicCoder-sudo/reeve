# Batch 15 — the conversation pack (steer, sudo policy, email channel)

Mined from the reference core (commit a6a7059). Three subsystems, each
the reference's own minimal subset.

## 1. Steer — guidance into a running turn, without stopping it

Reference: `agent/interrupt_control.py` (`steer()` — a pure buffer
write; the marker-wrapped user row at the tool tail is the only
role-alternation-safe mid-turn slot; a user Stop drops unread
steers).

- `AgentLoop.steer(text)`: queues owner guidance under a lock; the
  loop delivers it as `[ВНЕПОЛОСНОЕ СООБЩЕНИЕ ВЛАДЕЛЬЦА]…` user row
  right after the newest tool result — when the transcript tail is a
  tool result (otherwise it stays buffered for the next boundary,
  never inserted mid-list, never breaking the prompt cache). Multiple
  calls concatenate; the drain is one-shot; a user stop drops unread
  guidance.
- `RPC chat.steer {turn_id, text}`: a RUNNING turn gets the steer; an
  idle turn is rejected with `reason: idle` — the caller sends a
  normal message instead (the reference surfaces do exactly this).
  The delivery shows in the feed as a `_steer` event. Redirect (kill
  the in-flight request and rebuild the tail) is a documented
  deferral.

**Acceptance (offline).** A steer queued mid-batch lands as the marker
user row after the tool result; multiple steers concatenate; empty
refuses; an interrupt drops unread guidance; the runner steers a
running turn and rejects an idle one.

## 2. Sudo policy — the agent never sees a password

Reference: `terminal_backends/sudo.py` + `approval/detection/sudo_stdin.py`
(the brute-force floor). Reeve takes the safest contract, smaller than
the reference: no password prompt machinery at all.

- `[tools] sudo = "refuse"` (default): every sudo command turns away
  with the switch named. `"cached"`: sudo runs only against the
  OWNER's own sudo timestamp — `sudo -n true` is probed before the
  command; an invalid cache refuses with «выполните sudo -v в
  терминале (пароль агент не видит) и повторите».
- The brute-force floor: a command piping a password into
  `sudo -S`/`--stdin` is refused under EVERY policy — the model never
  guesses credentials.

**Acceptance (offline).** The refuse/cached matrix, env-wrapped sudo,
plain-command passthrough, the brute-force guard under both policies,
the full-loop backstop.

## 3. Email channel — IMAP poll + SMTP replies

Reference: `plugins/platforms/email/adapter.py` — the load-bearing
core (~150 lines equivalent): interval poll, owner allowlist, threaded
replies, one session per sender.

- `[email]` in config.toml: `address`, `password_env` (the NAME of the
  env var holding the app password — the value never sits in
  config.toml), `imap_host/smtp_host`, ports, `poll_seconds`,
  `allowed` (exact addresses).
- `reeve/gateways/email.py`: `UID SEARCH UNSEEN` → allowlist (exact
  match; strangers, self-mail and automated senders — noreply,
  Auto-Submitted, bulk Precedence — drop silently), body extraction
  (plain first, naive HTML strip), `[Тема: X]` prefixed dispatch into
  one session per sender (`email-dm-<addr>`), the reply threaded back
  over SMTP (`Re:` subject, `In-Reply-To`/`References` on the inbound
  Message-ID, fresh connection per send, everything marked seen).
- Sessions run behind the unattended guard: a dangerous action refuses
  with an honest pointer to Telegram/desktop, where approvals can
  actually be answered. `reeve email` is the daemon.
- Deferred by design: sender authentication (DMARC/SPF pins),
  attachments, pairing flows, IMAP IDLE.

**Acceptance (offline).** Address parsing and the filter matrix
(stranger/self/automated/allowed); the password fail-closed on a
missing env; a poll dispatches the allowed letter and threads the
reply; everything marked seen so a second poll sends nothing.

## Definition of done

- pytest fully green offline (IMAP/SMTP are injectable fakes; the HTTP
  sudo probe is a subprocess stub); no new dependencies.
- The guard is untouched: sudo refusals are tool-level backstops under
  the unchanged gate; email sessions run unattended.
- Token accounting unchanged; steered guidance is a transcript row in
  the audited turn.
- README + ARCHITECTURE.md updated.
