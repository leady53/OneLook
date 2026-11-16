from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any

import uvicorn

from app.config import SECRET_ENV_MAP, check_app_secret, get_data_dir, load_settings
from app.db import Database
from app.integrations.ai_engine import AIEngine
from app.integrations.beeper import build_beeper_client
from app.integrations.gcal import CalendarService
from app.services.consolidator import ConsolidatorService


def run_doctor(db: Database) -> dict[str, Any]:
    """Collect OS, vault, Beeper, AI engine, and Calendar diagnostics without leaking secrets."""
    settings = load_settings()
    cal = CalendarService(db, data_dir=get_data_dir())
    ai = AIEngine(settings)
    beeper_ok, beeper_detail = build_beeper_client(settings).health_check()

    vault_status = {}
    for slug in SECRET_ENV_MAP:
        ok, length = check_app_secret(slug)
        vault_status[slug] = {"configured": ok, "length": length}

    return {
        "os": platform.system(),
        "python": sys.version.split()[0],
        "data_dir": str(get_data_dir()),
        "mode": "demo" if settings.demo_mode else "live",
        "scheduled_sync_enabled": settings.scheduled_sync_enabled,
        "scheduled_sync_times": settings.scheduled_sync_times,
        "beeper": {"connected": beeper_ok, "detail": beeper_detail},
        "calendar": cal.status(),
        "ai_engine": ai.active_engine_name(),
        "vault": vault_status,
        "counts": {
            "contacts": len(db.list_contacts()),
            "projects": len(db.list_projects()),
            "open_follow_ups": len(db.list_follow_ups(include_done=False)),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Unified OneLook CLI for macOS and Windows (one-pass, WebApp, 24/7 service, Antigravity skill).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cons = sub.add_parser("consolidate", help="Run a single consolidation pass and exit")
    p_cons.add_argument("--push-telegram", action="store_true")
    p_cons.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("fetch-delta", help="Fetch unseen delta messages as JSON without committing cursors")

    p_apply = sub.add_parser("apply-triage", help="Apply structured triage JSON and commit cursors")
    p_apply.add_argument("--file", default="", help="Path to JSON payload (reads stdin if omitted)")
    p_apply.add_argument("--push-telegram", action="store_true")

    p_serve = sub.add_parser("serve", help="Start the OneLook WebApp server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--sync-on-start", action="store_true")
    p_serve.add_argument("--scheduled-sync", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check connector health and vault status")
    p_doc.add_argument("--json", action="store_true", dest="as_json")

    p_sec = sub.add_parser("secrets", help="Manage OS vault secrets (delegates to app.cli_secrets)")
    p_sec.add_argument("rest", nargs=argparse.REMAINDER)

    p_mig = sub.add_parser("migrate", help="Export/import state bundle (delegates to scripts.migrate_bundle)")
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
        uvicorn.run("app.main:app", host=args.host, port=args.port, reload=False)
        return 0

    db = Database()
    db.seed_demo_data_if_empty()
    consolidator = ConsolidatorService(db)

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
        payload = json.loads(raw)
        res = consolidator.apply_extracted_triage(
            extracted={
                "follow_ups": payload.get("follow_ups", []),
                "timeline_events": payload.get("timeline_events", []),
                "chat_reply_flags": payload.get("chat_reply_flags", {}),
            },
            chat_snapshots=payload.get("chat_snapshots", []),
            pending_cursors=payload.get("pending_cursors", {}),
            mode=str(payload.get("mode") or "live"),
            messages_count=int(payload.get("messages_count") or len(payload.get("pending_cursors", {}))),
            engine_used=str(payload.get("engine_used") or "antigravity-skill"),
            push_telegram=args.push_telegram,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "doctor":
        diag = run_doctor(db)
        if args.as_json:
            print(json.dumps(diag, indent=2))
        else:
            print(f"OneLook Doctor ({diag['os']}, Python {diag['python']})")
            print(f"  Data dir       : {diag['data_dir']}")
            print(f"  Mode           : {diag['mode']} (AI engine: {diag['ai_engine']})")
            print(f"  Beeper API     : {diag['beeper']['detail']}")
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
