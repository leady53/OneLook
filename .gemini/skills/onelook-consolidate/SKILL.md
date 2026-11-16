---
name: onelook-consolidate
description: Run OneLook chat consolidation directly inside Antigravity (on macOS or Windows) using the customer's signed-in Gemini AI Plus/Pro account. Use when the user asks Antigravity to consolidate WhatsApp and Telegram Saved Messages or runs a scheduled Antigravity automation.
---

# OneLook Antigravity Consolidation Skill

Use this workflow when consolidating OneLook directly inside Antigravity (interactive session or `/schedule` background automation) on either **macOS** or **Windows**.

## Python Command
- **macOS:** `".venv/bin/python"`
- **Windows:** `".venv\Scripts\python.exe"`

## Step 1: Fetch Unseen Delta Messages
Run `fetch-delta` (this reads unseen WhatsApp, Telegram, and *Telegram Saved Messages* since the last cursor without advancing cursors yet):

```bash
".venv/bin/python" -m app.cli fetch-delta
```

If `"messages"` is empty (`[]`), stop here and report that zero new messages arrived (0 AI tokens needed).

## Step 2: Triage Messages Using Your Antigravity Session
Inspect the returned `messages`, `contacts` (`priority_tier` 1=VIP, 2=Important, 3=Normal), and `projects` (`keywords`, `linked_chats`), then produce a JSON object matching:

```json
{
  "mode": "live",
  "messages_count": 3,
  "engine_used": "antigravity-skill",
  "follow_ups": [
    {
      "title": "Concise actionable follow-up title",
      "context_snippet": "Original short quote",
      "source_platform": "telegram_saved",
      "chat_title": "Saved Messages",
      "source_message_id": "<msg.message_id>",
      "contact_id": null,
      "project_id": 1,
      "urgency": 3,
      "due_hint": "Saved note",
      "created_at": "<msg.timestamp>"
    }
  ],
  "timeline_events": [
    {
      "project_id": 1,
      "occurred_at": "<msg.timestamp>",
      "source_platform": "whatsapp",
      "actor_name": "Marcus Chen",
      "source_message_id": "<msg.message_id>",
      "summary": "1-sentence timeline update",
      "raw_excerpt": "Original text"
    }
  ],
  "chat_reply_flags": {
    "<chat_id>": true
  },
  "chat_snapshots": [],
  "pending_cursors": {}
}
```

Preserve `chat_snapshots` and `pending_cursors` verbatim from Step 1, and always keep `source_message_id` on every follow-up and timeline event so persistence remains idempotent.

## Step 3: Commit Triage & Push Mobile Digest
Pipe the JSON into `apply-triage` (pass `--push-telegram` if the user wants an iPhone summary card):

```bash
".venv/bin/python" -m app.cli apply-triage --push-telegram <<'JSON'
{ ... }
JSON
```

## Safety Invariant
- **Never** send outbound messages to third-party contacts on WhatsApp or Telegram. Only surface follow-ups, timelines, stale-project alerts, and draft check-ins in OneLook.
