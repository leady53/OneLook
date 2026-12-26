# OneLook — Personal AI Briefing Dashboard & Assistant

OneLook consolidates **Telegram** (especially *Saved Messages*) and **WhatsApp** into a **subscription-only** personal briefing assistant with VIP priority ranking (`I Owe` vs. `Waiting On` vs. `Saved Notes`), chronological project timelines, stale-project check-in prompts (with one-click **Open draft in Beeper**), local SQLite FTS5 search, and Google Calendar controls.

It is designed around your existing **Google AI Plus / Pro subscription** (zero billed Gemini API keys):
- **From your iPhone anywhere:** Open **Antigravity Remote** on your phone and ask Antigravity to consolidate chats, deliver your briefing, search message history, pre-fill a Beeper draft, or manage your calendar.
- **At your desk or via Tailscale HTTPS:** Open the hardened OneLook WebApp (`http://127.0.0.1:8000`) on macOS or Windows.

---

## Symmetric Operating Modes (macOS & Windows)

| Mode | Purpose | macOS | Windows |
| :--- | :--- | :--- | :--- |
| **Bootstrap** | Create `.venv`, install deps, check `agy` CLI & `doctor` | `scripts/mac/setup.sh` | `scripts/windows/setup.bat` |
| **Antigravity Remote (Recommended Mobile Flow)** | Trigger consolidation, briefing, live Beeper queries (`chats`, `history`, `search`), drafts & calendar right from iPhone Antigravity Remote | `.agents/skills/onelook-consolidate/SKILL.md` | Same |
| **Mode A — Headless One-Pass** | Pull paginated delta chats, run `agy -p` subscription triage, optional Telegram push, exit | `scripts/mac/consolidate_once.command` | `scripts/windows/consolidate_once.bat` |
| **Mode B — Interactive WebApp** | Sync on start + open hardened `http://127.0.0.1:8000` dashboard & assistant | `scripts/mac/start_webapp.command` | `scripts/windows/start_webapp.bat` |
| **Mode C — Permanent 24/7 Service** | Background WebApp + timezone-aware cron syncs + sleep guard + auto-restart | `scripts/mac/start_24x7.sh` + `register_launchagent.sh` | `scripts/windows/start_24x7.bat` + `register_startup_task.ps1` |

---

## Architecture & Core Connectors

```text
WhatsApp + Telegram (including Saved Messages)
  ├─ Primary: Beeper Desktop Local API /v1 (http://127.0.0.1:23373, Free tier: 5 accounts / 1 per network)
  │    ├─ Cursor pagination (cursor + direction=after) across chats & messages (zero silent drops)
  │    ├─ Optional attachment/voice-note download (POST /v1/assets/download)
  │    ├─ One-click safe draft pre-fill in Beeper composer (POST /v1/focus with draftText)
  │    └─ Optional read-only Beeper Built-in MCP (http://127.0.0.1:23373/v0/mcp)
  └─ Optional Hybrid Add-On: Direct Telegram MTProto (`telethon`) for Saved Messages
       └─ Preserves forwarded source provenance (`saved_from_peer` / `fwd_from`)
        │
        ▼
OneLook Backend (FastAPI + SQLite WAL + FTS5 + Unified CLI `python -m app.cli`)
  ├─ Subscription-Only AI: Antigravity Remote / Desktop skill OR headless `agy -p --output-format json`
  ├─ Cross-Process SQLite Lease Lock + Single-Transaction Atomic Triage Commit
  ├─ Live VIP Ranking (`I Owe` / `Waiting On` / `Saved Note` + live age decay + word-boundary contact match)
  ├─ Zero-Token Stale Project Detector + Sliding-Window Thread Context + Soft Auto-Resolution
  ├─ Local SQLite FTS5 BM25 Message Archive + Live Beeper Search
  ├─ Google Calendar v3 OAuth (OS vault storage, paginated multi-calendar sync, all-day fix, freeBusy conflicts)
  └─ Security Middleware (Trusted Host / DNS-rebinding defense, Origin/Sec-Fetch-Site CSRF guard, Tailscale-User-Login allowlist)
        │
        ├──► Antigravity Remote on iPhone (primary mobile control plane — zero extra tokens/ports)
        ├──► Desktop / iPhone PWA Dashboard (private Tailscale HTTPS with manifest icons + Service Worker)
        └──► Optional Private Telegram Bot Digest Push
```

---

## Quick Start (macOS or Windows)

1. **Install dependencies:**
   - **macOS:** `bash scripts/mac/setup.sh`
   - **Windows:** `scripts\windows\setup.bat`
2. **Try Demo Mode immediately:**
   - **macOS:** `bash scripts/mac/start_webapp.command`
   - **Windows:** `scripts\windows\start_webapp.bat`
   Open **http://127.0.0.1:8000**.

3. **Connect Live Beeper Desktop (Free tier: up to 5 accounts, 1 per network):**
   - In Beeper Desktop → **Settings → Integrations → Beeper Desktop API** (older builds: *Settings → Developers*), toggle **Allow connections** ON, click **`+`** next to **Approved connections** (leave *Sensitive actions* OFF for draft-only safety), and copy your Access Token.
   - Store the token in your OS vault (macOS Keychain / Windows Credential Manager):
     ```bash
     # macOS
     ".venv/bin/python" -m app.cli secrets --set onelook-beeper-token

     # Windows
     ".venv\Scripts\python.exe" -m app.cli secrets --set onelook-beeper-token
     ```
   - Open **People & projects** in OneLook, uncheck **Use built-in Demo Inbox**, and click **Save runtime settings** → **Check connectors**.

4. **Use From Your iPhone via Antigravity Remote (Subscription-Only):**
   - Keep Antigravity Desktop open on your Mac/Windows machine signed into your Google AI Plus/Pro account and connect **Antigravity Remote** on your iPhone.
   - Simply message Antigravity in the `OneLook` workspace:
     - *"Consolidate my chats and give me my morning briefing"*
     - *"Draft a check-in to Elena for Harbor Migration and open it in Beeper"*
     - *"Search my chats for SLA"* / *"Mark follow-up #2 done"* / *"Snooze Harbor Migration 48h"*
   - *(Optional)* If you also want the WebApp's **Run consolidation** button or 24/7 background cron to use your subscription headlessly, install `agy` CLI and run `agy` once interactively to cache your Google sign-in.

5. **Connect Google Calendar (Optional — Local Preview Works Out of the Box):**
   - Save OAuth Desktop credentials from Google Cloud Console to `data/credentials.json`.
   - **Important (Prevents 7-Day Token Expiry):** In Google Cloud Console → **APIs & Services → OAuth consent screen**, set Publishing Status to **In Production** (for personal single-user use, you do not need Google verification—simply click through the one-time "Unverified app" screen).
   - Run one-time OAuth sign-in (stores token securely in OS Keychain / Windows Credential Manager with automatic chunking):
     - macOS: `".venv/bin/python" -m app.integrations.gcal --auth`
     - Windows: `".venv\Scripts\python.exe" -m app.integrations.gcal --auth`

6. **Optional Hybrid Add-On — Direct Telegram MTProto for Saved Messages:**
   - If you forward lots of messages/channels into Telegram *Saved Messages* and want exact forwarded-source provenance (`fwd_from`), install `telethon`, store `onelook-telegram-api-id` and `onelook-telegram-api-hash` via `python -m app.cli secrets --set ...`, run `python -m app.integrations.telegram_mtproto --auth`, and enable **Use direct Telegram MTProto for Saved Messages** in Settings.

7. **24/7 Mode & Private Tailscale Access (Optional):**
   - **macOS:** `bash scripts/mac/register_launchagent.sh` (uses modern `launchctl bootstrap` + `caffeinate -i`; note `caffeinate -i` prevents idle sleep while lid is open—keep lid open or use AC Clamshell Mode with an external monitor).
   - **Windows:** `powershell -ExecutionPolicy Bypass -File scripts\windows\register_startup_task.ps1` (registers logon startup with crash-restart policy; `serve --scheduled-sync` calls `SetThreadExecutionState` to prevent idle sleep).
   - **Tailscale:** Run `tailscale serve --bg 8000` and optionally add your Tailscale email in **Allowed Tailscale users** inside OneLook Settings for verified `Tailscale-User-Login` gating.

---

## Moving State Safely Between Mac and Windows (WAL-Safe Backup)

```bash
# Export a WAL-safe SQLite Online Backup snapshot + non-secret settings
python -m app.cli migrate export

# Restore on target machine (cleans stale -wal/-shm sidecars automatically), then re-add vault secrets
python -m app.cli migrate import migration_bundle_YYYYMMDD_HHMMSS.zip
python -m app.cli secrets --set onelook-beeper-token
```

---

## Running Tests & Diagnostics

```bash
# macOS
".venv/bin/python" -m app.cli doctor
".venv/bin/python" -m pytest -v

# Windows
".venv\Scripts\python.exe" -m app.cli doctor
".venv\Scripts\python.exe" -m pytest -v
```
