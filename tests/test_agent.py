"""The agent loop: tool calling, the voice pipeline, history hygiene and the transcript record."""

from __future__ import annotations

import json
import time

from conftest import StubBrain, StubBridge, StubOmni
from eve.agent import Agent, Voice
from eve.brain import Reply
from eve.media import Media
from eve.memory import Memory
from eve.tools import Tools
from eve.transcript import Transcript
from eve.world import World


def make(cfg, replies, events, world_props=2):
    media = Media(cfg.paths()["media"])
    world = World(cfg, media, StubBridge(), emit=lambda e, d: events.append((e, d)))
    if world_props:
        world.build(prop_count=world_props)
    omni = StubOmni()
    brain = StubBrain(replies)
    memory = Memory(cfg.paths()["memory"])
    transcript = Transcript(cfg.paths()["sessions"], "unit-session", media)
    transcript.start({"unit": True})
    emit = lambda event, data: events.append((event, data))  # noqa: E731
    tools = Tools(cfg, omni, world, memory, media, emit=emit, audio=None)
    voice = Voice(cfg, omni, media, emit=emit)
    voice._audio_io = False  # never open real hardware in a unit test
    agent = Agent(cfg, omni, brain, tools, world, memory, transcript, voice=voice, emit=emit)
    tools.speaker = agent.speak
    return agent, brain, omni, world, tools, media, transcript, events


def names(events):
    return [e for e, _ in events]


def tool_call(name, arguments, call_id="call_1"):
    return Reply(text="", tool_calls=[{"id": call_id, "name": name, "arguments": arguments}],
                 model="stub", finish_reason="tool_calls", ms=5.0)


def test_plain_reply_is_stored_streamed_and_spoken(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(
        cfg, [Reply(text="Two spoken sentences. Nothing else.", model="stub")], events)
    result = agent.run_turn(text="what is on the table?", source="ui")
    assert result["reply"].startswith("Two spoken")
    assert result["spoken"] is True and not result["interrupted"]
    for event in ("chat_user", "chat_agent", "speech_start", "speech_chunk", "speech_end"):
        assert event in names(events), event
    start = next(d for e, d in events if e == "speech_start")
    assert start["text"].startswith("Two spoken") and start["rate"] == 24000
    chunks = [d for e, d in events if e == "speech_chunk"]
    assert chunks and chunks[0]["seq"] == 0
    assert from_b64(chunks[0]["pcm_b64"])
    end = next(d for e, d in events if e == "speech_end")
    assert end["wav_url"].startswith("/api/media/") and end["duration_ms"] > 0
    wav = media.read(end["wav_url"].split("/")[-1])
    assert wav[:4] == b"RIFF"
    # history: the user message and the assistant answer, nothing else
    assert [m["role"] for m in agent.history] == ["user", "assistant"]
    record = last_turn(transcript)
    assert record["out"]["text"].startswith("Two spoken")
    assert record["out"]["wav"].endswith(".wav")
    assert record["source"] == "ui" and record["ms"] >= 0
    assert record["brain"]["model"] == "stub"
    assert record["world"]["objects"], "the world state is captured with the turn"


def from_b64(text):
    import base64
    return base64.b64decode(text)


def last_turn(transcript):
    records = transcript.load()
    return next(r for r in reversed(records) if r["type"] == "turn")


def test_tool_call_then_answer(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(
        cfg, [tool_call("see_screen", {"question": "what is open?"}),
              Reply(text="A browser window.", model="stub", ms=4.0)], events)
    result = agent.run_turn(text="look at the screen")
    assert result["reply"] == "A browser window."
    assert [s["name"] for s in result["steps"]] == ["see_screen"]
    assert result["steps"][0]["ok"] is True
    assert any(e == "tool_call" for e in names(events))
    second = brain.calls[1]["messages"]
    roles = [m["role"] for m in second]
    assert "tool" in roles and "assistant" in roles
    tool_message = next(m for m in second if m["role"] == "tool")
    assert tool_message["tool_call_id"] == "call_1"
    assert "browser" in tool_message["content"].lower() or "wooden table" in \
        tool_message["content"].lower()
    assert brain.calls[0]["tool_choice"] == "auto"
    assert omni.calls[0][0] == "describe"
    record = last_turn(transcript)
    assert record["steps"][0]["name"] == "see_screen" and record["steps"][0]["ok"] is True


def test_say_tool_speaks_once_not_twice(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(
        cfg, [tool_call("say", {"text": "I am listening"}, "call_say"),
              Reply(text="done", model="stub")], events)
    agent.run_turn(text="say hi")
    starts = [d for e, d in events if e == "speech_start"]
    assert len(starts) == 1 and starts[0]["text"] == "I am listening"
    assert last_turn(transcript)["out"]["text"] == "done"


def test_step_budget_exhaustion_forces_an_answer(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [], events)
    cfg.set("agent_max_steps", 2, save=False)
    forced = StubBrain([tool_call("world_state", {}, "c0"),
                        tool_call("world_state", {}, "c1"),
                        Reply(text="Enough clicking. Here is the answer.", model="stub")])
    agent.brain = forced
    result = agent.run_turn(text="keep going")
    assert result["reply"] == "Enough clicking. Here is the answer."
    assert len(result["steps"]) == 2
    assert forced.calls[-1]["tools"] is None, "the forced final answer runs without tools"
    assert len(forced.calls) == 3  # two tool rounds, then the forced answer


def test_brain_failure_is_reported_and_the_ears_stay_open(cfg):
    events = []

    def explode(messages, tools=None, on_delta=None, tool_choice="auto", temperature=None,
                max_tokens=None):
        raise __import__("eve.brain", fromlist=["BrainError"]).BrainError("brain is offline")

    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [], events)
    brain.think = explode
    result = agent.run_turn(text="hello?")
    assert result["error"] and result["reply"] == ""
    assert not [d for e, d in events if e == "speech_start"]
    assert any(d.get("kind") == "error" for e, d in events if e == "note")
    assert last_turn(transcript)["error"] == "brain is offline"
    # a failed turn must not poison the next one
    agent.brain = StubBrain([Reply(text="back again")])
    assert agent.run_turn(text="again")["reply"] == "back again"


def test_heard_speech_reaches_the_prompt_verbatim(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [Reply(text="ok")], events)
    heard = {"text": "turn the lamp on and move the goblet", "media": {"name": "mic.wav",
                                                                      "url": "/api/media/x.wav"},
             "utter_ms": 2400.0, "ms": 90.0, "level_db": -18.0, "noise_db": -52.0}
    result = agent.run_turn(source="voice", heard=heard)
    assert result["reply"] == "ok"
    messages = brain.calls[0]["messages"]
    joined = "\n".join(str(m.get("content")) for m in messages)
    assert "turn the lamp on and move the goblet" in joined
    assert "transcription may contain errors" in joined
    assert "table_1" in joined and "your world:" in joined
    assert "your body:" in joined and "speaks" in joined
    record = last_turn(transcript)
    assert record["asr"]["text"] == heard["text"] and record["asr"]["wav"] == "mic.wav"
    assert record["asr"]["duration_ms"] == 2400.0


def test_a_barge_in_mid_turn_stops_the_speech(cfg):
    events = []
    holder = {}

    def interrupting(messages, tools=None, on_delta=None, tool_choice="auto", temperature=None,
                     max_tokens=None):
        holder["agent"].interrupt()          # the user starts talking over her
        return holder["agent"].brain.Reply(text="too late", model="stub")

    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [], events)
    holder["agent"] = agent
    brain.think = interrupting
    result = agent.run_turn(text="stop that")
    assert result["interrupted"] is True
    assert not [d for e, d in events if e == "speech_start"]


def test_history_window_never_starts_on_a_tool_result(cfg):
    events = []
    replies = []
    for i in range(10):
        replies.append(tool_call("world_state", {}, f"c{i}"))
        replies.append(Reply(text=f"answer {i}", model="stub"))
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, replies, events)
    cfg.set("brain_max_msgs", 3, save=False)
    for i in range(10):
        agent.run_turn(text=f"turn {i}", auto_speak=False)
    assert len(agent.history) <= 6
    window = agent.history[-6:]
    assert window[0]["role"] != "tool", "a tool result needs its call inside the window"
    joined = "\n".join(str(m.get("content")) for m in brain.calls[-1]["messages"])
    assert "answer 9" in joined


def test_an_interrupt_before_a_turn_is_consumed_not_sticky(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [Reply(text="fine")], events)
    agent.interrupt()                      # a stale interrupt must not kill the next turn
    result = agent.run_turn(text="carry on")
    assert result["interrupted"] is False and result["reply"] == "fine"


def test_empty_input_is_skipped_without_calling_the_brain(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [Reply(text="x")], events)
    result = agent.run_turn(text="   ")
    assert result.get("skipped") == "empty" and brain.calls == []
    assert last_turn(transcript)["error"] == "empty input"


def test_resume_replays_a_previous_session(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [Reply(text="x")], events)
    records = [{"type": "turn", "in": [{"kind": "text", "text": "first question"}],
                "out": {"text": "first answer"}},
               {"type": "turn", "asr": {"text": "spoken question"}, "out": {"text": "spoken answer"}},
               {"type": "turn", "in": [{"kind": "text", "text": "no answer yet"}], "out": None}]
    assert agent.resume(records) == 2
    assert [m["content"] for m in agent.history] == ["first question", "first answer",
                                                     "spoken question", "spoken answer"]


def test_transcript_file_is_valid_jsonl_with_media_names(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [Reply(text="spoken words")],
                                                                  events)
    agent.run_turn(text="say something")
    lines = transcript.path.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert records[0]["type"] == "meta" and records[0]["schema"] == "eve.transcript/1"
    turn = next(r for r in records if r["type"] == "turn")
    for key in ("turn_id", "source", "in", "asr", "brain", "steps", "out", "world", "ms", "t"):
        assert key in turn
    assert turn["out"]["wav"] and (media.dir / turn["out"]["wav"]).is_file()
    assert all(isinstance(json.loads(line), dict) for line in lines)


def test_auto_body_expression_on_a_plain_answer(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [Reply(text="thanks, that "
                                                                                "is great!")],
                                                                  events)
    agent.run_turn(text="hi")
    assert any(e == "expression" and d["name"] == "happy" for e, d in events)


def test_voice_reports_a_missing_speaker_gracefully(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(cfg, [Reply(text="hello")], events)
    omni.speak = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("device gone"))
    result = agent.run_turn(text="talk")
    assert result["reply"] == "hello"
    assert result["spoken"] is False
    end = next(d for e, d in events if e == "speech_end")
    assert "device gone" in end["error"]


def test_tool_results_carry_the_id_that_opens_and_closes_the_row(cfg):
    """A page matches a result to the row it drew from the call. Without the id it opens a second,
    blank row, which is what made every tool look like it never finished."""
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(
        cfg, [tool_call("set_expression", {"name": "happy"}, call_id=""),
              Reply(text="expressed", model="stub")], events)
    agent.run_turn(text="smile")
    calls = [d for e, d in events if e == "tool_call"]
    results = [d for e, d in events if e == "tool_result"]
    assert calls and results
    assert calls[0]["id"], "a local server that omits the id gets one issued for it"
    assert calls[0]["turn_id"] == results[0]["turn_id"]
    assert results[0]["id"] == calls[0]["id"], "the row can be closed"
    assert results[0]["ok"] is True and results[0]["ms"] is not None


def test_idless_tool_calls_are_numbered_and_reused_consistently(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(
        cfg, [tool_call("world_state", {}, call_id=""),
              tool_call("set_gesture", {"name": "wave"}, call_id=""),
              Reply(text="did two things", model="stub")], events)
    result = agent.run_turn(text="do two things")
    calls = [d for e, d in events if e == "tool_call"]
    assert len(calls) == 2
    ids = [c["id"] for c in calls]
    assert len(set(ids)) == 2 and all(ids), "two calls must not share one invented id"
    turn_id = calls[0]["turn_id"]
    assert all(i.startswith(turn_id) for i in ids), ids
    second = brain.calls[1]["messages"]
    tool_rows = [m for m in second if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_rows] == ids, "the brain sees the same ids it issued"


def test_the_room_list_is_injected_and_said_to_outrank_the_eyes(cfg):
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(
        cfg, [Reply(text="ok", model="stub")], events)
    world.build(prop_count=2)
    context = "\n".join(m["content"] for m in agent.context_messages()
                        if isinstance(m.get("content"), str))
    assert "your world:" in context, "the room is handed over, not left for the model to ask for"
    assert "Never conclude from a look" in context
    assert "surfaces:" in context and "objects:" in context


def test_a_brain_that_thinks_itself_silent_still_says_something(cfg):
    """The worst failure is no output at all: it looks like the whole rig died. The user gets a
    sentence they can act on and the log gets the setting to turn."""
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make(
        cfg, [Reply(text="", model="stub", finish_reason="length")], events)
    out = agent.run_turn(text="how many stools are in the room?")
    assert out["reply"], "an empty answer is not an answer"
    assert "could not finish" in out["reply"]
    notes = [d for e, d in events if e == "note" and d.get("kind") == "error"]
    assert notes and "output tokens" in notes[-1]["text"], notes
