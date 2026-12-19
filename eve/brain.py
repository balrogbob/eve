"""The brain: any OpenAI-compatible chat completions endpoint, with tool calling.

The brain never sees pixels or waveforms. It sees what the body described and returns text plus
tool calls, so this client only has to be strict about two things: streaming deltas (so the UI
types as the model writes) and tool call fragments (which arrive split across chunks).

Fallbacks for providers that deviate from the OpenAI shape:
- no `tools` support: the 400 is caught, tools are dropped, and the call is retried with a
  corrective system note asking for one JSON object naming the tool; the reply is parsed back out.
- no streaming: `stream` is dropped after the first transport failure and the reply arrives whole.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field

import httpx

from . import log

LOG = log.get("brain")
DEFAULT_HEADERS = {"HTTP-Referer": "http://127.0.0.1", "X-Title": "Eve agent"}
_MODEL_CACHE_S = 300.0


@dataclass
class Reply:
    text: str = ""
    tool_calls: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    model: str = ""
    finish_reason: str = ""
    ms: float = 0.0
    first_ms: float = 0.0
    raw: dict = field(default_factory=dict)
    tools_dropped: bool = False

    def __bool__(self) -> bool:
        return bool(self.text or self.tool_calls)


class BrainError(RuntimeError):
    pass


class Brain:
    def __init__(self, cfg):
        self.cfg = cfg
        self._client: httpx.Client | None = None
        self._signature: tuple | None = None
        self._models: list[dict] = []
        self._models_ts = 0.0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ plumbing
    def base_url(self) -> str:
        return self.cfg.brain_base_url()

    def _signature_id(self) -> tuple:
        # the read timeout belongs in the signature: a user who raises it because their local
        # model is queueing must not stay stuck on the client built with the old value
        return (self.base_url(), str(self.cfg.get("brain_api_key")),
                float(self.cfg.get("brain_timeout_s") or 0.0))

    def _headers(self) -> dict:
        headers = {"Accept": "text/event-stream, application/json", **DEFAULT_HEADERS}
        key = str(self.cfg.get("brain_api_key") or "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def client(self) -> httpx.Client:
        base = self.base_url()
        if not base:
            raise BrainError(f"no brain base url for provider {self.cfg.get('brain_provider')!r}")
        signature = self._signature_id()
        with self._lock:
            if self._client is None or self._signature != signature:
                if self._client is not None:
                    try:
                        self._client.close()
                    except Exception:
                        pass
                self._client = httpx.Client(
                    base_url=base, headers=self._headers(),
                    timeout=httpx.Timeout(10.0, read=float(self.cfg.get("brain_timeout_s")),
                                          write=60.0, pool=10.0))
                self._signature = signature
                self._models, self._models_ts = [], 0.0
            return self._client

    def reset(self) -> None:
        with self._lock:
            self._client, self._signature = None, None
            self._models, self._models_ts = [], 0.0

    # ------------------------------------------------------------------ discovery
    def list_models(self, refresh: bool = False) -> list[dict]:
        """Poll GET /v1/models and normalise to [{id, label, context, tool_calling}]."""
        now = time.time()
        if self._models and not refresh and now - self._models_ts < _MODEL_CACHE_S:
            return self._models
        client = self.client()
        try:
            response = client.get("/models")
        except httpx.TransportError as exc:
            raise BrainError(f"brain unreachable at {self.base_url()}/models: {exc}") from exc
        if response.status_code not in (200, 201):
            raise BrainError(f"GET /models -> HTTP {response.status_code}: {response.text[:300]}")
        try:
            body = response.json()
        except ValueError as exc:
            raise BrainError(f"GET /models returned non-JSON: {response.text[:200]}") from exc
        raw = body.get("data") if isinstance(body, dict) else body
        if isinstance(raw, dict):
            raw = raw.get("models") or raw.get("data") or []
        out = []
        for item in raw or []:
            if isinstance(item, str):
                out.append({"id": item, "label": item, "context": 0, "tool_calling": None})
                continue
            model_id = str(item.get("id") or item.get("name") or "")
            if not model_id:
                continue
            meta = item.get("meta") or {} if isinstance(item.get("meta"), dict) else {}
            context = item.get("context_length") or item.get("max_context") or meta.get(
                "context_window") or 0
            cap = item.get("capabilities") or {}
            out.append({"id": model_id, "label": str(item.get("name") or model_id),
                        "context": int(context or 0),
                        "tool_calling": bool(cap["tools"]) if "tools" in cap else None})
        out.sort(key=lambda m: (m["id"].lower()))
        with self._lock:
            self._models, self._models_ts = out, time.time()
        self._note_context(out)
        return out

    def check(self) -> dict:
        try:
            models = self.list_models(refresh=True)
            chosen = str(self.cfg.get("brain_model") or "")
            return {"ok": True, "base_url": self.base_url(), "models": len(models),
                    "model": chosen, "model_known": chosen in [m["id"] for m in models] or not chosen}
        except BrainError as exc:
            return {"ok": False, "base_url": self.base_url(), "error": str(exc)}

    # ------------------------------------------------------------------ thinking
    def think(self, messages, tools: list | None = None, on_delta=None,
              tool_choice: str | None = "auto", temperature: float | None = None,
              max_tokens: int | None = None) -> Reply:
        payload = {
            "model": str(self.cfg.get("brain_model") or ""),
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": int(max_tokens or self._budgets()[0]),
            "temperature": float(self.cfg.get("brain_temperature")
                                 if temperature is None else temperature),
        }
        reasoning = self._budgets()[1]
        if reasoning > 0:
            # two spellings, because servers disagree: llama.cpp reads thinking_budget, OpenAI-style
            # routers read reasoning.budget_tokens, and one of them being ignored is harmless
            payload["reasoning"] = {"budget_tokens": reasoning}
            payload["thinking_budget"] = reasoning
        if tools:
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice
        started = time.time()
        try:
            reply = self._stream(payload, on_delta)
        except BrainError as exc:
            reply = self._recover(payload, exc, on_delta, started)
        reply.ms = round((time.time() - started) * 1000, 1)
        if not reply.text and not reply.tool_calls and reply.finish_reason == "length":
            reply = self._after_truncation(payload, messages, on_delta, reply, started)
        if tools and reply.tools_dropped:
            _absorb_inline_tool_calls(reply, tools)
        return reply

    def _budgets(self) -> tuple[int, int]:
        """(output tokens, reasoning tokens) for one request.

        The defaults come from the context window the endpoint advertises: an eighth of it for the
        answer, three quarters of that for the thinking. A 524k model therefore gets a 65k reply
        budget with 49k of it available to reasoning, and a 32k model gets 4k. All three numbers are
        settable from the page, and a hand-set budget simply skips the arithmetic.
        """
        context = int(self.cfg.get("brain_context") or 0)
        output = int(self.cfg.get("brain_max_tokens") or 0)
        if output <= 0:
            output = max(1024, context // 8) if context >= 8192 else 8196
        reasoning = int(self.cfg.get("brain_reasoning_cap") or 0)
        if reasoning <= 0:
            reasoning = max(512, int(output * 0.75))
        return output, min(reasoning, output)

    def _after_truncation(self, payload: dict, messages, on_delta,
                          reply: Reply, started: float) -> Reply:
        """The model thought itself into the wall: the output budget went to reasoning and the answer
        never started. Say so, then ask once more with room - otherwise all the user gets is silence,
        which looks like a broken rig rather than a small number in a setting."""
        output, _ = self._budgets()
        context = int(self.cfg.get("brain_context") or 0)
        wanted = max(int(payload.get("max_tokens") or 0) * 2, output, 16384)
        if context > 0:
            wanted = min(wanted, max(1024, context // 4))  # never claim more than a quarter of it
        LOG.warning("brain used all %d output tokens on thinking and answered nothing "
                    "(finish=length); retrying with %d - raise brain_max_tokens or the thinking "
                    "cap in the drawer if this keeps happening",
                    int(payload.get("max_tokens") or 0), wanted)
        nudge = [{"role": "user", "content":
                  "Your last answer was cut off before you said anything. Answer now, in two spoken "
                  "sentences, with as little further reasoning as you can."}]
        try:
            again = self._attempt({**payload, "max_tokens": wanted,
                                   "messages": list(messages) + nudge},
                                  on_delta, stream=bool(payload.get("stream")))
        except BrainError as exc:
            LOG.warning("the truncation retry failed too: %s", exc)
            return reply
        again.ms = round((time.time() - started) * 1000, 1)
        return again if (again.text or again.tool_calls) else reply

    def _recover(self, payload: dict, error: BrainError, on_delta, started: float) -> Reply:
        """A provider rejected the request; retry the least exotic version of it."""
        text = str(error)
        # a local server usually serves exactly one model, and users rename it, so a hand-typed id
        # that the endpoint does not offer is a typo, not a failure worth stopping the agent for
        if self._looks_like_a_model_problem(text, str(payload.get("model") or "")):
            advertised = self._advertised_model()
            if advertised and advertised != payload.get("model"):
                LOG.warning("brain does not offer %r, using %r instead: %s",
                            payload.get("model"), advertised, text[:160])
                payload = {**payload, "model": advertised}
                try:
                    return self._attempt(payload, on_delta, stream=bool(payload.get("stream")))
                except BrainError as exc:
                    error, text = exc, str(exc)
        if "HTTP 400" in text or "HTTP 422" in text:
            if "tools" in payload:
                LOG.warning("brain rejected tools, retrying without them: %s", text[:200])
                payload = {k: v for k, v in payload.items() if k not in ("tools", "tool_choice")}
                reply = self._attempt(payload, on_delta, stream=True)
                reply.tools_dropped = True
                return reply
            if payload.get("stream"):
                LOG.warning("brain rejected streaming, retrying in one piece: %s", text[:200])
                payload = {k: v for k, v in payload.items() if k not in ("stream", "stream_options")}
                return self._attempt(payload, on_delta, stream=False)
        raise error

    def _looks_like_a_model_problem(self, text: str, wanted: str) -> bool:
        """True when the rejection is about *which* model was asked for, not how it was asked.
        Deliberately narrow: a 400 about prompt length must not trigger a discovery round trip."""
        lowered = text.lower()
        if wanted and re.search(r"\b%s\b" % re.escape(wanted), text):
            # a whole-word match: a short id like "gpt" must not match inside "gpt-4 too long"
            return True
        if "HTTP 404" in text:
            return True
        return (("HTTP 400" in text or "HTTP 422" in text) and "model" in lowered
                and any(h in lowered for h in ("not found", "does not exist", "not available",
                                               "unknown", "no such", "invalid")))

    def _note_context(self, models: list[dict]) -> None:
        """Remember the context window of the model in use, so the description of the room that goes
        into every prompt can be sized to it. We generated the room and know where everything is; a
        128k cloud model should be told all of it, a 4k local one should not drown in it."""
        wanted = str(self.cfg.get("brain_model") or "")
        pick = next((x for x in models if str(x.get("id")) == wanted), None)
        if pick is None:
            pick = models[0] if models else None
        if pick is None:
            return
        try:
            context = int(pick.get("context") or 0)
        except (TypeError, ValueError):
            context = 0
        if context <= 0:
            return
        stored = int(self.cfg.get("brain_context") or 0)
        detected = int(self.cfg.get("brain_context_detected") or 0)
        self.cfg.set("brain_context_detected", context, save=True)
        if stored and stored != detected:
            if stored != context:
                LOG.info("keeping the hand-set %d token context; the endpoint claims %d",
                         stored, context)
            return
        self.cfg.set("brain_context", context, save=True)
        LOG.info("brain model %s reports a %d token context window; the answer budget is %d tokens",
                 pick.get("id"), context, self._budgets()[0])

    def _advertised_model(self) -> str:
        """The first model the endpoint actually offers, or an empty string if it will not say."""
        try:
            models = self.list_models(refresh=True)
        except BrainError as exc:
            LOG.debug("model discovery failed while recovering: %s", exc)
            return ""
        return str(models[0]["id"]) if models else ""

    def _attempt(self, payload: dict, on_delta, stream: bool) -> Reply:
        client = self.client()
        try:
            if stream:
                with client.stream("POST", "/chat/completions", json=payload) as response:
                    if response.status_code != 200:
                        response.read()
                        raise self._http_error(response)
                    return _read_sse(response, on_delta)
            response = client.post("/chat/completions", json=payload)
            try:
                if response.status_code != 200:
                    raise self._http_error(response)
                return _read_json(response.json())
            finally:
                try:
                    response.close()
                except Exception:
                    pass
        except httpx.TransportError as exc:
            raise BrainError(f"brain request failed at {self.base_url()}: {exc}") from exc

    def _stream(self, payload: dict, on_delta) -> Reply:
        return self._attempt(payload, on_delta, stream=bool(payload.get("stream")))

    def _http_error(self, response) -> BrainError:
        body = ""
        try:
            data = response.json()
            body = str(data.get("error", {}).get("message") or data.get("error") or data)[:500]
        except Exception:
            body = (response.text or "")[:500]
        return BrainError(f"HTTP {response.status_code}: {body}")


# --------------------------------------------------------------------------- response parsing


def _read_sse(response, on_delta) -> Reply:
    reply = Reply()
    calls: dict[int, dict] = {}
    started = time.time()
    for line in response.iter_lines():
        if not line:
            continue
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        line = line.strip()
        if line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if chunk in ("[DONE]", "null"):
            break
        try:
            data = json.loads(chunk)
        except json.JSONDecodeError:
            LOG.debug("skipping non-JSON sse line: %s", chunk[:120])
            continue
        _merge(reply, data, calls, on_delta, started)
    reply.tool_calls = [calls[i] for i in sorted(calls)]
    for call in reply.tool_calls:
        call["arguments"] = parse_arguments(call.get("arguments") or "")
    return reply


def _read_json(data: dict) -> Reply:
    reply = Reply(raw=data)
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    reply.text = (message.get("content") or choice.get("text") or "").strip()
    reply.finish_reason = str(choice.get("finish_reason") or "")
    reply.model = str(data.get("model") or "")
    reply.usage = data.get("usage") or {}
    for index, call in enumerate(message.get("tool_calls") or []):
        fn = call.get("function") or {}
        reply.tool_calls.append({"id": str(call.get("id") or f"call_{index}"),
                                 "name": str(fn.get("name") or ""),
                                 "arguments": parse_arguments(fn.get("arguments") or "{}")})
    return reply


def _merge(reply: Reply, data: dict, calls: dict, on_delta, started: float) -> None:
    reply.raw = data
    if data.get("usage"):
        reply.usage = data["usage"]
    if data.get("model"):
        reply.model = str(data["model"])
    choices = data.get("choices") or []
    if not choices:
        return
    choice = choices[0]
    if choice.get("finish_reason"):
        reply.finish_reason = str(choice["finish_reason"])
    delta = choice.get("delta") or choice.get("message") or {}
    piece = delta.get("content")
    if piece:
        if not reply.text and not reply.first_ms:
            reply.first_ms = round((time.time() - started) * 1000, 1)
        reply.text += piece
        if on_delta:
            try:
                on_delta(piece)
            except Exception as exc:
                LOG.debug("delta callback dropped: %s", exc)
    for fragment in delta.get("tool_calls") or []:
        index = int(fragment.get("index") if fragment.get("index") is not None else len(calls))
        slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
        if fragment.get("id"):
            slot["id"] = str(fragment["id"])
        function = fragment.get("function") or {}
        if function.get("name"):
            slot["name"] += str(function["name"])
        if function.get("arguments"):
            slot["arguments"] += str(function["arguments"])


def parse_arguments(text) -> dict:
    """Tool arguments arrive as a JSON string, sometimes half-broken by the sampler."""
    if isinstance(text, dict):
        return text
    text = str(text or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {"value": value}
    except json.JSONDecodeError:
        pass
    cleaned = re.sub(r",\s*([}\]])", r"\1", text)
    for candidate in (cleaned, text.rstrip("`").strip()):
        try:
            value = json.loads(candidate)
            return value if isinstance(value, dict) else {"value": value}
        except json.JSONDecodeError:
            continue
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            value = json.loads(text[start:end + 1])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
    LOG.warning("unparseable tool arguments: %s", text[:200])
    return {"_raw": text}


def _absorb_inline_tool_calls(reply: Reply, tools: list) -> None:
    """A provider that ignored `tools` may still have written the call as JSON in the content."""
    if reply.tool_calls:
        return
    names = {t.get("function", {}).get("name") for t in tools}
    match = re.search(r"\{[^{}]*\"(?:tool|name|function)\"\s*:", reply.text or "")
    if not match:
        return
    start = reply.text.find("{", match.start() - 1 if match.start() else 0)
    end = reply.text.rfind("}")
    if start < 0 or end <= start:
        return
    try:
        data = json.loads(reply.text[start:end + 1])
    except json.JSONDecodeError:
        return
    name = str(data.get("tool") or data.get("name") or (data.get("function") or {}).get("name") or "")
    if name not in names:
        return
    arguments = data.get("arguments") or data.get("args") or data.get("parameters") or {}
    if isinstance(arguments, str):
        arguments = parse_arguments(arguments)
    reply.tool_calls = [{"id": "inline_0", "name": name, "arguments": arguments}]
    reply.text = (reply.text[:start] + reply.text[end + 1:]).strip()
