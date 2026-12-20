from typing import Literal
import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class NotificationItem(BaseModel):
    id: uuid.UUID
    tier: int
    kind: str
    payload: dict
    read: bool
    created_at: datetime


class NotificationListResponse(BaseModel):
    notifications: list[NotificationItem]
    unread_count: int


class MarkReadRequest(BaseModel):
    ids: list[uuid.UUID] | None = None  # None = mark all read


class NotificationPrefsResponse(BaseModel):
    digest_enabled: bool
    quiet_hours_start: int | None
    quiet_hours_end: int | None
    timezone: str
    digest_day: int
    digest_hour: int
    fact_enabled: bool
    fact_hour: int
    recap_voice: Literal["playful", "plain"] = "playful"

    model_config = {"from_attributes": True}


class NotificationPrefsUpdate(BaseModel):
    digest_enabled: bool | None = None
    quiet_hours_start: int | None = Field(default=None, ge=0, le=23)
    quiet_hours_end: int | None = Field(default=None, ge=0, le=23)
    timezone: str | None = Field(default=None, max_length=64)
    digest_day: int | None = Field(default=None, ge=0, le=6)
    digest_hour: int | None = Field(default=None, ge=0, le=23)
    fact_enabled: bool | None = None
    fact_hour: int | None = Field(default=None, ge=0, le=23)
    recap_voice: Literal["playful", "plain"] | None = None
