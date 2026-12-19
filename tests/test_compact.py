"""Compaction: the trigger math, the temp-folder handoff, and what happens when the brain writes
nothing."""

from __future__ import annotations

import json
import pathlib

from eve.brain import Reply

from eve import compact as K


def window_cfg(cfg, tokens=524288, output=0):
    cfg.set("brain_context", tokens, save=False)
    cfg.set("brain_max_tokens", output, save=False)
    cfg.set("compact_trigger_fraction", 0.0, save=False)
    cfg.set("context_compact", True, save=False)
    return cfg


def test_the_trigger_leaves_exactly_enough_room_for_the_reply(cfg):
    """Seven eighths at the default budget - and if the reply budget is a quarter of the window, the
    trigger moves to three quarters, because the rule is headroom, not a fixed fraction."""
    window_cfg(cfg)
    assert K.context_window(cfg) == 524288
    assert K.output_budget(cfg) == 65536
    assert K.trigger_tokens(cfg) == 524288 - 65536 == 458752
    assert abs(K.trigger_tokens(cfg) / 524288 - 0.875) < 1e-9
    window_cfg(cfg, output=131072)                     # a quarter of the window spent on replies
    assert K.trigger_tokens(cfg) == 524288 - 131072 == 393216
    assert abs(K.trigger_tokens(cfg) / 524288 - 0.75) < 1e-9


def test_should_compact_listens_to_the_switch(cfg):
    window_cfg(cfg)
    assert K.should_compact(cfg, 460000) == 460000
    assert K.should_compact(cfg, 1000) == 0
    cfg.set("context_compact", False, save=False)
    assert K.should_compact(cfg, 999999) == 0, "a user who turned it off must not be compacted"


def test_an_unknown_window_falls_back_to_the_estimate(cfg):
    cfg.set("brain_context", 0, save=False)
    cfg.set("context_compact", True, save=False)
    cfg.set("compact_trigger_fraction", 0.0, save=False)
    assert K.trigger_tokens(cfg) == 0, "no window advertised: the token count cannot be trusted"
    assert K.should_compact(cfg, 0, estimated=7000) == 7000, "but the estimate still protects her"


def test_the_handoff_is_written_where_the_user_told_us(tmp_path, cfg):
    path = K.write_handoff("## Summary\nmoved the bottle", directory=tmp_path,
                           focus="the stools")
    assert path.is_file() and str(path).startswith(str(tmp_path))
    text = path.read_text(encoding="utf-8")
    assert text.startswith("> Focus for the next session: the stools")
    assert "moved the bottle" in text
    workspace = pathlib.Path(cfg.paths()["work"]).resolve()
    assert not str(path.resolve()).startswith(str(workspace)), "not in the workspace, by request"


def test_a_fenced_document_is_unwrapped():
    assert K.clean_document("```markdown\nDoc body\n```") == "Doc body"
    assert K.clean_document("  Doc body  ") == "Doc body"


def make_agent(cfg, replies=None, events=None, tmp=None):
    """An agent whose only job here is to remember things."""
    from eve import media as M
    from eve.memory import Memory
    from eve.transcript import Transcript
    from eve.world import World
    from eve.agent import Agent
    from conftest import StubBridge, StubBrain, StubOmni

    if replies is None:
        replies = [Reply(text="Summary of the moves.\n\nSuggested skills\n"
                              "- use_skill(\"stool-inventory\") before counting stools\n",
                         model="stub")]
    events = events if events is not None else []
    media = M.Media(cfg.paths()["media"])
    world = World(cfg, media, StubBridge(), emit=lambda e, d: None)
    brain = StubBrain(replies)
    transcript = Transcript(cfg.paths()["sessions"], "compact-test", media)
    agent = Agent(cfg, StubOmni(), brain, None, world, Memory(cfg.paths()["memory"]),
                  transcript, emit=lambda e, d: events.append((e, d)))
    agent.tools = None
    return agent, brain, events


def seeded(agent, count=12):
    agent.history = []
    for i in range(count):
        agent.history.append({"role": "user", "content": f"move the bottle to stool {i} " + "x" * 200})
        agent.history.append({"role": "assistant", "content": f"done, bottle on stool {i}"})
    return agent


def test_compaction_files_the_document_and_rebuilds_the_history(cfg, tmp_path, monkeypatch):
    cfg.set("brain_context", 8192, save=False)
    cfg.set("compact_keep_fraction", 0.1, save=False)
    agent, brain, events = make_agent(cfg)
    seeded(agent, 12)
    before = len(agent.history)
    original = K.write_handoff
    monkeypatch.setattr(K, "write_handoff",
                        lambda text, directory=None, focus="": original(text, tmp_path,
                                                                        focus=focus))
    result = agent.compact(focus="answering questions about stools")
    assert result["ok"], result
    assert pathlib.Path(result["path"]).is_file()
    assert "suggested skills" in pathlib.Path(result["path"]).read_text(
        encoding="utf-8").lower(), "the prompt asks for that section, so it should be in the file"
    assert len(agent.history) < before, "the point is to shrink the carried history"
    assert agent.history[-1]["role"] == "user" and "compacted" in agent.history[-1]["content"]
    assert result["kept"] and result["tokens_before"] > 0
    assert [e for e, d in events if e == "compaction"], "the page should be able to see this happen"
    rows = [json.loads(line)
            for path in pathlib.Path(cfg.paths()["sessions"]).glob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()]
    assert any(r.get("type") == "event" and r.get("kind") == "compaction" for r in rows), \
        "training data should show that a handoff happened"


def test_an_empty_handoff_leaves_everything_alone(cfg, tmp_path, monkeypatch):
    agent, brain, events = make_agent(cfg, [Reply(text="", model="stub", finish_reason="stop")])
    seeded(agent, 4)
    before = list(agent.history)
    result = agent.compact()
    assert not result["ok"] and "empty" in result["error"]
    assert agent.history == before, "a failed compaction must not eat the conversation"
    assert not [e for e, d in events if e == "compaction"]


def test_the_tail_keeps_the_newest_and_never_starts_on_a_tool_result():
    history = ([{"role": "user", "content": "old " + "y" * 400}] * 4
               + [{"role": "assistant", "content": "called", "tool_calls": [{"id": "c1"}]},
                  {"role": "tool", "tool_call_id": "c1", "content": "the answer"},
                  {"role": "user", "content": "the newest thing"}])
    kept = K.tail(history, 60)
    assert kept[-1]["content"] == "the newest thing", "the last message is never dropped"
    assert kept[0]["role"] != "tool", f"a tool result without its call confuses any provider: {kept}"
    assert K.tail([], 1000) == []
    assert K.tail(history, 0), "a budget of zero still keeps something"


def test_the_request_carries_the_users_own_words(cfg):
    request = K.build_request([{"role": "user", "content": "hi"}], focus="the bar")
    assert K.HANDOFF_PROMPT in request[0]["content"]
    assert "Arguments: the bar" in request[0]["content"]
    assert "temporary directory" in request[0]["content"], "the instruction must stay verbatim"
    assert "handoff document itself" in request[1]["content"]
    assert "hi" in request[2]["content"]
