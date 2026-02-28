"""Pydantic models for REST and WS payloads."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field
from app.config import DEFAULT_SOURCE_LANGUAGE, DEFAULT_TARGET_LANGUAGE


class CallRequest(BaseModel):
    to: str
    from_: str | None = Field(default=None, alias="from")
    source_language: str = DEFAULT_SOURCE_LANGUAGE
    target_language: str = DEFAULT_TARGET_LANGUAGE
    voice_gender: str | None = None

    model_config = {"populate_by_name": True}


class CallResponse(BaseModel):
    call_sid: str
    status: str


class EndCallResponse(BaseModel):
    call_sid: str
    status: str


class CallStatusResponse(BaseModel):
    call_sid: str
    status: str
    to: str
    from_: Optional[str] = Field(default=None, alias="from")
    source_language: Optional[str] = None
    target_language: Optional[str] = None

    model_config = {"populate_by_name": True}


class TranslationLanguage(BaseModel):
    code: str
    name: str
    locale: str
    default_voice_id: str


class TranslationLanguageListResponse(BaseModel):
    default_source_language: str
    default_target_language: str
    supported_languages: list[TranslationLanguage]


class AgentCallRequest(BaseModel):
    class GoalSchema(BaseModel):
        objective: str = ""
        required_fields: list[str] = Field(default_factory=list)

    to: str
    from_: str | None = Field(default=None, alias="from")
    prompt: str
    user_name: str = "Caller"
    language: str = DEFAULT_TARGET_LANGUAGE
    voice_gender: str | None = None
    goal_schema: GoalSchema | None = None

    model_config = {"populate_by_name": True}


class AgentCallResponse(BaseModel):
    call_sid: str
    status: str
