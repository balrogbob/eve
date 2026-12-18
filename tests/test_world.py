"""World state, the op language, and the falling-down physics."""

from __future__ import annotations

import time

from conftest import StubBridge, _surfaces
from eve import media as M
from eve.procibridge import pick_spawns, surfaces_from_parts
from eve.world import World

World.objects_for_test = lambda self, ref: next(
    (o for o in self.state["objects"] if o["id"] == str(ref)), None)


class Collector:
    def __init__(self):
        self.events = []

    def __call__(self, event, data):
        self.events.append((event, data))

    def names(self):
        return [e for e, _ in self.events]

    def last(self, name):
        return next(d for e, d in reversed(self.events) if e == name)


def make_world(cfg, emit=None):
    media = M.Media(cfg.paths()["media"])
    world = World(cfg, media, StubBridge(), emit=emit or Collector())
    return world, media


def test_build_makes_a_room_with_props(cfg):
    sink = Collector()
    world, _ = make_world(cfg, sink)
    snapshot = world.build(prop_count=5)
    assert snapshot["schema"] == "eve.world/1"
    assert snapshot["built"] is True
    level = snapshot["level"]
    assert level["asset"].endswith("room") and level["glb_url"] == "/api/world/level.glb"
    assert level["json_url"] == "/api/world/level.json"
    assert level["bounds"] == [[-4.0, 0.0, -4.0], [4.0, 3.0, 4.0]]
    assert snapshot["avatar"]["x"] == 0.0 and snapshot["avatar"]["z"] == 2.0
    assert len(snapshot["lights"]) == 1
    light = snapshot["lights"][0]
    assert light["color"].startswith("#") and light["on"] is True
    assert snapshot["surfaces"] and snapshot["surfaces"][0]["id"] == "table_1"
    assert "world_init" in sink.names()
    # every prop landed either on a surface or on the floor, inside the room
    for obj in snapshot["objects"]:
        assert obj["pos"][0] >= -4.0 and obj["pos"][0] <= 4.0
        assert obj["pos"][2] >= -4.0 and obj["pos"][2] <= 4.0
        assert obj["rest_y"] >= -0.001
        assert obj["glb_url"].startswith("/api/media/")


def test_props_land_on_furniture(cfg):
    world, _ = make_world(cfg)
    snapshot = world.build(prop_count=3)
    on_table = [o for o in snapshot["objects"] if o["on_surface"] == "table_1"]
    assert on_table, "props should be placed on the table"
    table = _surfaces()[0]
    for obj in on_table:
        assert abs(obj["rest_y"] - table["top_y"]) < 1e-6


def test_summary_mentions_the_body_and_the_objects(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=3)
    text = world.summary_text()
    assert "room:" in text and "you are at" in text
    assert "surfaces: table_1" in text
    for obj in world.objects():
        assert obj["id"] in text


def test_lift_drop_and_place(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=3)
    obj = world.objects()[0]
    applied = world.apply_ops([{"op": "lift", "id": obj["id"]}], actor="agent")
    assert applied[0]["attached_to"] == "avatar_hand"
    assert world.snapshot()["avatar"]["holding"] == obj["id"]
    held = world.objects_for_test(obj["id"])
    assert held["pos"] == world._hand_position()
    # physics must not touch what the body is carrying
    assert world._step(0.05) == []
    applied = world.apply_ops([{"op": "drop", "id": obj["id"]}], actor="agent")
    assert applied[0]["attached_to"] is None
    assert world.snapshot()["avatar"]["holding"] is None
    shelf = world.find_surface("shelf_1")
    applied = world.apply_ops([{"op": "place", "id": obj["id"], "surface": "shelf_1"}],
                              actor="user")
    assert applied[0]["on_surface"] == "shelf_1"
    assert applied[0]["pos"][1] == round(shelf["top_y"] + obj["size"][1] / 2, 4)
    assert world.objects()[0]["attached_to"] is None


def test_move_nudge_rotate_and_scale(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    obj = world.objects()[0]
    applied = world.apply_ops([{"op": "move", "id": obj["id"], "pos": [1.0, 0.05, -1.0]}],
                              actor="agent")
    assert applied[0]["pos"] == [1.0, 0.05, -1.0]
    applied = world.apply_ops([{"op": "nudge", "id": obj["id"], "dir": "east", "dist": 0.5}],
                              actor="agent")
    assert applied[0]["pos"][0] == 1.5
    applied = world.apply_ops([{"op": "rotate", "id": obj["id"], "yaw": 1.5708}], actor="agent")
    assert applied[0]["yaw"] == 1.5708
    applied = world.apply_ops([{"op": "scale", "id": obj["id"], "size": [0.2, 0.4, 0.2]}],
                              actor="agent")
    assert world.objects_for_test(obj["id"])["half"] == [0.1, 0.2, 0.1]
    applied = world.apply_ops([{"op": "move", "id": obj["id"], "to": "table_1"}], actor="agent")
    assert applied[0]["on_surface"] == "table_1"


def test_spawn_delete_hide_and_state_ops(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    before = len(world.objects())
    applied = world.apply_ops([{"op": "spawn", "object": {
        "id": "lantern_9", "label": "lantern", "pos": [0.0, 0.8, -0.5], "size": [0.1, 0.2, 0.1],
        "glb_url": "/api/media/obj_lantern.glb"}}], actor="agent")
    assert applied[0]["op"] == "spawn" and len(world.objects()) == before + 1
    assert world.find("lantern_9")["on_surface"] == "table_1"
    applied = world.apply_ops([{"op": "state", "id": "lantern_9", "state": {"lit": True}},
                               {"op": "hide", "id": "lantern_9"}], actor="agent")
    assert world.objects_for_test("lantern_9")["hidden"] is True
    assert world.objects_for_test("lantern_9")["state"] == {"lit": True}
    applied = world.apply_ops([{"op": "show", "id": "lantern_9"},
                               {"op": "delete", "id": "lantern_9"}], actor="agent")
    assert world.find("lantern_9") is None


def test_op_errors_are_reported_not_raised(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    applied = world.apply_ops([{"op": "move", "id": "ghost", "pos": [0, 0, 0]},
                               {"op": "teleport", "id": "x"},
                               {"op": "move", "id": world.objects()[0]["id"]}], actor="agent")
    assert applied[0]["error"].startswith("no object")
    assert applied[1]["error"].startswith("unknown op")
    assert applied[2]["error"] == "move needs pos or to"


def test_light_avatar_camera_and_body_ops(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    light_id = world.snapshot()["lights"][0]["id"]
    applied = world.apply_ops([{"op": "light", "id": light_id, "on": False, "intensity": 0.2}],
                              actor="agent")
    assert applied[0]["on"] is False and applied[0]["intensity"] == 0.2
    applied = world.apply_ops([{"op": "light", "id": "candle_new", "pos": [0, 1, 0],
                                "color": "#ffffff", "intensity": 2}], actor="agent")
    assert applied[0]["id"] == "candle_new"
    assert len(world.snapshot()["lights"]) == 2
    applied = world.apply_ops([{"op": "avatar", "x": 1.0, "z": -1.0, "yaw": 0.7854},
                               {"op": "camera", "mode": "first", "fov": 75}], actor="agent")
    snap = world.snapshot()
    assert snap["avatar"]["x"] == 1.0 and round(snap["avatar"]["yaw"], 4) == 0.7854
    assert snap["camera"]["mode"] == "first" and snap["camera"]["fov"] == 75
    applied = world.apply_ops([{"op": "expression", "name": "happy"},
                               {"op": "gesture", "name": "wave", "ms": 900}], actor="agent")
    assert world.snapshot()["avatar"]["expression"] == "happy"
    assert applied[1]["name"] == "wave"


def test_face_and_walk_to(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=3)
    world.apply_ops([{"op": "avatar", "x": 0.0, "z": 0.0, "yaw": 0.0}], actor="body")
    target = world.objects()[0]
    world.apply_ops([{"op": "move", "id": target["id"], "pos": [3.0, 0.5, -3.0]}], actor="agent")
    target = world.objects()[0]
    info = world.walk_to(target["id"])
    assert info["distance"] > 1.0
    avatar = world.snapshot()["avatar"]
    assert avatar["x"] != 0.0 or avatar["z"] != 0.0
    dx = target["pos"][0] - avatar["x"]
    dz = target["pos"][2] - avatar["z"]
    import math
    assert abs(math.atan2(dx, dz) - avatar["yaw"]) < 0.001
    applied = world.apply_ops([{"op": "face", "target": world.objects()[-1]["id"]}], actor="agent")
    assert applied[0]["op"] == "face"
    try:
        world.walk_to("nope")
    except Exception as exc:
        assert "no object" in str(exc)
    else:
        raise AssertionError("walking to a missing object must fail")


def test_walls_keep_objects_inside(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    obj = world.objects()[0]
    world.apply_ops([{"op": "move", "id": obj["id"], "pos": [99.0, 1.0, -99.0]}], actor="agent")
    world.apply_ops([{"op": "nudge", "id": obj["id"], "dir": "east", "dist": 5.0}], actor="agent")
    world.wake(400)
    for _ in range(30):
        world._step(1 / 30)
    after = world.objects_for_test(obj["id"])
    assert after["pos"][0] <= 4.0 + 1e-6 and after["pos"][2] >= -4.0 - 1e-6


def test_physics_lands_on_the_table_then_settles(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    obj = world.objects()[0]
    world.apply_ops([{"op": "move", "id": obj["id"], "pos": [0.0, 2.5, -0.5]}], actor="agent")
    world.apply_ops([{"op": "nudge", "id": obj["id"], "dir": "down", "dist": 0.0}], actor="agent")
    world.objects_for_test(obj["id"])["vel"] = [0.0, -0.5, 0.0]
    world.wake(2000)
    for _ in range(120):
        world._step(1 / 30)
    settled = world.objects_for_test(obj["id"])
    assert settled["on_surface"] == "table_1"
    assert abs(settled["pos"][1] - (0.75 + settled["size"][1] / 2)) < 0.02
    assert settled["vel"] == [0.0, 0.0, 0.0]
    public = next(o for o in world.objects() if o["id"] == obj["id"])
    assert public["moving"] is False
    assert world._step(1 / 30) == []


def test_physics_emits_patches_and_rev_increments(cfg):
    sink = Collector()
    world, _ = make_world(cfg, sink)
    world.build(prop_count=1)
    rev = world.rev
    obj = world.objects()[0]
    world.objects_for_test(obj["id"])["vel"] = [0.0, -1.0, 0.0]
    moved = world._step(1 / 30)
    assert moved and moved[0]["op"] == "move" and moved[0]["quiet"] is True
    world.start_physics()
    time.sleep(0.25)
    world.stop_physics()
    assert world.rev > rev
    assert "world_patch" in sink.names()
    patch = sink.last("world_patch")
    assert patch["ops"][0]["op"] == "move"


def test_frame_provider_round_trip(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    png, note = world.request_frame({"pos": [0, 1.5, 0]}, 1024, 576, 1.0)
    assert png is None and "no renderer" in note
    world.register_frame_provider(lambda camera, w, h, timeout: b"\x89PNGfake")
    png, note = world.request_frame({"pos": [0, 1.5, 0]}, 1024, 576, 1.0)
    assert png == b"\x89PNGfake" and note == "avatar eyes"
    world.register_frame_provider(lambda camera, w, h, timeout: None)
    png, note = world.request_frame({"pos": [0, 1.5, 0]})
    assert png is None and "did not answer" in note


def test_listeners_see_every_patch(cfg):
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    seen = []
    world.on_change(lambda ops, actor: seen.append((actor, [o["op"] for o in ops])))
    world.apply_ops([{"op": "rotate", "id": world.objects()[0]["id"], "yaw": 0.5}], actor="user")
    assert seen and seen[0][0] == "user" and seen[0][1] == ["rotate"]


def test_surfaces_from_parts_ignores_the_building():
    parts = {
        "table_1/body": {"pivot_world": [0, 0, 0], "bounds": [[-1, 0, -1], [1, 0.75, 0]],
                         "triangles": 100},
        "round_table_2/body": {"pivot_world": [2, 0, 0],
                               "bounds": [[1.2, 0, -0.6], [2.8, 0.72, 1.0]], "triangles": 90},
        "wall_1/body": {"pivot_world": [0, 0, -4], "bounds": [[-4, 0, -4.1], [4, 3, -3.9]],
                        "triangles": 400},
        "floor_1/body": {"pivot_world": [0, 0, 0], "bounds": [[-4, -0.1, -4], [4, 0, 4]],
                         "triangles": 2},
        "high_shelf_1/body": {"pivot_world": [0, 2.6, 0],
                              "bounds": [[-1, 2.4, -0.5], [1, 2.6, 0.5]], "triangles": 60},
    }
    surfaces = surfaces_from_parts(parts)
    ids = [s["id"] for s in surfaces]
    assert "table_1" in ids and "round_table_2" in ids
    assert "wall_1" not in ids and "floor_1" not in ids
    table = next(s for s in surfaces if s["id"] == "table_1")
    assert table["top_y"] == 0.75 and table["rect"] == [[-1, -1], [1, 0]]
    assert table["holder_id"] == "table_1/body"
    shelf = next(s for s in surfaces if s["id"] == "high_shelf_1")
    assert shelf["height_ok"] is False
    spawns = pick_spawns(surfaces, [0, 0, 0, 0], [[-4, 0, -4], [4, 3, 4]])
    assert "table_1" in spawns["surfaces"] and "high_shelf_1" not in spawns["surfaces"]
    assert spawns["floor"] and all(len(p) == 3 for p in spawns["floor"])
    start = spawns["floor"][0]
    assert not any(abs(p[0]) < 0.7 and abs(p[2]) < 0.7 for p in spawns["floor"][:1])


def test_surfaces_dedupe_by_furniture_piece():
    parts = {"chair_1/seat": {"pivot_world": [0, 0, 0], "bounds": [[0, 0.4, 0], [0.4, 0.45, 0.4]],
                              "triangles": 10},
             "chair_1/leg": {"pivot_world": [0, 0, 0], "bounds": [[0, 0, 0], [0.05, 0.4, 0.05]],
                             "triangles": 4},
             "bed_1/body": {"pivot_world": [2, 0, 2], "bounds": [[1, 0, 1], [3, 0.5, 3]],
                            "triangles": 30}}
    ids = [s["id"] for s in surfaces_from_parts(parts)]
    assert ids.count("chair_1") == 1 or "chair_1" not in ids
    assert "bed_1" in ids


def test_snapshot_quality_comes_from_config(cfg):
    world, _ = make_world(cfg)
    cfg.set("quality", {"pixel_ratio_cap": 1.0, "shadows": False}, save=False)
    snapshot = world.build(prop_count=1)
    assert snapshot["quality"]["pixel_ratio_cap"] == 1.0
    assert snapshot["quality"]["shadows"] is False
    assert snapshot["quality"]["fps_cap"]  # untouched defaults survive a partial update
