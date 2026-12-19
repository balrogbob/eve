"""The motion pack: what it says when there is no pack, which clip belongs to which verb, what the
gesture tool is allowed to name, and which bodies the page may load.

The pack is a download, so most of this file is about absence: a checkout that never ran
`scripts/fetch_vrm_pack.ps1` still has to run Eve, offer a sane `set_gesture`, and not report a fault.
"""

from __future__ import annotations

import json
import pathlib

from eve.motion import MotionPack

CLIPS = [
    {"name": "neutral_idle", "file": "/animations/neutral_idle.json", "category": "idle",
     "duration_ms": 6600, "loop": True, "tools": {}, "expression": None, "posture": "stand",
     "speed": 0.0, "bytes": 100},
    {"name": "action_pickingup", "file": "/animations/action_pickingup.json", "category": "action",
     "duration_ms": 3550, "loop": False, "tools": {"lift_object": 1.0}, "expression": None,
     "posture": None, "speed": None, "bytes": 120},
    {"name": "reach_gently", "file": "/animations/reach_gently.json", "category": "action",
     "duration_ms": 1200, "loop": False, "tools": {"lift_object": 3.0}, "expression": None,
     "posture": None, "speed": None, "bytes": 90},
    {"name": "action_greeting", "file": "/animations/action_greeting.json", "category": "action",
     "duration_ms": 4100, "loop": False, "tools": {"set_gesture:wave": 1.0}, "expression": None,
     "posture": None, "speed": None, "bytes": 80},
    {"name": "joy", "file": "/animations/joy.json", "category": "emotion", "duration_ms": 2600,
     "loop": False, "tools": {}, "expression": "happy", "posture": None, "speed": None,
     "bytes": 70},
    {"name": "sit_idle", "file": "/animations/sit_idle.json", "category": "posture",
     "duration_ms": 9000, "loop": True, "tools": {}, "expression": None, "posture": "sit",
     "speed": None, "bytes": 60},
]


def write_pack(root: pathlib.Path, clips=CLIPS, extra: dict | None = None) -> pathlib.Path:
    animations = root / "web" / "animations"
    animations.mkdir(parents=True, exist_ok=True)
    manifest = {"schema": "eve.motion-manifest/1", "source": "test", "clips": list(clips),
                "bind": {"hips": {"axis": [0.0, 1.0, 0.0], "second": [1.0, 0.0, 0.0],
                                  "second_from": "authored"}},
                "bind_joints": 1}
    manifest.update(extra or {})
    (animations / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for clip in clips:
        (animations / f"{clip['name']}.json").write_text(json.dumps(clip), encoding="utf-8")
    models = root / "web" / "samples" / "models"
    models.mkdir(parents=True, exist_ok=True)
    (models / "Aera.vrm").write_bytes(b"0" * 2000)
    (root / "web" / "samples" / "VRM1_Constraint_Twist_Sample.vrm").write_bytes(b"0" * 500)
    return animations


# ---------------------------------------------------------------------- absence is normal


def test_no_pack_is_a_working_state(tmp_path):
    pack = MotionPack(tmp_path / "web")
    assert not pack.available() and pack.clips() == [] and not pack.error()
    assert pack.for_tool("lift_object") is None and pack.for_expression("happy") is None
    assert pack.bodies() == []
    summary = pack.summary()
    assert summary["available"] is False and summary["clips"] == 0 and summary["error"] == ""
    assert summary["dir"] == "", "an absent folder is reported as absent, not as a fault"


def test_a_half_copied_pack_reports_instead_of_crashing(tmp_path):
    animations = write_pack(tmp_path)
    (animations / "manifest.json").write_text("{ this is not json", encoding="utf-8")
    pack = MotionPack(tmp_path / "web")
    assert pack.clips() == []
    assert "JSONDecodeError" in pack.error() or "json" in pack.error().lower(), pack.error()


def test_a_manifest_of_the_wrong_shape_is_an_error(tmp_path):
    animations = write_pack(tmp_path)
    (animations / "manifest.json").write_text(json.dumps({"clips": "not a list"}), encoding="utf-8")
    pack = MotionPack(tmp_path / "web")
    assert pack.clips() == [] and "no clips list" in pack.error()


def test_the_manifest_is_cached_until_asked_again(tmp_path):
    animations = write_pack(tmp_path)
    pack = MotionPack(tmp_path / "web", cache_seconds=600)
    assert len(pack.clips()) == len(CLIPS)
    (animations / "manifest.json").write_text(json.dumps({"schema": "x", "clips": CLIPS[:2]}),
                                              encoding="utf-8")
    assert len(pack.clips()) == len(CLIPS), "a refresh every turn would re-read disk for nothing"
    assert len(pack.manifest(refresh=True)["clips"]) == 2
    fresh = MotionPack(tmp_path / "web", cache_seconds=0)
    assert len(fresh.clips()) == 2, "a converter run should be picked up without a restart"


# --------------------------------------------------------------------------- the verb table


def test_the_strongest_clip_for_a_verb_wins(tmp_path):
    pack = MotionPack(write_pack(tmp_path).parent)
    assert pack.for_tool("lift_object")["name"] == "reach_gently", "tools weights decide, not order"
    assert pack.for_tool("set_gesture", {"name": "wave"})["name"] == "action_greeting"
    assert pack.for_tool("set_gesture", {"name": "WAVE"})["name"] == "action_greeting", \
        "a model that capitalises a gesture must not lose the animation"
    assert pack.for_tool("set_gesture", {}) is None, "no gesture named, no clip to key off"
    assert pack.for_tool("drop_object") is None
    assert pack.for_tool("") is None and pack.for_tool(None) is None


def test_an_expression_maps_to_the_body_language_under_it(tmp_path):
    pack = MotionPack(write_pack(tmp_path).parent)
    assert pack.for_expression("happy")["name"] == "joy"
    assert pack.for_expression("HAPPY")["name"] == "joy"
    assert pack.for_expression("grateful") is None, "not every feeling has a clip, and that is fine"


def test_a_missing_expression_clip_is_no_clip(tmp_path):
    write_pack(tmp_path, clips=[c for c in CLIPS if c["name"] != "joy"])
    pack = MotionPack(tmp_path / "web")
    assert pack.for_expression("happy") is None


def test_the_gesture_enum_leads_with_the_procedural_names(tmp_path):
    write_pack(tmp_path)
    choices = MotionPack(tmp_path / "web").gesture_choices()
    assert choices[:7] == ["wave", "point", "nod", "shrug", "bow", "think", "dance"], \
        "the client can do these without any pack, so they always work"
    assert "action_pickingup" in choices and "sit_idle" in choices
    assert "joy" not in choices, "emotion clips ride under an expression, not as a gesture"
    assert len(choices) == len(set(choices))


def test_no_pack_still_offers_the_procedural_gestures(tmp_path):
    assert MotionPack(tmp_path / "web").gesture_choices()[:7] == [
        "wave", "point", "nod", "shrug", "bow", "think", "dance"]


def test_an_event_names_the_clip_and_who_asked_for_it(tmp_path):
    pack = MotionPack(write_pack(tmp_path).parent)
    clip = pack.for_tool("lift_object")
    event = pack.event(clip, "tool:lift_object", weight=0.6)
    assert event == {"name": "reach_gently", "ms": 1200, "loop": False, "weight": 0.6,
                     "category": "action", "file": "/animations/reach_gently.json",
                     "source": "tool:lift_object"}


# ------------------------------------------------------------------------------- bodies


def test_the_body_list_marks_what_the_clips_were_authored_for(tmp_path):
    write_pack(tmp_path)
    avatar = tmp_path / "elsewhere" / "avatar.vrm"       # data/ moved out from under web/
    avatar.parent.mkdir(parents=True, exist_ok=True)
    avatar.write_bytes(b"0" * 900)
    pack = MotionPack(tmp_path / "web", uploads=avatar)
    bodies = pack.bodies()
    assert bodies[0] == {"name": "uploaded avatar", "url": "/api/avatar", "bytes": 900,
                         "pack": False, "tuned_for_motion": False}, \
        "the avatar the user chose leads the list, wherever data/ actually lives"
    names = [b["name"] for b in bodies]
    assert names == ["uploaded avatar", "Aera", "VRM1_Constraint_Twist_Sample (stock rig)"]
    assert bodies[1]["tuned_for_motion"] is True and bodies[1]["url"] == "/samples/models/Aera.vrm"
    assert bodies[2]["tuned_for_motion"] is False
    assert all(b["bytes"] > 0 for b in bodies)


def test_summary_counts_clips_categories_and_bodies(tmp_path):
    write_pack(tmp_path)
    summary = MotionPack(tmp_path / "web").summary()
    assert summary["available"] and summary["clips"] == len(CLIPS)
    assert summary["categories"] == {"action": 3, "emotion": 1, "idle": 1, "posture": 1}
    assert summary["bodies"] == 2
    assert summary["dir"].endswith("animations")


# --------------------------------------------------------------------- the tool layer fires it


def test_a_successful_tool_call_publishes_a_motion_event(cfg, tmp_path):
    from test_tools import make_tools
    write_pack(tmp_path)
    events: list[tuple] = []
    tools, world, media, memory = make_tools(cfg, events=events)
    tools._motion = MotionPack(tmp_path / "web")
    world.build(prop_count=3)
    target = world.objects()[0]
    result = tools.call("lift_object", {"id": target["id"]})
    assert result["ok"], result
    motion = [payload for kind, payload in events if kind == "motion"]
    assert motion and motion[0]["name"] == "reach_gently"
    assert motion[0]["source"] == "tool:lift_object"


def test_the_switch_and_a_failed_call_keep_her_still(cfg, tmp_path):
    from test_tools import make_tools
    write_pack(tmp_path)
    events: list[tuple] = []
    tools, world, media, memory = make_tools(cfg, events=events)
    tools._motion = MotionPack(tmp_path / "web")
    world.build(prop_count=3)
    failed = tools.call("lift_object", {"id": "ghost"})
    assert not failed["ok"]
    assert not [e for e in events if e[0] == "motion"], "a call that did nothing must not animate"
    target = world.objects()[0]
    cfg.set("avatar_motion", False, save=False)
    assert tools.call("lift_object", {"id": target["id"]})["ok"]
    assert not [e for e in events if e[0] == "motion"], "the master switch is honoured"
