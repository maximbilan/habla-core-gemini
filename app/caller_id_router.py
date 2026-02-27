"""Caller ID verification endpoints backed by Twilio outgoing caller IDs."""

from __future__ import annotations

import urllib.parse

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from twilio.base.exceptions import TwilioRestException

from app.twilio_client import get_twilio_client
from app.caller_id_ownership_client import (
    OwnershipServiceError,
    claim_sid,
    delete_claim,
    get_claim,
    list_claimed_sids,
)
from app.request_auth import require_device_id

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
async def start_verification(
    request: CallerIdVerifyRequest,
    device_id: str = Depends(require_device_id),
):
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        existing = client.outgoing_caller_ids.list(phone_number=request.phone_number)
        if existing:
            sid = existing[0].sid
            try:
                claimed = claim_sid(sid=sid, phone_number=request.phone_number, device_id=device_id)
            except OwnershipServiceError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

            if not claimed:
                return CallerIdVerifyResponse(
                    status="error",
                    phone_number=request.phone_number,
                    message=(
                        "This phone number is already linked to another device. "
                        "Verify a different number on this device."
                    ),
                    note=SPAIN_DELIVERABILITY_NOTE,
                )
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
async def verification_status(
    phone_number: str,
    device_id: str = Depends(require_device_id),
):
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
        sid = getattr(first, "sid", None)
        if not sid:
            return CallerIdStatusResponse(
                phone_number=decoded,
                verified=False,
                note=SPAIN_DELIVERABILITY_NOTE,
            )

        try:
            claimed = claim_sid(sid=sid, phone_number=decoded, device_id=device_id)
        except OwnershipServiceError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        if not claimed:
            return CallerIdStatusResponse(
                phone_number=decoded,
                verified=False,
                note=SPAIN_DELIVERABILITY_NOTE,
            )

        return CallerIdStatusResponse(
            phone_number=decoded,
            verified=True,
            friendly_name=getattr(first, "friendly_name", None),
            sid=sid,
            note=SPAIN_DELIVERABILITY_NOTE,
        )

    return CallerIdStatusResponse(
        phone_number=decoded,
        verified=False,
        note=SPAIN_DELIVERABILITY_NOTE,
    )


@router.get("/list", response_model=CallerIdListResponse)
async def list_caller_ids(device_id: str = Depends(require_device_id)):
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        owned_sids = list_claimed_sids(device_id)
    except OwnershipServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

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
            if cid.sid in owned_sids
        ],
        note=SPAIN_DELIVERABILITY_NOTE,
    )


@router.delete("/{sid}", response_model=CallerIdDeleteResponse)
async def delete_caller_id(
    sid: str,
    device_id: str = Depends(require_device_id),
):
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        claim = get_claim(sid)
    except OwnershipServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if not claim or claim.device_id != device_id:
        raise HTTPException(status_code=404, detail="Caller ID not found")

    try:
        deleted = client.outgoing_caller_ids(sid).delete()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=_twilio_error_message(exc)) from exc

    if not deleted:
        raise HTTPException(status_code=404, detail="Caller ID not found")

    try:
        delete_claim(sid=sid, device_id=device_id)
    except OwnershipServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return CallerIdDeleteResponse(status="deleted", sid=sid)
