from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class ContactCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    handle: str = ""
    platform: Literal["whatsapp", "telegram", "both"] = "whatsapp"
    priority_tier: int = Field(default=2, ge=1, le=3)
    role_note: str = ""


class ContactUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    handle: Optional[str] = None
    platform: Optional[Literal["whatsapp", "telegram", "both"]] = None
    priority_tier: Optional[int] = Field(default=None, ge=1, le=3)
    role_note: Optional[str] = None


class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=140)
    owner_contact_id: Optional[int] = None
    keywords: list[str] = Field(default_factory=list)
    linked_chats: list[str] = Field(default_factory=list)
    stale_days_threshold: int = Field(default=3, ge=1, le=60)
    latest_summary: str = ""


class ProjectUpdateLog(BaseModel):
    summary: str = Field(..., min_length=1, max_length=1000)
    actor_name: str = "Manual update"
    source_platform: str = "manual"
    occurred_at: Optional[str] = None


class FollowUpCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=280)
    context_snippet: str = ""
    source_platform: str = "manual"
    chat_title: str = ""
    contact_id: Optional[int] = None
    project_id: Optional[int] = None
    urgency: int = Field(default=2, ge=1, le=3)
    due_hint: str = ""


class FollowUpPatch(BaseModel):
    status: Optional[Literal["open", "done"]] = None
    urgency: Optional[int] = Field(default=None, ge=1, le=3)
    title: Optional[str] = None


class CalendarEventCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    start_at: str = Field(..., min_length=10)
    end_at: str = Field(..., min_length=10)
    location: str = ""
    notes: str = ""
    project_id: Optional[int] = None


class CalendarEventUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    start_at: Optional[str] = None
    end_at: Optional[str] = None
    location: Optional[str] = None
    notes: Optional[str] = None
    project_id: Optional[int] = None


class ChatTurnRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    history: list[dict[str, str]] = Field(default_factory=list)


class SettingsPatch(BaseModel):
    beeper_base_url: Optional[str] = None
    demo_mode: Optional[bool] = None
    scheduled_sync_enabled: Optional[bool] = None
    scheduled_sync_times: Optional[list[str]] = None
    telegram_chat_id: Optional[str] = None
    ai_model_preference: Optional[str] = None
    ignore_muted_groups: Optional[bool] = None
    default_stale_days: Optional[int] = Field(default=None, ge=1, le=60)
    timezone: Optional[str] = None


class TriageApplyPayload(BaseModel):
    follow_ups: list[dict] = Field(default_factory=list)
    timeline_events: list[dict] = Field(default_factory=list)
    chat_snapshots: list[dict] = Field(default_factory=list)
    chat_reply_flags: dict[str, bool] = Field(default_factory=dict)
    pending_cursors: dict[str, str] = Field(default_factory=dict)
    mode: str = "live"
    messages_scanned: int = 0
    engine_used: str = "antigravity-skill"
