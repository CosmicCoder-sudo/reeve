<p align="center">
  <img src="assets/banner.png" alt="Reeve — a local-first AI agent" width="100%">
</p>

# Reeve

<p align="center">
  <a href="https://github.com/CosmicCoder-sudo/reeve/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/CosmicCoder-sudo/reeve/ci.yml?style=for-the-badge&label=CI" alt="CI status"></a>
  <a href="https://github.com/CosmicCoder-sudo/reeve/releases"><img src="https://img.shields.io/github/downloads/CosmicCoder-sudo/reeve/total?style=for-the-badge&label=Downloads" alt="Release downloads"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0-blue?style=for-the-badge" alt="License: AGPL--3.0"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-informational?style=for-the-badge" alt="Python 3.12+">
</p>

**Reeve is a local-first personal AI agent.** It runs on your machine, works
with your files, talks to any OpenAI-compatible model you choose, and tells
you exactly what every run costs. Dangerous actions pass a mandatory approval
guard that cannot be switched off: in a dialog you confirm them, in unattended
runs they are refused — and the agent can never touch its own runtime.

## Quick Install

<table>
<tr>
<td width="50%" valign="top">
  <div align="center">
    <strong>🖥 Reeve Desktop</strong><br><br>
    Use the app on macOS, Windows,<br>or Linux. Talks to <code>reeve serve</code>.<br><br>
    <a href="https://github.com/CosmicCoder-sudo/reeve/releases/latest"><strong>Download Desktop →</strong></a>
  </div>
</td>
<td width="50%" valign="top">
  <div align="center">
    <strong>⌨️ Reeve CLI</strong><br><br>
    Work in a terminal, run scheduled<br>jobs, talk over Telegram.<br><br>
    <a href="#install-the-cli"><strong>Install the CLI →</strong></a>
  </div>
</td>
</tr>
</table>

### Install the CLI

macOS and Linux (an isolated venv, a launcher on PATH):

```bash
curl -fsSL https://raw.githubusercontent.com/CosmicCoder-sudo/reeve/main/setup-reeve.sh | bash
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/CosmicCoder-sudo/reeve/main/setup-reeve.ps1 | iex
```

Or with pip directly — any OpenAI-compatible model works, keys live in `.env`
or come from your password manager:

```bash
pip install reeve
```

Then:

```bash
reeve doctor   # check config and provider connectivity
reeve chat     # start working
```

### From source

Python **3.12+** — Linux, macOS, Windows:

```bash
git clone https://github.com/CosmicCoder-sudo/reeve.git
cd reeve
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .[dev]
cp .env.example .env    # fill in your provider's key, base URL and model
```

## Usage

```bash
# Interactive dialog with streamed answers and live tool activity
reeve chat

# Plan first, execute after approval: a frozen turn, tools disabled
reeve chat   # then: /plan migrate the site to the new domain

# One-shot task: answer to stdout, token report to JSON
reeve run -z "List the files in this folder" --usage-file usage.json

# Attach context inline: @file:notes.py @diff @url:https://… @folder:src
# (also in the desktop composer and Telegram-typed text)
```

Telegram answers stream into one live message as they arrive; voice
notes become text and are answered with a voice message when TTS is
configured; generated files leave as native attachments.

### Sign in through Reeve Cloud

The engine serves only after the device is authorized on your Reeve
Cloud platform (self-hosted: `harbor.cyberpulse.pro/reeve/reeve-cloud`):

```bash
reeve cloud login --url https://cloud.example.com
# → open https://cloud.example.com/pair, log in, enter the code
```

or press «Войти» on the desktop sign-in screen — it shows the pairing
code and opens the platform page for you.

What works out of the box:

| | |
|---|---|
| **Private by design** | Sessions, history and files stay on your machine (local SQLite); only model requests leave it. |
| **Authorized through Reeve Cloud** | The agent serves only after the device is authorized on your Reeve Cloud platform: `reeve cloud login` (or the desktop sign-in screen) pairs the device, an hourly check keeps the verdict current, a revoked token locks the server within the hour. When the platform is unreachable, a linked device keeps serving for up to 72 hours (`[server] cloud_grace_hours`). Disable entirely with `[server] require_cloud = false` in `config.toml`. |
| **A guard that cannot be disabled** | Every action passes an approval policy — confirmed by you in dialogs, refused with an explanation in unattended runs. |
| **Files, terminal, web** | Read/write/search scoped to the working folder, keyless web search, an undo journal for every edit, shadow checkpoints before every write. Business documents (.docx, .xlsx, .pdf, .ipynb, SQLite) are read as plain text; legacy .doc/.xls convert through an owner-configured tool; images generate via a provider or the owner's tool and ship as attachments. |
| **Scheduled jobs** | `reeve jobs add --cron "5 7 * * *" --task "…"` — the daemon runs them unattended, in the owner's time zone (`--tz Europe/Moscow`); the agent can schedule jobs itself. |
| **Skills** | Drop a `SKILL.md` folder into `skills/` — loaded on demand, trust-scanned, with an install ecosystem (`reeve skills`). |
| **Desktop, Telegram, email** | An Electron client, a private Telegram bot with inline confirmations, native file attachments and voice-note transcription, an IMAP→agent→SMTP email channel, incoming webhooks (`reeve webhooks serve`) for external services, and a browser that reads JS pages, takes screenshots the vision model can explain, and manages tabs. |
| **Honest accounting** | Tokens and cost for every turn; `reeve stats` shows the meter by day and session. |
| **Any OpenAI-compatible model** | One set of `.env` variables switches the provider — no code changes, no lock-in. Keys can also come from your password manager (`[[secrets.entries]]` — 1Password, pass, Bitwarden) and are redacted from every output. |

## More

A desktop client ships in [`desktop/`](desktop/). Talk to the agent from
Telegram, hand it long-running jobs, connect MCP servers and editors (ACP),
or inspect everything it did — `reeve doctor` (with `--fix` for the
mechanical), `reeve audit` for the security posture, `reeve stats`,
`reeve history`, `reeve export`, `reeve checkpoints`. The full engine
reference lives in [ARCHITECTURE.md](ARCHITECTURE.md), day-to-day
commands in `reeve --help`.

## Builds for macOS, Windows and Linux

Every GitHub release carries the engine wheel (pure Python — one
artifact for all three OSes) and unsigned desktop bundles built by CI:
a `.dmg`/`.zip` for macOS, an NSIS `.exe` for Windows, an
`.AppImage`/`.deb` for Linux. The engine alone installs with
`setup-reeve.sh` / `setup-reeve.ps1` (venv + launcher); the desktop
bundling is described in [`desktop/BUILDING.md`](desktop/BUILDING.md) —
the desktop talks to `reeve serve` over JSON-RPC, the engine is not
bundled into it.

## License

Licensed under **AGPL-3.0** — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
