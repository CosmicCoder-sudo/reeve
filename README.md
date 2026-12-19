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

**Reeve is a local-first personal AI agent — for everyone.** It runs on your machine, works with your files, talks to any OpenAI-compatible model you choose, and tells you exactly how many tokens every run costs. Dangerous actions pass through a mandatory approval guard that cannot be switched off: in a dialog you confirm them yourself, in unattended runs they are simply forbidden.

Use any model you want — Yandex AI Studio, GigaChat, DeepSeek, Ollama, OpenAI, your own endpoint. Switch with three variables in `.env` — no code changes, no lock-in.

<table>
<tr><td><b>A real terminal interface</b></td><td>Interactive <code>reeve chat</code> with streamed answers and live tool activity, one-shot <code>reeve run -z</code> with a JSON token report, and <code>reeve doctor</code> to check config and connectivity.</td></tr>
<tr><td><b>Local-first and private</b></td><td>Sessions, history and your files stay on your machine (local SQLite). Only the requests to the model you picked leave it.</td></tr>
<tr><td><b>A guard that cannot be disabled</b></td><td>Every action is checked against an approval policy. In a dialog the guard shows exactly what is about to happen and asks y/N; in unattended runs risky actions are refused, with the refusal explained back to the model.</td></tr>
<tr><td><b>Plain file tools</b></td><td><code>read_file</code>, <code>list_files</code>, <code>search_files</code>, <code>write_file</code> — scoped to the working folder by default; plus an honest <code>web_search</code> stub.</td></tr>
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

Recurring jobs — the background loop runs them unattended (the guard
forbids risky actions in that mode), job prompts must be self-contained:

```bash
reeve jobs add --name morning --cron "5 7 * * *" --task "Summarize this folder" --workdir .
reeve schedule            # the scheduler loop; Ctrl+C stops it
reeve jobs list           # also: enable / disable / rm / run
```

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
model compresses.

Add skills by dropping `SKILL.md` folders into `skills/` next to your files,
or list extra folders in `config.toml` (`[skills] paths`). The CLI interface
is Russian. Character lives in a plain `SOUL.md`.

## License

Licensed under **AGPL-3.0** — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
