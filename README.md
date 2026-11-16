# OneLook — Personal AI Briefing Dashboard & Assistant

OneLook consolidates **Telegram** (especially *Saved Messages*) and **WhatsApp** into a mobile-ready **One-Look Dashboard & AI Chatbot** with VIP priority ranking, chronological project timelines, stale-project no-update prompts, and direct Google Calendar **Add / Edit / Remove** controls.

Every operating mode runs identically on **both macOS and Windows**—you can run headless Antigravity consolidation, the interactive WebApp, or the permanent 24/7 host on either platform without rewriting anything.

---

## Symmetric Operating Modes (macOS & Windows)

| Mode | Purpose | macOS | Windows |
| :--- | :--- | :--- | :--- |
| **Bootstrap** | Create `.venv`, install deps + optional `google-antigravity`, check `doctor` | `scripts/mac/setup.sh` | `scripts/windows/setup.bat` |
| **Mode A — Headless One-Pass** | Pull delta chats, run Antigravity consolidation, push iPhone Telegram digest, exit | `scripts/mac/consolidate_once.command` | `scripts/windows/consolidate_once.bat` |
| **Mode B — Interactive WebApp** | Sync on start + open `http://127.0.0.1:8000` dashboard & chatbot | `scripts/mac/start_webapp.command` | `scripts/windows/start_webapp.bat` |
| **Mode C — Permanent 24/7 Service** | Background WebApp + scheduled batch syncs + auto-start at login + sleep guard | `scripts/mac/start_24x7.sh` + `register_launchagent.sh` | `scripts/windows/start_24x7.bat` + `register_startup_task.ps1` |
| **Antigravity Skill** | Consolidate directly inside Antigravity Desktop / `agy` CLI (`fetch-delta` -> `apply-triage`) | `.gemini/skills/onelook-consolidate/SKILL.md` | Same |

---

## Architecture & Core Connectors

```text
WhatsApp + Telegram (including Saved Messages)
        │  1-time QR link (Beeper Free tier)
        ▼
Beeper Desktop Local API (http://127.0.0.1:23373)
  ├─ URL-encoded chatIDs + participants.items / isSelf Saved Messages detection
  ├─ Attachment fallback ([Attachment: ...]) + muted group filtering
  └─ Deferred cursors (only committed after SQLite persistence succeeds!)
        │
        ▼
OneLook Backend (FastAPI + SQLite + Unified CLI `python -m app.cli`)
  ├─ Live VIP Contact Ranking (P1/P2/P3 + Saved Messages boost; auto-re-ranks on edit)
  ├─ Idempotent Follow-ups & Chronological Timeline (out-of-order timestamp guard)
  ├─ Zero-Token Stale Project Detector (SQLite age vs threshold + snooze)
  ├─ Batched AI Triage (Antigravity Gemini Flash / Gemini API / local fallback)
  └─ Google Calendar v3 OAuth (two-way sync + overlap conflict checks + local preview)
        │
        ├──► Desktop / iPhone PWA Dashboard (Add to Home Screen via Tailscale HTTPS)
        └──► Optional Private Telegram Bot Digest Push
```

### Protecting Your Google AI Plus Weekly Quota
- **Deferred cursor-based delta sync:** Every chat tracks `last_message_id` in SQLite. Zero new messages = `0` AI calls.
- **Pre-filtering before AI:** Muted, non-project group chats are filtered out in Python before reaching Gemini.
- **Zero-token staleness checks:** Detecting *"No updates on Project X for 3+ days"* runs strictly in SQLite/Python; AI is only invoked when generating a check-in draft or answering a chat turn.
- **Strict draft-only safety:** OneLook drafts check-in messages for review and copy—it never auto-sends WhatsApp or Telegram messages to contacts.

---

## Quick Start (macOS or Windows)

1. **Install dependencies:**
   - **macOS:** `bash scripts/mac/setup.sh`
   - **Windows:** `scripts\windows\setup.bat`
2. **Try Demo Mode immediately** (pre-loaded with WhatsApp, Telegram *Saved Messages*, stale project prompts, and preview calendar items):
   - **macOS:** `bash scripts/mac/start_webapp.command`
   - **Windows:** `scripts\windows\start_webapp.bat`
   Open **http://127.0.0.1:8000**.

3. **Connect Live Beeper Desktop (Free tier, 1 WhatsApp + 1 Telegram):**
   - In Beeper Desktop → **Settings → Developers → Beeper Desktop API**, enable **Start on launch** and copy your Access Token.
   - Store the token securely in your OS vault (macOS Keychain / Windows Credential Manager):
     ```bash
     # macOS
     ".venv/bin/python" -m app.cli secrets --set onelook-beeper-token

     # Windows
     ".venv\Scripts\python.exe" -m app.cli secrets --set onelook-beeper-token
     ```
   - Open **People & projects** in the OneLook WebApp, uncheck **Use built-in Demo Inbox**, and click **Save runtime settings** (or **Check connectors**).

4. **Connect Google Calendar (Optional — works with local preview until linked):**
   - Save OAuth Desktop credentials from Google Cloud Console to `data/credentials.json`.
   - Run one-time OAuth sign-in:
     - macOS: `".venv/bin/python" -m app.integrations.gcal --auth`
     - Windows: `".venv\Scripts\python.exe" -m app.integrations.gcal --auth`
   - Keep Google Calendar toggled on inside iPhone **Settings → Apps → Calendar → Calendar Accounts** for instant native iPhone sync.

5. **Toggle Permanent 24/7 Mode & iPhone PWA:**
   - Enable **Enable scheduled 24/7 background consolidation** directly inside the WebApp (**People & projects → Runtime and 24/7 schedule**) or register auto-start:
     - **macOS:** `bash scripts/mac/register_launchagent.sh` (uses `caffeinate -i` + `launchd`; remove anytime via `unregister_launchagent.sh`)
     - **Windows:** `powershell -ExecutionPolicy Bypass -File scripts\windows\register_startup_task.ps1` (remove via `unregister_startup_task.ps1`), plus set Windows Power Options to **Never sleep** and **Lid close: Do nothing** when plugged in.
   - Install **Tailscale** on the host machine and iPhone, run `tailscale serve --bg 8000`, and open the private `https://<host>.tailXXXX.ts.net` URL in iPhone Safari → **Share → Add to Home Screen**.

---

## Moving State Between Any Mac and Windows Machine

```bash
# Export SQLite state + non-secret settings (Mac or Windows)
python -m app.cli migrate export

# Restore on target machine, then re-enter vault tokens locally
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
