"""In-memory call/session lifecycle manager."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Optional

from fastapi import WebSocket

if TYPE_CHECKING:
    from app.translation_call_bridge import TranslationCallBridge


class CallStatus(str, Enum):
    INITIATING = "initiating"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(slots=True)
class CallState:
    call_sid: str
    to_number: str
    from_number: str | None
    source_language: str
    target_language: str
    status: CallStatus = CallStatus.INITIATING

    ios_ws: Optional[WebSocket] = None
    twilio_ws: Optional[WebSocket] = None
    twilio_stream_sid: str | None = None
    bridge: Optional["TranslationCallBridge"] = None

    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    cleanup_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(slots=True)
class CallSnapshot:
    call_sid: str
    to_number: str
    from_number: str | None
    source_language: str
    target_language: str
    status: str
    updated_at: float


class CallManager:
    def __init__(self) -> None:
        self._active_calls: dict[str, CallState] = {}
        self._ended_calls: dict[str, CallSnapshot] = {}

    def create_call(
        self,
        call_sid: str,
        to_number: str,
        from_number: str | None,
        source_language: str,
        target_language: str,
    ) -> CallState:
        state = CallState(
            call_sid=call_sid,
            to_number=to_number,
            from_number=from_number,
            source_language=source_language,
            target_language=target_language,
        )
        self._active_calls[call_sid] = state
        self._ended_calls.pop(call_sid, None)
        return state

    def get_call(self, call_sid: str) -> Optional[CallState]:
        return self._active_calls.get(call_sid)

    def get_snapshot(self, call_sid: str) -> Optional[CallSnapshot]:
        state = self.get_call(call_sid)
        if state:
            return CallSnapshot(
                call_sid=state.call_sid,
                to_number=state.to_number,
                from_number=state.from_number,
                source_language=state.source_language,
                target_language=state.target_language,
                status=state.status.value,
                updated_at=state.updated_at,
            )

        return self._ended_calls.get(call_sid)

    def set_status(self, call_sid: str, status: CallStatus) -> None:
        state = self.get_call(call_sid)
        if not state:
            return
        state.status = status
        state.updated_at = time.time()

    def attach_ios_websocket(self, call_sid: str, ws: WebSocket) -> None:
        state = self.get_call(call_sid)
        if not state:
            return
        state.ios_ws = ws
        state.updated_at = time.time()

    def attach_bridge(self, call_sid: str, bridge: "TranslationCallBridge") -> None:
        state = self.get_call(call_sid)
        if not state:
            return
        state.bridge = bridge
        state.updated_at = time.time()

    def attach_twilio_websocket(self, call_sid: str, ws: WebSocket, stream_sid: str) -> None:
        state = self.get_call(call_sid)
        if not state:
            return
        state.twilio_ws = ws
        state.twilio_stream_sid = stream_sid
        state.updated_at = time.time()

    async def cleanup_call(self, call_sid: str, *, status: CallStatus = CallStatus.COMPLETED) -> None:
        state = self.get_call(call_sid)
        if not state:
            return

        async with state.cleanup_lock:
            # Double-check after lock in case another task finished cleanup.
            current = self.get_call(call_sid)
            if not current:
                return
            state = current

            state.status = status
            state.updated_at = time.time()

            if state.bridge:
                try:
                    await state.bridge.close()
                except Exception:
                    pass

            for ws in (state.ios_ws, state.twilio_ws):
                if ws:
                    try:
                        await ws.close()
                    except Exception:
                        pass

            self._ended_calls[call_sid] = CallSnapshot(
                call_sid=state.call_sid,
                to_number=state.to_number,
                from_number=state.from_number,
                source_language=state.source_language,
                target_language=state.target_language,
                status=state.status.value,
                updated_at=state.updated_at,
            )
            self._active_calls.pop(call_sid, None)
