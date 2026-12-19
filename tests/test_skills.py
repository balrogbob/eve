"""Skills: the folders the user installs, the one-line index Eve sees, and the tools that open them."""

from __future__ import annotations

import pathlib
import zipfile

import pytest

from eve.skills import Skills, SkillError

SKILL = """---
name: Tavern report
description: Write the end-of-shift summary the user likes.
use_when: the user asks how the evening went
---
# Tavern report
Say what moved and what broke, in two spoken sentences. No lists.
"""


def root(cfg) -> pathlib.Path:
    return pathlib.Path(cfg.paths()["skills"])


def install(cfg, name="tavern-report", document="SKILL.md",
            extra=("guides/tone.md", "Never list. Never markdown.")):
    folder = root(cfg) / name
    (folder / pathlib.Path(extra[0]).parent).mkdir(parents=True, exist_ok=True)
    (folder / document).write_text(SKILL, encoding="utf-8")
    (folder / extra[0]).write_text(extra[1], encoding="utf-8")
    return folder


def tools_with(cfg, world=None, events=None):
    from test_tools import make_tools
    tools, world, media, memory = make_tools(cfg, world=world)
    tools.skills = Skills(root(cfg))
    return tools, world


# --------------------------------------------------------------------------- reading


def test_the_front_matter_becomes_the_line_she_sees(cfg):
    install(cfg)
    entries = Skills(root(cfg)).listing()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["name"] == "tavern-report" and entry["title"] == "Tavern report"
    assert entry["description"] == "Write the end-of-shift summary the user likes."
    assert entry["use_when"] == "the user asks how the evening went"
    assert "guides/tone.md" in entry["extras"], "the guides next to the skill are listed, not inlined"


def test_the_index_costs_a_line_per_skill(cfg):
    install(cfg)
    install(cfg, name="lighting", document="README.md", extra=("notes.md", "warm and low"))
    index = Skills(root(cfg)).index_prompt()
    assert index.count("\n") == 1 and "tavern-report:" in index and "lighting:" in index
    assert "(use when: the user asks how the evening went)" in index


def test_a_folder_without_a_document_is_not_a_skill(cfg):
    (root(cfg) / "half-written").mkdir(parents=True, exist_ok=True)
    (root(cfg) / "half-written" / "guide.md").write_text("nothing to load", encoding="utf-8")
    assert Skills(root(cfg)).listing() == []
    with pytest.raises(SkillError):
        Skills(root(cfg)).save_files("half-written", {"guide.md": b"still no document"})
    Skills(root(cfg)).save_files("half-written", {"guide.md": b"ok"}, require_document=False)
    assert not Skills(root(cfg)).loadable("half-written")


def test_a_description_can_come_from_the_prose(cfg):
    folder = root(cfg) / "plain"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "skill.md").write_text("# Plain\n\nCount the stools twice, then say one sentence.\n",
                                     encoding="utf-8")
    entries = Skills(root(cfg)).listing()
    assert entries[0]["description"].startswith("Count the stools twice")


def test_reading_stays_inside_the_skill(cfg):
    install(cfg)
    skills = Skills(root(cfg))
    name, body = skills.read("tavern-report")
    assert name == "tavern-report" and "two spoken sentences" in body
    rel, extra = skills.read_file("tavern-report", "guides/tone.md")
    assert rel == "guides/tone.md" and "Never markdown" in extra
    with pytest.raises(SkillError):
        skills.read_file("tavern-report", "../../data/config.json")
    with pytest.raises(SkillError):
        skills.read("nope")


def test_an_upload_cannot_climb_out_of_the_folder(cfg):
    skills = Skills(root(cfg))
    with pytest.raises(SkillError):
        skills.save_files("escape", {"../../outside.md": b"nope"})
    with pytest.raises(SkillError):
        skills.save_files("boring name!", {"SKILL.md": b"x"})


def test_a_huge_file_is_refused_before_it_is_written(cfg, monkeypatch):
    import eve.skills as skills_mod
    monkeypatch.setattr(skills_mod, "MAX_FILE_BYTES", 10)
    with pytest.raises(SkillError) as caught:
        Skills(root(cfg)).save_files("big", {"SKILL.md": b"0123456789abcdef"})
    assert "KB" in str(caught.value)


def test_a_zip_of_a_folder_becomes_that_skill(cfg):
    buffer = __import__("io").BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("pouring-tea/SKILL.md", "# Pouring tea\nWarm cup, slow hands.\n")
        archive.writestr("pouring-tea/guides/temperature.md", "60 degrees.\n")
        archive.writestr("__MACOSX/._SKILL.md", "junk")
    folder = Skills(root(cfg)).add_zip(buffer.getvalue())
    assert folder.name == "pouring-tea", "the top folder is the skill, not a wrapper around it"
    entry = next(e for e in Skills(root(cfg)).listing() if e["name"] == "pouring-tea")
    assert entry["extras"] == ["guides/temperature.md"]
    with pytest.raises(SkillError):
        Skills(root(cfg)).add_zip(b"not a zip at all")


def test_a_skill_can_be_removed(cfg):
    install(cfg)
    assert Skills(root(cfg)).delete("tavern-report") == "tavern-report"
    assert Skills(root(cfg)).listing() == []
    with pytest.raises(SkillError):
        Skills(root(cfg)).delete("tavern-report")


# ---------------------------------------------------------------------------- tools


def _definition_names(cfg) -> set:
    tools, _ = tools_with(cfg)
    return {spec["function"]["name"] for spec in tools.definitions()}


def test_the_skill_tools_only_exist_when_there_are_skills(cfg):
    absent = _definition_names(cfg)
    assert not {"list_skills", "use_skill", "skill_file"} & absent, "no skills, no verbs"
    assert "compact_now" in absent, "compaction is on by default"
    cfg.set("context_compact", False, save=False)
    assert "compact_now" not in _definition_names(cfg)
    cfg.set("context_compact", True, save=False)
    install(cfg)
    assert {"list_skills", "use_skill", "skill_file"} <= _definition_names(cfg)


def test_use_skill_returns_the_instructions_and_names_the_guides(cfg):
    install(cfg)
    tools, _ = tools_with(cfg)
    listed = tools.call("list_skills", {})
    assert listed["ok"] and "tavern-report" in listed["text"] and "guides/tone.md" in listed["text"]
    loaded = tools.call("use_skill", {"name": "Tavern-Report"})
    assert loaded["ok"] and "two spoken sentences" in loaded["text"], loaded
    assert loaded["skill"] == "tavern-report", "names are matched without regard to case"
    guide = tools.call("skill_file", {"name": "tavern-report", "path": "guides/tone.md"})
    assert guide["ok"] and "Never list" in guide["text"]
    bad = tools.call("use_skill", {"name": "ghost"})
    assert not bad["ok"] and "no skill named" in bad["error"]


def test_the_skill_index_rides_in_her_context(cfg):
    from test_agent import make as make_agent
    from eve.brain import Reply
    from eve.skills import Skills
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make_agent(
        cfg, [Reply(text="ok", model="stub")], events)
    install(cfg)
    tools.skills = Skills(root(cfg))
    context = "\n".join(m["content"] for m in agent.context_messages()
                        if isinstance(m.get("content"), str))
    assert "tavern-report" in context and "instructions they chose" in context
    cfg.set("skills_in_prompt", False, save=False)
    context = "\n".join(m["content"] for m in agent.context_messages()
                        if isinstance(m.get("content"), str))
    assert "tavern-report" not in context, "the index is a setting, not a fixture"


def test_compact_now_is_a_verb_she_can_use_deliberately(cfg):
    from test_agent import make as make_agent
    from eve.brain import Reply
    events = []
    agent, brain, omni, world, tools, media, transcript, _ = make_agent(
        cfg, [Reply(text="Summary.\n\nSuggested skills\n- use_skill(\"tavern-report\")\n",
                    model="stub")], events)
    tools.compact = agent.compact
    for i in range(10):
        agent.history.append({"role": "user", "content": f"move {i} " + "z" * 300})
        agent.history.append({"role": "assistant", "content": f"moved {i}"})
    result = tools.call("compact_now", {"focus": "the bar"})
    assert result["ok"], result
    assert pathlib.Path(result["path"]).is_file()
    assert "handoff written to" in result["text"]
