<p align="center">
  <img src="assets/banner.png" alt="Reeve — a local-first AI agent for everyone" width="100%">
</p>

# Reeve

<p align="center">
  <a href="https://github.com/CosmicCoder-sudo/reeve/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/CosmicCoder-sudo/reeve/ci.yml?style=for-the-badge&label=CI" alt="CI status"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0-blue?style=for-the-badge" alt="License: AGPL-3.0"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-informational?style=for-the-badge" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/Интерфейс-русский-yellow?style=for-the-badge" alt="Russian-language interface">
</p>

**Reeve is a local-first personal AI agent — for everyone.** It runs on your machine, works with your files, talks to any OpenAI-compatible model you choose, and tells you exactly how many tokens every run costs. Dangerous actions pass through a mandatory approval guard that cannot be switched off: in a dialog you confirm them yourself, in unattended runs they are simply forbidden. Under the guard sits a floor that no confirmation lifts: the agent cannot delete or overwrite its own running environment — the interpreter, its venv, the secrets file or the storage database (other projects and environments stay freely manageable).

Use any model you want — Yandex AI Studio, GigaChat, DeepSeek, Ollama, OpenAI, your own endpoint. Switch with three variables in `.env` — no code changes, no lock-in.

<table>
<tr><td><b>A real terminal interface</b></td><td>Interactive <code>reeve chat</code> with streamed answers and live tool activity, one-shot <code>reeve run -z</code> with a JSON token report, and <code>reeve doctor</code> to check config and connectivity.</td></tr>
<tr><td><b>Local-first and private</b></td><td>Sessions, history and your files stay on your machine (local SQLite). Only the requests to the model you picked leave it.</td></tr>
<tr><td><b>A guard that cannot be disabled</b></td><td>Every action is checked against an approval policy. In a dialog the guard shows exactly what is about to happen and asks y/N; in unattended runs risky actions are refused, with the refusal explained back to the model.</td></tr>
<tr><td><b>Plain file tools</b></td><td><code>read_file</code>, <code>list_files</code>, <code>search_files</code>, <code>write_file</code> — scoped to the working folder by default; plus a keyless <code>web_search</code> and self-scheduling (<code>schedule_job</code>).</td></tr>
<tr><td><b>Skills as folders</b></td><td>Drop a folder with a <code>SKILL.md</code> into <code>skills/</code> — the agent sees it in the index and loads full instructions on demand. Open agentskills.io format, no code required.</td></tr>
<tr><td><b>Honest token accounting</b></td><td>Input, output, total tokens and API calls for every turn; <code>reeve run</code> writes a JSON usage report — you always know what the model costs you.</td></tr>
</table>

## Quick Install

Python **3.12+** — Linux, macOS, Windows:

```bash
git clone https://github.com/CosmicCoder-sudo/reeve.git
cd reeve
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .[dev]
cp .env.example .env
```

Then fill in `.env` with your provider's three variables:

```
REEVE_API_KEY=your-key
REEVE_BASE_URL=https://foundation-models.api.cloud.yandex.net/v1
REEVE_MODEL=yandexgpt
```

After installation:

```bash
reeve doctor   # check config and provider connectivity
reeve chat     # start working!
```

## Usage

```bash
# Interactive dialog; files are read and written in the current folder
reeve chat

# One-shot task: answer to stdout, token report to JSON (exit 0 only on completed turns)
reeve run -z "List the files in this folder and briefly describe the project" \
    --usage-file usage.json
```

Images ride along when the model supports vision: attach a screenshot in
the desktop (attach button or Ctrl+V), prefix a chat line with
`/img путь/к/файлу.png`, or pass `--image file.png` to `reeve run`.
Text-only models get an honest degrade: the turn retries without the
image and says so. A long vision dialog stays affordable: once a request
would cross the image budget (24 MB decoded, 50 images), the oldest
attachments leave the request in one batch — the dialog keeps them all,
and the current turn's images are never touched.

Recurring jobs — the background loop runs them unattended (the guard
forbids risky actions in that mode), job prompts must be self-contained:

```bash
reeve jobs add --name morning --cron "5 7 * * *" --task "Summarize this folder" --workdir .
reeve jobs add --name pulse --every-minutes 30 --task "Check for new files" --workdir .
reeve jobs add --name taxes --at "2026-12-28 09:00" --task "Remind me about the fixed contribution" --workdir .
reeve schedule            # the scheduler loop; Ctrl+C stops it
reeve jobs list           # also: enable / disable / rm / run
reeve jobs blueprints     # ready-made job templates, installed by name:
reeve jobs install-blueprint morning-folder-digest --workdir .
reeve jobs incidents      # grouped job failures; `reeve jobs ack <id>` silences a known one
reeve jobs notepad morning set cursor 2026-01-01T09:00   # durable per-job notes (cursors, watermarks)
```

The agent can schedule jobs itself — ask it in a chat ("remind me on the
28th") and it calls `schedule_job`; every job still runs behind the
unattended guard. Web search is on by default (keyless Bing or
DuckDuckGo, switch in `[web]`). A job that hits a transient provider wall
before any tool ran is re-run (5 and 15 minutes later; then it is a
failure like any other). A run the scheduler did not see to the end is
reported as «interrupted», never as a success — and a one-shot job in
that state is switched off instead of firing twice.

Two owner switches for housekeeping:

```bash
reeve estop on            # pause: no new turns or jobs; running ones finish
reeve estop off           # resume
reeve compress            # squeeze the latest dialog into a forked session
reeve approvals test --tool write_file --args '{"path": "x"}'   # guard dry-run (no execution)
```

In `reeve chat`, a line starting with `!` runs a local shell command —
no model turn, no history entry (the terminal tool's guard still asks).
Idle dialogs auto-archive after 3 days; a Telegram bot restart redelivers
answers that were lost mid-send, with an honest «возможен повтор» marker;
`reeve run` exits 75 on a transient provider wall (wrappers may requeue)
and 78 on a terminal one. Tool arguments are read against their schema
before the guard sees them — `"30"` becomes 30, `"false"` stays false,
and a key the tool does not know comes back as an error naming it — and
captured command output reaches the model without terminal colour codes
or progress-bar overwrites.

A stream is kept alive on three budgets (`[provider]`): the first
fragment may take `first_token_seconds` (a reasoning model writes nothing
while it thinks), after it `timeout_seconds` of silence is a stall, and
no stream outlives `stream_max_seconds`. An answer the stream cut in the
middle is kept and delivered marked incomplete — never restarted, the
part is already on the screen. A call the model repeats to the same
result is named as a loop from its third outcome. The compression
threshold is anchored to the provider's own token counts (it means real
tokens, not a chars guess), a dialog restored from storage is compressed
before the first call, and a dropped prompt cache is reported in the run
diagnostics.

The agent is also an OpenAI-compatible endpoint: `POST /v1/chat/completions`
and `GET /v1/models` on the same server accept any OpenAI client (IDEs,
web UIs, scripts); the same dialog is resumed via the `X-Reeve-Session-Id`
header. Spawned children are supervised (an agent death reaps them), a
recycled pid is never signalled, and shell `cd`/`export` persist across
`run_command` calls with full output spilled to a file when truncated.

`reeve chat --quiet` shows only your prompts and the agent's answers —
tool activity is counted, not printed. Leaked `<think>`/`<tool_call>`
markup from small local models is stripped from answers automatically.

For autonomy, RPC surfaces `chat.loop` and `chat.goal` arm self-paced
wakeups (the delay doubles while nothing changes; `LOOP_COMPLETE` stops
the loop) and a goal contract with a shell gate plus a judge model —
the agent keeps working toward a verifiable outcome between your
messages, within an explicit continuation budget. After every 10 turns
a background fork offers durable facts to long-term memory on its own.

Wide toolsets stay light: external MCP tools and a configured cold set
hide behind one `tool_search` tool — the model searches, sees the full
schema, and calls the tool in the same turn (the guard still checks
every call the same way). MCP servers themselves are lazy: tools
register from an on-disk schema snapshot and the server process spawns
on the first actual call. One `delegate_task` call can carry a batch of
independent tasks (`tasks=[...]`) — parallel fresh-context children,
per-task results, one honest report; with `[agent] worktree_isolation
= true` each child targeting the parent's folder works in its own git
worktree (`.worktrees/subagent-<id>`, branch `reeve-subagent/<id>`) —
edits never collide, and merging back stays the owner's decision (the
report carries the path and the branch). And a big card can be
decomposed: `kanban_create(parents=[...])` parks children until every
parent is done, the dispatcher wakes them bottom-up, and the claim
gate never sends a card to a worker while its parents are open.

Secrets never travel: `.env` keys and credential-shaped strings are
masked at the tool-result boundary, on every database write and at the
Telegram egress — the model and the logs see `[REDACTED]`, and a broken
redactor sends `[redaction-unavailable]` instead of raw text
(`[security] allow` spares owner-declared non-secrets). In `reeve chat`,
`/btw <question>` asks about the dialog without touching it — a
transient fork answers beside a running turn, tools disabled, nothing
persisted, tokens land in the session's accounting. Skills pass a trust
scan at load (dangerous content is not loaded; caution loads marked;
`reeve skills install/update` track origin and checksum, protecting
local edits), and the agent can keep its promises: `notify_subscribe`
tells the owner in Telegram when a card closes or a job starts failing —
the scheduler claims unseen events with a cursor and rides the same
delivery ledger the bot already drains.

Delegation is interruptible as a unit: a stop on the parent turn
reaches its delegate children mid-run (an interrupt scope tracks the
subtree for exactly the children's duration), and a child's stop never
leaks back into the parent. A kanban card can demand proof: with
`ACCEPT=owner/repo` in its body, `kanban_complete` only lands when the
cited PR is open/merged and every `[kanban] required_checks` CI check is
green on the current head — the receipt goes to the card's event log,
and anything else bounces the completion honestly. `config.toml` now
carries a schema stamp with a migration ladder, and `reeve doctor`
names unknown keys the schema would silently ignore.

A running turn accepts course corrections: `chat.steer` (RPC) queues
your guidance into the turn without stopping it — the text lands as a
marked user row right after the tool results, and a stop drops it
unread. `run_command` treats `sudo` safely: commands with sudo are
refused by default; `[tools] sudo = "cached"` runs them against your
own sudo timestamp (`sudo -v` in your terminal — the agent never sees
a password), and piping a password into `sudo -S` is refused under
every policy. There is also an email channel: `[email]` with an owner
allowlist turns `reeve email` into an IMAP poll → agent turn →
threaded SMTP reply, unattended-guarded like every other daemon.

MCP servers can be remote: a `url` instead of `command` switches the
transport to plain HTTP JSON-RPC (no child process), with `headers`
whose `${VAR}` values come from `.env` — an unresolved variable fails
closed, 401/403 refuses honestly, and a moved server invalidates its
schema snapshot. Servers that need a login take OAuth device flow:
`oauth_client_id` in the server config, `reeve mcp login <name>` once
(code confirmed on any device), and the token rides as a Bearer header
with in-place refresh from a 0600 store. Mid-turn guidance works from
everywhere: Telegram text while the agent is busy and the desktop
composer while streaming become `chat.steer` — the guidance lands in
the running turn without stopping it. Editors speak ACP: `reeve acp`
is a line-JSON-RPC stdio backend (initialize, session/new,
session/prompt streamed on a worker thread, cancel, session/list,
session/load with history replay, session/set_model, session/fork,
session/close, session/set_mode) whose dangerous-action cards render
as native permission prompts in the editor — answerable mid-turn —
and the agent's todo list shows up as the editor's native plan panel. And with `[browser]
enabled = true` the agent reads JS-rendered pages through headless
Chrome over the DevTools protocol (`browser_read`/`browser_eval`,
launch on first use, ephemeral profile, private-network URLs refused
by an SSRF floor that never turns off). Skills gain an ecosystem:
`reeve skills tap add <name> <git-url>` registers a source,
`reeve skills search <query>` finds skills across taps, and
`reeve skills hub-install <tap>/<skill>` installs with full provenance
— dangerous content is refused regardless of the tap. And `reeve stats` shows
the meter — tokens per day and per session, with a cost estimate when
you configure per-mtoken prices. Attach an image and the agent
understands it: vision-capable main models take it natively, and when
the main model refuses multipart content, a configured `[vision]`
model describes the pictures and the descriptions ride into the turn
(the `vision_analyze` tool lets the agent look at files on demand).
Every file-mutating action is preceded
by an invisible shadow checkpoint (one content-addressed git store in
the state home, nothing lands in your project): `reeve checkpoints
list` shows what was snapshotted and why, `reeve checkpoints rollback
<hash>` brings the content back after a confirmation — and a rollback is
undoable itself: the current state is snapshotted right before the
restore, the owner reads which files will be overwritten and which of
them the agent never wrote (`--agent-only` brings back just the agent's
files, leaving hand edits alone). Skills get a deterministic lifecycle: long-unused ones
are marked stale, abandoned ones move to `skills/.archive/` (never
deleted; `reeve skills restore` brings them back; `pin` exempts
forever). And «работа» vs «дом» is two isolated homes:
`reeve profile create work && reeve --profile work chat` gives that
context its own sessions, memories, skills, `.env` and persona — one
process, one profile, switching never mutates a running command.

Search your past sessions (offline, no model calls — exact word forms):

```bash
reeve history "договор"
```

Desktop clients connect over local JSON-RPC (`POST /rpc`, localhost by
default, optional token in `config.toml`):

```bash
reeve serve               # Ctrl+C stops it
```

A minimal Electron client ships in [`desktop/`](desktop/): `npm install &&
npm start` inside that folder (needs Node.js 18+), then point Settings to
`http://127.0.0.1:8765/rpc`.

Talk to the agent from Telegram: put the bot token from @BotFather into
`.env` (`REEVE_TELEGRAM_BOT_TOKEN`) and your numeric id into `config.toml`
(`[telegram] owner_id`). The bot obeys the owner only — strangers get
silence; risky actions are confirmed with buttons right in the chat; due
scheduled jobs deliver their results as messages, so one daemon covers
dialog + schedule:

```bash
reeve telegram            # Ctrl+C stops it
```

Unattended runs (`run -z`, schedule) stage memory writes instead of
refusing them: the agent proposes new MEMORY.md/USER.md content, nothing
is applied until the owner reviews the diff — via the CLI or the
`/pending` buttons in Telegram:

```bash
reeve pending list        # also: show <id> / approve <id> / deny <id>
```

Several daemons never fight over jobs: an exclusive lock on `jobs.lock`
means only one process runs due jobs at a time, the others skip their
tick with a log line.

Long dialogs are compressed automatically when they outgrow the token
budget (`[context]` in `config.toml`): old tool outputs are pruned and the
middle is summarized into one message; the full history stays in SQLite.
A cheaper auxiliary model can do the summarizing — set `REEVE_AUX_API_KEY`,
`REEVE_AUX_BASE_URL` and `REEVE_AUX_MODEL` in `.env`; otherwise the main
model compresses. A backup endpoint (`REEVE_FALLBACK_API_KEY`,
`REEVE_FALLBACK_BASE_URL`, `REEVE_FALLBACK_MODEL` in `.env`) serves when
the primary fails and hands traffic back after a cooldown
(`[provider] fallback_cooldown_seconds`).

Add skills by dropping `SKILL.md` folders into `skills/` next to your files,
or list extra folders in `config.toml` (`[skills] paths`). The agent can
also file new skills itself — after a hard-won procedure it calls
`skill_manage`, and the next session picks the skill up from the index.

Old history does not pile up forever: `reeve prune --days 30 --keep 5`
deletes unpinned sessions past the cutoff and compacts the SQLite file
when a quarter of it is free pages (`--dry-run` previews the counts). With
`[storage] retention_days = 30` the daemons run the same housekeeping
hourly on their own, and if the database ever refuses writes mid-session,
unpersisted records go to a JSONL spill file next to it instead of dying
with the turn.

Scheduled jobs can pin their own model (`--model`, cheap for routine
briefs) and continue from a past session (`--context-from <session_id>` —
each run forks it), so "daily brief" reads the whole project history.
Schedules accept plain phrases: `--schedule "ежедневно в 9:00"`,
`"каждые 30 мин"`, `"через 2ч"`, `"по будням в 9am"`.

Shell access exists but is closed by default: `[tools] terminal = true`
in `config.toml` enables the `run_command` tool, and even then every
command is shown verbatim to the owner for confirmation in a dialog and
refused in unattended modes. Session recall understands phrases, AND/OR/NOT,
`prefix*` and parentheses; long-dialog compression can follow the model's
context window instead of an absolute token count (`[context] window_tokens`).

Each entry point can carry its own tool set: `[tools.platforms.telegram]
enabled = [...]` replaces the global list for the Telegram bot, the same
for `chat`, `server`, `run` and `scheduled` (the model-registered tools
— memory, recall, todos, scheduling, skills — ride along everywhere),
mirroring the platform toolsets of the reference engine. The agent can
ask the owner a structured question mid-turn (`ask_owner` — console
prompt in chat, inline buttons in Telegram, an honest "nobody to ask"
in unattended modes) and hand bounded sub-tasks to a fresh-context
subagent (`delegate_task` — unattended guard, its own iteration budget,
token spend folded into the parent's report).

The default model is switchable from the CLI: `reeve model` shows the
current one and its source, `reeve model <name>` writes a non-secret
override to `state.json` next to the database (env `REEVE_MODEL` always
wins), `reeve model --reset` clears it. `reeve backup` zips a WAL-safe
database snapshot together with jobs and memory; `reeve prune` takes
such a backup automatically before deleting anything (`--no-backup` opts
out). `reeve doctor` reports the effective tool set per platform.

Three engine-grade subsystems round out the core:

- **Deterministic context pruning** (`[context] prune_tokens`, off by
  default): before each turn, old and duplicate tool results become
  one-line stubs — without a single model call. Originals are archived
  next to the database, so nothing is lost; a hysteresis gate keeps the
  prompt cache intact when the reclaim is small.
- **Shell hooks** (`[hooks]` in config.toml): the owner's scripts around
  the agent's actions — `pre_tool_call` may veto or reshape arguments
  *before* the guard (which then evaluates the modified args),
  `pre_llm_call` may veto the turn or append context, `post_tool_call`
  and `post_llm_call` observe, `session_start`/`session_end` bracket the
  whole dialog. Fail-open by default, per-(event, command) consent in an
  allowlist, exit code 2 = block (Claude Code compatible).
- **Outbound webhooks** (`[[webhooks.entries]]`): the same lifecycle
  events POST a signed JSON body (`X-Reeve-Signature: sha256=<hmac>` of
  the raw body; the secret comes from `secret_env`) from a bounded
  queue — fire-and-forget, a dead endpoint never blocks a turn.
  Config-owned, no consent prompt.
- **Self-review memory** (`[memory] self_review = true`): after each
  completed turn a daemon pass asks the (cheaper, else main) model what
  durable fact is worth keeping and appends it to MEMORY.md through the
  same policy — budget, duplicate skip, injection scan. The dialog is
  untouched; the review's spend lands as its own row, so `reeve stats`
  stays honest. Off by default — it spends tokens and writes without
  asking.
- **`execute_code`** (`[tools] code_execution`, off by default): the
  model writes Python in a persistent kernel — variables survive between
  calls — and imports tools as a `reeve_tools` module. Every script tool
  call passes the same registry and guard as a plain call; the run
  itself is confirmed every time; the child env is scrubbed of secrets.

And the multi-worker board: `[kanban] enabled = true` turns on a SQLite
task board. The agent (or the owner) files cards (`kanban_create`), the
`reeve schedule` daemon dispatches ready cards to up to `max_workers`
parallel worker processes, each running one unattended-guarded turn and
closing its card with `kanban_complete` — CAS-protected per run, with a
circuit breaker after three dead runs. Inspect with `reeve kanban list`
and `reeve kanban show <id>`.

Dev mode for the desktop shell: `REEVE_DEV=1 ./node_modules/.bin/electron .` in
`desktop/` opens DevTools detached and marks the window title.

External tools connect over the MCP standard: `[mcp.servers.<name>]`
with `command`/`args` starts a stdio server, its tools appear in the
agent's set as `mcp_<server>_<tool>` and pass the same guard as native
tools — confirmed per call unless the server is marked `confirm = false`
(trusted by configuration). A dead server yields an honest error and
reconnects on the next call. Server-to-client requests are answered,
never ignored: `elicitation/create` reaches the owner through the
platform's ask callback (nobody home → an honest decline, so a server
is never wedged), `roots/list` gets an empty set, anything else a
polite "not supported". Session recall scrolls: search hits carry the
message number, and `session_read(around_seq=…)` opens a window around
a hit instead of reading the whole tail. Long-running work goes to background
processes (`[tools] background = true`): `start_process` returns a
handle, `poll_output` tails the log, `kill_process` stops it — every
start is owner-confirmed, output lives next to the database.

Every changing write/edit journals the previous file version; `undo_edit`
(the tool) and `reeve undo` (the CLI) restore it — the agent's file edits
are reversible. Per-project instructions from `AGENTS.md`/`PROJECT.md` in
the working folder join the system prompt. Tool calls record duration,
output size and an action class (`read_only`/`side_effect`/`destructive`)
for the audit trail.

## License

Licensed under **AGPL-3.0** — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
