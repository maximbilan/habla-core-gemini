"""Twilio helpers for outbound call lifecycle and media stream TwiML."""

from __future__ import annotations

import logging

from fastapi import HTTPException
from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client
from twilio.twiml.voice_response import Connect, Stream, VoiceResponse

from app.config import (
    PUBLIC_URL,
    TWILIO_ACCOUNT_SID,
    TWILIO_API_SECRET,
    TWILIO_API_SID,
    TWILIO_AUTH_TOKEN,
    TWILIO_FROM_NUMBER,
    validate_twilio_client_configuration,
    validate_twilio_configuration,
)
from app.caller_id_ownership_client import OwnershipServiceError, get_claim

logger = logging.getLogger(__name__)


def get_twilio_client() -> Client:
    validate_twilio_client_configuration()
    # Twilio API keys use SK...; guard against misconfigured AC... values.
    if (
        TWILIO_API_SID
        and TWILIO_API_SECRET
        and TWILIO_API_SID.strip().upper().startswith("SK")
    ):
        return Client(TWILIO_API_SID, TWILIO_API_SECRET, TWILIO_ACCOUNT_SID)
    return Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)


def _ws_base_url() -> str:
    return PUBLIC_URL.replace("https://", "wss://").replace("http://", "ws://")


def _agent_webhook_url() -> str:
    return f"{PUBLIC_URL}/agent/twilio/webhook/pending"


def _translation_webhook_url() -> str:
    return f"{PUBLIC_URL}/twilio/webhook/pending"


def _translation_status_callback_url() -> str:
    return f"{PUBLIC_URL}/twilio/status/pending"


def generate_translation_media_stream_twiml(call_sid: str) -> str:
    response = VoiceResponse()
    connect = Connect()
    stream = Stream(url=f"{_ws_base_url()}/twilio/media-stream/{call_sid}")
    connect.append(stream)
    response.append(connect)
    return str(response)


def generate_agent_media_stream_twiml(call_sid: str) -> str:
    response = VoiceResponse()
    connect = Connect()
    stream = Stream(url=f"{_ws_base_url()}/agent/twilio/media-stream/{call_sid}")
    connect.append(stream)
    response.append(connect)
    return str(response)


def _resolve_outbound_caller_id(
    client: Client,
    from_number: str | None,
    device_id: str | None = None,
) -> str:
    if not from_number:
        return TWILIO_FROM_NUMBER

    if not device_id:
        raise HTTPException(
            status_code=400,
            detail="Missing X-Habla-Device-ID header for custom caller ID",
        )

    try:
        existing = client.outgoing_caller_ids.list(phone_number=from_number)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed validating caller ID: {exc}") from exc

    if not existing:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Phone number {from_number} is not verified. "
                "Verify it first in Caller ID settings."
            ),
        )

    sid = getattr(existing[0], "sid", None)
    if not sid:
        raise HTTPException(status_code=400, detail="Caller ID SID is missing")

    try:
        claim = get_claim(sid)
    except OwnershipServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if not claim or claim.device_id != device_id:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Phone number {from_number} is not available on this device. "
                "Verify it on this device first in Caller ID settings."
            ),
        )
    return from_number


def initiate_agent_outbound_call(
    to_number: str,
    from_number: str | None = None,
    device_id: str | None = None,
) -> tuple[str, str]:
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    caller_id = _resolve_outbound_caller_id(client, from_number, device_id)

    try:
        call = client.calls.create(
            to=to_number,
            from_=caller_id,
            url=_agent_webhook_url(),
            method="POST",
        )
    except TwilioRestException as exc:
        detail = exc.msg or str(exc) or "Twilio call creation failed"
        raise HTTPException(status_code=400, detail=detail) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc) or "Twilio call creation failed") from exc

    logger.info("Agent outbound call created: sid=%s to=%s", call.sid, to_number)
    return call.sid, caller_id


def initiate_translation_outbound_call(
    to_number: str,
    from_number: str | None = None,
    device_id: str | None = None,
) -> tuple[str, str]:
    validate_twilio_configuration()
    try:
        client = get_twilio_client()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    caller_id = _resolve_outbound_caller_id(client, from_number, device_id)

    try:
        call = client.calls.create(
            to=to_number,
            from_=caller_id,
            url=_translation_webhook_url(),
            method="POST",
            status_callback=_translation_status_callback_url(),
            status_callback_method="POST",
            status_callback_event=["initiated", "ringing", "answered", "completed"],
        )
    except TwilioRestException as exc:
        detail = exc.msg or str(exc) or "Twilio call creation failed"
        raise HTTPException(status_code=400, detail=detail) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc) or "Twilio call creation failed") from exc

    logger.info("Translation outbound call created: sid=%s to=%s", call.sid, to_number)
    return call.sid, caller_id


def end_twilio_call(call_sid: str) -> None:
    try:
        get_twilio_client().calls(call_sid).update(status="completed")
    except Exception as exc:
        logger.warning("Failed ending Twilio call %s: %s", call_sid, exc)


def fetch_twilio_call_status(call_sid: str) -> dict[str, str]:
    try:
        call = get_twilio_client().calls(call_sid).fetch()
    except Exception:
        return {"call_sid": call_sid, "status": "unknown"}

    return {
        "call_sid": call.sid,
        "status": getattr(call, "status", "unknown") or "unknown",
        "to": getattr(call, "to", ""),
        "from": getattr(call, "from_", ""),
    }
