"""Caller ID verification endpoints backed by Twilio outgoing caller IDs."""

from __future__ import annotations

import urllib.parse

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from twilio.base.exceptions import TwilioRestException

from app.twilio_client import get_twilio_client

router = APIRouter(prefix="/caller-id", tags=["caller-id"])

SPAIN_DELIVERABILITY_NOTE = (
    "Spain note: personal calls with verified Spanish mobile caller IDs usually work, "
    "but some carriers may filter or rewrite caller ID. If this happens, use the Twilio number."
)


class CallerIdVerifyRequest(BaseModel):
    phone_number: str
    friendly_name: str | None = None


class CallerIdVerifyResponse(BaseModel):
    status: str
    phone_number: str
    validation_code: str | None = None
    call_sid: str | None = None
    message: str | None = None
    note: str | None = None


class CallerIdStatusResponse(BaseModel):
    phone_number: str
    verified: bool
    friendly_name: str | None = None
    sid: str | None = None
    note: str | None = None


class CallerIdEntry(BaseModel):
    phone_number: str
    friendly_name: str | None
    sid: str
    date_created: str | None


class CallerIdListResponse(BaseModel):
    caller_ids: list[CallerIdEntry]
    note: str | None = None


class CallerIdDeleteResponse(BaseModel):
    status: str
    sid: str


def _twilio_error_message(exc: Exception) -> str:
    if isinstance(exc, TwilioRestException) and exc.msg:
        return exc.msg
    return str(exc) or "Unknown Twilio error"


@router.post("/verify/start", response_model=CallerIdVerifyResponse)
async def start_verification(request: CallerIdVerifyRequest):
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        existing = client.outgoing_caller_ids.list(phone_number=request.phone_number)
        if existing:
            return CallerIdVerifyResponse(
                status="already_verified",
                phone_number=request.phone_number,
                note=SPAIN_DELIVERABILITY_NOTE,
            )

        validation = client.validation_requests.create(
            phone_number=request.phone_number,
            friendly_name=request.friendly_name or request.phone_number,
        )
        return CallerIdVerifyResponse(
            status="verification_started",
            phone_number=request.phone_number,
            validation_code=validation.validation_code,
            call_sid=validation.call_sid,
            note=SPAIN_DELIVERABILITY_NOTE,
        )
    except TwilioRestException as exc:
        return CallerIdVerifyResponse(
            status="error",
            phone_number=request.phone_number,
            message=f"Unable to verify this number. Twilio error: {_twilio_error_message(exc)}",
            note=SPAIN_DELIVERABILITY_NOTE,
        )


@router.get("/verify/status/{phone_number:path}", response_model=CallerIdStatusResponse)
async def verification_status(phone_number: str):
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    decoded = urllib.parse.unquote(phone_number)

    try:
        existing = client.outgoing_caller_ids.list(phone_number=decoded)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=_twilio_error_message(exc)) from exc

    if existing:
        first = existing[0]
        return CallerIdStatusResponse(
            phone_number=decoded,
            verified=True,
            friendly_name=getattr(first, "friendly_name", None),
            sid=getattr(first, "sid", None),
            note=SPAIN_DELIVERABILITY_NOTE,
        )

    return CallerIdStatusResponse(
        phone_number=decoded,
        verified=False,
        note=SPAIN_DELIVERABILITY_NOTE,
    )


@router.get("/list", response_model=CallerIdListResponse)
async def list_caller_ids():
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        caller_ids = client.outgoing_caller_ids.list()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=_twilio_error_message(exc)) from exc

    return CallerIdListResponse(
        caller_ids=[
            CallerIdEntry(
                phone_number=cid.phone_number,
                friendly_name=cid.friendly_name,
                sid=cid.sid,
                date_created=cid.date_created.isoformat() if cid.date_created else None,
            )
            for cid in caller_ids
        ],
        note=SPAIN_DELIVERABILITY_NOTE,
    )


@router.delete("/{sid}", response_model=CallerIdDeleteResponse)
async def delete_caller_id(sid: str):
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        deleted = client.outgoing_caller_ids(sid).delete()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=_twilio_error_message(exc)) from exc

    if not deleted:
        raise HTTPException(status_code=404, detail="Caller ID not found")

    return CallerIdDeleteResponse(status="deleted", sid=sid)
