"""The training record: one JSONL file per session, media by reference, nothing silently dropped."""

from __future__ import annotations

import json
import time

from conftest import StubBrain
from eve.media import Media
from eve.transcript import Transcript, session_id


def make(cfg, ident="unit-transcript"):
    media = Media(cfg.paths()["media"])
    transcript = Transcript(cfg.paths()["sessions"], ident, media)
    transcript.start({"schema_probe": True, "body": {"model": "eve-omni"}})
    return transcript, media


def records(transcript):
    return [json.loads(line) for line in transcript.path.read_text(encoding="utf-8").splitlines()]


def test_a_session_starts_with_one_meta_line(cfg):
    transcript, media = make(cfg)
    rows = records(transcript)
    assert len(rows) == 1
    meta = rows[0]
    assert meta["type"] == "meta" and meta["schema"] == "eve.transcript/1"
    assert meta["session"] == "unit-transcript"
    assert meta["started"] > 0 and meta["body"]["model"] == "eve-omni"
    assert transcript.path.name.startswith("unit-transcript")


def test_a_full_turn_is_one_line_with_every_stage(cfg):
    transcript, media = make(cfg)
    turn = transcript.begin_turn(source="voice", text="")
    turn.heard({"text": "put the lantern on the bar", "utter_ms": 2130.0, "ms": 912.0,
                "level_db": -18.0, "noise_db": -52.0, "speech_ms": 1900.0, "preroll_ms": 450.0,
                "continues": False},
               "put the lantern on the bar",
               (mic := media.save(b"\x00\x01" * 3000, "mic", "wav")))
    turn.perception({"screen": "a terminal window", "ambience": "a fan hums"})
    turn.world({"rev": 4, "built": True, "objects": [{"id": "lantern_1", "pos": [0.1, 0.9, 0.2]}],
                "lights": [{"id": "light_0", "on": True}], "avatar": {"x": 0.0, "y": 0.0,
                                                                      "holding": "lantern_1"}})
    started = time.time() - 0.04
    turn.step("lift_object", {"id": "lantern_1"}, {"ok": True, "text": "lifted the lantern",
                                                   "ms": 41.2}, started,
              summary="lifted the lantern")
    turn.step("place_object", {"id": "lantern_1", "surface": "bar_counter_1"},
              {"ok": True, "text": "placed on bar_counter_1", "ms": 18.0}, started,
              summary="placed")
    brain = StubBrain([])
    turn.thinking(brain.reply(text="done", model="probe-model", ms=1400.0),
                  [{"role": "system", "content": "you are eve"},
                   {"role": "user", "content": "put the lantern on the bar"}])
    wav = media.save(b"RIFF" + b"\x00" * 40, "speech", "wav")
    turn.spoke({"text": "done", "rate": 24000, "voice": "female", "lang": "en",
                "first_ms": 291.0, "duration_ms": 640.0, "chunks": 5}, wav)
    record = turn.finish("done")

    rows = [r for r in records(transcript) if r["type"] == "turn"]
    assert len(rows) == 1 and rows[0] == record
    t = record
    assert t["source"] == "voice"
    assert t["asr"]["text"] == "put the lantern on the bar"
    assert t["asr"]["duration_ms"] == 2130.0, "the spoken length, not the round trip"
    assert t["asr"]["ms"] == 912.0 and t["asr"]["level_db"] == -18.0
    assert t["asr"]["noise_db"] == -52.0 and t["asr"]["continues"] is False
    assert t["asr"]["wav"] == mic["name"]                       # referenced, not embedded
    assert (media.dir / t["asr"]["wav"]).is_file()
    assert t["perception"]["screen"] == "a terminal window"
    assert t["world"]["rev"] == 4 and t["world"]["objects"][0]["id"] == "lantern_1"
    assert [s["name"] for s in t["steps"]] == ["lift_object", "place_object"]
    assert [s["i"] for s in t["steps"]] == [0, 1], "the brain sees the order"
    first = t["steps"][0]
    assert first["ok"] is True and first["args"] == {"id": "lantern_1"}
    assert first["summary"] == "lifted the lantern"
    assert 0 <= first["ms"] < 5000, "a duration, not a timestamp"
    assert first["error"] is None
    assert t["brain"]["model"] == "probe-model" and t["brain"]["ms"] == 1400.0
    assert t["brain"]["prompt_head"][0]["role"] == "system"
    assert t["out"]["text"] == "done" and t["out"]["wav"] == wav["name"]
    assert t["out"]["rate"] == 24000 and t["out"]["first_ms"] == 291.0
    assert t["interrupted"] is False and not t.get("error")
    assert t["turn_id"] == t["turn_id"] and t["ms"] >= 0


def test_giant_tool_results_are_clipped_not_dropped(cfg):
    transcript, media = make(cfg)
    turn = transcript.begin_turn(source="ui", text="list everything")
    turn.step("list_dir", {"path": "."}, {"ok": True, "text": "x" * 40000, "ms": 3.0},
              time.time() - 0.001)
    record = turn.finish("ok")
    line = transcript.path.read_text(encoding="utf-8").splitlines()[-1]
    assert len(line) < 12000, "a single turn must stay small enough to train on"
    assert len(record["steps"][0]["summary"]) <= 2000, "clipped, but not thrown away"


def test_an_errored_turn_is_kept_with_the_error(cfg):
    transcript, media = make(cfg)
    turn = transcript.begin_turn(source="voice")
    turn.heard({"text": "hello?", "utter_ms": 700.0, "ms": 100.0}, "hello?")
    record = turn.finish("", error="brain is offline")
    assert record["error"] == "brain is offline"
    assert record["asr"]["text"] == "hello?"
    assert record["interrupted"] is False


def test_an_interrupted_turn_says_so(cfg):
    transcript, media = make(cfg)
    turn = transcript.begin_turn(source="voice", text="")
    record = turn.finish("half a sentence", interrupted=True)
    assert record["interrupted"] is True and record["out"]["text"] == "half a sentence"


def test_a_turn_that_cannot_be_json_still_writes(cfg):
    transcript, media = make(cfg)
    turn = transcript.begin_turn(source="ui", text="odd input")
    turn.step("weird", {"bytes": b"\x00\x01"}, {"ok": True, "raw": b"\xff\xfe"}, 1.0)
    record = turn.finish("ok")
    assert record["type"] == "turn"
    assert json.loads(transcript.path.read_text(encoding="utf-8").splitlines()[-1])["type"] == "turn"


def test_events_are_auditable_between_turns(cfg):
    transcript, media = make(cfg)
    transcript.event("barge_in", {"ms": 120})
    transcript.event("world_rebuild", {"asset": "interior/room"})
    rows = [r for r in records(transcript) if r["type"] == "event"]
    assert [r["kind"] for r in rows] == ["barge_in", "world_rebuild"]
    assert rows[0]["data"] == {"ms": 120}


def test_turn_ids_are_sequential_and_unique(cfg):
    transcript, media = make(cfg)
    ids = []
    for i in range(3):
        turn = transcript.begin_turn(source="ui", text=f"t{i}")
        ids.append(turn.finish(f"a{i}")["turn_id"])
    assert len(set(ids)) == 3
    assert [i.split("-")[-1] for i in ids] == ["0001", "0002", "0003"]


def test_listing_and_loading_a_session(cfg):
    transcript, media = make(cfg)
    for i in range(2):
        transcript.begin_turn(source="ui", text=f"q{i}").finish(f"a{i}")
    rows = transcript.load()
    assert [r["type"] for r in rows] == ["meta", "turn", "turn"]
    listing = transcript.list_all()
    mine = next(row for row in listing if row["id"] == "unit-transcript")
    assert mine["turns"] == 2 and mine["bytes"] > 0 and mine["started"] > 0
    assert set(mine) >= {"id", "path", "bytes", "started", "turns", "brain"}
    assert all("id" in row and "turns" in row for row in listing)


def test_two_sessions_do_not_bleed_into_each_other(cfg):
    one, media = make(cfg, "session-one")
    two, _ = make(cfg, "session-two")
    one.begin_turn(source="ui", text="first").finish("a")
    two.begin_turn(source="ui", text="second").finish("b")
    assert [r["in"][0]["text"] for r in one.load() if r["type"] == "turn"] == ["first"]
    assert [r["in"][0]["text"] for r in two.load() if r["type"] == "turn"] == ["second"]


def test_session_ids_sort_chronologically(cfg):
    first, second = session_id(1_700_000_000.0), session_id(1_700_000_001.0)
    assert first < second and len(first) == len(second)
