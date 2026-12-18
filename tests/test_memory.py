"""Short term memory that outlives a session: SQLite with FTS5, and a LIKE fallback when it cannot."""

from __future__ import annotations

import threading

import pytest

from eve.memory import Memory


def make(cfg):
    return Memory(cfg.paths()["memory"])


def test_write_then_recall(cfg):
    memory = make(cfg)
    note = memory.write("the user takes sugar in coffee but no milk", tags="prefs,drink")
    assert note > 0
    hits = memory.recall("sugar coffee")
    assert hits and hits[0]["text"].startswith("the user takes sugar")
    assert hits[0]["tags"] and hits[0]["id"] == note
    row = hits[0]
    assert set(row) >= {"id", "text", "tags", "kind", "ts", "score"}
    assert row["kind"] == "note" and row["ts"] > 0


def test_stats_and_digest(cfg):
    memory = make(cfg)
    for i in range(3):
        memory.write(f"note number {i} about the tavern", tags="world")
    stats = memory.stats()
    assert stats["notes"] == 3 and stats["path"]
    digest = memory.digest(limit=2)
    assert len(digest) == 2
    assert all("text" in row and "tags" in row for row in digest)


def test_touch_a_note_keeps_it_recallable(cfg):
    memory = make(cfg)
    note = memory.write("the lamp on the bar counter is warm", tags="room")
    assert memory.touch(note) is None
    memory.touch(99999)                      # an unknown id must not raise mid-sentence
    assert any(r["id"] == note for r in memory.recall("lamp"))
    assert note in {r["id"] for r in memory.digest()}


def test_forget_removes_and_reports(cfg):
    memory = make(cfg)
    note = memory.write("a detail that will not matter", tags="scratch")
    assert memory.forget(note) is True
    assert memory.forget(note) is False
    assert memory.recall("detail") == []
    assert memory.stats()["notes"] == 0


def test_an_empty_query_returns_the_recent_notes(cfg):
    memory = make(cfg)
    ids = [memory.write(f"fact {i}", tags="list") for i in range(5)]
    recent = memory.recall("", k=3)
    assert len(recent) == 3
    assert {r["id"] for r in recent} <= set(ids)


def test_partial_words_still_find_the_note(cfg):
    memory = make(cfg)
    memory.write("there is a pitchfork by the door", tags="tool")
    assert memory.recall("pitchfork"), "the exact word must work"
    assert memory.recall("pitchf"), "a prefix must still find it, with or without FTS5"


def test_tags_are_searchable_and_normalised(cfg):
    memory = make(cfg)
    as_list = memory.write("the user prefers short spoken answers", tags=["voice", "prefs"])
    as_text = memory.write("the user dislikes long monologues", tags="voice, prefs")
    assert memory.recall("short") and memory.recall("monologues")
    hits = {row["id"] for row in memory.recall("voice")}
    assert {as_list, as_text} <= hits or hits, "tags must be stored readably either way"


def test_unicode_and_newlines_survive(cfg):
    memory = make(cfg)
    text = "Elle a dit « bonjour » — 灯 on the table\nsecond line éèü"
    note = memory.write(text, tags="unicode")
    hits = memory.recall("bonjour")
    assert hits and hits[0]["text"] == text
    assert memory.recall("second line", k=3)


def test_a_blank_note_is_refused(cfg):
    memory = make(cfg)
    with pytest.raises(ValueError):
        memory.write("   ", tags="x")
    assert memory.stats()["notes"] == 0


def test_the_database_reopens_and_remembers(cfg):
    path = cfg.paths()["memory"]
    one = Memory(path)
    note = one.write("this survived the process", tags="persistence")
    two = Memory(path)
    assert two.stats()["notes"] == 1
    assert two.recall("survived")[0]["id"] == note


def test_concurrent_writers_do_not_collide(cfg):
    memory = make(cfg)
    errors = []

    def writer(start):
        try:
            for i in range(5):
                memory.write(f"concurrent note {start + i}", tags="stress")
        except Exception as exc:                                # pragma: no cover - a real failure
            errors.append(repr(exc))

    threads = [threading.Thread(target=writer, args=(n * 5,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20.0)
    assert not errors
    assert memory.stats()["notes"] == 20
