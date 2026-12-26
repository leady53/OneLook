from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any

import uvicorn

from app.config import SECRET_ENV_MAP, check_app_secret, get_data_dir, load_settings, save_settings
from app.db import Database, parse_iso
from app.integrations.ai_engine import AIEngine, _format_in_tz
from app.integrations.beeper import build_beeper_client
from app.integrations.gcal import CalendarService
from app.integrations.telegram_mtproto import TelegramMTProtoClient
from app.models import TriageApplyPayload
from app.services.consolidator import ConsolidatorService

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def _set_windows_keep_awake(enable: bool) -> None:
    """Request Windows to prevent idle sleep while the 24/7 OneLook host is running."""
    if sys.platform != "win32":
        return
    try:
        flags = (_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED) if enable else _ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def run_doctor(db: Database) -> dict[str, Any]:
    """Collect OS, vault, SQLite, Beeper, MTProto, AI subscription, and Calendar diagnostics."""
    settings = load_settings()
    cal = CalendarService(db, data_dir=get_data_dir())
    ai = AIEngine(settings)
    beeper_client = build_beeper_client(settings)
    beeper_ok, beeper_detail = beeper_client.health_check()
    beeper_token_info = beeper_client.get_token_info() if beeper_ok else {
        "available": False,
        "scope": "",
        "draft_only_enforced": None,
        "expires_at": "",
        "days_remaining": None,
        "expiring_soon": False,
    }
    mtproto = TelegramMTProtoClient(data_dir=get_data_dir())

    vault_status = {}
    for slug in SECRET_ENV_MAP:
        ok, length = check_app_secret(slug)
        vault_status[slug] = {"configured": ok, "length": length}

    ai_status = ai.status()
    return {
        "os": platform.system(),
        "python": sys.version.split()[0],
        "data_dir": str(get_data_dir()),
        "mode": "demo" if settings.demo_mode else "live",
        "timezone": settings.timezone,
        "scheduled_sync_enabled": settings.scheduled_sync_enabled,
        "scheduled_sync_times": settings.scheduled_sync_times,
        "sqlite": db.get_health_info(),
        "beeper": {
            "connected": beeper_ok,
            "detail": beeper_detail,
            "mcp_url": beeper_client.mcp_endpoint_url(),
            "token": beeper_token_info,
        },
        "telegram_mtproto": mtproto.status(settings),
        "calendar": cal.status(),
        "ai_engine": ai_status["engine"],
        "ai_status": ai_status,
        "vault": vault_status,
        "counts": {
            "contacts": len(db.list_contacts()),
            "projects": len(db.list_projects()),
            "open_follow_ups": len(db.list_follow_ups(include_done=False)),
        },
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "secrets":
        from app.cli_secrets import main as secrets_main

        return secrets_main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "migrate":
        from scripts.migrate_bundle import main as migrate_main

        return migrate_main(raw_argv[1:])

    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Unified OneLook CLI for Antigravity Remote, macOS, and Windows.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cons = sub.add_parser("consolidate", help="Run a single consolidation pass and exit")
    p_cons.add_argument("--push-telegram", action="store_true")
    p_cons.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("fetch-delta", help="Fetch unseen delta messages + context as JSON without committing cursors")

    p_apply = sub.add_parser("apply-triage", help="Apply structured triage JSON and commit cursors atomically")
    p_apply.add_argument("--file", default="", help="Path to JSON payload (reads stdin if omitted)")
    p_apply.add_argument("--push-telegram", action="store_true")

    p_brief = sub.add_parser("briefing", help="Print a compact mobile-ready briefing (ideal for Antigravity Remote)")
    p_brief.add_argument("--json", action="store_true", dest="as_json")

    p_chats = sub.add_parser("chats", help="List or search WhatsApp & Telegram chats via Beeper /v1/chats/search")
    p_chats.add_argument("--query", default="", help="Filter by chat title or participant name")
    p_chats.add_argument("--platform", choices=["all", "whatsapp", "telegram"], default="all")
    p_chats.add_argument("--unread", action="store_true", help="Only return chats with unread messages")
    p_chats.add_argument("--inbox", choices=["primary", "low-priority", "archive"], default=None)
    p_chats.add_argument("--type", choices=["any", "single", "group"], default="any", dest="chat_type")
    p_chats.add_argument("--scope", choices=["titles", "participants"], default="titles")
    p_chats.add_argument("--after", default="", help="Only chats active after ISO 8601 datetime")
    p_chats.add_argument("--before", default="", help="Only chats active before ISO 8601 datetime")
    p_chats.add_argument("--include-muted", action="store_true", help="Include muted chats")
    p_chats.add_argument("--limit", type=int, default=20)
    p_chats.add_argument("--json", action="store_true", dest="as_json")

    p_hist = sub.add_parser("history", help="Read recent message history for a specific chat (by name or chat_id)")
    p_hist.add_argument("chat", help="Chat title, participant name, or Beeper chat_id")
    p_hist.add_argument("--limit", type=int, default=20)
    p_hist.add_argument("--platform", choices=["all", "whatsapp", "telegram"], default="all")
    p_hist.add_argument("--json", action="store_true", dest="as_json")

    p_search = sub.add_parser("search", help="Search live Beeper messages (/v1/messages/search) + local SQLite FTS5 archive")
    p_search.add_argument("query", nargs="?", default="", help="Search keywords (optional if using filters)")
    p_search.add_argument("--platform", choices=["all", "whatsapp", "telegram"], default="all")
    p_search.add_argument("--chat", default="", help="Limit search to a specific chat name or chat_id")
    p_search.add_argument("--sender", choices=["me", "others"], default=None, help="Filter by sender")
    p_search.add_argument("--media", choices=["any", "video", "image", "link", "file"], default=None, help="Filter by attachment/media type")
    p_search.add_argument("--type", choices=["single", "group"], default=None, dest="chat_type")
    p_search.add_argument("--after", default="", help="Only messages strictly after ISO 8601 datetime")
    p_search.add_argument("--before", default="", help="Only messages strictly before ISO 8601 datetime")
    p_search.add_argument("--include-muted", action="store_true", help="Include muted chats in search")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--json", action="store_true", dest="as_json")

    p_focus = sub.add_parser("focus-draft", help="Pre-fill a draft in Beeper composer via POST /v1/focus (never auto-sends)")
    p_focus.add_argument("--chat-id", default="", help="Target Beeper chatID")
    p_focus.add_argument("--chat", default="", help="Target chat title or participant name (auto-resolved to chatID)")
    p_focus.add_argument("--project-id", type=int, default=None, help="Resolve best chat & optional stale check-in draft from project ID")
    p_focus.add_argument("--text", default="", help="Draft text to pre-fill in composer")
    p_focus.add_argument("--message-id", default="", help="Optional messageID to focus")
    p_focus.add_argument("--json", action="store_true", dest="as_json")

    p_contact = sub.add_parser("contact", help="Manage OneLook VIP contacts or look up live Beeper contacts")
    ct_sub = p_contact.add_subparsers(dest="ct_cmd", required=True)
    p_ct_list = ct_sub.add_parser("list", help="List tracked OneLook contacts/VIPs")
    p_ct_list.add_argument("--json", action="store_true", dest="as_json")
    p_ct_add = ct_sub.add_parser("add", help="Add a VIP / tracked contact")
    p_ct_add.add_argument("name")
    p_ct_add.add_argument("--handle", default="")
    p_ct_add.add_argument("--platform", choices=["whatsapp", "telegram", "both"], default="whatsapp")
    p_ct_add.add_argument("--tier", type=int, choices=[1, 2, 3], default=1, help="1=VIP, 2=Important, 3=Normal")
    p_ct_add.add_argument("--note", default="")
    p_ct_rm = ct_sub.add_parser("remove", help="Remove a tracked contact by ID")
    p_ct_rm.add_argument("id", type=int)
    p_ct_lookup = ct_sub.add_parser("lookup", help="Search live WhatsApp/Telegram contacts via Beeper API")
    p_ct_lookup.add_argument("query", help="Name, phone number, or username")
    p_ct_lookup.add_argument("--platform", choices=["all", "whatsapp", "telegram"], default="all")
    p_ct_lookup.add_argument("--limit", type=int, default=15)
    p_ct_lookup.add_argument("--json", action="store_true", dest="as_json")

    p_mute = sub.add_parser("mute", help="Hide a noisy chat from OneLook briefings and future consolidation")
    p_mute.add_argument("chat", help="Chat title or Beeper chat_id to hide")
    p_unmute = sub.add_parser("unmute", help="Re-enable a previously hidden chat in OneLook")
    p_unmute.add_argument("chat", help="Chat title or Beeper chat_id to restore")

    p_asset = sub.add_parser("asset", help="Download a Beeper mxc:// media attachment on demand")
    as_sub = p_asset.add_subparsers(dest="as_cmd", required=True)
    p_as_dl = as_sub.add_parser("download", help="Download mxc:// or localmxc:// URL via POST /v1/assets/download")
    p_as_dl.add_argument("url", help="mxc:// or localmxc:// attachment URL")
    p_as_dl.add_argument("--json", action="store_true", dest="as_json")

    p_set = sub.add_parser("settings", help="Inspect or update OneLook runtime settings")
    set_sub = p_set.add_subparsers(dest="set_cmd", required=True)
    p_set_show = set_sub.add_parser("show", help="Show current non-secret runtime settings")
    p_set_show.add_argument("--json", action="store_true", dest="as_json")
    p_set_upd = set_sub.add_parser("set", help="Update runtime preferences")
    p_set_upd.add_argument("--timezone", default=None, help="IANA timezone e.g. Asia/Singapore")
    p_set_upd.add_argument("--ignore-muted-groups", choices=["true", "false"], default=None)
    p_set_upd.add_argument("--ignore-readonly-channels", choices=["true", "false"], default=None)
    p_set_upd.add_argument("--download-beeper-media", choices=["true", "false"], default=None)
    p_set_upd.add_argument("--default-stale-days", type=int, default=None)
    p_set_upd.add_argument("--demo-mode", choices=["true", "false"], default=None)

    p_fu = sub.add_parser("followup", help="Manage follow-ups (list, add, done, reopen)")
    fu_sub = p_fu.add_subparsers(dest="fu_cmd", required=True)
    p_fu_list = fu_sub.add_parser("list")
    p_fu_list.add_argument("--all", action="store_true", dest="include_done")
    p_fu_list.add_argument("--json", action="store_true", dest="as_json")
    p_fu_add = fu_sub.add_parser("add")
    p_fu_add.add_argument("title")
    p_fu_add.add_argument("--type", choices=["i_owe", "waiting_on", "note"], default="i_owe")
    p_fu_add.add_argument("--urgency", type=int, choices=[1, 2, 3], default=2)
    p_fu_add.add_argument("--project-id", type=int, default=None)
    p_fu_done = fu_sub.add_parser("done")
    p_fu_done.add_argument("id", type=int)
    p_fu_done.add_argument("--note", default="")
    p_fu_reopen = fu_sub.add_parser("reopen")
    p_fu_reopen.add_argument("id", type=int)

    p_proj = sub.add_parser("project", help="Inspect, add, update, or snooze tracked projects")
    proj_sub = p_proj.add_subparsers(dest="proj_cmd", required=True)
    p_proj_list = proj_sub.add_parser("list")
    p_proj_list.add_argument("--json", action="store_true", dest="as_json")
    p_proj_add = proj_sub.add_parser("add")
    p_proj_add.add_argument("name")
    p_proj_add.add_argument("--keywords", default="", help="Comma-separated keywords")
    p_proj_add.add_argument("--chats", default="", help="Comma-separated linked chat names")
    p_proj_add.add_argument("--stale-days", type=int, default=3)
    p_proj_add.add_argument("--summary", default="")
    p_proj_upd = proj_sub.add_parser("update")
    p_proj_upd.add_argument("id", type=int)
    p_proj_upd.add_argument("summary")
    p_proj_upd.add_argument("--actor", default="Antigravity Remote")
    p_proj_snz = proj_sub.add_parser("snooze")
    p_proj_snz.add_argument("id", type=int)
    p_proj_snz.add_argument("--hours", type=int, default=24)

    p_cal = sub.add_parser("calendar", help="List, add, edit, or remove calendar events")
    cal_sub = p_cal.add_subparsers(dest="cal_cmd", required=True)
    p_cal_list = cal_sub.add_parser("list")
    p_cal_list.add_argument("--refresh", action="store_true")
    p_cal_list.add_argument("--json", action="store_true", dest="as_json")
    p_cal_add = cal_sub.add_parser("add")
    p_cal_add.add_argument("--title", required=True)
    p_cal_add.add_argument("--start", required=True, help="ISO 8601 start timestamp")
    p_cal_add.add_argument("--end", required=True, help="ISO 8601 end timestamp")
    p_cal_add.add_argument("--location", default="")
    p_cal_add.add_argument("--notes", default="")
    p_cal_rm = cal_sub.add_parser("remove")
    p_cal_rm.add_argument("id", type=int)

    p_serve = sub.add_parser("serve", help="Start the OneLook WebApp server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--sync-on-start", action="store_true")
    p_serve.add_argument("--scheduled-sync", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check connector health, AI subscription engine, SQLite, and vault")
    p_doc.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("reset-live", help="Clear seeded demo data and switch cleanly to Live Beeper mode")

    p_sec = sub.add_parser("secrets", help="Manage OS vault secrets (delegates to app.cli_secrets)")
    p_sec.add_argument("rest", nargs=argparse.REMAINDER)

    p_mig = sub.add_parser("migrate", help="Export/import WAL-safe state bundle (delegates to scripts.migrate_bundle)")
    p_mig.add_argument("rest", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)

    if args.command == "secrets":
        from app.cli_secrets import main as secrets_main

        return secrets_main(args.rest)

    if args.command == "migrate":
        from scripts.migrate_bundle import main as migrate_main

        return migrate_main(args.rest)

    if args.command == "serve":
        if args.sync_on_start:
            os.environ["ONELOOK_SYNC_ON_START"] = "1"
        if args.scheduled_sync:
            os.environ["ONELOOK_SCHEDULED_SYNC"] = "1"
            _set_windows_keep_awake(True)
        try:
            uvicorn.run("app.main:app", host=args.host, port=args.port, reload=False)
        finally:
            if args.scheduled_sync:
                _set_windows_keep_awake(False)
        return 0

    db = Database()
    db.seed_demo_data_if_empty()
    consolidator = ConsolidatorService(db)
    settings = load_settings()

    if args.command == "consolidate":
        res = consolidator.run_pass(push_telegram=args.push_telegram)
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"[OneLook] {res['detail']} (Telegram push: {res['telegram_push']})")
        return 0 if res.get("ok") else 1

    if args.command == "fetch-delta":
        delta = consolidator.fetch_pending_delta()
        out = {
            "ok": delta["ok"],
            "mode": delta["mode"],
            "detail": delta["detail"],
            "messages": delta["messages_json"],
            "recent_context": delta.get("recent_context", {}),
            "open_follow_ups": delta.get("open_follow_ups", []),
            "chat_snapshots": delta["chat_snapshots"],
            "pending_cursors": delta["pending_cursors"],
            "contacts": delta["contacts"],
            "projects": delta["projects"],
        }
        print(json.dumps(out, indent=2))
        return 0 if delta["ok"] else 1

    if args.command == "apply-triage":
        if args.file:
            raw = Path(args.file).read_text(encoding="utf-8")
        else:
            raw = sys.stdin.read()
        payload = TriageApplyPayload.model_validate_json(raw)
        res = consolidator.apply_extracted_triage(
            extracted={
                "follow_ups": payload.follow_ups,
                "timeline_events": payload.timeline_events,
                "resolved_followups": [r.model_dump() for r in payload.resolved_followups],
                "chat_reply_flags": payload.chat_reply_flags,
            },
            chat_snapshots=payload.chat_snapshots,
            pending_cursors=payload.pending_cursors,
            raw_messages=payload.raw_messages,
            mode=payload.mode,
            messages_count=payload.resolved_message_count(),
            engine_used=payload.engine_used,
            push_telegram=args.push_telegram,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "briefing":
        if args.as_json:
            cal = CalendarService(db, data_dir=get_data_dir())
            projects = db.list_projects()
            out = {
                "stale_projects": [p for p in projects if p.get("is_stale")],
                "follow_ups": db.list_follow_ups(include_done=False),
                "priority_chats": db.list_priority_chats()[:8],
                "calendar_events": cal.list_events(force_sync=False)[:8],
                "last_sync": db.get_last_sync_run(),
            }
            print(json.dumps(out, indent=2))
        else:
            print(consolidator.build_mobile_digest(include_calendar=True))
        return 0

    if args.command == "chats":
        if not settings.demo_mode:
            items = build_beeper_client(settings).search_chats(
                query=args.query,
                platform=args.platform,
                inbox=args.inbox,
                unread_only=args.unread,
                chat_type=args.chat_type,
                scope=args.scope,
                after=args.after or None,
                before=args.before or None,
                include_muted=args.include_muted,
                limit=args.limit,
            )
        else:
            q_low = args.query.strip().lower()
            items = []
            for c in db.list_priority_chats():
                if args.platform != "all" and args.platform not in str(c.get("platform", "")):
                    continue
                if args.unread and int(c.get("unread_count") or 0) <= 0:
                    continue
                if q_low and q_low not in str(c.get("chat_title", "")).lower():
                    continue
                items.append(
                    {
                        "chat_id": c["chat_id"],
                        "title": c["chat_title"],
                        "platform": c["platform"],
                        "chat_type": "single",
                        "unread_count": c["unread_count"],
                        "is_muted": False,
                        "is_archived": False,
                        "is_readonly": False,
                        "is_pinned": False,
                        "last_activity": c.get("last_message_at", ""),
                        "preview": c.get("last_message_preview", ""),
                    }
                )
            items = items[: args.limit]
        if args.as_json:
            print(json.dumps({"chats": items, "count": len(items)}, indent=2))
        else:
            if not items:
                print("No matching chats found.")
            else:
                for c in items:
                    flags = []
                    if c.get("unread_count"):
                        flags.append(f"{c['unread_count']} unread")
                    if c.get("is_archived"):
                        flags.append("archived")
                    if c.get("is_muted"):
                        flags.append("muted")
                    meta = f" ({', '.join(flags)})" if flags else ""
                    prev = str(c.get("preview") or "")[:90]
                    print(f"- [{c['platform']}] {c['title']}{meta} | id={c['chat_id']}")
                    if prev:
                        print(f"    {prev}")
        return 0

    if args.command == "history":
        if not settings.demo_mode:
            res = build_beeper_client(settings).get_chat_history(
                args.chat,
                limit=args.limit,
                platform=args.platform,
            )
        else:
            target = next(
                (
                    c
                    for c in db.list_priority_chats()
                    if c["chat_id"] == args.chat or args.chat.lower() in str(c.get("chat_title", "")).lower()
                ),
                None,
            )
            if not target:
                res = {"ok": False, "detail": f"No demo chat matched '{args.chat}'.", "chat": None, "messages": []}
            else:
                recent = db.get_recent_messages_for_chats([target["chat_id"]], per_chat=args.limit).get(
                    target["chat_id"], []
                )
                res = {
                    "ok": True,
                    "detail": f"Loaded {len(recent)} archived message(s) from {target['chat_title']}.",
                    "chat": {"chat_id": target["chat_id"], "title": target["chat_title"], "platform": target["platform"]},
                    "messages": recent,
                }
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            if not res.get("ok"):
                print(f"[ERROR] {res.get('detail')}")
                return 1
            ch = res.get("chat") or {}
            print(f"Chat: {ch.get('title')} [{ch.get('platform')}] (id={ch.get('chat_id')})")
            for m in res.get("messages", []):
                dt = parse_iso(str(m.get("timestamp") or ""))
                when = _format_in_tz(dt, settings.timezone) if dt else str(m.get("timestamp") or "")
                att = f" [mxc: {m['attachment_url']}]" if m.get("attachment_url") else ""
                print(f"  [{when}] {m.get('sender_name')}: {m.get('text')}{att}")
        return 0 if res.get("ok") else 1

    if args.command == "search":
        has_filter = any([args.chat, args.sender, args.media, args.chat_type, args.after, args.before])
        if not args.query.strip() and not has_filter:
            print("[ERROR] Provide search keywords or at least one filter (--chat, --sender, --media, --after, --before).")
            return 1
        hits: list[dict[str, Any]] = []
        if not settings.demo_mode:
            bclient = build_beeper_client(settings)
            chat_ids: list[str] = []
            if args.chat.strip():
                resolved = bclient.resolve_chat_id(args.chat.strip(), platform=args.platform)
                if resolved and resolved.get("chat_id"):
                    chat_ids = [str(resolved["chat_id"])]
                else:
                    chat_ids = [args.chat.strip()]
            hits.extend(
                bclient.search_messages(
                    query=args.query,
                    limit=args.limit,
                    platform=args.platform,
                    chat_ids=chat_ids or None,
                    chat_type=args.chat_type,
                    sender=args.sender,
                    media_types=[args.media] if args.media else None,
                    date_after=args.after or None,
                    date_before=args.before or None,
                    include_muted=args.include_muted,
                )
            )
        if args.query.strip() and not any([args.sender, args.media, args.chat_type, args.after, args.before]):
            local_hits = db.search_local_messages(args.query, limit=args.limit)
            seen = {(h.get("chat_title"), str(h.get("text", ""))[:80]) for h in hits}
            for lh in local_hits:
                if args.platform != "all" and args.platform not in str(lh.get("platform", "")):
                    continue
                if args.chat.strip() and args.chat.strip().lower() not in str(lh.get("chat_title", "")).lower():
                    continue
                k = (lh.get("chat_title"), str(lh.get("text", ""))[:80])
                if k not in seen:
                    seen.add(k)
                    hits.append(lh)
        hits = hits[: args.limit]
        if args.as_json:
            print(json.dumps({"query": args.query, "hits": hits}, indent=2))
        else:
            if not hits:
                print(f"No matches found for '{args.query or '(filtered search)'}'.")
            else:
                for h in hits:
                    dt = parse_iso(str(h.get("timestamp") or ""))
                    when = f" ({_format_in_tz(dt, settings.timezone)})" if dt else ""
                    print(f"- [{h.get('platform')}] {h.get('chat_title')}{when} — {h.get('sender_name')}: {h.get('text')}")
        return 0

    if args.command == "focus-draft":
        chat_id = args.chat_id.strip()
        draft_text = args.text.strip()
        if not chat_id and args.chat.strip():
            if not settings.demo_mode:
                resolved = build_beeper_client(settings).resolve_chat_id(args.chat.strip())
                if resolved and resolved.get("chat_id"):
                    chat_id = str(resolved["chat_id"])
            if not chat_id:
                match = next(
                    (
                        c
                        for c in db.list_priority_chats()
                        if args.chat.strip().lower() in str(c.get("chat_title", "")).lower()
                    ),
                    None,
                )
                if match:
                    chat_id = str(match["chat_id"])
        if args.project_id is not None:
            proj = db.get_project(args.project_id)
            if not proj:
                print(f"[ERROR] Project #{args.project_id} not found.")
                return 1
            if not chat_id:
                best_chat = db.find_best_chat_for_project(proj)
                chat_id = best_chat["chat_id"] if best_chat else ""
            if not draft_text:
                draft_text = AIEngine(settings).draft_stale_checkin(proj)
        if not chat_id or not draft_text:
            print("[ERROR] Provide --chat-id / --chat (or --project-id with a known chat) and --text.")
            return 1
        if settings.demo_mode:
            out = {
                "ok": False,
                "mode": "demo",
                "chat_id": chat_id,
                "draft_text": draft_text,
                "detail": "Demo mode active: draft generated locally (switch to Live Beeper to pre-fill Beeper composer).",
            }
            print(json.dumps(out, indent=2) if args.as_json else out["detail"])
            return 0
        ok, detail = build_beeper_client(settings).focus_draft(
            chat_id=chat_id,
            draft_text=draft_text,
            message_id=args.message_id or None,
        )
        out = {"ok": ok, "chat_id": chat_id, "draft_text": draft_text, "detail": detail}
        print(json.dumps(out, indent=2) if args.as_json else f"[OneLook] {detail}")
        return 0 if ok else 1

    if args.command == "contact":
        if args.ct_cmd == "list":
            items = db.list_contacts()
            if args.as_json:
                print(json.dumps(items, indent=2))
            else:
                if not items:
                    print("No tracked contacts yet. Add one with: python -m app.cli contact add \"Name\" --tier 1")
                else:
                    tier_names = {1: "VIP", 2: "Important", 3: "Normal"}
                    for c in items:
                        h = f" ({c['handle']})" if c.get("handle") else ""
                        print(f"[#{c['id']}] [{tier_names.get(c['priority_tier'], 'Normal')}] {c['name']}{h} [{c['platform']}]")
            return 0
        if args.ct_cmd == "add":
            created = db.create_contact(
                name=args.name,
                handle=args.handle,
                platform=args.platform,
                priority_tier=args.tier,
                role_note=args.note,
            )
            print(json.dumps(created, indent=2))
            return 0
        if args.ct_cmd == "remove":
            ok = db.delete_contact(args.id)
            if not ok:
                print(f"[ERROR] Contact #{args.id} not found.")
                return 1
            print(f"[OK] Removed contact #{args.id}.")
            return 0
        if args.ct_cmd == "lookup":
            if settings.demo_mode:
                items = [
                    {"name": c["name"], "handle": c["handle"], "platform": c["platform"], "id": str(c["id"])}
                    for c in db.list_contacts()
                    if args.query.lower() in c["name"].lower() or args.query.lower() in c["handle"].lower()
                ]
            else:
                items = build_beeper_client(settings).search_contacts(
                    args.query, platform=args.platform, limit=args.limit
                )
            if args.as_json:
                print(json.dumps({"query": args.query, "contacts": items}, indent=2))
            else:
                if not items:
                    print(f"No Beeper contacts matched '{args.query}'.")
                else:
                    for c in items:
                        h = f" ({c['handle']})" if c.get("handle") else ""
                        print(f"- [{c['platform']}] {c['name']}{h}")
            return 0

    if args.command == "mute":
        target = args.chat.strip()
        existing = list(settings.ignored_chats or [])
        if target and not any(x.lower() == target.lower() for x in existing):
            existing.append(target)
            save_settings(settings.model_copy(update={"ignored_chats": existing}))
        is_id = target.startswith("!") and ":" in target
        removed = db.delete_chat_and_items(
            chat_id=target if is_id else "",
            chat_title="" if is_id else target,
        )
        print(f"[OK] Hidden '{target}' from OneLook briefings (removed {removed}).")
        return 0

    if args.command == "unmute":
        target = args.chat.strip().lower()
        updated = [x for x in (settings.ignored_chats or []) if x.strip().lower() != target]
        save_settings(settings.model_copy(update={"ignored_chats": updated}))
        print(f"[OK] Restored '{args.chat.strip()}' in OneLook.")
        return 0

    if args.command == "asset":
        if args.as_cmd == "download":
            if settings.demo_mode:
                print("[ERROR] Asset download requires Live Beeper mode.")
                return 1
            local_path = build_beeper_client(settings).download_asset(args.url)
            out = {"ok": bool(local_path), "url": args.url, "local_path": local_path}
            if args.as_json:
                print(json.dumps(out, indent=2))
            else:
                if local_path:
                    print(f"[OK] Downloaded attachment: {local_path}")
                else:
                    print(f"[ERROR] Failed to download attachment '{args.url}'.")
            return 0 if local_path else 1

    if args.command == "settings":
        if args.set_cmd == "show":
            data = settings.model_dump()
            if args.as_json:
                print(json.dumps(data, indent=2))
            else:
                print(f"Mode                     : {'demo' if settings.demo_mode else 'live'}")
                print(f"Timezone                 : {settings.timezone}")
                print(f"Ignore muted groups      : {settings.ignore_muted_groups}")
                print(f"Ignore read-only channels: {settings.ignore_readonly_channels}")
                print(f"Download Beeper media    : {settings.download_beeper_media}")
                print(f"Default stale days       : {settings.default_stale_days}")
                print(f"Ignored chats            : {settings.ignored_chats}")
            return 0
        if args.set_cmd == "set":
            patch: dict[str, Any] = {}
            if args.timezone is not None:
                patch["timezone"] = args.timezone.strip()
            if args.ignore_muted_groups is not None:
                patch["ignore_muted_groups"] = args.ignore_muted_groups == "true"
            if args.ignore_readonly_channels is not None:
                patch["ignore_readonly_channels"] = args.ignore_readonly_channels == "true"
            if args.download_beeper_media is not None:
                patch["download_beeper_media"] = args.download_beeper_media == "true"
            if args.default_stale_days is not None:
                patch["default_stale_days"] = max(1, min(60, args.default_stale_days))
            if args.demo_mode is not None:
                patch["demo_mode"] = args.demo_mode == "true"
            updated = settings.model_copy(update=patch)
            save_settings(updated)
            print(json.dumps(updated.model_dump(), indent=2))
            return 0

    if args.command == "followup":
        if args.fu_cmd == "list":
            items = db.list_follow_ups(include_done=args.include_done)
            if args.as_json:
                print(json.dumps(items, indent=2))
            else:
                for item in items:
                    st = "DONE" if item["status"] == "done" else item.get("commitment_type", "i_owe").upper()
                    print(f"[#{item['id']}] ({st}) {item['title']} — {item['priority_reason']}")
            return 0
        if args.fu_cmd == "add":
            created = db.create_follow_up(
                title=args.title,
                commitment_type=args.type,
                urgency=args.urgency,
                project_id=args.project_id,
                source_platform="manual",
            )
            print(json.dumps(created, indent=2))
            return 0
        if args.fu_cmd == "done":
            upd = db.patch_follow_up(args.id, status="done", resolution_note=args.note or None)
            if not upd:
                print(f"[ERROR] Follow-up #{args.id} not found.")
                return 1
            print(f"[OK] Marked follow-up #{args.id} done: {upd['title']}")
            return 0
        if args.fu_cmd == "reopen":
            upd = db.patch_follow_up(args.id, status="open")
            if not upd:
                print(f"[ERROR] Follow-up #{args.id} not found.")
                return 1
            print(f"[OK] Reopened follow-up #{args.id}: {upd['title']}")
            return 0

    if args.command == "project":
        if args.proj_cmd == "list":
            items = db.list_projects()
            if args.as_json:
                print(json.dumps(items, indent=2))
            else:
                for p in items:
                    flag = "STALE" if p.get("is_stale") else f"{p['days_silent']}d quiet"
                    print(f"[#{p['id']}] {p['name']} ({flag}): {p['latest_summary']}")
            return 0
        if args.proj_cmd == "add":
            kw = [x.strip() for x in args.keywords.split(",") if x.strip()]
            lc = [x.strip() for x in args.chats.split(",") if x.strip()]
            created = db.create_project(
                name=args.name,
                keywords=kw or None,
                linked_chats=lc or None,
                stale_days_threshold=max(1, min(60, args.stale_days)),
                latest_summary=args.summary,
            )
            print(json.dumps(created, indent=2))
            return 0
        if args.proj_cmd == "update":
            upd = db.log_project_update(args.id, summary=args.summary, actor_name=args.actor)
            if not upd:
                print(f"[ERROR] Project #{args.id} not found.")
                return 1
            print(f"[OK] Updated {upd['name']}: {upd['latest_summary']}")
            return 0
        if args.proj_cmd == "snooze":
            upd = db.snooze_project(args.id, hours=args.hours)
            if not upd:
                print(f"[ERROR] Project #{args.id} not found.")
                return 1
            print(f"[OK] Snoozed {upd['name']} for {args.hours}h.")
            return 0

    if args.command == "calendar":
        cal = CalendarService(db, data_dir=get_data_dir())
        if args.cal_cmd == "list":
            events = cal.list_events(force_sync=args.refresh)
            if args.as_json:
                print(json.dumps(events, indent=2))
            else:
                for ev in events:
                    dt = parse_iso(ev["start_at"])
                    when = _format_in_tz(dt, settings.timezone) if dt else ev["start_at"]
                    print(f"[#{ev['id']}] {when}: {ev['title']}")
            return 0
        if args.cal_cmd == "add":
            ev = cal.create_event(
                title=args.title,
                start_at=args.start,
                end_at=args.end,
                location=args.location,
                notes=args.notes,
            )
            print(json.dumps(ev, indent=2))
            return 0
        if args.cal_cmd == "remove":
            rm = cal.delete_event(args.id)
            if not rm:
                print(f"[ERROR] Calendar event #{args.id} not found.")
                return 1
            print(f"[OK] Removed calendar event #{args.id}: {rm['title']}")
            return 0

    if args.command == "reset-live":
        db.clear_all_data()
        updated = settings.model_copy(update={"demo_mode": False})
        save_settings(updated)
        print("[OK] Cleared demo data and switched settings to Live Beeper mode (demo_mode=False).")
        return 0

    if args.command == "doctor":
        diag = run_doctor(db)
        if args.as_json:
            print(json.dumps(diag, indent=2))
        else:
            print(f"OneLook Doctor ({diag['os']}, Python {diag['python']})")
            print(f"  Data dir       : {diag['data_dir']}")
            print(f"  Mode           : {diag['mode']} (Timezone: {diag['timezone']})")
            print(f"  AI engine      : {diag['ai_engine']} — {diag['ai_status']['note']}")
            print(f"  SQLite         : journal={diag['sqlite']['journal_mode']} fts5={diag['sqlite']['fts5_enabled']} archived={diag['sqlite']['archived_messages']}")
            print(f"  Beeper API     : {diag['beeper']['detail']} (MCP: {diag['beeper']['mcp_url']})")
            tok = diag["beeper"].get("token") or {}
            if tok.get("available"):
                safety = "draft-only enforced (read)" if tok.get("draft_only_enforced") else f"elevated ({tok.get('scope')})"
                exp_note = (
                    f", expires in {tok['days_remaining']}d ({tok['expires_at']})"
                    if tok.get("days_remaining") is not None
                    else ", no expiry"
                )
                warn = " [WARNING: expiring soon!]" if tok.get("expiring_soon") else ""
                print(f"  Beeper Token   : {safety}{exp_note}{warn}")
            print(f"  Telegram MTProto: {diag['telegram_mtproto']['label']}")
            print(f"  Calendar       : {diag['calendar']['label']}")
            print(f"  Scheduled sync : {diag['scheduled_sync_enabled']} {diag['scheduled_sync_times']}")
            print(f"  DB counts      : {diag['counts']}")
            for slug, info in diag["vault"].items():
                st = f"OK (len={info['length']})" if info["configured"] else "MISSING"
                print(f"  Vault [{slug}]: {st}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
