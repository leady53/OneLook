from __future__ import annotations

from typing import Any, Literal, Optional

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


class ProjectUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=140)
    owner_contact_id: Optional[int] = None
    keywords: Optional[list[str]] = None
    linked_chats: Optional[list[str]] = None
    stale_days_threshold: Optional[int] = Field(default=None, ge=1, le=60)
    latest_summary: Optional[str] = None
    status: Optional[Literal["active", "archived"]] = None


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
    commitment_type: Literal["i_owe", "waiting_on", "note"] = "i_owe"


class FollowUpPatch(BaseModel):
    status: Optional[Literal["open", "done"]] = None
    urgency: Optional[int] = Field(default=None, ge=1, le=3)
    title: Optional[str] = Field(default=None, min_length=1, max_length=280)
    commitment_type: Optional[Literal["i_owe", "waiting_on", "note"]] = None
    resolution_note: Optional[str] = None


class CalendarEventCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    start_at: str = Field(..., min_length=10)
    end_at: str = Field(..., min_length=10)
    location: str = ""
    notes: str = ""
    project_id: Optional[int] = None
    is_all_day: bool = False


class CalendarEventUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    start_at: Optional[str] = None
    end_at: Optional[str] = None
    location: Optional[str] = None
    notes: Optional[str] = None
    project_id: Optional[int] = None
    is_all_day: Optional[bool] = None


class FocusDraftRequest(BaseModel):
    chat_id: Optional[str] = None
    draft_text: str = Field(default="", max_length=4000)
    message_id: Optional[str] = None
    attachment_path: Optional[str] = None


class MuteChatRequest(BaseModel):
    chat_id: str = ""
    chat_title: str = ""


class ChatTurnRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    history: list[dict[str, str]] = Field(default_factory=list)


class SettingsPatch(BaseModel):
    beeper_base_url: Optional[str] = None
    demo_mode: Optional[bool] = None
    scheduled_sync_enabled: Optional[bool] = None
    scheduled_sync_times: Optional[list[str]] = None
    telegram_chat_id: Optional[str] = None
    telegram_mtproto_enabled: Optional[bool] = None
    download_beeper_media: Optional[bool] = None
    ai_model_preference: Optional[str] = None
    agy_cli_path: Optional[str] = None
    ignore_muted_groups: Optional[bool] = None
    ignore_readonly_channels: Optional[bool] = None
    ignored_chats: Optional[list[str]] = None
    default_stale_days: Optional[int] = Field(default=None, ge=1, le=60)
    timezone: Optional[str] = None
    calendar_ids: Optional[list[str]] = None
    calendar_sync_ttl_seconds: Optional[int] = Field(default=None, ge=30, le=3600)
    allowed_hosts: Optional[list[str]] = None
    allowed_tailscale_users: Optional[list[str]] = None


class ResolvedFollowUpProposal(BaseModel):
    followup_id: int
    reason: str = ""
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class TriageApplyPayload(BaseModel):
    follow_ups: list[dict[str, Any]] = Field(default_factory=list)
    timeline_events: list[dict[str, Any]] = Field(default_factory=list)
    resolved_followups: list[ResolvedFollowUpProposal] = Field(default_factory=list)
    raw_messages: list[dict[str, Any]] = Field(default_factory=list)
    chat_snapshots: list[dict[str, Any]] = Field(default_factory=list)
    chat_reply_flags: dict[str, bool] = Field(default_factory=dict)
    pending_cursors: dict[str, Any] = Field(default_factory=dict)
    mode: str = "live"
    messages_count: Optional[int] = None
    messages_scanned: Optional[int] = None
    engine_used: str = "antigravity-skill"

    def resolved_message_count(self) -> int:
        if self.messages_count is not None:
            return int(self.messages_count)
        if self.messages_scanned is not None:
            return int(self.messages_scanned)
        if self.raw_messages:
            return len(self.raw_messages)
        return len(self.pending_cursors)


class ToolActionPayload(BaseModel):
    """Strict validation schema for LLM-returned chat actions."""

    action: Literal[
        "create_event",
        "update_event",
        "delete_event",
        "mark_followup_done",
        "log_project_update",
        "search_messages",
    ]
    title: Optional[str] = Field(default=None, max_length=200)
    start_at: Optional[str] = None
    end_at: Optional[str] = None
    location: Optional[str] = Field(default=None, max_length=200)
    notes: Optional[str] = Field(default=None, max_length=1000)
    event_id: Optional[int] = None
    followup_id: Optional[int] = None
    project_id: Optional[int] = None
    summary: Optional[str] = Field(default=None, max_length=1000)
    query: Optional[str] = Field(default=None, max_length=300)
