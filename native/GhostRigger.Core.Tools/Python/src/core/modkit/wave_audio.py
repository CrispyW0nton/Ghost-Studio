"""Normalize Odyssey audio containers and measure audition clip lengths."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import wave


@dataclass(frozen=True, slots=True)
class VoiceClip:
    data: bytes
    extension: str
    seconds: float | None


def _riff(payload: bytes) -> bool:
    return payload[:4] == b"RIFF" and payload[8:12] == b"WAVE"


def _mp3_frame(payload: bytes, offset: int) -> tuple[int, float] | None:
    if offset + 4 > len(payload):
        return None
    sync, flags, format_byte = payload[offset:offset + 3]
    if sync != 255 or (flags & 0xE6) != 0xE2:
        return None
    version = (flags >> 3) & 3
    bitrate = format_byte >> 4
    frequency = (format_byte >> 2) & 3
    if version == 1 or not 1 <= bitrate <= 14 or frequency == 3:
        return None
    rates = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
    low_rates = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
    hz = (44100, 48000, 32000)[frequency] // {0: 4, 2: 2, 3: 1}[version]
    samples = 1152 if version == 3 else 576
    kbps = (rates if version == 3 else low_rates)[bitrate]
    size = samples * 125 * kbps // hz + ((format_byte >> 1) & 1)
    return size, samples / hz


def _mp3_start(payload: bytes) -> int | None:
    if payload.startswith(b"ID3") and len(payload) >= 10:
        start = 10
        for index, byte in enumerate(payload[6:10]):
            start += (byte & 127) << (7 * (3 - index))
        return start + (10 if payload[5] & 16 else 0)
    return 0 if _mp3_frame(payload, 0) is not None else None


def normalize_audio(payload: bytes) -> VoiceClip | None:
    # Voice files open with a 58-byte decoy RIFF header (size 50) over MP3 data; effects hide a real WAV at 470.
    for offset in (0, 58, 470):
        if _riff(payload[offset:offset + 12]) and payload[offset + 4:offset + 8] != bytes((50, 0, 0, 0)):
            data = payload[offset:]
            try:
                with wave.open(BytesIO(data)) as audio:
                    seconds = audio.getnframes() / audio.getframerate()
            except (wave.Error, EOFError, ZeroDivisionError):
                seconds = None
            return VoiceClip(data, "wav", seconds or None)

    for offset in (0, 470, 58):
        data = payload[offset:]
        start = _mp3_start(data)
        if start is None:
            continue
        seconds = 0.0
        while (frame := _mp3_frame(data, start)) is not None:
            size, duration = frame
            if start + size > len(data):
                break
            seconds += duration
            start += size
        return VoiceClip(data, "mp3", seconds or None)
    return None
