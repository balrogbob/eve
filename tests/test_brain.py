"""The brain client: streaming tool calls and the tolerances real providers need."""

from __future__ import annotations

import json

import httpx

from conftest import attach_httpx, json_response, sse
from eve.brain import Brain, BrainError, parse_arguments


def make(cfg, seen, responses, base=None):
    brain = Brain(cfg)
    queue = list(responses)

    def handler(request):
        body = request.content.decode() if request.content else ""
        seen.append((request.url.path, json.loads(body or "{}")))
        reply = queue.pop(0) if queue else httpx.Response(500, json={"error": "queue empty"})
        return reply

    attach_httpx(brain, handler, base=base or brain.base_url())
    return brain


def delta(content=None, tool_calls=None, finish=None, model="stub-model"):
    """One SSE chunk. Pass the same model in every delta; the reply keeps the last seen."""
    choice = {"delta": {}, "index": 0}
    if content is not None:
        choice["delta"]["content"] = content
    if tool_calls is not None:
        choice["delta"]["tool_calls"] = tool_calls
    if finish:
        choice["finish_reason"] = finish
    return {"id": "x", "model": model, "choices": [choice]}


def test_streaming_text_usage_and_deltas(cfg):
    seen = []
    brain = make(cfg, seen, [httpx.Response(200, content=sse([
        delta("Hel", model="chosen-model"), delta("lo, ", model="chosen-model"),
        delta("world", model="chosen-model", finish="stop"),
        {"usage": {"prompt_tokens": 21, "completion_tokens": 3}}]))])
    got = []
    reply = brain.think([{"role": "user", "content": "hi"}], on_delta=got.append)
    assert reply.text == "Hello, world"
    assert got == ["Hel", "lo, ", "world"]
    assert reply.usage["prompt_tokens"] == 21
    assert reply.finish_reason == "stop"
    assert reply.model == "chosen-model"
    assert reply.ms >= 0 and reply.first_ms >= 0
    assert not reply.tool_calls
    path, payload = seen[0]
    assert path.endswith("/chat/completions")
    assert payload["stream"] is True
    assert payload["stream_options"]["include_usage"] is True


def test_tool_call_fragments_are_reassembled(cfg):
    seen = []
    brain = make(cfg, seen, [httpx.Response(200, content=sse([
        delta(tool_calls=[{"index": 0, "id": "call_a",
                           "function": {"name": "see_", "arguments": "{\"quest"}}]),
        delta(tool_calls=[{"index": 0,
                           "function": {"name": "screen", "arguments": "ion\": \"the desk\"}"}}]),
        delta(tool_calls=[{"index": 1, "id": "call_b",
                           "function": {"name": "set_expression",
                                        "arguments": "{\"name\": \"happy\"}"}}]),
        delta(finish="tool_calls")]))])
    reply = brain.think([{"role": "user", "content": "look"}],
                        tools=[{"type": "function", "function": {"name": "see_screen"}}])
    assert len(reply.tool_calls) == 2
    first, second = reply.tool_calls
    assert first["id"] == "call_a" and first["name"] == "see_screen"
    assert first["arguments"] == {"question": "the desk"}
    assert second["name"] == "set_expression" and second["arguments"] == {"name": "happy"}
    assert seen[0][1]["tools"][0]["function"]["name"] == "see_screen"
    assert seen[0][1]["tool_choice"] == "auto"


def test_tools_rejected_falls_back_and_absorbs_inline_call(cfg):
    seen = []
    inline = httpx.Response(200, content=sse([
        delta('{"tool": "see_screen", "arguments": {"question": "the desk"}}'),
        delta(finish="stop")]))
    brain = make(cfg, seen, [httpx.Response(400, json={"error": {"message": "tools not supported"}}),
                             inline])
    reply = brain.think([{"role": "user", "content": "look"}],
                        tools=[{"type": "function",
                                "function": {"name": "see_screen", "parameters": {}}}])
    assert reply.tools_dropped is True
    assert seen[1][0].endswith("/chat/completions")
    assert "tools" not in seen[1][1] and "tool_choice" not in seen[1][1]
    assert len(reply.tool_calls) == 1
    assert reply.tool_calls[0]["name"] == "see_screen"
    assert reply.tool_calls[0]["arguments"] == {"question": "the desk"}
    assert reply.text == ""


def test_stream_rejected_falls_back_to_one_shot(cfg):
    seen = []
    brain = make(cfg, seen, [
        httpx.Response(400, json={"error": {"message": "stream not supported"}}),
        httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "plain answer"},
                                                             "finish_reason": "stop"}],
                                  "usage": {"total_tokens": 4}})])
    reply = brain.think([{"role": "user", "content": "hi"}])
    assert reply.text == "plain answer"
    assert "stream" not in seen[1][1]
    assert reply.usage["total_tokens"] == 4


def test_unreachable_brain_raises(cfg):
    brain = Brain(cfg)

    def handler(request):
        raise httpx.ConnectError("nobody home", request=httpx.Request("POST", request.url))

    attach_httpx(brain, handler, base=brain.base_url())
    try:
        brain.think([{"role": "user", "content": "hi"}])
    except BrainError as exc:
        assert "brain request failed" in str(exc)
    else:
        raise AssertionError("an unreachable brain must raise BrainError")


def test_list_models_normalises_shapes(cfg):
    seen = []
    payload = {"data": [{"id": "gpt-x", "name": "GPT X", "meta": {"context_window": 131072},
                         "capabilities": {"tools": True}},
                        {"id": "small"},
                        {"id": "no-tools", "capabilities": {"tools": False}}]}
    brain = make(cfg, seen, [json_response(payload)])
    models = brain.list_models()
    assert [m["id"] for m in models] == ["gpt-x", "no-tools", "small"]
    assert models[0]["context"] == 131072 and models[0]["tool_calling"] is True
    assert models[1]["tool_calling"] is False
    assert models[2]["tool_calling"] is None
    assert seen[0][0].endswith("/models")


def test_list_models_caches_and_refreshes(cfg):
    seen = []
    brain = make(cfg, seen, [json_response({"data": [{"id": "a"}]}),
                             json_response({"data": [{"id": "b"}]})])
    assert brain.list_models()[0]["id"] == "a"
    assert brain.list_models()[0]["id"] == "a"  # cached
    assert brain.list_models(refresh=True)[0]["id"] == "b"
    assert len(seen) == 2


def test_list_models_http_error(cfg):
    seen = []
    brain = make(cfg, seen, [httpx.Response(401, text="bad key")])
    try:
        brain.list_models()
    except BrainError as exc:
        assert "HTTP 401" in str(exc)
    else:
        raise AssertionError("a 401 must raise")


def test_base_url_presets_and_override(cfg):
    from eve.config import BRAIN_PRESETS
    brain = Brain(cfg)
    cfg.set("brain_provider", "zai", save=False)
    cfg.set("brain_base_url", "", save=False)
    assert brain.base_url() == "https://api.z.ai/api/paas/v4"
    cfg.set("brain_provider", "openai", save=False)
    cfg.set("brain_base_url", "http://127.0.0.1:8080/v1/", save=False)
    assert brain.base_url() == "http://127.0.0.1:8080/v1"
    for provider, url in BRAIN_PRESETS.items():
        cfg.set("brain_provider", provider, save=False)
        cfg.set("brain_base_url", "", save=False)
        assert brain.base_url() == url.rstrip("/"), provider
    cfg.set("brain_provider", "not-a-provider", save=False)
    assert brain.base_url() == ""


def test_authorization_header_only_when_key_set(cfg):
    cfg.set("brain_api_key", "secret-token", save=False)
    seen = []
    brain = make(cfg, seen, [json_response({"data": []})])
    from conftest import attach_httpx  # noqa: F401 - keep the import used
    brain.list_models()
    assert brain._headers().get("Authorization") == "Bearer secret-token"
    cfg.set("brain_api_key", "", save=False)
    brain.reset()
    assert "Authorization" not in brain._headers()


def test_parse_arguments_repairs_and_flags():
    assert parse_arguments('{"a": 1}') == {"a": 1}
    assert parse_arguments('{"a": 1,}') == {"a": 1}
    assert parse_arguments('{"a": "x", }') == {"a": "x"}
    assert parse_arguments('junk {"a": 2} junk') == {"a": 2}
    assert parse_arguments("") == {}
    assert parse_arguments("[1, 2]") == {"value": [1, 2]}
    assert parse_arguments({"already": "dict"}) == {"already": "dict"}
    assert parse_arguments("I will look now").get("_raw") == "I will look now"


def test_reply_falsy_when_empty():
    from eve.brain import Reply
    assert not Reply()
    assert Reply(text="hi")
    assert Reply(tool_calls=[{"name": "x"}])


# ------------------------------------------------------------------ unknown model recovery


def test_an_unknown_model_is_swapped_for_what_the_endpoint_offers(cfg):
    seen = []
    cfg.set("brain_model", "qwen4-35b-a3b-compact", save=False)
    brain = make(cfg, seen, [
        httpx.Response(400, json={"error": {"message": "model not found: qwen4-35b-a3b-compact"}}),
        json_response({"data": [{"id": "qwen3.8-flash-next-iq3_s",
                                 "context_length": 524288}]}),
        httpx.Response(200, content=sse([delta(content="served answer", finish="stop",
                                               model="qwen3.8-flash-next-iq3_s")])),
    ])
    reply = brain.think([{"role": "user", "content": "hi"}])
    assert reply.text == "served answer"
    paths = [path for path, _ in seen]
    assert paths[0].endswith("/chat/completions")
    assert paths[1].endswith("/models"), "the endpoint is asked what it actually serves"
    assert paths[2].endswith("/chat/completions")
    assert seen[2][1]["model"] == "qwen3.8-flash-next-iq3_s", "the retry uses the advertised id"
    assert seen[0][1]["model"] == "qwen4-35b-a3b-compact", "the first try used what was configured"


def test_an_unrelated_rejection_does_not_go_model_hunting(cfg):
    seen = []
    cfg.set("brain_model", "served-model", save=False)
    brain = make(cfg, seen, [
        httpx.Response(400, json={"error": {"message": "prompt is too long: 41 tokens"}}),
        httpx.Response(200, content=sse([delta(content="shortened", finish="stop")])),
    ])
    reply = brain.think([{"role": "user", "content": "hi"}], tools=[{
        "type": "function", "function": {"name": "see_screen", "description": "look"}}])
    assert reply.text == "shortened" and reply.tools_dropped is True
    assert all("/models" not in path for path, _ in seen), "no discovery call for a length problem"


def test_the_model_problem_heuristic_is_narrow(cfg):
    brain = make(cfg, [], [])
    wanted = "qwen4-35b-a3b-compact"
    assert brain._looks_like_a_model_problem("HTTP 400: model not found: qwen4-35b-a3b-compact",
                                             wanted)
    assert brain._looks_like_a_model_problem("HTTP 404: The model abc does not exist", "abc")
    assert brain._looks_like_a_model_problem("HTTP 422: unknown model", "x")
    assert not brain._looks_like_a_model_problem("HTTP 400: prompt is too long", "x")
    assert not brain._looks_like_a_model_problem("HTTP 401: No cookie auth credentials found", "x")
    assert not brain._looks_like_a_model_problem("HTTP 500: upstream exploded", "x")


def test_a_slow_local_model_gets_five_minutes_by_default(cfg):
    brain = Brain(cfg)
    assert float(cfg.get("brain_timeout_s")) == 300.0
    assert brain.client().timeout.read == 300.0


def test_raising_the_timeout_replaces_the_client(cfg):
    """A user who bumps the timeout because their model is queueing must not stay stuck on the
    connection pool built with the old value."""
    brain = Brain(cfg)
    before = brain.client()
    cfg.set("brain_timeout_s", 600.0, save=False)
    after = brain.client()
    assert after is not before
    assert before.timeout.read == 300.0 and after.timeout.read == 600.0
    cfg.set("brain_timeout_s", 300.0, save=False)
    back = brain.client()
    assert back.timeout.read == 300.0, "going back to 300 rebuilds for the right reason"
    assert brain.client() is back, "an unchanged signature keeps the pool"


def test_the_advertised_context_window_is_remembered(cfg):
    """The room description is sized from this, so the number has to be noticed when polled."""
    cfg.set("brain_model", "gpt-x", save=False)
    brain = make(cfg, [], [json_response({"data": [{"id": "gpt-x", "context_length": 131072},
                                                   {"id": "other", "context_length": 8192}]})])
    models = brain.list_models(refresh=True)
    assert [m["id"] for m in models] == ["gpt-x", "other"]
    assert int(cfg.get("brain_context")) == 131072, "the model in use, not the first one listed"


def test_an_endpoint_that_will_not_say_leaves_the_size_alone(cfg):
    brain = make(cfg, [], [json_response({"data": [{"id": "mystery"}]})])
    brain.list_models(refresh=True)
    assert int(cfg.get("brain_context") or 0) == 0, "no claim, no change: stay on the cautious budget"


def test_the_output_budget_is_an_eighth_of_the_advertised_context(cfg):
    """The endpoint says how big the window is; a seventh of it is prompt and history, an eighth is
    the answer, and the other seven eighths of that answer are available to the thinking."""
    cfg.set("brain_max_tokens", 0, save=False)
    cfg.set("brain_reasoning_cap", 0, save=False)
    cfg.set("brain_context", 524288, save=False)
    assert Brain(cfg)._budgets() == (65536, 49152)
    cfg.set("brain_context", 32768, save=False)
    assert Brain(cfg)._budgets() == (4096, 3072)
    cfg.set("brain_context", 0, save=False)
    assert Brain(cfg)._budgets()[0] == 8196, "an endpoint that will not say still gets a floor"


def test_both_budgets_can_be_set_by_hand(cfg):
    cfg.set("brain_context", 524288, save=False)
    cfg.set("brain_max_tokens", 24000, save=False)
    cfg.set("brain_reasoning_cap", 6000, save=False)
    assert Brain(cfg)._budgets() == (24000, 6000)
    cfg.set("brain_reasoning_cap", 90000, save=False)
    assert Brain(cfg)._budgets() == (24000, 24000), "thinking can never outgrow the answer budget"


def test_the_thinking_budget_is_told_to_the_endpoint(cfg):
    cfg.set("brain_context", 131072, save=False)
    cfg.set("brain_max_tokens", 0, save=False)
    cfg.set("brain_reasoning_cap", 0, save=False)
    seen = []
    brain = make(cfg, seen, [httpx.Response(200, content=sse([delta("ok", finish="stop")]))])
    brain.think([{"role": "user", "content": "hi"}])
    _, payload = seen[0]
    assert payload["max_tokens"] == 16384
    assert payload["reasoning"] == {"budget_tokens": 12288}
    assert payload["thinking_budget"] == 12288, "servers disagree on the spelling, so say both"


def test_an_answer_truncated_by_its_own_thinking_is_retried_once(cfg):
    """600 tokens of reasoning and no answer at all used to end the turn in silence."""
    seen = []
    brain = make(cfg, seen, [
        httpx.Response(200, content=sse([delta(finish="length")])),
        httpx.Response(200, content=sse([delta("Thirteen stools.", finish="stop")]))])
    reply = brain.think([{"role": "user", "content": "how many stools are here?"}])
    assert reply.text == "Thirteen stools.", seen
    assert len(seen) == 2, "one retry, not a loop"
    first, second = seen[0][1], seen[1][1]
    assert second["max_tokens"] > first["max_tokens"]
    assert "cut off" in second["messages"][-1]["content"]


def test_a_hand_set_context_survives_a_models_poll(cfg):
    cfg.set("brain_context", 131072, save=False)
    brain = make(cfg, [], [json_response({"data": [{"id": "stub-model",
                                                    "context_length": 8192}]})])
    brain.list_models(refresh=True)
    assert int(cfg.get("brain_context")) == 131072, "detection must not overwrite what was typed in"
    assert int(cfg.get("brain_context_detected")) == 8192, "and the claim is still on record"
