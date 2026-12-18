"""Media store and PCM helpers."""

from __future__ import annotations

import math
import struct

from eve import media as M


def _sine(rate: int, seconds: float, amplitude: int = 12000, freq: float = 440.0) -> bytes:
    frames = int(rate * seconds)
    return b"".join(struct.pack("<h", int(amplitude * math.sin(2 * math.pi * freq * i / rate)))
                    for i in range(frames))


def test_wav_round_trip():
    pcm = _sine(16000, 0.25)
    wav = M.pcm16_to_wav(pcm, 16000)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    back, rate, channels = M.wav_to_pcm16(wav)
    assert (rate, channels) == (16000, 1)
    assert back == pcm


def test_bare_pcm_is_assumed_16k_mono():
    pcm = _sine(16000, 0.05)
    back, rate, channels = M.wav_to_pcm16(pcm)
    assert (rate, channels) == (16000, 1)
    assert back == pcm


def test_resample_ratio_and_bounds():
    pcm = _sine(16000, 1.0)
    up = M.resample_pcm16(pcm, 16000, 24000)
    assert abs(len(up) - len(pcm) * 1.5) < 64
    assert max(abs(s) for s in struct.unpack(f"<{len(up) // 2}h", up)) <= 32767
    assert M.resample_pcm16(pcm, 16000, 16000) == pcm


def test_levels():
    assert M.level_db(b"\x00\x00" * 480) == -120.0
    loud = M.level_db(_sine(16000, 0.1, amplitude=20000))
    quiet = M.level_db(_sine(16000, 0.1, amplitude=1000))
    assert loud > quiet + 15


def test_chunks_are_whole_frames():
    pcm = _sine(24000, 1.0)
    chunks = M.pcm_b64_chunks(pcm, 24000, chunk_ms=120)
    assert len(chunks) == 9 or len(chunks) == 8  # 1000 ms / 120 ms, last one short
    assert chunks[0]["seq"] == 0
    assert chunks[0]["frames"] == 2880
    assert sum(c["frames"] for c in chunks) == len(pcm) // 2
    assert M.unb64(chunks[0]["pcm_b64"]) == pcm[: chunks[0]["frames"] * 2]


def test_ms_frames_helpers():
    assert M.ms_to_frames(120, 16000) == 1920
    assert M.frames_to_ms(2880, 24000) == 120.0


def test_media_save_and_lookup(tmp_path):
    store = M.Media(tmp_path)
    ref = store.save(b"\x89PNG\r\n\x1a\n" + b"0" * 20, "screen")
    assert ref["name"].endswith(".png")
    assert ref["url"].startswith("/api/media/")
    assert store.read(ref["name"])[:8] == b"\x89PNG\r\n\x1a\n"
    assert store.path_for(ref["name"]).is_file()


def test_media_named_and_unsafe(tmp_path):
    store = M.Media(tmp_path)
    ref = store.save(b"glTF", "obj", "glb", name="obj_items_tool_lantern_3.glb")
    assert ref["name"] == "obj_items_tool_lantern_3.glb"
    sneaky = store.save(b"x", "kind", "bin", name="../evil")
    assert "/" not in sneaky["name"] and ".." not in sneaky["name"]
    assert (store.dir / sneaky["name"]).is_file()
    try:
        store.path_for("../nonexistent")
    except (FileNotFoundError, ValueError):
        pass
    else:
        raise AssertionError("a path traversal name must not reach outside the media dir")


def test_guess_ext(tmp_path):
    assert M._guess_ext(M.pcm16_to_wav(b"\x00\x00", 8000)) == "wav"
    assert M._guess_ext(b"\x89PNG\r\n\x1a\n") == "png"
    assert M._guess_ext(b"\xff\xd8\xff\xe0") == "jpg"
    assert M._guess_ext(b"glTF\x02") == "glb"
    assert M._guess_ext(b"RIFF\x00\x00\x00\x00AVI ") == "bin"


def test_downscale_image_shrinks_and_reencodes(tmp_path):
    Image = pytest_import()
    img = Image.new("RGB", (1920, 1080), (30, 60, 90))
    raw = img.save(tmp_path / "in.png", "PNG") or (tmp_path / "in.png").read_bytes()
    data, mime = M.downscale_image(raw, max_w=1280)
    assert mime == "image/jpeg"
    out = Image.open(__import__("io").BytesIO(data))
    assert out.width == 1280 and out.height == 720
    assert len(data) < len(raw)


def pytest_import():
    from PIL import Image
    return Image
