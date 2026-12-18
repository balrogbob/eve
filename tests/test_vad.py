"""The VAD: where an utterance starts, ends, and gets split."""

from __future__ import annotations

import math
import struct

from eve import media as M
from eve.vad import FRAME_MS, HANGOVER_MS, PREROLL_MS, Vad, split_long


def silence(seconds: float, rate: int = 16000, noise: int = 40) -> bytes:
    frames = int(rate * seconds)
    return b"".join(struct.pack("<h", noise if i % 7 else -noise) for i in range(frames))


def tone(seconds: float, rate: int = 16000, amplitude: int = 12000) -> bytes:
    frames = int(rate * seconds)
    return b"".join(struct.pack("<h", int(amplitude * math.sin(2 * math.pi * 300 * i / rate)))
                    for i in range(frames))


def feed(vad: Vad, pcm: bytes) -> list[dict]:
    events, step = [], int(FRAME_MS * 16) * 2
    for i in range(0, len(pcm), step):
        events.extend(vad.push(pcm[i:i + step]))
    return events


def test_one_utterance_between_silences():
    vad = Vad(gain_db=8.0)
    pcm = silence(0.6) + tone(0.8) + silence(1.6)
    events = feed(vad, pcm)
    assert len(events) == 1
    event = events[0]
    assert 700 <= event["ms"] <= 1500
    assert event["continues"] is False
    assert M.pcm_rms(event["pcm"]) > 1000


def test_preroll_catches_the_onset():
    vad = Vad(gain_db=8.0)
    tone_only = tone(0.8)
    events = feed(vad, silence(0.4) + tone_only + silence(1.2))
    assert len(events) == 1
    assert len(events[0]["pcm"]) > len(tone_only)  # the attack is not clipped
    assert PREROLL_MS > 0


def test_two_utterances_split_by_a_long_pause():
    vad = Vad(gain_db=8.0)
    pcm = silence(0.4) + tone(0.5) + silence(1.5) + tone(0.5) + silence(1.5)
    events = feed(vad, pcm)
    assert len(events) == 2
    assert all(not e["continues"] for e in events)


def test_hangover_keeps_the_word_tail():
    vad = Vad(gain_db=8.0)
    events = feed(vad, silence(0.3) + tone(0.6) + silence(1.0))
    event = events[0]
    assert 480 <= event["speech_ms"] <= 720, "speech length is measured without the padding"
    tail = event["ms"] - event["speech_ms"] - event["preroll_ms"]
    assert 90 <= tail <= 420, "the trailing silence is trimmed, not kept whole"
    assert event["ms"] < 600 + PREROLL_MS + 500


def test_max_utterance_splits_and_flags_continues():
    vad = Vad(gain_db=8.0, max_utter_s=1.0)
    events = feed(vad, silence(0.3) + tone(3.2) + silence(1.2))
    assert events, "a long utterance must produce events"
    assert events[0]["continues"] is True
    assert events[0]["ms"] <= 1200
    assert not events[-1]["continues"]


def test_noise_floor_tracks_hiss():
    vad = Vad(gain_db=8.0)
    feed(vad, silence(1.0, noise=2000) + tone(0.5, amplitude=20000) + silence(1.0, noise=2000))
    assert vad.noise_db > -50  # hiss raised the floor
    loud = Vad(gain_db=8.0)
    feed(loud, silence(0.6) + tone(0.6, amplitude=20000) + silence(1.2))
    assert loud.noise_db < -40  # a quiet room keeps a low floor


def test_barge_gate_is_higher():
    vad = Vad(gain_db=8.0, barge_gain_db=25.0)
    vad.noise_db = -50.0
    assert vad.threshold(barge=True) > vad.threshold(barge=False)


def test_short_events_are_flagged():
    vad = Vad(gain_db=8.0)
    events = feed(vad, silence(0.4) + tone(0.1) + silence(1.2))
    assert events, "a 100 ms click is still detected as sound"
    assert events[0]["speech_ms"] < 300
    assert vad.too_short(events[0]) is True
    long_vad = Vad(gain_db=8.0)
    kept = feed(long_vad, silence(0.4) + tone(0.8) + silence(1.2))
    assert long_vad.too_short(kept[0]) is False


def test_split_long_helper_covers_the_audio():
    vad = Vad(gain_db=8.0, max_utter_s=10.0)
    events = feed(vad, silence(0.3) + tone(4.0) + silence(1.2))
    parts = split_long(events[0], 1500)
    assert b"".join(p["pcm"] for p in parts) == events[0]["pcm"]
    assert parts[-1]["continues"] is False
    assert all(p["ms"] <= 1600 for p in parts)
