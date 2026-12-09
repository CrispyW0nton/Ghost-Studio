"""KOTOR I / II sound effects: convert any audio to a game-ready WAV and check WAVs before they ship.

Sound effects in Override are plain RIFF WAVE files. Positional (3D) sounds must be MONO to be placed in the world; stereo
plays flat. 16-bit PCM is the safe format. Resrefs are at most 16 characters, lowercase ASCII, digits and underscore.
Conversion uses ffmpeg (bit-exact, no metadata chunks, so the file is a clean 44-byte-header WAV).
Standard library only, so the gate scripts can load this module by file path.
"""
from __future__ import annotations

import re
import shutil
import struct
import subprocess
from pathlib import Path

RESREF_RE = re.compile(r"^[a-z0-9_]{1,16}$")
RATES = (11025, 22050, 32000, 44100, 48000)


def wav_info(data: bytes) -> dict:
    """Parse a RIFF WAVE header: format tag, channels, rate, bits, data size, duration, chunk list."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a RIFF WAVE file")
    info = {"chunks": []}
    p = 12
    while p + 8 <= len(data):
        cid, size = data[p:p + 4], struct.unpack_from("<I", data, p + 4)[0]
        info["chunks"].append(cid.decode("latin-1"))
        body = data[p + 8:p + 8 + size]
        if cid == b"fmt ":
            tag, ch, rate, _bps, align, bits = struct.unpack_from("<HHIIHH", body, 0)
            info.update(format_tag=tag, channels=ch, rate=rate, bits=bits, block_align=align)
        elif cid == b"data":
            info["data_bytes"] = min(size, len(data) - p - 8)
        p += 8 + size + (size & 1)
    if "format_tag" not in info or "data_bytes" not in info:
        raise ValueError("missing fmt or data chunk")
    info["duration_s"] = info["data_bytes"] / max(1, info["block_align"] * info["rate"])
    return info


def check_k2_sfx(data: bytes, name: str, positional: bool = True) -> list[str]:
    """Problems that keep a WAV from working as a K1 / K2 sound effect; empty list = PASS."""
    out = []
    stem = Path(name).stem
    if not RESREF_RE.match(stem):
        out.append(f"resref {stem!r}: must be 1-16 chars of a-z 0-9 _")
    try:
        i = wav_info(data)
    except ValueError as e:
        return out + [str(e)]
    if i["format_tag"] != 1:
        out.append(f"format tag {i['format_tag']} (need 1 = PCM)")
    if i["bits"] != 16:
        out.append(f"{i['bits']}-bit (need 16)")
    if i["rate"] not in RATES:
        out.append(f"rate {i['rate']} (use one of {RATES})")
    if positional and i["channels"] != 1:
        out.append(f"{i['channels']} channels (positional sounds must be mono)")
    if i["data_bytes"] <= 0:
        out.append("empty data chunk")
    if i["data_bytes"] % max(1, i["block_align"]):
        out.append("data size not a multiple of the block size")
    return out


def to_k2_sfx(src: str | Path, dst: str | Path, rate: int = 44100, mono: bool = True, ffmpeg: str | None = None) -> dict:
    """Convert any audio file ffmpeg reads to a 16-bit PCM WAV for K1 / K2; returns wav_info of the result."""
    exe = ffmpeg or shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg not found on PATH")
    if rate not in RATES:
        raise ValueError(f"rate {rate} not in {RATES}")
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [exe, "-nostdin", "-v", "error", "-y", "-i", str(src), "-map", "0:a:0", "-map_metadata", "-1",
           "-fflags", "+bitexact", "-flags:a", "+bitexact", "-ar", str(rate), "-c:a", "pcm_s16le"]
    if mono:
        cmd += ["-ac", "1"]
    subprocess.run(cmd + [str(dst)], check=True, capture_output=True)
    return wav_info(dst.read_bytes())
