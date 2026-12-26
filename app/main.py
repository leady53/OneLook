from __future__ import annotations

import argparse
import os
import platform
from contextlib import asynccontextmanager
from datetime import timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.cli import _set_windows_keep_awake, run_doctor
from app.config import get_data_dir, load_settings, save_settings
from app.db import Database
from app.integrations.ai_engine import AIEngine
from app.integrations.beeper import build_beeper_client
from app.integrations.gcal import CalendarService
from app.models import (
    CalendarEventCreate,
    CalendarEventUpdate,
    ChatTurnRequest,
    ContactCreate,
    ContactUpdate,
    FocusDraftRequest,
    FollowUpCreate,
    FollowUpPatch,
    MuteChatRequest,
    ProjectCreate,
    ProjectUpdate,
    ProjectUpdateLog,
    SettingsPatch,
)
from app.services.chat_assistant import ChatAssistantService
from app.services.consolidator import ConsolidatorService

STATIC_DIR = Path(__file__).resolve().parent / "static"
_DEFAULT_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}


def _extract_hostname(raw_host: str) -> str:
    host = (raw_host or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end != -1 else host
    return host.split(":", 1)[0]


def _is_host_allowed(hostname: str, extra_hosts: list[str]) -> bool:
    if not hostname:
        return False
    if hostname in _DEFAULT_ALLOWED_HOSTS:
        return True
    if hostname.endswith(".ts.net"):
        return True
    normalized_extras = {_extract_hostname(h) for h in extra_hosts if h and h.strip()}
    return hostname in normalized_extras


def _get_tz(tz_name: str) -> timezone | ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return timezone.utc


class SchedulerController:
    """Manages APScheduler cron jobs with explicit timezone and generous sleep/wake misfire grace."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.scheduler = BackgroundScheduler(
            job_defaults={
                "coalesce": True,
                "max_instances": 1,
                "misfire_grace_time": 900,
            }
        )
        self.enabled = False
        self.timezone_name = "Asia/Singapore"

    def configure(self, enabled: bool, times: list[str], tz_name: str = "Asia/Singapore") -> None:
        self.enabled = bool(enabled)
        self.timezone_name = tz_name
        tz = _get_tz(tz_name)
        if not self.enabled:
            if self.scheduler.running:
                self.scheduler.remove_all_jobs()
            return

        if not self.scheduler.running:
            self.scheduler.start()
        self.scheduler.remove_all_jobs()
        for idx, hhmm in enumerate(times):
            try:
                hour_str, min_str = hhmm.strip().split(":", 1)
                hour = int(hour_str)
                minute = int(min_str)
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    continue
                self.scheduler.add_job(
                    lambda: ConsolidatorService(self.db).run_pass(push_telegram=True),
                    "cron",
                    id=f"onelook_sync_{idx}",
                    hour=hour,
                    minute=minute,
                    timezone=tz,
                    coalesce=True,
                    max_instances=1,
                    misfire_grace_time=900,
                )
            except Exception:
                continue

    def is_active(self) -> bool:
        return bool(self.enabled and self.scheduler.running and len(self.scheduler.get_jobs()) > 0)

    def active_jobs(self) -> list[dict[str, str]]:
        if not self.scheduler.running:
            return []
        jobs = []
        for job in self.scheduler.get_jobs():
            next_run = getattr(job, "next_run_time", None)
            jobs.append(
                {
                    "id": job.id,
                    "next_run": next_run.isoformat() if next_run else "",
                }
            )
        return jobs

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)


def _build_system_status(
    db: Database,
    cal: CalendarService,
    scheduler_ctrl: Optional[SchedulerController] = None,
) -> dict[str, Any]:
    settings = load_settings()
    ai = AIEngine(settings)
    if settings.demo_mode:
        beeper_state = {"connected": False, "label": "Demo Inbox Feed (toggle in Settings)"}
    else:
        ok, detail = build_beeper_client(settings).health_check()
        beeper_state = {"connected": ok, "label": detail}

    ai_status = ai.status()
    return {
        "mode": "demo" if settings.demo_mode else "live",
        "host_os": platform.system(),
        "timezone": settings.timezone,
        "beeper": beeper_state,
        "calendar": cal.status(),
        "ai_engine": ai_status["engine"],
        "ai_status": ai_status,
        "ai_plan_note": "Subscription-only via Antigravity Remote / `agy` CLI (0 API key billing)",
        "scheduled_sync_enabled": settings.scheduled_sync_enabled,
        "scheduled_sync_times": settings.scheduled_sync_times,
        "scheduler_active": scheduler_ctrl.is_active() if scheduler_ctrl else False,
        "scheduler_jobs": scheduler_ctrl.active_jobs() if scheduler_ctrl else [],
        "last_sync": db.get_last_sync_run(),
    }


def _build_dashboard_payload(
    db: Database,
    cal: CalendarService,
    scheduler_ctrl: Optional[SchedulerController] = None,
) -> dict[str, Any]:
    projects = db.list_projects()
    stale_projects = [p for p in projects if p.get("is_stale")]
    settings = load_settings()
    return {
        "system_status": _build_system_status(db, cal, scheduler_ctrl),
        "stale_projects": stale_projects,
        "projects": projects,
        "follow_ups": db.list_follow_ups(include_done=True),
        "priority_chats": db.list_priority_chats(),
        "timeline": db.list_timeline(limit=50),
        "calendar_events": cal.list_events(force_sync=False),
        "contacts": db.list_contacts(),
        "settings": settings.model_dump(),
    }


def create_app(
    db_path: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    sync_on_start: bool = False,
    scheduled_sync: bool = False,
) -> FastAPI:
    """Create and configure the hardened OneLook FastAPI application."""
    db = Database(db_path=db_path)
    resolved_data_dir = Path(data_dir) if data_dir else get_data_dir()
    cal = CalendarService(db, data_dir=resolved_data_dir)
    scheduler_ctrl = SchedulerController(db)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        db.seed_demo_data_if_empty()
        if sync_on_start or os.getenv("ONELOOK_SYNC_ON_START") == "1":
            ConsolidatorService(db).run_pass(push_telegram=True)

        settings = load_settings()
        sched_enabled = (
            scheduled_sync
            or settings.scheduled_sync_enabled
            or os.getenv("ONELOOK_SCHEDULED_SYNC") == "1"
        )
        scheduler_ctrl.configure(
            sched_enabled,
            settings.scheduled_sync_times,
            tz_name=settings.timezone,
        )

        try:
            yield
        finally:
            scheduler_ctrl.shutdown()

    app = FastAPI(title="OneLook Personal AI Assistant", lifespan=lifespan)
    app.state.db = db
    app.state.cal = cal
    app.state.scheduler_ctrl = scheduler_ctrl
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def local_and_tailscale_security_middleware(request: Request, call_next):
        """
        Defense-in-depth for localhost + Tailscale Serve:
          1. Rejects DNS rebinding via strict Host validation.
          2. Enforces optional `Tailscale-User-Login` allowlist when proxied by Tailscale Serve.
          3. Blocks cross-site CSRF writes (`Sec-Fetch-Site: cross-site` or mismatched `Origin`).
        """
        settings = load_settings()
        req_host = _extract_hostname(request.headers.get("host", ""))
        if not _is_host_allowed(req_host, settings.allowed_hosts):
            return JSONResponse(status_code=403, content={"detail": "Blocked untrusted Host header."})

        ts_user = (request.headers.get("tailscale-user-login") or "").strip().lower()
        if ts_user and settings.allowed_tailscale_users:
            allowed_users = {u.strip().lower() for u in settings.allowed_tailscale_users if u.strip()}
            if allowed_users and ts_user not in allowed_users:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Tailscale user is not authorized for this OneLook instance."},
                )

        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/"):
            sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if sec_fetch == "cross-site":
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Blocked cross-site state-changing request."},
                )
            origin = (request.headers.get("origin") or "").strip()
            if origin:
                origin_host = _extract_hostname(urlparse(origin).netloc)
                if origin_host and origin_host != req_host:
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Blocked request with mismatched Origin header."},
                    )

        return await call_next(request)

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/manifest.webmanifest")
    def manifest() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
        )

    @app.get("/icon.svg")
    def icon_svg() -> FileResponse:
        return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")

    @app.get("/sw.js")
    def service_worker() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/api/dashboard")
    def get_dashboard() -> dict[str, Any]:
        return _build_dashboard_payload(db, cal, scheduler_ctrl)

    @app.get("/api/doctor")
    def api_doctor() -> dict[str, Any]:
        diag = run_doctor(db)
        diag["scheduler_active"] = scheduler_ctrl.is_active()
        diag["scheduler_jobs"] = scheduler_ctrl.active_jobs()
        return diag

    @app.get("/api/search")
    def api_search(
        q: str = Query(..., min_length=1, max_length=200),
        limit: int = Query(default=10, ge=1, le=30),
    ) -> dict[str, Any]:
        settings = load_settings()
        chat_title_by_id = {c["chat_id"]: c["chat_title"] for c in db.list_priority_chats()}
        hits: list[dict[str, Any]] = []
        if not settings.demo_mode:
            for h in build_beeper_client(settings).search_messages(q, limit=limit):
                raw_ct = str(h.get("chat_title") or "")
                if raw_ct in chat_title_by_id:
                    h["chat_title"] = chat_title_by_id[raw_ct]
                elif raw_ct.endswith(":beeper.local"):
                    h["chat_title"] = str(h.get("sender_name") or "Chat")
                hits.append(h)
        local_hits = db.search_local_messages(q, limit=limit)
        seen = {(h.get("chat_title"), str(h.get("text", ""))[:80]) for h in hits}
        for lh in local_hits:
            k = (lh.get("chat_title"), str(lh.get("text", ""))[:80])
            if k not in seen:
                seen.add(k)
                hits.append(lh)
        return {"query": q, "hits": hits[:limit]}

    @app.post("/api/consolidate")
    def run_consolidation(push_telegram: bool = Query(default=False)) -> dict[str, Any]:
        result = ConsolidatorService(db).run_pass(push_telegram=push_telegram)
        return {
            "result": result,
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.post("/api/follow-ups")
    def create_follow_up(body: FollowUpCreate) -> dict[str, Any]:
        created = db.create_follow_up(
            title=body.title,
            context_snippet=body.context_snippet,
            source_platform=body.source_platform,
            chat_title=body.chat_title,
            contact_id=body.contact_id,
            project_id=body.project_id,
            urgency=body.urgency,
            due_hint=body.due_hint,
            commitment_type=body.commitment_type,
        )
        return {"follow_up": created}

    @app.patch("/api/follow-ups/{followup_id}")
    def patch_follow_up(followup_id: int, body: FollowUpPatch) -> dict[str, Any]:
        updated = db.patch_follow_up(
            followup_id,
            status=body.status,
            urgency=body.urgency,
            title=body.title,
            commitment_type=body.commitment_type,
            resolution_note=body.resolution_note,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Follow-up not found")
        return {"follow_up": updated}

    @app.delete("/api/follow-ups/{followup_id}")
    def delete_follow_up(followup_id: int) -> dict[str, Any]:
        if not db.delete_follow_up(followup_id):
            raise HTTPException(status_code=404, detail="Follow-up not found")
        return {"deleted": True}

    @app.post("/api/contacts")
    def create_contact(body: ContactCreate) -> dict[str, Any]:
        contact = db.create_contact(
            name=body.name,
            handle=body.handle,
            platform=body.platform,
            priority_tier=body.priority_tier,
            role_note=body.role_note,
        )
        return {
            "contact": contact,
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.patch("/api/contacts/{contact_id}")
    def patch_contact(contact_id: int, body: ContactUpdate) -> dict[str, Any]:
        updated = db.update_contact(contact_id, **body.model_dump(exclude_none=True))
        if not updated:
            raise HTTPException(status_code=404, detail="Contact not found")
        return {
            "contact": updated,
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.delete("/api/contacts/{contact_id}")
    def delete_contact(contact_id: int) -> dict[str, Any]:
        if not db.delete_contact(contact_id):
            raise HTTPException(status_code=404, detail="Contact not found")
        return {
            "deleted": True,
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.post("/api/projects")
    def create_project(body: ProjectCreate) -> dict[str, Any]:
        proj = db.create_project(
            name=body.name,
            owner_contact_id=body.owner_contact_id,
            keywords=body.keywords,
            linked_chats=body.linked_chats,
            stale_days_threshold=body.stale_days_threshold,
            latest_summary=body.latest_summary,
        )
        return {"project": proj}

    @app.patch("/api/projects/{project_id}")
    def patch_project(project_id: int, body: ProjectUpdate) -> dict[str, Any]:
        updated = db.update_project(project_id, **body.model_dump(exclude_unset=True))
        if not updated:
            raise HTTPException(status_code=404, detail="Project not found")
        return {
            "project": updated,
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.delete("/api/projects/{project_id}")
    def delete_project(project_id: int) -> dict[str, Any]:
        if not db.delete_project(project_id):
            raise HTTPException(status_code=404, detail="Project not found")
        return {
            "deleted": True,
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.post("/api/projects/{project_id}/update")
    def log_project_update(project_id: int, body: ProjectUpdateLog) -> dict[str, Any]:
        proj = db.log_project_update(
            project_id=project_id,
            summary=body.summary,
            actor_name=body.actor_name,
            source_platform=body.source_platform,
            occurred_at=body.occurred_at,
        )
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found")
        return {"project": proj, "timeline": db.list_timeline(limit=50)}

    @app.post("/api/projects/{project_id}/draft-checkin")
    def draft_project_checkin(project_id: int) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found")
        ai = AIEngine(load_settings())
        draft = ai.draft_stale_checkin(proj)
        best_chat = db.find_best_chat_for_project(proj)
        return {
            "project": proj,
            "draft": draft,
            "suggested_chat_id": best_chat["chat_id"] if best_chat else None,
            "suggested_chat_title": best_chat["chat_title"] if best_chat else None,
        }

    @app.post("/api/chats/mute")
    def mute_chat(body: MuteChatRequest) -> dict[str, Any]:
        """Hide/mute a noisy channel, bot, or group permanently in OneLook."""
        key = (body.chat_title or body.chat_id or "").strip()
        if not key:
            raise HTTPException(status_code=400, detail="Provide chat_id or chat_title to mute.")
        current = load_settings()
        existing = list(current.ignored_chats or [])
        lower_set = {x.strip().lower() for x in existing}
        for candidate in (body.chat_title.strip(), body.chat_id.strip()):
            if candidate and candidate.lower() not in lower_set:
                existing.append(candidate)
                lower_set.add(candidate.lower())
        updated = current.model_copy(update={"ignored_chats": existing})
        save_settings(updated)
        removed = db.delete_chat_and_items(chat_id=body.chat_id, chat_title=body.chat_title)
        return {
            "ok": True,
            "muted": key,
            "removed": removed,
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.post("/api/chats/unmute")
    def unmute_chat(body: MuteChatRequest) -> dict[str, Any]:
        """Restore a previously hidden/muted chat in OneLook."""
        targets = {x.strip().lower() for x in (body.chat_id, body.chat_title) if x and x.strip()}
        current = load_settings()
        kept = [x for x in (current.ignored_chats or []) if x.strip().lower() not in targets]
        updated = current.model_copy(update={"ignored_chats": kept})
        save_settings(updated)
        return {
            "ok": True,
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.post("/api/beeper/focus-draft")
    def focus_beeper_chat(body: FocusDraftRequest) -> dict[str, Any]:
        """Open a chat (and optionally pre-fill draftText) inside Beeper Desktop (strictly draft-only)."""
        settings = load_settings()
        chat_id = (body.chat_id or "").strip()
        if not chat_id:
            raise HTTPException(status_code=400, detail="chat_id is required.")
        if settings.demo_mode:
            return {
                "ok": False,
                "mode": "demo",
                "detail": "Demo mode active — switch to Live Beeper to open chats in Beeper Desktop.",
            }
        ok, detail = build_beeper_client(settings).focus_draft(
            chat_id=chat_id,
            draft_text=body.draft_text,
            message_id=body.message_id,
            attachment_path=body.attachment_path,
        )
        return {"ok": ok, "chat_id": chat_id, "detail": detail}

    @app.post("/api/projects/{project_id}/focus-draft")
    def focus_project_draft(project_id: int, body: FocusDraftRequest) -> dict[str, Any]:
        """Pre-fill a check-in draft inside Beeper Desktop composer (strictly draft-only)."""
        proj = db.get_project(project_id)
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found")
        settings = load_settings()
        chat_id = (body.chat_id or "").strip()
        if not chat_id:
            best_chat = db.find_best_chat_for_project(proj)
            chat_id = best_chat["chat_id"] if best_chat else ""
        if not chat_id:
            raise HTTPException(
                status_code=400,
                detail="No linked Beeper chat found for this project yet. Copy the draft manually or link a chat.",
            )
        if settings.demo_mode:
            return {
                "ok": False,
                "mode": "demo",
                "chat_id": chat_id,
                "detail": "Demo mode active — switch to Live Beeper to pre-fill the Beeper Desktop composer.",
            }
        ok, detail = build_beeper_client(settings).focus_draft(
            chat_id=chat_id,
            draft_text=body.draft_text,
            message_id=body.message_id,
            attachment_path=body.attachment_path,
        )
        return {"ok": ok, "chat_id": chat_id, "detail": detail}

    @app.post("/api/projects/{project_id}/snooze")
    def snooze_project(project_id: int, hours: int = Query(default=24, ge=1, le=168)) -> dict[str, Any]:
        proj = db.snooze_project(project_id, hours=hours)
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found")
        return {"project": proj}

    @app.get("/api/timeline")
    def get_timeline(
        project_id: Optional[int] = Query(default=None),
        source_platform: Optional[str] = Query(default=None),
    ) -> dict[str, Any]:
        return {"timeline": db.list_timeline(project_id=project_id, source_platform=source_platform)}

    @app.get("/api/calendar")
    def list_calendar(refresh: bool = Query(default=False)) -> dict[str, Any]:
        return {
            "calendar_events": cal.list_events(force_sync=refresh),
            "status": cal.status(),
        }

    @app.post("/api/calendar")
    def create_calendar_event(body: CalendarEventCreate) -> dict[str, Any]:
        ev = cal.create_event(
            title=body.title,
            start_at=body.start_at,
            end_at=body.end_at,
            location=body.location,
            notes=body.notes,
            project_id=body.project_id,
            is_all_day=body.is_all_day,
        )
        return {"event": ev}

    @app.put("/api/calendar/{event_id}")
    def update_calendar_event(event_id: int, body: CalendarEventUpdate) -> dict[str, Any]:
        ev = cal.update_event(event_id, **body.model_dump(exclude_none=True))
        if not ev:
            raise HTTPException(status_code=404, detail="Calendar event not found")
        return {"event": ev}

    @app.delete("/api/calendar/{event_id}")
    def delete_calendar_event(event_id: int) -> dict[str, Any]:
        removed = cal.delete_event(event_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Calendar event not found")
        return {"deleted": True, "event": removed}

    @app.post("/api/chat")
    def chat_turn(body: ChatTurnRequest) -> dict[str, Any]:
        assistant = ChatAssistantService(db, cal)
        res = assistant.handle_message(body.message, body.history)
        payload: dict[str, Any] = {
            "reply": res["reply"],
            "executed_action": res["executed_action"],
            "mutated": res["mutated"],
        }
        if res["mutated"]:
            payload["calendar_events"] = cal.list_events(force_sync=False)
            payload["follow_ups"] = db.list_follow_ups(include_done=True)
        return payload

    @app.post("/api/reset-live")
    def reset_live() -> dict[str, Any]:
        """Clear seeded demo data and switch runtime cleanly to Live Beeper mode."""
        db.clear_all_data()
        current = load_settings()
        updated = current.model_copy(update={"demo_mode": False})
        save_settings(updated)
        return {
            "ok": True,
            "detail": "Cleared demo data and switched to Live Beeper mode.",
            "dashboard": _build_dashboard_payload(db, cal, scheduler_ctrl),
        }

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        return {"settings": load_settings().model_dump()}

    @app.put("/api/settings")
    def update_settings(body: SettingsPatch) -> dict[str, Any]:
        current = load_settings()
        updated = current.model_copy(update=body.model_dump(exclude_none=True))
        save_settings(updated)
        scheduler_ctrl.configure(
            updated.scheduled_sync_enabled,
            updated.scheduled_sync_times,
            tz_name=updated.timezone,
        )
        return {
            "settings": updated.model_dump(),
            "system_status": _build_system_status(db, cal, scheduler_ctrl),
        }

    return app


class _LazyASGIApp:
    """Defer default app/DB initialization until ASGI startup so module imports stay side-effect free."""

    def __init__(self) -> None:
        self._inner: Optional[FastAPI] = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if self._inner is None:
            self._inner = create_app()
        await self._inner(scope, receive, send)


app = _LazyASGIApp()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run OneLook Personal AI Assistant server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--sync-on-start", action="store_true")
    parser.add_argument("--scheduled-sync", action="store_true")
    args = parser.parse_args()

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


if __name__ == "__main__":
    main()
