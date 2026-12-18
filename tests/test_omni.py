"""The body client: request shapes the llama.cpp server actually accepts, and its capability probe.

These tests pin the contract in docs/CONTRACT.md: ASR must carry the `Perform ASR in <lang>.`
system prompt, media goes as base64 content parts, and speech comes back as streamable PCM.
"""

from __future__ import annotations

import json

import httpx

from conftest import attach_httpx, json_response
from eve import media as M
from eve.omni import Caps, Omni, OmniError

ANSWER = {"id": "c1", "choices": [{"message": {"content": "the answer"}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 10, "completion_tokens": 3},
          "timings": {"predicted_per_second": 40.0}}

MODELS = {"object": "list", "data": [{"id": "eve-omni", "object": "model",
                                      "architecture": {"input_modalities": ["text", "image",
                                                                            "audio", "video"],
                                                       "output_modalities": ["text", "audio"]}}]}
PROPS = {"voices": ["female", "male"], "modalities": {"vision": True},
         "build_info": "b13368-7b923e60a", "media_marker": "<__media__>", "model_path": "/m.gguf"}


def make(cfg, seen, health_code=200, speech=None):
    omni = Omni(cfg)

    def handler(request):
        path = request.url.path
        body = request.content
        seen.append((path, request.method, body, dict(request.headers)))
        if path == "/health":
            return httpx.Response(health_code, text="ok")
        if path == "/v1/models":
            return json_response(MODELS)
        if path == "/props":
            return json_response(PROPS)
        if path == "/v1/chat/completions":
            return json_response(ANSWER)
        if path == "/v1/audio/speech":
            return httpx.Response(200, content=speech or (b"\x01\x00" * 7200),
                                  headers={"content-type":
                                           "audio/pcm;rate=24000;encoding=signed-int;bits=16"})
        return httpx.Response(404, json={"error": "no such route"})

    attach_httpx(omni, handler)
    return omni


def test_health_and_caps(cfg):
    seen = []
    omni = make(cfg, seen)
    assert omni.health() == "up"
    caps = omni.caps()
    assert isinstance(caps, Caps)
    assert (caps.image, caps.audio_in, caps.video, caps.speech_out) == (True, True, True, True)
    assert caps.voices == ["female", "male"]
    assert caps.model_id == "eve-omni"
    assert caps.missing() == []
    paths = [p for p, *_ in seen]
    assert "/health" in paths and "/v1/models" in paths and "/props" in paths


def test_health_loading_and_down(cfg):
    assert make(cfg, [], health_code=503).health() == "loading"
    assert make(cfg, [], health_code=404).health() == "down"


def test_asr_uses_the_system_prompt_and_input_audio(cfg):
    seen = []
    omni = make(cfg, seen)
    wav = M.pcm16_to_wav(b"\x00\x01" * 8000, 16000)
    answer = omni.asr(wav)
    assert answer["text"] == "the answer"
    path, method, body, _ = [s for s in seen if s[0] == "/v1/chat/completions"][-1]
    payload = json.loads(body)
    assert payload["model"] == cfg.get("omni_model")
    assert payload["temperature"] == 0.0
    assert payload["messages"][0]["content"] == "Perform ASR in English."
    parts = payload["messages"][1]["content"]
    assert parts[0]["type"] == "input_audio"
    assert parts[0]["input_audio"]["format"] == "wav"
    assert M.unb64(parts[0]["input_audio"]["data"]) == wav


def test_asr_accepts_bare_pcm_and_custom_language(cfg):
    seen = []
    omni = make(cfg, seen)
    omni.asr(b"\x00\x01" * 100, rate=16000, lang="German")
    payload = json.loads([s for s in seen if s[0] == "/v1/chat/completions"][-1][2])
    assert payload["messages"][0]["content"] == "Perform ASR in German."
    wav = M.unb64(payload["messages"][1]["content"][0]["input_audio"]["data"])
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"


def test_describe_sends_a_data_url_image(cfg):
    seen = []
    omni = make(cfg, seen)
    omni.describe(b"\xff\xd8\xff\xe0jpeg", "what is this?", "image/jpeg")
    payload = json.loads([s for s in seen if s[0] == "/v1/chat/completions"][-1][2])
    parts = payload["messages"][1]["content"]
    assert parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert parts[1] == {"type": "text", "text": "what is this?"}
    assert "only on what can be seen" in payload["messages"][0]["content"]


def test_watch_video_inline_data_and_file_uri(cfg, tmp_path):
    seen = []
    omni = make(cfg, seen)
    omni.watch_video(b"glTFsmall", "what happens?")
    payload = json.loads([s for s in seen if s[0] == "/v1/chat/completions"][-1][2])
    assert payload["messages"][0]["content"] == ("Answer questions about the video using what you "
                                                 "see and hear.")
    assert M.unb64(payload["messages"][1]["content"][0]["input_video"]["data"]) == b"glTFsmall"
    big = tmp_path / "big.mp4"
    big.write_bytes(b"x" * (9 * 1024 * 1024))
    omni.watch_video(big, "and now?", media_dir=tmp_path)
    payload = json.loads([s for s in seen if s[0] == "/v1/chat/completions"][-1][2])
    assert payload["messages"][1]["content"][0]["input_video"]["url"].startswith("file:///")


def test_watch_video_missing_file(cfg):
    seen = []
    try:
        make(cfg, seen).watch_video("nope.mp4")
    except OmniError as exc:
        assert "no such video" in str(exc)
    else:
        raise AssertionError("a missing video must raise OmniError")


def test_speak_streams_pcm_and_rebuilds_a_wav(cfg):
    seen = []
    pcm = b"\x02\x00" * 12000
    omni = make(cfg, seen, speech=pcm)
    chunks = []
    result = omni.speak("hello, I am Eve", on_chunk=lambda piece, seq: chunks.append((seq, piece)))
    path, method, body, _ = [s for s in seen if s[0] == "/v1/audio/speech"][-1]
    payload = json.loads(body)
    assert payload["input"] == "hello, I am Eve"
    assert payload["voice"] == "female"
    assert payload["response_format"] == "pcm"
    assert payload["stream_format"] == "audio"
    assert [c for c, _ in chunks] == list(range(len(chunks)))
    assert b"".join(c for _, c in chunks) == pcm
    assert result["rate"] == 24000 and omni.last_rate == 24000
    assert result["frames"] == 12000
    back, rate, channels = M.wav_to_pcm16(result["wav"])
    assert (rate, channels, back) == (24000, 1, pcm)
    assert result["duration_ms"] == 500.0


def test_speak_empty_text_makes_no_request(cfg):
    seen = []
    omni = make(cfg, seen)
    result = omni.speak("   ")
    assert result.get("empty") and not [s for s in seen if s[0] == "/v1/audio/speech"]


def test_chat_error_becomes_omni_error(cfg):
    omni = Omni(cfg)

    def handler(request):
        return httpx.Response(500, json={"error": {"message": "slot busy"}})

    attach_httpx(omni, handler)
    try:
        omni.chat([{"role": "user", "content": "hi"}])
    except OmniError as exc:
        assert "HTTP 500" in str(exc) and "slot busy" in str(exc)
    else:
        raise AssertionError("a 500 must raise")


def test_server_args_follow_the_plan(cfg, monkeypatch):
    from eve import omni as omni_mod
    for key in ("omni_binary", "omni_model_path", "omni_mmproj_path"):
        Path = __import__("pathlib").Path
        Path(str(cfg.get(key))).write_bytes(b"x")
    args = omni_mod.server_args(cfg)
    joined = " ".join(args)
    assert "-dev Vulkan0" in joined and "--reasoning off" in joined
    assert "-ngl 99" in joined and "--no-webui" in joined
    assert f"-c {cfg.get('omni_ctx')}" in joined and "-np 1" in joined
    assert f"--port {cfg.get('omni_port')}" in joined
    assert f"-mm {cfg.get('omni_mmproj_path')}" in joined


def test_server_args_refuse_missing_files(cfg):
    from eve import omni as omni_mod
    try:
        omni_mod.server_args(cfg)
    except OmniError as exc:
        assert "not found" in str(exc)
    else:
        raise AssertionError("missing model files must refuse to launch")
