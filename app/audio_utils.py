"""Audio conversion helpers for Twilio and Gemini PCM16 streams."""

from __future__ import annotations

import base64

try:
    import audioop  # Python <=3.12
except ModuleNotFoundError:  # pragma: no cover
    import audioop_lts as audioop  # type: ignore[no-redef]


PCM_SAMPLE_WIDTH_BYTES = 2
PCM_CHANNELS = 1


def resample_pcm16_mono(pcm_data: bytes, from_rate: int, to_rate: int) -> bytes:
    """Resample signed 16-bit little-endian mono PCM."""
    if not pcm_data or from_rate == to_rate:
        return pcm_data

    converted, _ = audioop.ratecv(
        pcm_data,
        PCM_SAMPLE_WIDTH_BYTES,
        PCM_CHANNELS,
        from_rate,
        to_rate,
        None,
    ) 
    return converted


def mulaw_to_pcm16(mulaw_data: bytes) -> bytes:
    return audioop.ulaw2lin(mulaw_data, PCM_SAMPLE_WIDTH_BYTES)


def pcm16_to_mulaw(pcm_data: bytes) -> bytes:
    return audioop.lin2ulaw(pcm_data, PCM_SAMPLE_WIDTH_BYTES)


def mulaw_8k_to_pcm16_16k(mulaw_data: bytes) -> bytes:
    pcm_8k = mulaw_to_pcm16(mulaw_data)
    return resample_pcm16_mono(pcm_8k, from_rate=8000, to_rate=16000)


def pcm16_24k_to_mulaw_8k(pcm_24k: bytes) -> bytes:
    pcm_8k = resample_pcm16_mono(pcm_24k, from_rate=24000, to_rate=8000)
    return pcm16_to_mulaw(pcm_8k)


def decode_twilio_media(payload_b64: str) -> bytes:
    return base64.b64decode(payload_b64)


def encode_twilio_media(audio_bytes: bytes) -> str:
    return base64.b64encode(audio_bytes).decode("utf-8")
