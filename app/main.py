from __future__ import annotations

import argparse
import os
import platform
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.cli import run_doctor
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
    FollowUpCreate,
    FollowUpPatch,
    ProjectCreate,
    ProjectUpdateLog,
    SettingsPatch,
)
from app.services.chat_assistant import ChatAssistantService
from app.services.consolidator import ConsolidatorService

STATIC_DIR = Path(__file__).resolve().parent / "static"


class SchedulerController:
    """Manages APScheduler cron jobs dynamically so 24/7 mode toggles live."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.scheduler = BackgroundScheduler()
        self.enabled = False

    def configure(self, enabled: bool, times: list[str]) -> None:
        self.enabled = bool(enabled)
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

    return {
        "mode": "demo" if settings.demo_mode else "live",
        "host_os": platform.system(),
        "beeper": beeper_state,
        "calendar": cal.status(),
        "ai_engine": ai.active_engine_name(),
        "ai_plan_note": "Gemini Flash batching (AI Plus quota-safe)",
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
        "calendar_events": cal.list_events(),
        "contacts": db.list_contacts(),
        "settings": settings.model_dump(),
    }


def create_app(
    db_path: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    sync_on_start: bool = False,
    scheduled_sync: bool = False,
) -> FastAPI:
    """Create and configure the OneLook FastAPI application."""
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
        scheduler_ctrl.configure(sched_enabled, settings.scheduled_sync_times)

        try:
            yield
        finally:
            scheduler_ctrl.shutdown()

    app = FastAPI(title="OneLook Personal AI Assistant", lifespan=lifespan)
    app.state.db = db
    app.state.cal = cal
    app.state.scheduler_ctrl = scheduler_ctrl
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/manifest.webmanifest")
    def manifest() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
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
        )
        return {"follow_up": created}

    @app.patch("/api/follow-ups/{followup_id}")
    def patch_follow_up(followup_id: int, body: FollowUpPatch) -> dict[str, Any]:
        updated = db.patch_follow_up(
            followup_id,
            status=body.status,
            urgency=body.urgency,
            title=body.title,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Follow-up not found")
        return {"follow_up": updated}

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
        return {"project": proj, "draft": draft}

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
    def list_calendar() -> dict[str, Any]:
        return {"calendar_events": cal.list_events(), "status": cal.status()}

    @app.post("/api/calendar")
    def create_calendar_event(body: CalendarEventCreate) -> dict[str, Any]:
        ev = cal.create_event(
            title=body.title,
            start_at=body.start_at,
            end_at=body.end_at,
            location=body.location,
            notes=body.notes,
            project_id=body.project_id,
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
            payload["calendar_events"] = cal.list_events()
            payload["follow_ups"] = db.list_follow_ups(include_done=True)
        return payload

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        return {"settings": load_settings().model_dump()}

    @app.put("/api/settings")
    def update_settings(body: SettingsPatch) -> dict[str, Any]:
        current = load_settings()
        updated = current.model_copy(update=body.model_dump(exclude_none=True))
        save_settings(updated)
        scheduler_ctrl.configure(updated.scheduled_sync_enabled, updated.scheduled_sync_times)
        return {
            "settings": updated.model_dump(),
            "system_status": _build_system_status(db, cal, scheduler_ctrl),
        }

    return app


app = create_app()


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

    uvicorn.run("app.main:app", host=args.host, port=args.port, reload=False)


if __name__ == "__main__":
    main()
