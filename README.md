# OneLook — Personal AI Briefing Dashboard & Assistant

OneLook consolidates **Telegram** (especially *Saved Messages*) and **WhatsApp** into a mobile-ready **One-Look Dashboard & AI Chatbot** with VIP priority ranking, chronological project timelines, stale-project no-update prompts, and direct calendar **Add / Edit / Remove** controls.

Designed specifically for a **phased deployment** on a **Google AI Plus** subscription:
- **Phase 1 (Now — MacBook On-Demand Consolidation):** Open your MacBook and double-click `scripts/mac/OneLook Consolidate.command` to pull delta messages, refresh timelines & follow-ups, and optionally push a summary digest to your iPhone via a private Telegram Bot.
- **Phase 2 (Later — Permanent 24/7 Windows Laptop + iPhone PWA):** Export state with `scripts/migrate_bundle.py`, copy to a permanent Windows 10/11 PC, turn on scheduled batch syncs, and access the responsive PWA from your iPhone over Tailscale HTTPS.

---

## Architecture & Quota Protection

```text
WhatsApp + Telegram (including Saved Messages)
        │  1-time QR link (Beeper Free tier)
        ▼
Beeper Desktop Local API (http://127.0.0.1:23373)
        │  Delta cursor pull + muted-group filtering in Python
        ▼
OneLook Backend (FastAPI + SQLite)
  ├─ VIP Contact Ranking (P1 / P2 / P3 + Saved Messages boost)
  ├─ Zero-Token Stale Project Detector (SQLite age vs threshold)
  ├─ Batched AI Triage (Antigravity Gemini Flash -> local fallback)
  └─ Google Calendar v3 OAuth (local SQLite preview when unlinked)
        │
        ├──► Desktop / iPhone PWA Dashboard (Add to Home Screen)
        └──► Optional Private Telegram Bot Digest Push
```

### Protecting Your Google AI Plus Weekly Quota
- **Cursor-based delta sync:** Every chat tracks `last_message_id` in SQLite. If no new messages arrived since your last run, AI is skipped (`0` tokens used).
- **Pre-filtering before AI:** Muted, non-project group chats are filtered out in Python before reaching Gemini.
- **Zero-token staleness checks:** Detecting *"No updates on Project X for 3+ days"* runs strictly in SQLite/Python; AI is only invoked when you request a check-in draft or ask the chatbot.
- **Strict draft-only safety:** OneLook drafts check-in messages for you to review and copy — it never auto-sends WhatsApp or Telegram messages to contacts.

---

## Quick Start (MacBook — Phase 1)

1. **Install & start:**
   ```bash
   chmod +x scripts/mac/setup_mac.sh "scripts/mac/OneLook Consolidate.command"
   ./scripts/mac/setup_mac.sh
   ```
2. **Launch in Demo Mode immediately** (pre-loaded with realistic WhatsApp, Telegram *Saved Messages*, stale project alerts, and preview calendar items):
   Double-click `scripts/mac/OneLook Consolidate.command` or run:
   ```bash
   .venv/bin/python -m app.main --sync-on-start
   ```
   Open **http://127.0.0.1:8000**.

3. **Connect Live Beeper Desktop (Free tier, 1 WhatsApp + 1 Telegram):**
   - Open Beeper Desktop → **Settings → Developers → Beeper Desktop API** → Enable **Start on launch** and copy your Access Token.
   - Store the token securely in macOS Keychain (never in plaintext `.env` files):
     ```bash
     .venv/bin/python -m app.cli_secrets --set onelook-beeper-token
     ```
   - In the OneLook web UI, click **People & projects** and uncheck **Use built-in Demo Inbox**.

4. **Connect Google Calendar (Optional — works with local preview until linked):**
   - Download OAuth Desktop credentials JSON from Google Cloud Console to `data/credentials.json`.
   - Run one-time OAuth sign-in:
     ```bash
     .venv/bin/python -m app.integrations.gcal --auth
     ```
   - On iPhone **Settings → Apps → Calendar → Calendar Accounts**, keep Google Calendar toggled on so events appear natively on your iPhone.

5. **Optional Mobile Digest Push (MacBook → iPhone):**
   - Create a private bot with `@BotFather`, store the token via `.venv/bin/python -m app.cli_secrets --set onelook-telegram-bot-token`, and save your `telegram_chat_id` in `data/settings.json`.

---

## Migrating to Your Permanent 24/7 Windows Laptop (Phase 2)

1. **Export state on MacBook:**
   ```bash
   .venv/bin/python scripts/migrate_bundle.py export
   ```
   *(Packs `onelook.db` and `settings.json`. Credentials stay safely inside OS vaults and are re-entered locally on Windows.)*

2. **Bootstrap Windows 10/11 PC:**
   - Clone this repo, copy the zip into the repo root, and run `scripts\windows\setup_windows.bat`.
   - Restore state & re-store your Beeper token in **Windows Credential Manager**:
     ```bat
     .venv\Scripts\python.exe scripts\migrate_bundle.py import migration_bundle_YYYYMMDD_HHMMSS.zip
     .venv\Scripts\python.exe -m app.cli_secrets --set onelook-beeper-token
     ```
   - Register auto-start at Windows logon:
     ```powershell
     powershell -ExecutionPolicy Bypass -File scripts\windows\register_startup_task.ps1
     ```

3. **Permanent Windows Laptop Checklist:**
   - **Lid close action:** Control Panel → Power Options → *When I close the lid (Plugged in): Do nothing*.
   - **Sleep:** Settings → Power & battery → *When plugged in, put my device to sleep after: Never*.
   - **Private iPhone PWA Access:** Install Tailscale on Windows + iPhone and run:
     ```powershell
     tailscale serve --bg 8000
     ```
     Open the generated `https://<pc-name>.tailXXXX.ts.net` URL in iPhone Safari → **Share → Add to Home Screen**.

---

## Running Tests

```bash
.venv/bin/pytest -v
```
