"""World state, the op language, and the falling-down physics."""

from __future__ import annotations

import math
import time

from conftest import StubBridge, _surfaces
from eve import media as M
from eve.procibridge import pick_spawns, surfaces_from_parts
from eve.world import World, WorldError, _surface_digest, compass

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
    assert applied[2]["error"].startswith("move needs pos")


def test_a_failed_op_leaves_the_world_alone(cfg):
    """A rejected op must not climb the revision: a client that reconciles towards the rev it was
    told would be chasing a change that never happened."""
    world, _ = make_world(cfg)
    world.build(prop_count=2)
    rev = world.rev
    events = []
    world._listeners.append(lambda ops, actor: events.append(ops))
    applied = world.apply_ops([{"op": "place", "id": world.objects()[0]["id"], "surface": "moon"}],
                              actor="user")
    assert applied[0]["error"].startswith("no surface")
    assert world.rev == rev, "nothing changed, so nothing is numbered"
    assert not events, "and nothing is published"


def test_the_op_language_accepts_the_names_the_snapshot_uses(cfg):
    """The snapshot calls it `on_surface`, the op calls it `surface`, and a small model - or the
    inspector - reaches for whichever one it saw first. Accept both, and name the alternatives when
    the guess misses."""
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    ident = world.objects()[0]["id"]
    surface = world.snapshot()["surfaces"][0]["id"]

    applied = world.apply_ops([{"op": "place", "id": ident, "on_surface": surface}])
    assert "error" not in applied[0], applied[0]
    assert world.find(ident)["on_surface"] == surface

    applied = world.apply_ops([{"op": "move", "id": ident, "surface": surface, "yaw": 1.2}])
    assert "error" not in applied[0], applied[0]
    assert world.find(ident)["yaw"] == round(1.2, 3), "a yaw given with a move is not thrown away"

    error = world.apply_ops([{"op": "place", "id": ident, "surface": "stool 99"}])[0]["error"]
    assert surface in error, "the error should say what was available: " + error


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
        assert "nothing in the room answers to" in str(exc) and "world list" in str(exc), exc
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


def test_the_brain_sees_every_kind_of_surface(cfg):
    """A flat list cut at eight entries hid thirteen stools, and the brain then reported, honestly,
    that the room had no stools in it. The digest groups by kind so nothing falls off the end."""
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    world.state["surfaces"] = ([{"id": "long_table_1", "top_y": 0.92},
                                {"id": "bar_counter_1", "top_y": 1.23}]
                               + [{"id": f"round_table_{i}", "top_y": 1.03} for i in range(1, 5)]
                               + [{"id": f"stool_{i}", "top_y": 0.55} for i in range(1, 14)])
    digest = world.summary_text()
    for kind in ("long_table_1", "bar_counter_1", "round_table", "stool"):
        assert kind in digest, f"{kind} missing from the brain's view of the room:\n{digest}"
    assert "stool x13" in digest and "0.55" in digest
    surfaces_line = next(line for line in digest.splitlines() if line.startswith("surfaces:"))
    assert len(surfaces_line) < 400, "grouping has to stay cheaper than the list it replaced"


def test_grouped_surfaces_keep_heights_and_names():
    digest = _surface_digest([{"id": "stool_1", "top_y": 0.55}, {"id": "stool_2", "top_y": 0.58},
                              {"id": "crate_1", "top_y": 0.4}])
    assert "stool x2 (stool_1, stool_2, tops 0.55-0.58m)" in digest
    assert "crate_1 (top 0.40m)" in digest
    assert _surface_digest([]) == "none"


def test_the_room_description_scales_with_the_brains_context_window(cfg):
    """We generated the room, so the whole layout is knowable. The only reason to withhold it is a
    small window - and the endpoint tells us the window, so the description grows with it."""
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    world.state["surfaces"] = ([{"id": "bar_counter_1", "top_y": 1.23}]
                               + [{"id": f"stool_{i}", "top_y": 0.55} for i in range(1, 14)])
    cfg.set("brain_context", 4096, save=False)
    assert world.context_budget() == 900
    small = world.summary_text()
    assert "stool x13" in small and "stool_13" not in small and "convention:" not in small
    cfg.set("brain_context", 200000, save=False)
    assert world.context_budget() == 9000
    big = world.summary_text()
    assert all(f"stool_{i}" in big for i in range(1, 14)), "a 200k model is told where they all are"
    assert "convention:" in big and len(big) > len(small)


def test_objects_are_described_from_where_she_is_standing(cfg):
    """Bearings are relative to her facing, so they have to move when she turns. The anchor the brain
    is told is: at yaw 0 you face +z and +x is to your right; the numbers must agree with that."""
    world, _ = make_world(cfg)
    world.build(prop_count=2)
    cfg.set("brain_context", 200000, save=False)

    def place(x, z, yaw_deg):
        with world.lock:
            world.state["avatar"]["x"] = 0.0
            world.state["avatar"]["z"] = 0.0
            world.state["avatar"]["yaw"] = math.radians(yaw_deg)
            world.state["objects"][0]["pos"] = [x, 0.9, z]
        return world.summary_text()

    assert "1.00 m straight ahead" in place(0.0, 1.0, 0.0)
    assert "1.00 m behind you" in place(0.0, -1.0, 0.0)
    assert "1.00 m to your right" in place(1.0, 0.0, 0.0)
    assert "1.00 m to your left" in place(-1.0, 0.0, 0.0)
    assert "1.00 m straight ahead" in place(1.0, 0.0, 90.0)     # she turned toward it
    assert "1.00 m to your left" in place(1.0, 0.0, 180.0)      # and it is now on her other side
    assert "1.41 m ahead and to your right" in place(1.0, 1.0, 0.0)   # distance is the real one


def test_the_budget_can_be_pinned_by_hand(cfg):
    world, _ = make_world(cfg)
    cfg.set("brain_context", 200000, save=False)
    cfg.set("world_context_chars", 1200, save=False)
    assert world.context_budget() == 1200, "an explicit setting outranks the advertised window"


def test_bearings_are_said_the_way_a_person_would():
    assert compass(0) == "straight ahead"
    assert compass(90) == "to your right"
    assert compass(180) == "behind you"
    assert compass(270) == "to your left"
    assert compass(-90) == "to your left"
    assert compass(45) == "ahead and to your right"
    assert compass(359) == "straight ahead"


def test_a_generous_window_tells_her_where_the_surfaces_are(cfg):
    """She counted thirteen stools and then refused to name the nearest one, because the grouped list
    gave names and heights but no positions. With the window for it, the positions go in."""
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    with world.lock:
        world.state["surfaces"] = [{"id": f"stool_{i}", "top_y": 0.49,
                                    "rect": [[i * 0.5, 1.0], [i * 0.5 + 0.3, 1.3]]}
                                   for i in range(1, 14)]
    cfg.set("brain_context", 4096, save=False)
    compact = next(line for line in world.summary_text().splitlines()
                   if line.startswith("surfaces:"))
    assert "stool x13 (stool_1, stool_2, stool_3, ..." in compact and "(0.65, 1.15)" not in compact

    cfg.set("brain_context", 200000, save=False)
    generous = next(line for line in world.summary_text().splitlines()
                    if line.startswith("surfaces:"))
    assert "stool_1 (0.65, 1.15)" in generous, generous
    assert "stool_13 (6.65, 1.15)" in generous, "every one of them, located"
    assert len(generous) < 2500, "still cheaper than a page of json"


def test_surfaces_carry_the_distance_she_can_act_on(cfg):
    """She named the right stool and mis-stated how far it was, because the list gave centres and she
    had to do the subtraction. Now the arithmetic is done for her."""
    world, _ = make_world(cfg)
    world.build(prop_count=1)
    with world.lock:
        world.state["avatar"]["x"] = 0.0
        world.state["avatar"]["z"] = 0.0
        world.state["avatar"]["yaw"] = 0.0
        world.state["surfaces"] = [{"id": "stool_1", "top_y": 0.49,
                                    "rect": [[0.6, 0.6], [1.0, 1.0]]}]
    cfg.set("brain_context", 200000, save=False)
    line = next(l for l in world.summary_text().splitlines() if l.startswith("surfaces:"))
    assert "stool_1 (0.80, 0.80) 1.13 m ahead and to your right" in line, line
    cfg.set("brain_context", 4096, save=False)
    short = next(l for l in world.summary_text().splitlines() if l.startswith("surfaces:"))
    assert "1.13 m" not in short, "the compact form stays compact"


def test_walk_to_accepts_the_names_the_world_list_gives_her(cfg):
    """`stool_4` is a surface, not an object, and the list names it exactly like an object. Refusing
    it wasted two of her seven steps and left her facing a stool from across the room."""
    world, _ = make_world(cfg)
    world.build(prop_count=2)
    surface = next(s for s in world.snapshot()["surfaces"] if s["id"].startswith("table"))
    info = world.walk_to(surface["id"])
    assert info["id"] == surface["id"] and info["distance"] > 0
    (x0, z0), (x1, z1) = surface["rect"]
    centre_x, centre_z = (x0 + x1) / 2, (z0 + z1) / 2
    apart = math.hypot(info["moved_to"][0] - centre_x, info["moved_to"][1] - centre_z)
    assert apart >= max(abs(x1 - x0), abs(z1 - z0)) / 2, "beside the furniture, not inside it"

    spot = world.walk_to("[1.20, 0.4, -1.60]")          # coordinates as a string, as she writes them
    assert spot["label"] == "that spot"
    assert math.hypot(spot["moved_to"][0] - 1.20, spot["moved_to"][1] + 1.60) < 1.0

    try:
        world.walk_to("elephant")
    except WorldError as exc:
        message = str(exc)
        assert "world list" in message and surface["id"] in message, message
    else:
        raise AssertionError("an unknown name should say what was available")


def test_she_stands_beside_a_tall_thing_not_behind_it(cfg):
    """The old stop distance came from the tallest dimension, so a 1.2 m shovel kept her a metre and
    a half away from a thing as wide as a pencil."""
    world, _ = make_world(cfg)
    world.build(prop_count=2)
    with world.lock:
        shovel = world.state["objects"][0]
        shovel["id"] = "shovel_9"
        shovel["label"] = "shovel"
        shovel["size"] = [0.06, 1.20, 0.06]
        shovel["pos"] = [2.0, 0.6, 0.0]
        world.state["avatar"].update({"x": -3.0, "z": 0.0, "yaw": 0.0})
    info = world.walk_to("shovel_9")
    gap = abs(info["moved_to"][0] - 2.0)
    assert 0.4 < gap < 1.0, f"stopped {gap:.2f} m from a 6 cm wide handle"
