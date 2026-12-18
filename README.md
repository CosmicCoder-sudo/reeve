<p align="center">
  <img src="assets/banner.svg" alt="Reeve — a local-first AI agent for everyone" width="100%">
</p>

# Reeve

<p align="center">
  <a href="https://github.com/CosmicCoder-sudo/reeve/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/CosmicCoder-sudo/reeve/ci.yml?style=for-the-badge&label=CI" alt="CI status"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0-blue?style=for-the-badge" alt="License: AGPL-3.0"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-informational?style=for-the-badge" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/Интерфейс-русский-yellow?style=for-the-badge" alt="Russian-language interface">
</p>

**Reeve is a local-first personal AI agent — for everyone.** It runs on your machine, works with your files, talks to any OpenAI-compatible model you choose, and tells you exactly how many tokens every run costs. Dangerous actions pass through a mandatory approval guard that cannot be switched off: in a dialog you confirm them yourself, and in unattended runs they are simply forbidden.

No cloud behind your back. No agent framework. Just a small, readable Python core you can audit in an evening.

| | |
|---|---|
| **Local-first and private** | Sessions, history and your files stay on your machine. Only the requests to the model you picked leave it. |
| **Any OpenAI-compatible model** | Yandex AI Studio, GigaChat, DeepSeek, Ollama, OpenAI, your own endpoint — anything that speaks `chat.completions`. Three variables in `.env`, no code changes, no lock-in. |
| **A guard that cannot be disabled** | Every action is checked against an approval policy. In a dialog the guard shows you exactly what is about to happen and asks y/N; in unattended runs dangerous actions are refused, with the refusal explained back to the model. |
| **Honest token accounting** | Every turn reports input, output and total tokens plus API calls. `reeve run` writes a JSON usage report — so you always know what the model costs you. |
| **Plain file tools** | Read, list, search and write files, scoped to the working folder by default. A layered system prompt keeps the agent's character in a plain `SOUL.md`. |
| **Skills as folders** | Drop a folder with a `SKILL.md` into `skills/` — the agent sees it in the index and loads full instructions on demand. Open `SKILL.md` format (agentskills.io), no code required. |
| **Durable local history** | Sessions, messages, tool events and per-turn token usage live in a local SQLite database. |
| **One core, many entry points** | `reeve chat` and `reeve run -z` drive the same agent loop; Telegram and a local server are the next stops. |

## Installation

Requires Python **3.12+** (Linux; macOS and Windows should work).

```bash
git clone https://github.com/CosmicCoder-sudo/reeve.git
cd reeve
python3 -m venv .venv && source .venv/bin/activate
pip install -e .[dev]
```

## Configuration

1. Copy `.env.example` to `.env` and point Reeve at your model provider:

   ```
   REEVE_API_KEY=your-key
   REEVE_BASE_URL=https://foundation-models.api.cloud.yandex.net/v1
   REEVE_MODEL=yandexgpt
   ```

   Secrets live only in `.env`; it is ignored by git from the first commit.

2. Optionally tune `config.toml`: provider label for reports, request
   timeout, iteration limit (12 by default), working folder, enabled
   tools, SQLite path.

3. Optionally drop a `SOUL.md` into the working folder — it becomes the
   character layer of the system prompt.

## Usage

```bash
# Check configuration and provider connectivity (spends nothing)
reeve doctor

# Interactive dialog; files are read and written in the current folder
reeve chat

# One-shot task: answer to stdout, token report to JSON
reeve run -z "List the files in this folder and briefly describe the project" \
    --usage-file usage.json
```

Both commands accept `--workdir/-w`, `--config` and `--env-file`.

In `chat`: exit with `/exit` (or Ctrl+D); token usage is shown after
every answer; before a dangerous action the guard asks
"Разрешить действие?" — y/N, with the exact action spelled out.

`reeve run -z` exits 0 when the turn completes with a final answer, and
1 on a provider error or when the iteration limit is hit — script-friendly.

A `usage.json` example:

```json
{
  "model": "yandexgpt",
  "provider": "yandex-ai-studio",
  "input_tokens": 812,
  "output_tokens": 145,
  "cache_read_tokens": null,
  "cache_write_tokens": null,
  "reasoning_tokens": null,
  "total_tokens": 957,
  "api_calls": 2,
  "estimated_cost_usd": null,
  "cost_status": "unknown",
  "completed": true,
  "turn_exit_reason": "final_text",
  "seconds": 4.2
}
```

## Tools

| Tool | What it does |
|---|---|
| `read_file` | reads a text file; large files in parts (`start_line` / `max_lines`) |
| `list_files` | lists files and folders with sizes, skipping technical directories |
| `search_files` | substring search across text files, reported as `path:line: text` |
| `write_file` | creates or overwrites a file entirely (UTF-8) |
| `web_search` | a stub: honestly answers that search is not implemented yet |
| `load_skill` | returns a skill's full instructions or a file from its folder |

Paths are resolved against the working folder by default.

## Skills

A skill is a folder with a `SKILL.md` (YAML front-matter: `name`,
`description`; optional `allowed-tools`, `metadata`) plus optional
`scripts/` and `reference/` subfolders — the open
[agentskills.io](https://agentskills.io) format. Reeve uses progressive
disclosure: the system prompt carries only the index (name — short
description), and the model loads full instructions on demand with
`load_skill(name, file=...)`.

Where skills come from:

- `skills/` inside the working folder (business-specific skills);
- extra folders listed in `config.toml`:

  ```toml
  [skills]
  paths = ["/home/me/reeve-skills"]
  ```

The `load_skill` tool appears automatically whenever at least one skill
loads. Skill scripts are readable but not executable in this version —
the agent will suggest the command for you to run.

## The approval guard

| Action class | In dialog (`chat`) | Unattended (`run -z`, scheduled) |
|---|---|---|
| Read/search/write inside the working folder; web search | free | free |
| Read/write outside the working folder and similar risky steps | owner confirmation (y/N) | forbidden |
| Money, sending messages, changes in external systems | confirmation of the exact text | forbidden |

A refused action does not break the turn: the model gets an explanation
that this is not allowed and can propose another way. There is no flag
or setting to disable the guard — by design.

## Where your data lives

Sessions, messages and token usage are stored in SQLite on your machine —
by default `~/.local/state/reeve/reeve.sqlite3` (Linux/macOS; under
`AppData\Local\reeve` on Windows), configurable in `config.toml`.
Outward traffic is limited to requests to the model you configured.

## Status and roadmap

- **M1 — core (done):** agent loop, OpenAI-compatible provider,
  file tools, approval guard, SQLite storage, CLI.
- **M2 — in progress:** skills loader (done); Telegram bot and
  scheduled jobs are next.
- **M3:** full-text search over sessions, context compression, local server.
- **M4:** connectors (bank statements, registries, CRM) as a separate package.

## Development

```bash
pytest    # 105 tests: tools, guard, agent loop, provider, skills, CLI — no network used
```

Tests never touch the network: the provider is emulated with a scripted
fake and `httpx.MockTransport`.

## License

Licensed under **AGPL-3.0** — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
