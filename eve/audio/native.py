"""ctypes binding for the native audio DLL (native/eve_audio.h, built into bin/eve_audio.dll).

Nothing here depends on the rest of Eve: import this module from anywhere. Every symbol of the
frozen C ABI is declared with argtypes/restypes, char* returns are decoded by hand, and any
non-zero result comes back as an EveAudioError carrying ea_last_error() text.

available() is how the rest of Eve degrades when the DLL has not been built yet.
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading
from pathlib import Path

# ea_kind values (frozen).
EA_CAPTURE = 1
EA_PLAYBACK = 2
EA_LOOPBACK = 4
EA_DUPLEX = 8

# Sample formats (frozen): 0 = float32, 1 = signed 16 bit little endian.
EA_FORMAT_F32 = 0
EA_FORMAT_S16 = 1

# ea_context_init() backend mask; 0 = auto (wasapi, dsound, winmm).
EA_BACKEND_WASAPI = 1
EA_BACKEND_DSOUND = 2
EA_BACKEND_WINMM = 4
EA_BACKEND_NULL = 8

BYTES_PER_SAMPLE = {EA_FORMAT_F32: 4, EA_FORMAT_S16: 2}

BIN_DIR = Path(__file__).resolve().parent / "bin"
BUILD_HINT = "build it first: pwsh -NoProfile -File scripts/build_audio.ps1"

if os.name == "nt":
    DLL_PATH = BIN_DIR / "eve_audio.dll"
elif sys.platform == "darwin":
    DLL_PATH = BIN_DIR / "libeve_audio.dylib"
else:
    DLL_PATH = BIN_DIR / "libeve_audio.so"

_I32 = ctypes.c_int32
_VOID_P = ctypes.c_void_p
_CHAR_P = ctypes.POINTER(ctypes.c_char)

# name -> ([argtypes], restype). ea_last_error/ea_version_string return const char*, which we read
# through c_void_p so the decode is explicit and a NULL pointer cannot raise inside ctypes.
_SIGNATURES: dict[str, tuple[list, object]] = {
    "ea_context_init":     ([_I32], _I32),
    "ea_context_uninit":   ([], None),
    "ea_version_string":   ([], _VOID_P),
    "ea_is_loopback_supported": ([], _I32),
    "ea_device_count":     ([_I32], _I32),
    "ea_device_get":       ([_I32, _I32, _CHAR_P, _I32, _CHAR_P, _I32, ctypes.POINTER(_I32)], _I32),
    "ea_device_find":      ([_CHAR_P, _I32, _CHAR_P, _I32], _I32),
    "ea_stream_open":      ([_I32, ctypes.c_char_p, _I32, _I32, _I32], _I32),
    "ea_stream_start":     ([_I32], _I32),
    "ea_stream_stop":      ([_I32], _I32),
    "ea_stream_close":     ([_I32], None),
    "ea_read":             ([_I32, _CHAR_P, _I32], _I32),
    "ea_read_poll":        ([_I32, ctypes.POINTER(_I32)], _I32),
    "ea_write":            ([_I32, _CHAR_P, _I32], _I32),
    "ea_write_room":       ([_I32, ctypes.POINTER(_I32)], _I32),
    "ea_flush":            ([_I32], _I32),
    "ea_stream_rate":      ([_I32], _I32),
    "ea_resample":         ([_CHAR_P, _I32, _I32, ctypes.POINTER(_VOID_P), _I32, _I32, _I32], _I32),
    "ea_decode":           ([_CHAR_P, _I32, ctypes.POINTER(_I32), ctypes.POINTER(_I32),
                            ctypes.POINTER(_I32), ctypes.POINTER(_VOID_P)], _I32),
    "ea_encode_wav":       ([_CHAR_P, _I32, _I32, _I32, ctypes.POINTER(_VOID_P),
                            ctypes.POINTER(_I32)], _I32),
    "ea_free":             ([_VOID_P], None),
    "ea_last_error":       ([], _VOID_P),
}


class EveAudioError(RuntimeError):
    """Any failing native call. `code` is the miniaudio ma_result."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


_lock = threading.Lock()
_lib: ctypes.CDLL | None = None
_load_error: str = ""


def _load() -> ctypes.CDLL:
    global _lib, _load_error

    if _lib is not None:
        return _lib
    with _lock:
        if _lib is not None:
            return _lib
        if not DLL_PATH.exists():
            _load_error = f"{DLL_PATH} not found - {BUILD_HINT}"
            raise EveAudioError(_load_error)
        try:
            if os.name == "nt" and hasattr(os, "add_dll_directory"):
                with os.add_dll_directory(str(BIN_DIR)):
                    lib = ctypes.CDLL(str(DLL_PATH))
            else:
                lib = ctypes.CDLL(str(DLL_PATH))
        except OSError as exc:
            _load_error = f"cannot load {DLL_PATH}: {exc}"
            raise EveAudioError(_load_error) from exc
        for name, (argtypes, restype) in _SIGNATURES.items():
            try:
                fn = getattr(lib, name)
            except AttributeError as exc:
                _load_error = f"{DLL_PATH} is missing the {name} symbol: {exc}"
                raise EveAudioError(_load_error) from exc
            fn.argtypes = argtypes
            fn.restype = restype
        _lib = lib
        _load_error = ""
        return lib


def available() -> tuple[bool, str]:
    """(True, dll path) when the native library is usable, else (False, why not)."""
    try:
        lib = _load()
    except EveAudioError as exc:
        return False, str(exc)
    return True, _text(lib.ea_version_string())


def library() -> ctypes.CDLL:
    """The loaded CDLL with every signature declared. Raises EveAudioError when absent."""
    return _load()


def last_error() -> str:
    try:
        return _text(_lib.ea_last_error()) if _lib is not None else ""
    except Exception:
        return ""


def _text(ptr: int | None) -> str:
    """const char* -> str, tolerating NULL and non-UTF-8 bytes."""
    if not ptr:
        return ""
    return ctypes.string_at(ptr).decode("utf-8", "replace")


def _buffer_text(buf: ctypes.Array) -> str:
    raw = buf.raw
    end = raw.find(b"\0")
    if end >= 0:
        raw = raw[:end]
    return raw.decode("utf-8", "replace")


def _check(result: int, where: str) -> int:
    if result != 0:
        detail = last_error()
        raise EveAudioError(f"{where} failed: {detail or 'no detail from the native library'}",
                            code=result)
    return result


def _take(ptr: ctypes.c_void_p, size: int) -> bytes:
    """Copy a malloc'd native buffer into Python bytes and hand it back with ea_free()."""
    try:
        return ctypes.string_at(ptr, size)
    finally:
        _lib.ea_free(ptr)


def bytes_per_frame(channels: int, fmt: int = EA_FORMAT_S16) -> int:
    return max(1, int(channels)) * BYTES_PER_SAMPLE[int(fmt)]


# --------------------------------------------------------------------------- context


def context_init(backend_mask: int = 0) -> None:
    lib = _load()
    _check(lib.ea_context_init(int(backend_mask)), "ea_context_init")


def context_uninit() -> None:
    if _lib is None:
        return
    _lib.ea_context_uninit()


def version_string() -> str:
    lib = _load()
    return _text(lib.ea_version_string())


def is_loopback_supported() -> bool:
    """True when WASAPI duplicated-output capture is available on this context."""
    lib = _load()
    return lib.ea_is_loopback_supported() == 0


# --------------------------------------------------------------------------- devices


def device_count(kind: int) -> int:
    lib = _load()
    return max(0, int(lib.ea_device_count(int(kind))))


def device_get(kind: int, index: int) -> tuple[str, str, bool]:
    """(id, name, is_default) for one device. Raises when the index is out of range."""
    lib = _load()
    id_buf = ctypes.create_string_buffer(1024)
    name_buf = ctypes.create_string_buffer(512)
    default = _I32(0)
    _check(lib.ea_device_get(int(kind), int(index), id_buf, len(id_buf), name_buf, len(name_buf),
                             ctypes.byref(default)), "ea_device_get")
    return _buffer_text(id_buf), _buffer_text(name_buf), bool(default.value)


def list_devices(kind: int) -> list[dict]:
    """[{id, name, is_default}] for one ea_kind."""
    lib = _load()
    out = []
    for i in range(device_count(kind)):
        dev_id, name, is_default = device_get(kind, i)
        out.append({"id": dev_id, "name": name, "is_default": is_default})
    return out


def device_find(name_substring: str, kind: int) -> str:
    """Device id for the first case-insensitive substring match on the device name."""
    lib = _load()
    id_buf = ctypes.create_string_buffer(1024)
    _check(lib.ea_device_find(str(name_substring).encode("utf-8"), int(kind), id_buf, len(id_buf)),
           "ea_device_find")
    return _buffer_text(id_buf)


# --------------------------------------------------------------------------- streams


def stream_open(kind: int, device_id: str | None, sample_rate: int, channels: int,
                fmt: int = EA_FORMAT_S16) -> int:
    """Positive handle. `device_id` may be None for the system default for that kind."""
    lib = _load()
    encoded = device_id.encode("utf-8") if device_id else None
    handle = lib.ea_stream_open(int(kind), encoded, int(sample_rate), int(channels), int(fmt))
    if handle <= 0:
        _check(handle, "ea_stream_open")
    return int(handle)


def stream_start(handle: int) -> None:
    _check(_load().ea_stream_start(int(handle)), "ea_stream_start")


def stream_stop(handle: int) -> None:
    _check(_lib.ea_stream_stop(int(handle)), "ea_stream_stop")


def stream_close(handle: int) -> None:
    if _lib is not None and handle:
        _lib.ea_stream_close(int(handle))


def stream_rate(handle: int) -> int:
    rate = int(_load().ea_stream_rate(int(handle)))
    if rate <= 0:
        _check(rate, "ea_stream_rate")
    return rate


def read(handle: int, n_frames: int) -> bytes:
    """Blocks until n_frames are in hand.

    Raises EveAudioError on MA_NO_DATA_AVAILABLE (the stream stopped first) or MA_TIMEOUT (the
    device went 10 s without a single frame).
    """
    lib = _load()
    size = frame_size(handle) * max(0, int(n_frames))
    buf = ctypes.create_string_buffer(size + 4)
    _check(lib.ea_read(int(handle), buf, int(n_frames)), "ea_read")
    return buf.raw[:size]


def read_poll(handle: int) -> int:
    lib = _load()
    frames = _I32(0)
    _check(lib.ea_read_poll(int(handle), ctypes.byref(frames)), "ea_read_poll")
    return int(frames.value)


def write(handle: int, pcm: bytes | bytearray | memoryview) -> None:
    """Blocks until every frame is handed to the device, unless a flush drops the remainder."""
    lib = _load()
    data = bytes(pcm)
    n_frames = len(data) // _frame_size[handle]
    if n_frames <= 0:
        return
    _check(lib.ea_write(int(handle), data, int(n_frames)), "ea_write")


def write_room(handle: int) -> int:
    lib = _load()
    frames = _I32(0)
    _check(lib.ea_write_room(int(handle), ctypes.byref(frames)), "ea_write_room")
    return int(frames.value)


def flush(handle: int) -> None:
    _check(_load().ea_flush(int(handle)), "ea_flush")


# Streams are plain int handles, so the frame size has to be remembered next to them.
_frame_size: dict[int, int] = {}


def open_stream(kind: int, sample_rate: int, channels: int, fmt: int = EA_FORMAT_S16,
                device_id: str | None = None) -> int:
    """stream_open() plus the bookkeeping read()/write() need to size their buffers."""
    handle = stream_open(kind, device_id, sample_rate, channels, fmt)
    _frame_size[handle] = bytes_per_frame(channels, fmt)
    _stream_kind[handle] = int(kind)
    return handle


_stream_kind: dict[int, int] = {}


def frame_size(handle: int) -> int:
    return _frame_size.get(int(handle), 2)


def is_capture(handle: int) -> bool:
    return bool(_stream_kind.get(int(handle), 0) & (EA_CAPTURE | EA_LOOPBACK | EA_DUPLEX))


def close_stream(handle: int) -> None:
    stream_close(handle)
    _frame_size.pop(int(handle), None)
    _stream_kind.pop(int(handle), None)


# --------------------------------------------------------------------------- offline


def resample(src: bytes | bytearray | memoryview, src_frames: int, src_rate: int,
             dst_rate: int, channels: int, fmt: int = EA_FORMAT_S16) -> bytes:
    lib = _load()
    data = bytes(src)
    dst = _VOID_P()
    _check(lib.ea_resample(data, int(src_frames), int(src_rate), ctypes.byref(dst), int(dst_rate),
                           int(channels), int(fmt)), "ea_resample")
    frames = -(-int(src_frames) * int(dst_rate) // int(src_rate))
    return _take(dst, max(1, frames) * bytes_per_frame(channels, fmt))


def decode(data: bytes | bytearray | memoryview) -> tuple[bytes, int, int]:
    """Any WAV/MP3/FLAC in memory -> (s16 pcm, rate, channels)."""
    lib = _load()
    blob = bytes(data)
    rate, channels, frames, ptr = _I32(), _I32(), _I32(), _VOID_P()
    _check(lib.ea_decode(blob, len(blob), ctypes.byref(rate), ctypes.byref(channels),
                         ctypes.byref(frames), ctypes.byref(ptr)), "ea_decode")
    size = max(0, frames.value) * bytes_per_frame(max(1, channels.value), EA_FORMAT_S16)
    return _take(ptr, size), int(rate.value), int(channels.value)


def encode_wav(pcm: bytes | bytearray | memoryview, rate: int, channels: int) -> bytes:
    lib = _load()
    data = bytes(pcm)
    frames = len(data) // bytes_per_frame(channels, EA_FORMAT_S16)
    ptr, out_len = _VOID_P(), _I32()
    _check(lib.ea_encode_wav(data, int(frames), int(rate), int(channels), ctypes.byref(ptr),
                             ctypes.byref(out_len)), "ea_encode_wav")
    return _take(ptr, max(0, out_len.value))
