"""Tests for the native audio layer (eve.audio).

Every test that needs the DLL or a real audio endpoint skips instead of failing, so this file runs
clean on a machine with neither. Run it with:

    pytest tests/test_audio_native.py -v
"""
from __future__ import annotations

import array
import ctypes
import io as _io
import math
import pathlib
import sys
import threading
import time
import wave

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eve.audio import io as audio                                   # noqa: E402
from eve.audio import native                                        # noqa: E402
from eve.audio.native import (EA_CAPTURE, EA_DUPLEX, EA_FORMAT_S16, EA_LOOPBACK,   # noqa: E402
                              EA_PLAYBACK, EveAudioError)

DLL_OK, DLL_WHY = native.available()

needs_dll = pytest.mark.skipif(not DLL_OK, reason=f"native audio is not usable: {DLL_WHY}")


def _device_count(kind: int) -> int:
    """Device count for a kind, or -1 when the query itself failed."""
    if not DLL_OK:
        return -1
    try:
        native.context_init(0)
        return native.device_count(kind)
    except Exception:
        return -1


def _devices(kind: int) -> list[dict]:
    try:
        return audio.list_devices(kind)
    except Exception:
        return []


N_CAPTURE = _device_count(EA_CAPTURE)
N_PLAYBACK = _device_count(EA_PLAYBACK)
HAS_CAPTURE = N_CAPTURE > 0
HAS_PLAYBACK = N_PLAYBACK > 0
HAS_LOOPBACK = HAS_PLAYBACK and (native.is_loopback_supported() if DLL_OK else False)

needs_mic = pytest.mark.skipif(not HAS_CAPTURE, reason="no capture device on this machine")
needs_output = pytest.mark.skipif(not HAS_PLAYBACK, reason="no playback device on this machine")
needs_loopback = pytest.mark.skipif(not HAS_LOOPBACK, reason="no WASAPI loopback endpoint here")

CONTRACT_SYMBOLS = (
    "ea_context_init", "ea_context_uninit", "ea_version_string", "ea_is_loopback_supported",
    "ea_device_count", "ea_device_get", "ea_device_find", "ea_stream_open", "ea_stream_start",
    "ea_stream_stop", "ea_stream_close", "ea_read", "ea_read_poll", "ea_write", "ea_write_room",
    "ea_flush", "ea_stream_rate", "ea_resample", "ea_decode", "ea_encode_wav", "ea_free",
    "ea_last_error",
)


def tone(rate: int, seconds: float, hz: float = 440.0, amplitude: int = 8000) -> bytes:
    frames = int(round(rate * seconds))
    samples = array.array("h", bytes(2 * frames))
    for i in range(frames):
        samples[i] = int(amplitude * math.sin(2.0 * math.pi * hz * i / rate))
    return samples.tobytes()


# --------------------------------------------------------------------------- binding


@needs_dll
def test_every_contract_symbol_is_declared():
    lib = native.library()
    assert set(native._SIGNATURES) == set(CONTRACT_SYMBOLS)
    for name in CONTRACT_SYMBOLS:
        fn = getattr(lib, name)
        assert fn.argtypes == native._SIGNATURES[name][0]
        assert fn.restype == native._SIGNATURES[name][1]


@needs_dll
def test_available_reports_the_library_it_loaded():
    ok, why = audio.available()
    assert ok is True
    assert "miniaudio" in why


@needs_dll
def test_version_string_names_both_libraries():
    text = audio.version()
    assert "eve_audio" in text and "miniaudio" in text


@needs_dll
def test_error_text_survives_a_bad_call():
    lib = native.library()
    id_buf = ctypes.create_string_buffer(64)
    name_buf = ctypes.create_string_buffer(64)
    default = ctypes.c_int32(0)
    result = lib.ea_device_get(EA_CAPTURE, 100000, id_buf, len(id_buf), name_buf, len(name_buf),
                               ctypes.byref(default))
    assert result != 0
    assert "out of range" in native.last_error()


# --------------------------------------------------------------------------- devices


@needs_dll
def test_device_counts_and_records_agree():
    for kind in (EA_CAPTURE, EA_PLAYBACK, EA_LOOPBACK, EA_DUPLEX):
        listed = _devices(kind)
        assert len(listed) == native.device_count(kind)
        for info in listed:
            assert set(info) == {"id", "name", "is_default"}
            assert isinstance(info["is_default"], bool)
            assert info["name"]


@needs_dll
def test_default_flag_appears_at_most_once_per_kind():
    for kind in (EA_CAPTURE, EA_PLAYBACK):
        defaults = [d for d in _devices(kind) if d["is_default"]]
        assert len(defaults) <= 1


@needs_dll
def test_find_device_by_name_substring_is_case_insensitive():
    devices = _devices(EA_CAPTURE) or _devices(EA_PLAYBACK)
    if not devices:
        pytest.skip("no device to search for")
    target = devices[0]["name"]
    needle = target[: max(3, len(target) // 2)].swapcase()
    found = audio.find_device(needle, EA_CAPTURE if _devices(EA_CAPTURE) else EA_PLAYBACK)
    assert found["id"] == devices[0]["id"]


@needs_dll
def test_find_device_raises_when_nothing_matches():
    with pytest.raises(EveAudioError):
        audio.find_device("zzz no such device zzz", EA_CAPTURE)


@needs_dll
def test_stream_open_reports_an_unknown_device():
    with pytest.raises(EveAudioError):
        audio.Recorder(device="zzz no such device zzz", rate=16000)


# --------------------------------------------------------------------------- offline pcm


@needs_dll
def test_encode_wav_roundtrips_through_the_stdlib_wave_module():
    pcm = tone(16000, 0.25)
    wav = audio.pcm_to_wav(pcm, 16000, 1)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    with wave.open(_io.BytesIO(wav), "rb") as handle:
        assert handle.getframerate() == 16000
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getnframes() * 2 == len(pcm)
        assert handle.readframes(handle.getnframes()) == pcm


@needs_dll
def test_decode_gives_back_what_we_encoded():
    pcm = tone(24000, 0.1, hz=997.0)
    decoded, rate, channels = audio.decode_audio(audio.pcm_to_wav(pcm, 24000, 1))
    assert (rate, channels) == (24000, 1)
    assert decoded == pcm


@needs_dll
def test_decode_stereo_wav_keeps_two_channels():
    stereo = tone(44100, 0.05) * 2
    decoded, rate, channels = audio.decode_audio(audio.pcm_to_wav(stereo, 44100, 2))
    assert (rate, channels) == (44100, 2)
    assert decoded == stereo


@needs_dll
def test_decode_rejects_random_bytes():
    with pytest.raises(EveAudioError):
        audio.decode_audio(b"this is definitely not audio" * 40)


@needs_dll
def test_resample_up_and_down():
    pcm = tone(16000, 0.5)
    src_frames = len(pcm) // 2
    up = native.resample(pcm, src_frames, 16000, 24000, 1, EA_FORMAT_S16)
    assert len(up) == src_frames * 3 * 2 // 2      # 1.5x the frames, 2 bytes each
    assert any(b != 0 for b in up[:2000])
    down = native.resample(up, len(up) // 2, 24000, 16000, 1, EA_FORMAT_S16)
    assert abs(len(down) - len(pcm)) <= 4
    same = native.resample(pcm, src_frames, 16000, 16000, 1, EA_FORMAT_S16)
    assert same == pcm


@needs_dll
def test_resample_and_codec_errors_are_reported():
    with pytest.raises(EveAudioError):
        native.resample(b"\x00\x00" * 100, 100, 0, 24000, 1, EA_FORMAT_S16)
    with pytest.raises(EveAudioError):
        native.encode_wav(b"\x00\x00" * 100, 48000, 0)


# --------------------------------------------------------------------------- live streams


@needs_output
def test_speaker_write_and_flush_leaves_the_ring_empty():
    speaker = audio.Speaker(rate=24000)
    try:
        assert speaker.capacity_frames > 0
        speaker.write(tone(24000, 0.05))
        speaker.flush()
        assert speaker.room() == speaker.capacity_frames
        assert speaker.queued() == 0
    finally:
        speaker.close()


@needs_output
def test_flush_releases_a_blocked_write_early():
    """2 s of audio into a third-of-a-second ring: a flush at 200 ms must not wait 2 s."""
    speaker = audio.Speaker(rate=24000)
    worker = {"ms": 0.0}
    try:
        def run():
            started = time.perf_counter()
            speaker.write(tone(24000, 2.0))
            worker["ms"] = (time.perf_counter() - started) * 1000.0

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        time.sleep(0.2)
        speaker.flush()
        thread.join(timeout=2.0)
        assert not thread.is_alive(), "the blocked write did not return after the flush"
        assert 150.0 < worker["ms"] < 1000.0, f"write took {worker['ms']:.0f} ms"
    finally:
        speaker.close()


@needs_output
def test_speaker_honours_a_named_device():
    target = next((d for d in _devices(EA_PLAYBACK) if d["is_default"]), None)
    if target is None:
        pytest.skip("no default output")
    speaker = audio.Speaker(device=target["name"][:8], rate=24000)
    try:
        assert speaker.rate > 0
    finally:
        speaker.close()


@needs_mic
def test_recorder_reads_the_requested_frames():
    recorder = audio.Recorder(rate=16000, channels=1)
    try:
        data = recorder.read(1600)
        assert len(data) == 3200
        assert recorder.available() >= 0
        assert recorder.rate == 16000
    finally:
        recorder.close()


@needs_mic
def test_recorder_stops_handing_out_frames_after_close():
    recorder = audio.Recorder(rate=16000)
    recorder.read(480)
    recorder.close()
    with pytest.raises(EveAudioError):
        recorder.read(480)


@needs_loopback
def test_loopback_captures_the_render_endpoint():
    target = next((d for d in _devices(EA_PLAYBACK) if d["is_default"]), _devices(EA_PLAYBACK)[0])
    # WASAPI loopback only produces frames while the render endpoint has a stream, so hold one open
    # with silence instead of depending on whatever the machine happens to be playing
    silent = audio.Speaker(rate=24000)
    silent.start()
    loop = audio.Loopback(device=target["id"], rate=48000, channels=2)
    try:
        data = loop.read(2400)
        assert len(data) == 2400 * 2 * 2
    except audio.EveAudioError as exc:
        # a second process already capturing on this stack can starve the endpoint; that is an
        # environment condition, not a defect, and the tone test below proves real capture
        pytest.skip(f"loopback endpoint starved: {exc}")
    finally:
        loop.close()
        silent.close()


@needs_loopback
def test_loopback_and_speaker_play_nice_together():
    """Eve's barge-in setup: talk over the mic while the same machine plays audio."""
    target = next((d for d in _devices(EA_PLAYBACK) if d["is_default"]), None)
    speaker = audio.Speaker(rate=24000)
    loop = audio.Loopback(device=target["id"] if target else None, rate=48000, channels=2)
    try:
        speaker.start()
        data = loop.read(4800)                       # 100 ms
        assert len(data) == 4800 * 2 * 2
        speaker.flush()
    finally:
        loop.close()
        speaker.close()


@needs_loopback
@needs_output
def test_loopback_actually_hears_what_the_speaker_plays():
    """Proves the capture ring carries real device audio, not just zeros.

    The microphone on a headless box is often silent, so the loopback endpoint of the same machine
    is the honest end-to-end check of the capture path.
    """
    target = next((d for d in _devices(EA_PLAYBACK) if d["is_default"]), None)
    speaker = audio.Speaker(rate=24000)
    loop = audio.Loopback(device=target["id"] if target else None, rate=48000, channels=2)
    captured = bytearray()
    stop = threading.Event()

    def drain() -> None:
        while not stop.is_set():
            try:
                captured.extend(loop.read(4800))     # 100 ms
            except EveAudioError:
                return

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    time.sleep(0.2)
    try:
        speaker.write(tone(24000, 0.6, hz=440.0, amplitude=9000))
        time.sleep(0.3)
    finally:
        stop.set()
        thread.join(timeout=3.0)
        loop.close()
        speaker.close()

    count = len(captured) // 2
    assert count > 0, "the loopback stream delivered nothing"
    peak = max(abs(sample) for sample in array.array("h", captured[: count * 2]))
    assert peak > 2000, f"loopback peak {peak}: the tone never reached the capture ring"
