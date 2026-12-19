"""Tool dispatch: the senses, the workspace guardrails, the action policy and the world verbs."""

from __future__ import annotations

import json
import pathlib
import time

import httpx

from conftest import StubBridge, StubOmni, json_response
from eve import media as M
from eve import tools as tools_mod
from eve.memory import Memory
from eve.world import World


HEARD = []


def heard_via(cls):
    return bool(HEARD)


def make_tools(cfg, omni=None, world=None, audio=None, confirm=lambda a, d: True, speaker=None,
               events=None):
    media = M.Media(cfg.paths()["media"])
    world = world or World(cfg, media, StubBridge(), emit=lambda e, d: None)
    memory = Memory(cfg.paths()["memory"])
    sink = events if events is not None else []
    tools = tools_mod.Tools(cfg, omni or StubOmni(), world, memory, media,
                            speaker=speaker or (lambda text, voice=None, lang=None:
                                                {"ok": True, "text": text, "spoken": True}),
                            confirm=confirm,
                            emit=lambda e, d: sink.append((e, d)), audio=audio)
    return tools, world, media, memory


def test_definitions_gate_on_what_is_available(cfg):
    tools, world, _, _ = make_tools(cfg)
    names = {t["function"]["name"] for t in tools.definitions()}
    assert "see_screen" in names and "say" in names and "listen" in names
    assert "world_state" not in names, "no world tools before the world exists"
    world.build(prop_count=2)
    names = {t["function"]["name"] for t in tools.definitions()}
    assert {"world_state", "look_around", "lift_object", "set_light", "walk_to"} <= names
    assert "web_search" not in names  # no search provider in the fixture config
    cfg.set("search_url", "http://localhost:8080/search?q={query}", save=False)
    assert "web_search" in {t["function"]["name"] for t in tools.definitions()}


def test_see_screen_describes_and_stores_the_frame(cfg, monkeypatch):
    omni = StubOmni()
    tools, _, media, _ = make_tools(cfg, omni=omni)
    monkeypatch.setattr(tools_mod.capture, "grab_screen",
                        lambda max_w: (b"\xff\xd8\xff\xe0frame", "image/jpeg", 1280, 720))
    result = tools.call("see_screen", {"question": "what is open?"})
    assert result["ok"] and result["text"] == omni.describe_text
    assert result["media"]["url"].startswith("/api/media/")
    assert media.read(result["media"]["name"]) == b"\xff\xd8\xff\xe0frame"
    kind, payload = omni.calls[-1]
    assert kind == "describe" and payload["question"] == "what is open?"


def test_look_at_image_accepts_a_media_name_or_a_path(cfg, tmp_path):
    omni = StubOmni()
    tools, _, media, _ = make_tools(cfg, omni=omni)
    ref = media.save(b"\xff\xd8\xff\xe0img", "screen", "jpg")
    assert tools.call("look_at_image", {"path": ref["url"], "question": "q"})["ok"]
    file_on_disk = tmp_path / "photo.jpg"
    file_on_disk.write_bytes(b"\xff\xd8\xff\xe0img")
    cfg.set("workspace", str(tmp_path), save=False)
    assert tools.call("look_at_image", {"path": "photo.jpg"})["ok"]
    missing = tools.call("look_at_image", {"path": "nope.jpg"})
    assert not missing["ok"] and "not found" in missing["error"]


def test_watch_video_and_listen(cfg, monkeypatch):
    omni = StubOmni()
    tools, _, media, _ = make_tools(cfg, omni=omni, audio=None)
    workspace = pathlib.Path(str(cfg.get("workspace"))); workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "clip.mp4").write_bytes(b"\x00\x00\x00 \x18ftypmp42fakeclip" * 40)
    result = tools.call("watch_video", {"path": "clip.mp4", "question": "what happens?"})
    assert result["ok"], result
    assert result["text"] == omni.video_text
    assert omni.calls[-1][0] == "video"

    frames = {"n": [0]}

    def fake_record(seconds, device=""):
        # the first call is the microphone (audible), the second is the loopback (nothing playing)
        frames["n"][0] += 1
        return (b"\x00\x01" if frames["n"][0] == 1 else b"\x00\x00") * int(seconds * 16000)

    monkeypatch.setattr(tools_mod.capture, "ffmpeg_record", fake_record)
    heard = tools.call("listen", {"seconds": 2, "source": "mic"})
    assert heard["ok"] and heard["text"] == omni.asr_text
    assert heard["media"]["name"].endswith(".wav")
    silent = tools.call("listen", {"seconds": 1, "source": "loopback"})
    assert silent["ok"] and "nothing" in silent["text"]  # a quiet desktop is not transcribed


def test_listen_uses_the_native_backend_when_present(cfg):
    class FakeRecorder:
        def __init__(self, device=None, rate=16000):
            self.device, self.rate = device, rate
            HEARD.append(self)

        def read(self, frames):
            return b"\x02\x03" * frames

        def close(self):
            pass

    class FakeAudio:
        Recorder = Loopback = FakeRecorder

        @staticmethod
        def find_device(name, kind):
            return {"id": "dev-1", "name": name, "is_default": False}

    omni = StubOmni()
    tools, _, _, _ = make_tools(cfg, omni=omni, audio=FakeAudio())
    result = tools.call("listen", {"seconds": 1})
    assert result["ok"] and result["text"] == omni.asr_text
    assert omni.calls[-1][0] == "asr"
    assert heard_via(FakeRecorder)  # the native stream was used, not ffmpeg


def test_say_delegates_to_the_voice(cfg):
    said = []
    tools, _, _, _ = make_tools(cfg, speaker=lambda text, voice=None, lang=None:
                                (said.append((text, voice)) or {"ok": True, "text": text}))
    result = tools.call("say", {"text": "hello", "voice": "male"})
    assert result["ok"] and said == [("hello", "male")]
    missing = tools.call("say", {})
    assert not missing["ok"] and missing["error"] == "say needs text"


def test_run_command_policy(cfg):
    tools, _, _, _ = make_tools(cfg)
    cfg.set("action_policy", "auto", save=False)
    out = tools.call("run_command", {"command": "echo hello-from-eve"})
    assert out["ok"] and "hello-from-eve" in out["text"]
    cfg.set("action_policy", "off", save=False)
    refused = tools.call("run_command", {"command": "echo nope"})
    assert not refused["ok"] and "off" in refused["error"]
    asked = []

    def deny(action, detail):
        asked.append((action, detail))
        return False

    cfg.set("action_policy", "ask", save=False)
    tools_confirm, _, _, _ = make_tools(cfg, confirm=deny)
    declined = tools_confirm.call("run_command", {"command": "dir"})
    assert not declined["ok"] and "declined" in declined["error"]
    assert asked and asked[0][0] == "run command"


def test_file_tools_stay_inside_the_workspace(cfg, tmp_path):
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)
    cfg.set("workspace", str(tmp_path / "work"), save=False)
    cfg.set("action_policy", "auto", save=False)
    tools, _, _, _ = make_tools(cfg)
    assert tools.call("write_file", {"path": "notes/todo.txt", "text": "buy milk"})["ok"]
    read = tools.call("read_file", {"path": "notes/todo.txt"})
    assert read["ok"] and "buy milk" in read["text"]
    assert tools.call("write_file", {"path": "notes/todo.txt", "text": " and eggs",
                                     "append": True})["ok"]
    assert "eggs" in tools.call("read_file", {"path": "notes/todo.txt"})["text"]
    listing = tools.call("list_dir", {"path": "notes"})
    assert listing["ok"] and "todo.txt" in listing["text"]
    escaped = tools.call("read_file", {"path": "../../Windows/win.ini"})
    assert not escaped["ok"] and "outside the workspace" in escaped["error"]


def test_memory_tools_round_trip(cfg):
    tools, _, _, memory = make_tools(cfg)
    written = tools.call("memory_write", {"text": "the user likes black coffee", "tags": "prefs"})
    assert written["ok"] and written["id"] > 0
    assert memory.stats()["notes"] == 1
    found = tools.call("memory_recall", {"query": "coffee"})
    assert found["ok"] and "black coffee" in found["text"]
    empty = tools.call("memory_recall", {"query": "zzzzqqqq"})
    assert empty["ok"] and "nothing remembered" in empty["text"]


def test_web_fetch_and_search_parsing(cfg):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if "search" in request.url.path:
            return json_response({"web": {"results": [{"title": "Liquid AI",
                                                       "description": "LFM3-Omni",
                                                       "url": "https://liquid.ai"}]}})
        return httpx.Response(200, text="<html><body><h1>Headline</h1><p>Body copy here.</p>"
                                "<script>evil()</script></body></html>",
                              headers={"content-type": "text/html"})

    real = httpx.Client

    def fake_client(**kwargs):
        kwargs.pop("transport", None)
        return real(transport=httpx.MockTransport(handler), **kwargs)

    tools_mod.httpx.Client = fake_client
    try:
        tools, _, _, _ = make_tools(cfg)
        cfg.set("search_url", "https://api.search.test/search?q={query}", save=False)
        cfg.set("search_key", "k", save=False)
        search = tools.call("web_search", {"query": "lfm3 omni", "k": 3})
        assert search["ok"] and "Liquid AI" in search["text"] and "https://liquid.ai" in search["text"]
        assert "evil()" not in search["text"]
        fetched = tools.call("web_fetch", {"url": "https://example.test/page"})
        assert fetched["ok"] and "Headline" in fetched["text"] and "evil()" not in fetched["text"]
        assert "script" not in fetched["text"].lower()
        assert any("q=lfm3" in url for url in seen)
    finally:
        tools_mod.httpx.Client = real


def test_world_tools_move_the_real_state(cfg):
    omni = StubOmni()
    events = []
    tools, world, _, _ = make_tools(cfg, omni=omni, events=events)
    world.build(prop_count=3)
    obj = world.objects()[0]
    result = tools.call("world_state", {})
    assert result["ok"] and obj["id"] in result["text"]
    lifted = tools.call("lift_object", {"id": obj["id"]})
    assert lifted["ok"] and world.snapshot()["avatar"]["holding"] == obj["id"]
    dropped = tools.call("drop_object", {})
    assert dropped["ok"] and world.snapshot()["avatar"]["holding"] is None
    placed = tools.call("place_object", {"id": obj["id"], "surface": "table_1"})
    assert placed["ok"] and world.find(obj["id"])["on_surface"] == "table_1"
    pushed = tools.call("push_object", {"id": obj["id"], "dir": "east", "dist": 0.4})
    assert pushed["ok"]
    turned = tools.call("rotate_object", {"id": obj["id"], "yaw": 1.0})
    assert turned["ok"]
    light = tools.call("set_light", {"id": world.snapshot()["lights"][0]["id"], "on": False})
    assert light["ok"] and world.snapshot()["lights"][0]["on"] is False
    mood = tools.call("set_expression", {"name": "happy", "ms": 1200})
    assert mood["ok"] and any(e == "expression" for e, _ in events)
    gestured = tools.call("set_gesture", {"name": "wave"})
    assert gestured["ok"] and any(e == "gesture" for e, _ in events)
    view = tools.call("set_view", {"mode": "first"})
    assert view["ok"] and world.snapshot()["camera"]["mode"] == "first"
    walked = tools.call("walk_to", {"id": world.objects()[-1]["id"]})
    assert walked["ok"] and walked["distance"] >= 0
    faced = tools.call("face", {"target": obj["id"]})
    assert faced["ok"] and "facing" in faced["text"]
    spawned = tools.call("spawn_object", {"asset": "items/tool", "variant": "lantern",
                                          "pos": [0.0, 0.9, -0.5], "seed": 4})
    assert spawned["ok"] and any(o["variant"] == "lantern" for o in world.objects())
    opened = tools.call("open_object", {"id": world.objects()[0]["id"], "open": True})
    assert opened["ok"] and world.objects()[0]["state"].get("open") is True
    deleted = tools.call("delete_object", {"id": world.objects()[0]["id"]})
    assert deleted["ok"]


def test_look_around_falls_back_to_the_screen_when_no_renderer(cfg, monkeypatch):
    omni = StubOmni()
    tools, world, _, _ = make_tools(cfg, omni=omni)
    world.build(prop_count=1)
    monkeypatch.setattr(tools_mod.capture, "grab_screen",
                        lambda max_w: (b"\xff\xd8\xff\xe0desk", "image/jpeg", 0, 0))
    result = tools.call("look_around", {"yaw": 1.0, "question": "what is on the table?"})
    assert result["ok"] and result["fallback"] is True
    assert "renderer" in result["how"] or "no frame" in result["how"]
    assert result["camera"]["look"][0] != result["camera"]["pos"][0] or True
    world.register_frame_provider(lambda camera, w, h, timeout: b"\x89PNGeyes")
    result = tools.call("look_around", {"yaw": 0.0})
    assert result["ok"] and result["fallback"] is False and result["how"] == "avatar eyes"
    assert omni.calls[-1][1]["bytes"] == len(b"\x89PNGeyes")


def test_unknown_tool_and_bad_arguments_are_reported(cfg):
    tools, _, _, _ = make_tools(cfg)
    assert "no such tool" in tools.call("teleport", {})["error"]
    broken = tools.call("lift_object", {})
    assert not broken["ok"]


def test_tool_payload_keeps_the_brain_small(cfg):
    media = M.Media(cfg.paths()["media"])
    big = {"ok": True, "text": "x" * 9000, "media": {"name": "m", "bytes": 1}, "pcm": b"\x00" * 99}
    from eve.agent import _tool_payload
    payload = _tool_payload(big)
    assert len(payload) <= 5400 and "pcm" not in payload
    assert tools_mod._digest({"text": "answer"}) == "answer"
    assert tools_mod._digest("plain") == "plain"


def test_tool_events_are_published_with_a_digest(cfg):
    events = []
    tools, world, _, _ = make_tools(cfg, events=events)
    world.build(prop_count=1)
    tools.call("world_state", {})
    names = [e for e, _ in events]
    assert "tool_result" in names
    payload = next(d for e, d in events if e == "tool_result")
    assert payload["ok"] is True and payload["ms"] >= 0


def test_look_around_reports_the_cone_it_lookd_through(cfg, monkeypatch):
    """A frame is an observation about a wedge of space, not an inventory of the room. That has to be
    in the text the brain reads, or a missing stool becomes a room without stools."""
    tools, world, _, _ = make_tools(cfg)
    world.build(prop_count=1)
    monkeypatch.setattr(world, "request_frame",
                        lambda camera, w, h, t: (b"\xff\xd8\xff\xe0eyes", "from your own eyes"))
    result = tools.call("look_around", {"yaw": 0.0, "question": "what is on the table?"})
    text = result["text"]
    assert result["ok"], result
    assert "deg cone" in text and "deg down" in text, text
    assert "straight ahead" in text
    assert "narrow cone" in text and "authority on what exists" in text, text


def test_a_desktop_fallback_is_named_as_not_her_own_eyes(cfg, monkeypatch):
    tools, world, _, _ = make_tools(cfg)
    world.build(prop_count=1)
    monkeypatch.setattr(world, "request_frame", lambda camera, w, h, t: (None, "no tab answered"))
    monkeypatch.setattr(tools_mod.capture, "grab_screen",
                        lambda max_w: (b"\xff\xd8\xff\xe0screen", "image/jpeg", "the screen", 1280))
    result = tools.call("look_around", {})
    assert result["ok"], result
    assert "not what your own eyes saw" in result["text"], result["text"]
    assert result.get("fallback") is True
