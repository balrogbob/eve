"""Device-facing Python API over the native audio DLL: record, loopback, speak, and WAV glue.

Imports nothing but the standard library and eve.audio.native, so the rest of Eve can be written in
parallel with it. `device=` arguments accept None (system default), an id from list_devices(), or a
name / unique substring of a name - the native side resolves all three.

Everything is s16le by default: 16 kHz mono in for ASR, 24 kHz mono out for TTS (docs/CONTRACT.md).
"""
from __future__ import annotations

from typing import Iterable

from . import native
from .native import (EA_CAPTURE, EA_DUPLEX, EA_FORMAT_F32, EA_FORMAT_S16, EA_LOOPBACK,
                     EA_PLAYBACK, EveAudioError)

KINDS = {"capture": EA_CAPTURE, "playback": EA_PLAYBACK, "loopback": EA_LOOPBACK,
         "duplex": EA_DUPLEX}

_context_ready = False


def kind_value(kind) -> int:
    """Accepts "capture"/"playback"/"loopback"/"duplex" or the ea_kind integer."""
    if isinstance(kind, str):
        try:
            return KINDS[kind.strip().lower()]
        except KeyError:
            raise ValueError(f"unknown audio kind {kind!r} (want one of {sorted(KINDS)})") from None
    return int(kind)


def available() -> tuple[bool, str]:
    """(True, version string) when the native library loads, else (False, what to do about it)."""
    return native.available()


def _ensure_context() -> None:
    global _context_ready
    if not _context_ready:
        native.context_init(0)
        _context_ready = True


def version() -> str:
    return native.version_string()


def loopback_supported() -> bool:
    _ensure_context()
    return native.is_loopback_supported()


# --------------------------------------------------------------------------- devices


def list_devices(kind) -> list[dict]:
    """[{id, name, is_default}] for one kind ("capture", "playback" or "loopback")."""
    _ensure_context()
    return native.list_devices(kind_value(kind))


def find_device(name_substring: str, kind) -> dict:
    """The one device whose name contains `name_substring` (case-insensitive).

    Raises EveAudioError when nothing matches.
    """
    _ensure_context()
    dev_id = native.device_find(name_substring, kind_value(kind))
    for info in native.list_devices(kind_value(kind)):
        if info["id"] == dev_id:
            return info
    return {"id": dev_id, "name": str(name_substring), "is_default": False}


def default_device(kind) -> dict | None:
    """The system default endpoint for a kind, or None when there is none."""
    kind = kind_value(kind)
    for info in list_devices(kind):
        if info["is_default"]:
            return info
    devices = list_devices(kind)
    return devices[0] if devices else None


# --------------------------------------------------------------------------- streams


class _Stream:
    """Common open/start/stop/close plumbing for the three stream types."""

    kind = EA_CAPTURE

    def __init__(self, device: str | None = None, rate: int = 16000, channels: int = 1,
                 fmt: int = EA_FORMAT_S16) -> None:
        _ensure_context()
        self.device = device or None
        self.requested_rate = int(rate)
        self.channels = int(channels)
        self.format = int(fmt)
        self.handle = native.open_stream(kind_value(self.kind), self.requested_rate, self.channels,
                                         self.format, device_id=self.device)
        self.rate = self._negotiated_rate()
        self.frame_bytes = native.frame_size(self.handle)
        self.started = False
        self.closed = False

    def _negotiated_rate(self) -> int:
        try:
            return native.stream_rate(self.handle)
        except EveAudioError:
            return self.requested_rate

    def start(self) -> None:
        if not self.started and not self.closed:
            native.stream_start(self.handle)
            self.started = True

    def stop(self) -> None:
        if self.started and not self.closed:
            try:
                native.stream_stop(self.handle)
            except EveAudioError:
                pass
            self.started = False

    def close(self) -> None:
        if not self.closed:
            self.stop()
            native.close_stream(self.handle)
            self.closed = True

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_exc) -> bool:
        self.close()
        return False

    def __repr__(self) -> str:
        state = "closed" if self.closed else ("running" if self.started else "idle")
        return (f"<{type(self).__name__} {self.rate}Hz x{self.channels} "
                f"{'f32' if self.format == EA_FORMAT_F32 else 's16'} device={self.device or 'default'} "
                f"{state}>")


class Recorder(_Stream):
    """Microphone capture. read(frames) blocks until it has that many frames."""

    kind = EA_CAPTURE

    def available(self) -> int:
        """Frames waiting in the ring right now (never blocks)."""
        self.start()
        return native.read_poll(self.handle)

    def read(self, frames: int) -> bytes:
        """Frames x channels of s16le. Raises EveAudioError if the device stopped first."""
        self.start()
        return native.read(self.handle, int(frames))

    def read_seconds(self, seconds: float) -> bytes:
        return self.read(int(round(float(seconds) * self.rate)))


class Loopback(Recorder):
    """WASAPI duplicated-output capture: what the PC is playing, as if it were a microphone."""

    kind = EA_LOOPBACK


class Speaker(_Stream):
    """Playback. write() blocks like a file handle; flush() drops what is queued, right now."""

    kind = EA_PLAYBACK

    def __init__(self, device: str | None = None, rate: int = 24000, channels: int = 1,
                 fmt: int = EA_FORMAT_S16) -> None:
        super().__init__(device=device, rate=rate, channels=channels, fmt=fmt)
        # Room measured on an empty ring is the ring's capacity, which is what queued() needs.
        self.capacity_frames = native.write_room(self.handle)
        self.written_frames = 0
        self.flushes = 0

    def frames_of(self, pcm16: bytes | bytearray | memoryview) -> int:
        return len(bytes(pcm16)) // self.frame_bytes

    def write(self, pcm16: bytes | bytearray | memoryview) -> int:
        """Blocks until the frames are handed to the device.

        Returns the frame count offered to the device: a flush from another thread drops what is
        still queued and returns early, which is how barge-in stops speech mid-sentence. `flushes`
        counts those, and a trailing partial frame is ignored.
        """
        self.start()
        data = bytes(pcm16)
        usable = (len(data) // self.frame_bytes) * self.frame_bytes
        if usable == 0:
            return 0
        native.write(self.handle, data[:usable])
        self.written_frames += usable // self.frame_bytes
        return usable // self.frame_bytes

    def write_many(self, chunks: Iterable[bytes]) -> int:
        total = 0
        for chunk in chunks:
            written = self.write(chunk)
            total += written
            if written == 0:
                break
        return total

    def room(self) -> int:
        """Frames that can be written without blocking."""
        return native.write_room(self.handle)

    def queued(self) -> int:
        """Frames already queued for the device but not played yet."""
        return max(0, self.capacity_frames - self.room())

    def flush(self) -> None:
        """Drop everything queued for playback, this millisecond."""
        self.flushes += 1
        native.flush(self.handle)

    def flush_ms(self) -> float:
        """How much audio a flush would throw away right now."""
        return 1000.0 * self.queued() / max(1, self.rate)


# --------------------------------------------------------------------------- wav glue


def decode_audio(data: bytes | bytearray | memoryview) -> tuple[bytes, int, int]:
    """WAV / MP3 / FLAC bytes in memory -> (s16le pcm, rate, channels)."""
    return native.decode(data)


def pcm_to_wav(pcm16: bytes | bytearray | memoryview, rate: int, channels: int = 1) -> bytes:
    """s16le PCM -> a complete WAV file in memory (miniaudio's own writer)."""
    return native.encode_wav(pcm16, int(rate), int(channels))


def wav_to_pcm(data: bytes | bytearray | memoryview) -> tuple[bytes, int, int]:
    """Alias for decode_audio(), for readers who expect the symmetric name."""
    return decode_audio(data)


def pcm_frames(data: bytes | bytearray | memoryview, rate: int, channels: int = 1) -> int:
    return len(bytes(data)) // (2 * max(1, int(channels)))


def pcm_ms(data: bytes | bytearray | memoryview, rate: int, channels: int = 1) -> float:
    return 1000.0 * pcm_frames(data, rate, channels) / max(1, int(rate))
