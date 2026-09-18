# Claude Code Telegram bridge (Windows)

Drive Claude Code on this laptop from Telegram, without logging in to it. A Windows port of
Heimdall, the bridge on Saxa1: same queue, typing indicator, CONFIRM/AUTONOMY modes and
`PROPOSE:` flow, adapted to a single-user laptop.

## Setup (about 10 minutes)

1. **Create a new bot.** In Telegram, message @BotFather → `/newbot` → copy the token.
   Use a new bot, not Heimdall's: two bridges polling one token steal each other's messages.
2. **Your chat id** is your numeric Telegram user id — the same number as `HEIMDALL_CHAT_ID` in
   `/opt/claudeops/etc/heimdall.env` on Saxa1.
3. **Python 3**, if it isn't installed: `winget install Python.Python.3.12`, then open a new
   PowerShell window.
4. **Claude Code must already work** on this laptop: `claude -p "say hi"` should answer.
5. **Install:** unzip this folder anywhere, then in PowerShell from that folder:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```

6. **Configure and start:**

   ```powershell
   notepad "$env:LOCALAPPDATA\claude-tg-bridge\bridge.env"     # BOT_TOKEN, CHAT_ID, WORKDIR
   Start-ScheduledTask 'Claude Telegram Bridge'
   ```

   Within about 30 seconds the bot says it is up. Send it `/help`.

## Using it

| Command | What it does |
|---|---|
| any message | Claude Code works on it in the current folder (1–3 min for a real task) |
| `/status` | laptop uptime, power/battery, folder, mode, queue — instant, no model |
| `/cd C:\path\to\project` | switch project; each folder keeps its own conversation |
| `/pwd`, `/new` | show the folder; start a fresh conversation there |
| `/autonomy on 30`, `/autonomy off` | act without CONFIRM for 30 min (max 480), auto-reverts |
| `CONFIRM` | run the command it last proposed (proposals expire after 15 min) |
| `/cancel` | drop queued messages |

**CONFIRM mode (default):** it reads and searches, runs read-only git, and edits files inside the
current project folder (set `CONFIRM_ALLOWS_EDITS=false` to stop that). Anything else — builds,
tests, installs, deletes — comes back as `PROPOSE: <PowerShell command>` and runs only when you
reply `CONFIRM`.

## Behaviour to know about

- **It only runs while you are logged in and the laptop is awake.** Messages sent while it sleeps
  are held by Telegram; on wake, anything older than 30 minutes is **not executed** — it tells you
  what it skipped so you can resend. During a run it keeps the laptop from sleeping.
- **Only your Telegram account can drive it**, so your Telegram account is now a key to this laptop.
  Turn on Telegram's two-step verification (Settings → Privacy and Security → Two-Step Verification).
- Conversations are ordinary Claude Code sessions in that folder, so the project's own `CLAUDE.md`
  and settings apply.
- Protected even in AUTONOMY: the bridge folder, `~/.claude/.credentials.json`, `~/.ssh`, `~/.aws`.
- It runs on your Claude subscription. The `$` shown on replies is the notional API-equivalent cost.

## Files

Everything lives in `%LOCALAPPDATA%\claude-tg-bridge`, readable only by your account:
`bridge.env` (settings), `charter.md` (its identity and rules — edit freely),
`state\bridge.log`, `state\transcript.log` (every exchange in full).

Restart after changing settings:
`Stop-ScheduledTask 'Claude Telegram Bridge'; Start-ScheduledTask 'Claude Telegram Bridge'`

Remove: `powershell -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\claude-tg-bridge\uninstall.ps1"`
(add `-Purge` to also delete settings and transcripts).
