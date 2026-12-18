"""Fixtures and fakes. Nothing here touches real hardware or the network."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eve import config as config_mod  # noqa: E402


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    """A Config that ignores the developer's real .env and writes into tmp_path."""
    monkeypatch.setenv("EVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("EVE_WORKSPACE", str(tmp_path / "work"))
    monkeypatch.setenv("EVE_OMNI_MODEL_PATH", str(tmp_path / "model.gguf"))
    monkeypatch.setenv("EVE_OMNI_MMPROJ_PATH", str(tmp_path / "mmproj.gguf"))
    monkeypatch.setenv("EVE_OMNI_BINARY", str(tmp_path / "llama-server.exe"))
    monkeypatch.setenv("EVE_PROCIBATTLE_DIR", str(tmp_path / "Procibattle"))
    monkeypatch.setenv("EVE_BRAIN_API_KEY", "")
    monkeypatch.setenv("EVE_ACTION_POLICY", "auto")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    # the real project root, so the web assets and vendored three.js are the ones under test
    return config_mod.Config(config_mod.ROOT)


class StubOmni:
    """Stands in for eve.omni.Omni: records calls, returns canned answers."""

    def __init__(self, caps=None, describe_text="a wooden table with a red cup",
                 asr_text="hello eve", speech_pcm=b"", video_text="a person reads a book"):
        self.calls: list[tuple[str, dict]] = []
        self.last_rate = 24000
        self._caps = caps or _caps()
        self.describe_text = describe_text
        self.asr_text = asr_text
        self.speech_pcm = speech_pcm
        self.video_text = video_text

    def caps(self, refresh=False):
        return self._caps

    def health(self, timeout=3.0):
        return "up"

    def describe(self, image, question="", mime="image/jpeg", system=None):
        self.calls.append(("describe", {"bytes": len(image), "question": question, "mime": mime}))
        return {"text": self.describe_text, "ms": 42.0, "usage": {"total_tokens": 300}}

    def asr(self, wav, rate=16000, lang=None):
        self.calls.append(("asr", {"bytes": len(wav), "lang": lang}))
        return {"text": self.asr_text, "ms": 30.0, "audio_bytes": len(wav)}

    def listen_ambience(self, wav, rate=16000, question=""):
        self.calls.append(("ambience", {"bytes": len(wav)}))
        return {"text": "a television talking in the background", "ms": 25.0}

    def watch_video(self, source, question="", media_dir=None):
        self.calls.append(("video", {"source": str(source), "question": question}))
        return {"text": self.video_text, "ms": 900.0}

    def speak(self, text, voice=None, lang=None, on_chunk=None, chunk_ms=120.0):
        self.calls.append(("speak", {"text": text, "voice": voice, "lang": lang}))
        pcm = self.speech_pcm or (b"\x00\x01" * 4800)
        if on_chunk:
            step = 5760
            for seq in range(0, max(1, -(-len(pcm) // step))):
                on_chunk(pcm[seq * step:(seq + 1) * step] or b"", seq)
        from eve import media as M
        return {"wav": M.pcm16_to_wav(pcm, 24000), "pcm": pcm, "chunks": 1, "rate": 24000,
                "voice": voice or "female", "ms": 210.0, "first_ms": 60.0,
                "frames": len(pcm) // 2, "duration_ms": len(pcm) / 48.0, "text": text}

    def interrupt(self):
        self.calls.append(("interrupt", {}))


class StubBridge:
    """Stands in for eve.procibridge.Bridge: a two table room and three props."""

    def __init__(self):
        self.built = []

    def build_level(self, asset, variant, seed, out_dir=None, encounters=False, level=1,
                    difficulty="normal"):
        self.built.append((asset, variant, seed))
        return {"asset": f"{asset}", "variant": variant, "seed": seed,
                "bounds": [[-4.0, 0.0, -4.0], [4.0, 3.0, 4.0]], "start": [0.0, 0.0, 2.0, 0.0],
                "lights": [{"pos": [1.0, 1.6, -1.0], "color": [1.0, 0.8, 0.4], "energy": 1.2,
                            "range": 4.0, "part": "lamp_1/body"}],
                "doors": [{"name": "front_door", "moving": True}],
                "moving_parts": ["front_door_leaf"], "markers": [], "rooms": [],
                "atlas": "modern", "kind": "room", "triangles": 1234, "ms": 12.0,
                "surfaces": _surfaces(), "spawn": {"surfaces": ["table_1", "shelf_1"],
                                                   "floor": [[-1.0, 0.0, 0.0], [1.5, 0.0, -1.0]]}}

    def prop_menu(self, wanted):
        return [("items/tool", "lantern"), ("items/treasure", "goblet"), ("items/gear", "pouch")]

    def build_prop(self, asset, variant, seed, media, tile=64):
        sizes = {"lantern": [0.14, 0.25, 0.14], "goblet": [0.09, 0.16, 0.09],
                 "pouch": [0.18, 0.12, 0.06]}
        size = sizes.get(variant, [0.1, 0.1, 0.1])
        return {"glb": {"name": f"obj_{variant}.glb", "url": f"/api/media/obj_{variant}.glb",
                        "path": "/tmp", "bytes": 4096},
                "asset": asset, "variant": variant, "seed": seed,
                "bounds": [[-s / 2 for s in size], [s / 2 for s in size]], "size": size,
                "half": [s / 2 for s in size], "rest_offset": size[1] / 2, "mass": 0.4,
                "sockets": {"grip": {}}, "hold": True, "label": variant,
                "atlas": "items", "atlas_url": "/api/atlas/items.png", "triangles": 200,
                "ms": 3.0}

    def catalogue(self, refresh=False):
        return {"kits": [{"kit": "items", "assets": [{"id": "items/tool", "name": "tools",
                                                      "variants": ["lantern"], "level": False,
                                                      "prop": True, "doc": "", "params": {}}]}],
                "world_kits": ["interior"], "levels": ["interior/room"]}

    def atlas_png(self, layout="items", tile=64, style="textured"):
        return b"\x89PNG\r\n\x1a\nfake"

    def thumbnail(self, asset, variant=None, seed=0, size=128):
        return b"\x89PNG\r\n\x1a\nthumb"


def _surfaces():
    return [
        {"id": "table_1", "label": "long table", "top_y": 0.75,
         "rect": [[-1.0, -1.0], [1.0, 0.0]], "area": 2.0, "holder_id": "table_1/body",
         "height_ok": True},
        {"id": "shelf_1", "label": "shelf", "top_y": 1.6,
         "rect": [[2.0, -2.0], [3.0, -1.5]], "area": 0.5, "holder_id": "shelf_1/body",
         "height_ok": True},
        {"id": "low_stool_1", "label": "stool", "top_y": 0.4,
         "rect": [[-3.0, 1.0], [-2.5, 1.5]], "area": 0.25, "holder_id": "low_stool_1/body",
         "height_ok": True},
    ]


def _caps():
    from eve.omni import Caps
    return Caps(model_id="eve-omni", image=True, audio_in=True, video=True, speech_out=True,
                voices=["female", "male"], build_info="b13368", raw={})


class StubBrain:
    """Returns a scripted list of replies (eve.brain.Reply objects)."""

    def __init__(self, replies):
        from eve.brain import Reply
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.Reply = Reply

    def reply(self, **kwargs):
        return self.Reply(**kwargs)

    def think(self, messages, tools=None, on_delta=None, tool_choice="auto", temperature=None,
              max_tokens=None):
        from eve.brain import Reply
        self.calls.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        if not self.replies:
            return Reply(text="I have nothing more to say.", model="stub", ms=10.0)
        item = self.replies.pop(0)
        if callable(item):
            return item(messages, tools)
        if isinstance(item, Reply):
            if on_delta and item.text:
                on_delta(item.text)
            return item
        return Reply(text=str(item), model="stub", ms=10.0)

    def base_url(self):
        return "https://example.test/v1"

    def list_models(self, refresh=False):
        return [{"id": "stub-model", "label": "stub-model", "context": 8192,
                 "tool_calling": True}]

    def reset(self):
        pass

    def check(self):
        return {"ok": True, "base_url": self.base_url(), "models": 1, "model": "stub-model",
                "model_known": True}


def attach_httpx(client_obj, handler, base=None):
    """Point an Omni/Brain client at a MockTransport instead of a socket."""
    base = (base or client_obj.base_url()).rstrip("/")
    client_obj._client = httpx.Client(base_url=base, transport=httpx.MockTransport(handler),
                                      timeout=5.0)
    client_obj._base = base
    # adopt whatever the object's own cache key is, so the fake is never thrown away because the
    # production signature grew another field
    if hasattr(client_obj, "_signature_id"):
        client_obj._signature = client_obj._signature_id()
    else:
        client_obj._signature = (base, str(getattr(client_obj.cfg, "_values", {})
                                           .get("brain_api_key", "")))
    return client_obj


def json_response(payload, status=200):
    return httpx.Response(status, json=payload)


def sse(lines):
    """Build an SSE body from a list of dicts or raw strings."""
    out = []
    for line in lines:
        payload = line if isinstance(line, str) else json.dumps(line)
        out.append(f"data: {payload}\n\n")
    out.append("data: [DONE]\n\n")
    return "".join(out).encode()


@pytest.fixture()
def stub_omni():
    return StubOmni()


@pytest.fixture()
def stub_bridge():
    return StubBridge()
