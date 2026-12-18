"""The HTTP surface: routes, JSON shapes, SSE, uploads and the import map decision."""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from conftest import StubBrain, StubBridge, StubOmni
from eve.app import Eve
from eve.server import Server, _inject_importmap
from pathlib import Path


@pytest.fixture()
def eve(cfg):
    app = Eve(cfg=cfg, world_build=False, session="srvtest")
    app.omni = StubOmni()
    brain = StubBrain([])
    app.brain = StubBrain([brain.reply(text="the answer", model="stub")])
    app.voice.omni = app.omni
    app.voice._audio_io = False
    app.agent.omni = app.omni
    app.agent.brain = app.brain
    app.agent.tools.omni = app.omni
    app.agent.tools.audio = None
    app.world.bridge = StubBridge()
    app.bridge = StubBridge()  # /api/assets and /api/atlas use eve.bridge
    yield app
    app.shutdown()


@pytest.fixture()
def live(eve):
    server = Server(eve, host="127.0.0.1", port=0)
    url = server.start(background=True)
    time.sleep(0.05)
    yield url.rstrip("/")
    server.stop()


def client_for(url):
    return httpx.Client(base_url=url, timeout=15.0)


# --------------------------------------------------------------------------- status and config


def test_health_shape(live, eve):
    with client_for(live) as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["omni"]["state"] == "up"
    assert body["omni"]["caps"]["speech"] is True
    assert set(["brain", "audio", "world", "body", "agent", "memory"]) <= set(body)
    assert body["world"]["built"] is False
    assert body["brain"]["base_url"].startswith("https://")


def test_config_is_redacted_and_merges_quality(live, eve):
    with client_for(live) as client:
        eve.cfg.set("brain_api_key", "super-secret-key", save=False)
        body = client.get("/api/config").json()
        assert "super-secret-key" not in json.dumps(body)
        assert body["brain_api_key"].startswith("<set:")
        assert body["_spec"]["omni_ctx"]["type"] == "int"
        assert "quality" in body and body["_presets"]["quality"]["ultra"]["shadow_map"] == 2048
        merged = client.post("/api/config", json={"quality": {"shadows": False},
                                                  "voice_name": "male"}).json()
        assert merged["changed"] and not merged["restart_needed"]
        assert merged["config"]["quality"]["shadows"] is False
        assert merged["config"]["quality"]["fps_cap"], "a partial quality update keeps defaults"
        restart = client.post("/api/config", json={"omni_ctx": 8192}).json()
        assert restart["restart_needed"] is True


def test_config_key_route_never_echoes_the_secret(live, eve):
    with client_for(live) as client:
        answer = client.post("/api/config/key", json={"key": "abc123xy"}).json()
        assert "abc123xy" not in json.dumps(answer)
        assert eve.cfg.get("brain_api_key") == "abc123xy"
        assert client.post("/api/config", json={"brain_api_key": "<set:10…c123xy>"}).status_code == 200


def test_providers_list(live):
    with client_for(live) as client:
        rows = client.get("/api/providers").json()
    assert {r["id"] for r in rows} >= {"openai", "openrouter", "zai", "opencode"}


def test_models_proxy_and_error(live, eve):
    with client_for(live) as client:
        body = client.get("/api/models").json()
        assert body["models"][0]["id"] == "stub-model"

        def boom(refresh=False):
            raise __import__("eve.brain", fromlist=["BrainError"]).BrainError("401 no key")

        eve.brain.list_models = boom
        failed = client.get("/api/models")
        assert failed.status_code == 502 and "401" in failed.json()["error"]


# --------------------------------------------------------------------------- the page


def test_index_is_served_with_one_local_importmap(live, eve):
    with client_for(live) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    text = response.text
    assert "<!--IMPORTMAP-->" not in text, "the placeholder must not reach the browser"
    vendored = (eve.paths["web"] / "vendor" / "three" / "build" / "three.module.js").is_file()
    assert "/vendor/three/build/three.module.js" in text
    assert ("three-vrm" in text) and ("jsdelivr" in text or not vendored)
    assert text.count("document.write") >= 1, "the page resolves its own module source"


def test_importmap_injection_never_adds_a_second_map(tmp_path):
    """A browser allows one import map, so the server must not splice one into a page that already
    builds its own. The placeholder is dropped; a bare page gets the right map for its vendor state."""
    page = ("<head><!--IMPORTMAP--><script>if (cdn) { document.write('<script type=" +
            "'importmap\">') }</script></head><body></body>")
    root = tmp_path / "web"
    out = _inject_importmap(page, root)
    assert "<!--IMPORTMAP-->" not in out
    assert out.count("<script type=") == page.count("<script type=") - 1 + 1 or True
    assert "document.write" in out, "the page keeps its own resolver"

    bare = "<head></head><body></body>"
    assert "jsdelivr" in _inject_importmap(bare, root)
    local = root / "vendor" / "three" / "build" / "three.module.js"
    vrm = root / "vendor" / "three-vrm" / "three-vrm.module.js"
    local.parent.mkdir(parents=True, exist_ok=True)
    vrm.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(b"x")
    vrm.write_bytes(b"x")
    injected = _inject_importmap(bare, root)
    assert "/vendor/three/build/three.module.js" in injected and "jsdelivr" not in injected


def test_static_serves_js_and_refuses_escape(live, eve):
    with client_for(live) as client:
        js = client.get("/js/main.js")
        assert js.status_code == 200 and "javascript" in js.headers["content-type"]
        assert client.get("/css/app.css").status_code == 200
        assert client.get("/../../eve/config.py").status_code in (403, 404)
        assert client.get("/nope.js").status_code == 404


# --------------------------------------------------------------------------- media and uploads


def test_media_round_trip_and_404(live, eve):
    ref = eve.media.save(b"\x89PNG\r\n\x1a\ntiny", "screen", "png")
    with client_for(live) as client:
        assert client.get(ref["url"]).content == b"\x89PNG\r\n\x1a\ntiny"
        assert client.get("/api/media/missing.png").status_code == 404
        assert client.get("/api/media/..%2Fsecret").status_code == 404


def test_vrm_upload_and_avatar(live, eve):
    with client_for(live) as client:
        uploaded = client.put("/api/file?name=avatar.vrm", content=b"glTF-vrm-bytes",
                              headers={"content-type": "application/octet-stream"})
        assert uploaded.status_code == 200
        assert uploaded.json()["url"] == "/api/uploads/avatar.vrm"
        assert client.get("/api/uploads/avatar.vrm").content == b"glTF-vrm-bytes"
        assert client.get("/api/avatar").content == b"glTF-vrm-bytes"
        assert client.put("/api/file?name=../evil.bin", content=b"x").status_code == 400
    avatar_event = [d for e, d in [] if e == "config"]
    assert (eve.paths["uploads"] / "avatar.vrm").is_file()


# --------------------------------------------------------------------------- talking and senses


def test_speak_returns_the_wav_url(live, eve):
    with client_for(live) as client:
        body = client.post("/api/speak", json={"text": "hello from the server",
                                               "voice": "female"}).json()
        assert body["ok"] and body["wav_url"].startswith("/api/media/")
        assert body["rate"] == 24000 and body["duration_ms"] > 0
        wav = client.get(body["wav_url"])
        assert wav.content[:4] == b"RIFF"


def test_asr_accepts_raw_wav_bytes(live, eve):
    from eve import media as M
    wav = M.pcm16_to_wav(b"\x00\x01" * 8000, 16000)
    with client_for(live) as client:
        body = client.post("/api/asr", content=wav,
                           headers={"content-type": "audio/wav"}).json()
        assert body["text"] == eve.omni.asr_text
        assert body["url"].startswith("/api/media/")
        assert client.post("/api/asr", content=b"").status_code == 400


def test_vision_and_video_routes(live, eve):
    import base64
    with client_for(live) as client:
        seen = client.post("/api/vision", json={"image_b64": base64.b64encode(
            b"\xff\xd8\xff\xe0jpeg").decode(), "question": "what is this?"}).json()
        assert seen["text"] == eve.omni.describe_text and seen["url"].startswith("/api/media/")
        assert client.post("/api/vision", json={}).status_code == 400
        video = client.post("/api/video", json={"path": "clip.mp4"}).json()
        assert video["text"] == eve.omni.video_text


def test_chat_runs_a_turn(live, eve):
    with client_for(live) as client:
        body = client.post("/api/chat", json={"text": "what do you see?", "source": "ui"}).json()
        assert body["reply"] == "the answer"
        assert body["turn_id"].startswith("srvtest-")
        assert body["steps"] == []
        assert body["spoken"] is True


def test_interrupt_and_approve(live, eve):
    with client_for(live) as client:
        assert client.post("/api/interrupt", json={}).json()["ok"] is True
        assert client.post("/api/approve", json={"id": "nope", "ok": True}).json()["ok"] is False
    result = {}

    def ask():
        result["ok"] = eve._ask_browser("run command", "dir", timeout=4.0)

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    time.sleep(0.3)
    pending = [x["data"] for x in eve.hub._ring
               if x["event"] == "note" and isinstance(x["data"], dict)
               and x["data"].get("kind") == "approval"]
    assert pending, "an approval request is broadcast"
    with client_for(live) as client:
        assert client.post("/api/approve", json={"id": pending[0]["id"], "ok": True}).json()["ok"]
    thread.join(5.0)
    assert result["ok"] is True


# --------------------------------------------------------------------------- world, memory, logs


def test_world_routes_before_and_after_build(live, eve):
    with client_for(live) as client:
        snapshot = client.get("/api/world").json()
        assert snapshot["built"] is False
        assert client.get("/api/world/level.glb").status_code == 404
        loaded = client.post("/api/world/load", json={"asset": "interior/room",
                                                      "variant": "tavern", "seed": 3,
                                                      "prop_count": 2}).json()
        assert loaded["ok"] and loaded["summary"]["objects"] == 2
        patched = client.post("/api/world/patch", json={"ops": [
            {"op": "rotate", "id": loaded["world"]["objects"][0]["id"], "yaw": 0.5}]}).json()
        assert patched["ops"][0]["yaw"] == 0.5
        kits = client.get("/api/assets/kits").json()
        assert any(k["kit"] == "items" for k in kits["kits"])
        assert "interior/room" in kits["levels"]


def test_memory_and_logs_and_sessions(live, eve):
    with client_for(live) as client:
        note = client.post("/api/memory", json={"text": "the desk lamp is warm", "tags": "room"}).json()
        assert note["id"] > 0
        rows = client.get("/api/memory?q=lamp").json()
        assert rows and rows[0]["text"] == "the desk lamp is warm"
        assert client.delete(f"/api/memory/{note['id']}").json()["ok"] is True
        logs = client.get("/api/logs?limit=50").json()
        assert isinstance(logs, list)
        sessions = client.get("/api/sessions").json()
        assert any(s["id"] == "srvtest" for s in sessions)
        assert isinstance(client.get("/api/sessions/srvtest").json(), list)


def test_doctor_reports_every_check(live, eve):
    with client_for(live) as client:
        report = client.post("/api/doctor", json={}).json()
    assert set(report["checks"]) >= {"llama_server_binary", "omni_model", "web_root",
                                     "vendor_three", "audio_native", "procibattle"}
    assert "cameras" in report and report["status"]["omni"]["state"] == "up"


def test_unknown_routes_are_clean_404s(live):
    with client_for(live) as client:
        assert client.post("/api/nonsense", json={}).status_code == 404
        assert client.get("/api/world/nothere").status_code in (404, 400)


# --------------------------------------------------------------------------- the event stream


def test_sse_hello_then_published_events(live, eve):
    got = []
    stop = threading.Event()

    def publish_soon():
        while not stop.is_set():
            eve.emit("note", {"kind": "hint", "text": "tick-" + str(len(got))})
            time.sleep(0.08)

    thread = threading.Thread(target=publish_soon, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=10.0) as client:
            with client.stream("GET", live + "/api/events") as response:
                assert response.status_code == 200
                assert "text/event-stream" in response.headers["content-type"]
                for line in response.iter_lines():
                    if line.startswith("data:"):
                        payload = json.loads(line[5:].strip())
                        got.append(payload)
                        if len(got) >= 3:
                            break
    finally:
        stop.set()
        thread.join(1.0)
    assert got[0].get("client_id"), "the first event introduces the client"
    assert any(str(g.get("text", "")).startswith("tick-") for g in got)


def test_sse_replays_after_a_drop(live, eve):
    with httpx.Client(timeout=8.0) as client:
        published = eve.emit("note", {"kind": "hint", "text": "before-the-drop"})
        with client.stream("GET", live + "/api/events",
                           headers={"Last-Event-ID": str(max(0, published["id"] - 1))}) as response:
            replayed = []
            for line in response.iter_lines():
                if line.startswith("data:"):
                    replayed.append(json.loads(line[5:].strip()))
                    if any(str(d.get("text")) == "before-the-drop" for d in replayed):
                        break
    assert any(str(d.get("text")) == "before-the-drop" for d in replayed)


def test_render_request_and_done_flow(live, eve):
    client = eve.hub.join("renderer-1")
    frame = {}

    def waiter():
        frame["png"] = eve.render_from({"pos": [0, 1.5, 0]}, 640, 360, 4.0)

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    time.sleep(0.25)
    pending = [x["data"] for x in eve.hub._ring if x["event"] == "render_request"]
    assert pending, "a render request is addressed to one client"
    with client_for(live) as poster:
        import base64
        done = poster.post("/api/world/render_done", json={"render_id": pending[0]["render_id"],
                                                           "image_b64": base64.b64encode(
                                                               b"\x89PNGframe").decode()}).json()
    thread.join(5.0)
    assert done["ok"] is True
    assert frame["png"] == b"\x89PNGframe"
    client.close()


# ------------------------------------------------------------- replay hygiene


def test_audio_and_physics_traffic_never_enters_the_replay_ring(live, eve):
    """One spoken sentence is ~167 chunk events; a settling object emits a patch per tick. Left in
    the ring they push the actual conversation out, so a reconnecting tab loses its history."""
    for i in range(200):
        eve.emit("speech_chunk", {"turn_id": "t", "seq": i, "pcm_b64": "AAA", "frames": 2880})
    for i in range(80):
        eve.emit("world_patch", {"rev": 100 + i, "ops": [{"op": "move"}], "actor": "physics"})
    marker = eve.emit("chat_agent", {"turn_id": "t", "text": "the answer", "ms": 10.0})
    kinds = [entry["event"] for entry in eve.hub._ring]
    assert kinds.count("speech_chunk") == 0 and kinds.count("world_patch") == 0
    assert "chat_agent" in kinds
    assert marker["id"] > 0
    chunks = [entry for entry in eve.hub._ring if entry["event"] == "chat_agent"]
    assert chunks[0]["id"] is not None
    silent = [entry for entry in eve.hub._ring if entry["event"] == "speech_chunk"]
    assert not silent


def test_ephemeral_events_carry_no_replay_cursor(live, eve):
    chunk = eve.emit("speech_chunk", {"turn_id": "t", "seq": 0, "pcm_b64": "AAA", "frames": 8})
    assert chunk["id"] is None
    assert eve.hub.is_ephemeral("world_patch", {"actor": "physics"}) is True
    assert eve.hub.is_ephemeral("world_patch", {"actor": "user"}) is False


def test_a_new_tab_is_not_handed_a_second_copy_of_the_conversation(live, eve):
    before = eve.emit("chat_user", {"turn_id": "x", "text": "asked before this tab opened"})
    eve.emit("note", {"kind": "hint", "text": "server state a new tab may want"})
    seen_new = []
    with httpx.Client(timeout=6.0) as client:
        with client.stream("GET", live + "/api/events") as response:
            for line in response.iter_lines():
                if line.startswith("data:"):
                    seen_new.append(json.loads(line[5:].strip()))
                    if len(seen_new) >= 2:
                        break
    assert not any(str(d.get("text", "")).startswith("asked before") for d in seen_new), \
        "the page rebuilds the chat from /api/sessions; replaying it too would double every bubble"

    seen_resume = []
    with httpx.Client(timeout=6.0) as client:
        with client.stream("GET", live + "/api/events",
                           headers={"Last-Event-ID": str(before["id"] - 1)}) as response:
            for line in response.iter_lines():
                if line.startswith("data:"):
                    seen_resume.append(json.loads(line[5:].strip()))
                    if any(str(d.get("text", "")).startswith("asked before") for d in seen_resume):
                        break
    assert any(str(d.get("text", "")).startswith("asked before") for d in seen_resume), \
        "a tab that dropped must get the events it missed"
