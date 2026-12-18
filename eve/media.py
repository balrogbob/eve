"""Media store and the small PCM/image helpers the rest of Eve shares.

Every wav, png or glb the agent produces is written to data/media with a sortable name and served
at /api/media/<name>, so a transcript line can point at the exact bytes a turn saw or said. audioop
is gone in 3.13, so the few resample and level helpers live here instead.
"""

from __future__ import annotations

import base64
import hashlib
import io
import math
import struct
import threading
import time
import wave
from pathlib import Path

CHUNK_ALIGN = 2  # s16 samples


class Media:
    def __init__(self, directory: Path | str):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq = 0

    def new_name(self, kind: str, ext: str) -> str:
        with self._lock:
            self._seq += 1
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            return f"{stamp}-{kind}-{self._seq:04d}.{ext}"

    def save(self, data: bytes, kind: str, ext: str | None = None, name: str = "") -> dict:
        ext = (ext or _guess_ext(data)).lstrip(".")
        name = _safe_name(name or self.new_name(_safe_kind(kind), ext))
        if not name.endswith("." + ext):
            name = f"{name}.{ext}"
        path = self.dir / name
        path.write_bytes(data)
        return {"name": name, "url": f"/api/media/{name}", "path": str(path), "kind": kind,
                "bytes": len(data), "sha1": hashlib.sha1(data).hexdigest()[:12],
                "ts": round(time.time(), 3)}

    def path_for(self, name: str) -> Path:
        clean = Path(str(name)).name
        if not clean or ".." in clean:
            raise ValueError(f"unsafe media name {name!r}")
        path = self.dir / clean
        if not path.is_file():
            raise FileNotFoundError(f"no media file {clean!r}")
        return path

    def read(self, name: str) -> bytes:
        return self.path_for(name).read_bytes()

    def copy_in(self, path: Path | str, kind: str, ext: str | None = None) -> dict:
        path = Path(path)
        return self.save(path.read_bytes(), kind, ext or path.suffix.lstrip("."))


def _safe_kind(kind: str) -> str:
    keep = [c if c.isalnum() or c in "-_" else "-" for c in str(kind or "file").lower()]
    return "".join(keep)[:24] or "file"


def _safe_name(name: str) -> str:
    keep = [c if c.isalnum() or c in "-_." else "-" for c in str(name)]
    clean = "".join(keep).strip("-.")
    return clean[:80] or "file"


def _guess_ext(data: bytes) -> str:
    head = data[:12]
    if head.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "wav"
    if head.startswith(b"\x89PNG"):
        return "png"
    if head.startswith(b"\xff\xd8"):
        return "jpg"
    if head.startswith(b"glTF"):
        return "glb"
    if head[:4] in (b"OggS", b"fLaC"):
        return "ogg" if head[:4] == b"OggS" else "flac"
    if head[4:8] == b"ftyp":
        return "mp4"
    return "bin"


# --------------------------------------------------------------------------- wav and pcm


def pcm16_to_wav(pcm: bytes, rate: int, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(max(1, int(channels)))
        w.setsampwidth(2)
        w.setframerate(int(rate))
        w.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm16(data: bytes) -> tuple[bytes, int, int]:
    """(s16le samples, rate, channels) from a wav. Tolerates a bare s16 stream."""
    try:
        with wave.open(io.BytesIO(data), "rb") as r:
            if r.getsampwidth() != 2:
                return _pcm16_from_width(r.readframes(r.getnframes()), r.getframerate(),
                                         r.getnchannels())
            return r.readframes(r.getnframes()), r.getframerate(), r.getnchannels()
    except (EOFError, wave.Error):
        return data, 16000, 1


def _pcm16_from_width(raw: bytes, rate: int, channels: int) -> tuple[bytes, int, int]:
    out = bytearray()
    for value in struct.unpack(f"<{len(raw) // 2}H", raw[: len(raw) - 1]):
        out += struct.pack("<h", int(value))
    return bytes(out), rate, channels


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int, channels: int = 1) -> bytes:
    """Linear interpolation; good enough for speech into an ASR model."""
    src_rate, dst_rate = int(src_rate), int(dst_rate)
    if src_rate == dst_rate or not pcm:
        return pcm
    n = len(pcm) // CHUNK_ALIGN
    src = struct.unpack(f"<{n}h", pcm[: n * CHUNK_ALIGN])
    if n == 0:
        return b""
    ratio = src_rate / dst_rate
    per = max(1, int(channels))
    frames_out = max(1, int(n // per * dst_rate / src_rate))
    out = []
    last = len(src) - 1
    for i in range(frames_out * per):
        frame = i // per
        pos = frame * ratio
        left = min(int(pos), last)
        right = min(left + per, last)
        frac = pos - int(pos)
        a = src[left * per + (i % per)]
        b = src[right * per + (i % per)]
        out.append(int(a + (b - a) * frac))
    return struct.pack(f"<{len(out)}h", *out)


def pcm_rms(pcm: bytes) -> float:
    n = len(pcm) // CHUNK_ALIGN
    if not n:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm[: n * CHUNK_ALIGN])
    return math.sqrt(sum(s * s for s in samples) / n)


def level_db(pcm: bytes) -> float:
    rms = pcm_rms(pcm)
    return -120.0 if rms <= 1.0 else 20.0 * math.log10(rms / 32768.0)


def ms_to_frames(ms: float, rate: int) -> int:
    return max(1, int(round(float(ms) * rate / 1000.0)))


def frames_to_ms(frames: int, rate: int) -> float:
    return round(frames * 1000.0 / max(1, rate), 1)


def pcm_b64_chunks(pcm: bytes, rate: int, chunk_ms: float = 120.0) -> list[dict]:
    """Split s16 mono audio into the speech_chunk payloads the web clients expect."""
    frames = chunk_ms * rate / 1000.0
    step = max(2, int(frames // 1 * CHUNK_ALIGN))
    step -= step % CHUNK_ALIGN
    chunks = []
    for seq, i in enumerate(range(0, len(pcm), step)):
        piece = pcm[i:i + step]
        if not piece:
            break
        chunks.append({"seq": seq, "frames": len(piece) // CHUNK_ALIGN,
                       "pcm_b64": base64.b64encode(piece).decode()})
    return chunks


def downscale_image(data: bytes, max_w: int = 1280, quality: int = 85) -> tuple[bytes, str]:
    """Shrink a capture before it becomes vision tokens; passthrough without Pillow."""
    try:
        from PIL import Image
    except ImportError:
        return data, "image/png"
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except (OSError, ValueError):
        return data, "image/png"
    if max_w and img.width > int(max_w):
        height = max(1, int(img.height * int(max_w) / img.width))
        img = img.resize((int(max_w), height), Image.LANCZOS)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=int(quality), optimize=True)
    return buf.getvalue(), "image/jpeg"


def data_url(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def unb64(text: str) -> bytes:
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1]
    return base64.b64decode(text)
