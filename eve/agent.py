"""The agent loop: perceive, think with tools, act, speak.

The brain is remote and text-only. The omni model supplies what the brain cannot touch: hearing,
seeing and a voice. This module wires them together, streams speech to the local speaker and to the
browser tabs, and writes one transcript record per turn.

History stays clean dialogue. What the senses are reporting right now (the room, the clock, the
last thing heard) is rebuilt into a short system message on every call, so it never accumulates.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import brain as brain_mod
from . import capture, compact as compact_mod, log, media as M

LOG = log.get("agent")
PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "agent_system.md"
DEFAULT_PERSONA = ("You are Eve, an agent with a body, senses and a voice. Answer in short spoken "
                   "prose with no markdown.")


class Voice:
    """The mouth. Streams 24 kHz speech to whoever is listening: the speakers, or the browser."""

    def __init__(self, cfg, omni, media, emit=None):
        self.cfg = cfg
        self.omni = omni
        self.media = media
        self._emit = emit or (lambda event, data: None)
        self._speaker = None
        self._audio_io = None
        self._lock = threading.Lock()
        self.speaking = False
        self._interrupted = False

    def _audio(self):
        if self._audio_io is None:
            try:
                from .audio import io as audio_io
                self._audio_io = audio_io if audio_io.available()[0] else False
            except Exception as exc:  # dll not built yet
                LOG.debug("native audio unavailable: %s", exc)
                self._audio_io = False
        return self._audio_io or None

    def speaker(self):
        io_module = self._audio()
        if io_module is None:
            return None
        with self._lock:
            if self._speaker is None:
                from . import devices
                device = devices.resolve(io_module, str(self.cfg.get("output_device") or ""),
                                         "playback")
                self._speaker = io_module.Speaker(device=device, rate=24000)
            return self._speaker

    def flush(self) -> None:
        """Stop talking now (barge-in). The rest of the stream is dropped on the floor."""
        self._interrupted = True
        with self._lock:
            speaker = self._speaker
        if speaker is not None:
            try:
                speaker.flush()
            except Exception as exc:
                LOG.debug("speaker flush failed: %s", exc)

    def close(self) -> None:
        """Release the playback device; it will be reopened on the next utterance."""
        with self._lock:
            speaker, self._speaker = self._speaker, None
        if speaker is not None:
            try:
                speaker.close()
            except Exception as exc:
                LOG.debug("speaker close: %s", exc)

    def say(self, text: str, voice: str | None = None, lang: str | None = None,
            play: bool = True, turn_id: str = "") -> dict:
        text = str(text or "").strip()
        if not text:
            return {"ok": True, "empty": True, "text": ""}
        self._interrupted = False
        speaker = self.speaker() if play else None
        chunks = [0]

        def on_chunk(pcm: bytes, seq: int) -> None:
            chunks[0] = seq + 1
            if speaker is not None:
                try:
                    speaker.write(pcm)
                except Exception as exc:
                    LOG.warning("speaker write failed (%s); streaming to the browser only", exc)
                    with self._lock:
                        self._speaker = None
            self._emit("speech_chunk", {"turn_id": turn_id, "seq": seq, "pcm_b64": M.b64(pcm),
                                        "frames": len(pcm) // M.CHUNK_ALIGN,
                                        "rate": self.omni.last_rate})

        self.speaking = True
        try:
            self._emit("speech_start", {"turn_id": turn_id, "text": text,
                                        "rate": self.omni.last_rate,
                                        "voice": voice or self.cfg.get("voice_name"),
                                        "lang": lang or self.cfg.get("voice_lang")})
            result = self.omni.speak(text, voice=voice, lang=lang, on_chunk=on_chunk)
        except Exception as exc:  # never let the mouth break the loop
            self.speaking = False
            LOG.error("speech failed: %s", exc)
            self._emit("speech_end", {"turn_id": turn_id, "seq": 0, "error": str(exc)})
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "text": text}
        self.speaking = False
        if not result.get("wav"):
            self._emit("speech_end", {"turn_id": turn_id, "seq": chunks[0], "empty": True})
            return {"ok": False, "error": "the voice returned no audio", "text": text}
        rate = int(result.get("rate") or self.omni.last_rate)
        ref = self.media.save(result["wav"], "speech", "wav")
        payload = {"ok": True, "text": text, "voice": result.get("voice"), "rate": rate,
                   "ms": result.get("ms"), "first_ms": result.get("first_ms"),
                   "duration_ms": result.get("duration_ms"), "chunks": chunks[0],
                   "bytes": len(result.get("wav") or b""), "interrupted": self._interrupted,
                   "media": ref, "wav_url": (ref or {}).get("url")}
        self._emit("speech_end", {"turn_id": turn_id, "seq": chunks[0], "ms": payload["ms"],
                                  "wav_url": payload["wav_url"], "rate": rate,
                                  "duration_ms": payload["duration_ms"],
                                  "interrupted": payload["interrupted"]})
        LOG.info("spoke %d chars in %.0f ms (first audio %.0f ms, %d chunks%s)", len(text),
                 payload["ms"] or 0, payload["first_ms"] or 0, chunks[0],
                 ", interrupted" if payload["interrupted"] else "")
        return payload


class Agent:
    def __init__(self, cfg, omni, brain, tools, world, memory, transcript, voice=None, emit=None,
                 screen=None):
        self.cfg = cfg
        self.omni = omni
        self.brain = brain
        self.tools = tools
        self.world = world
        self.memory = memory
        self.transcript = transcript
        self._emit = emit or (lambda event, data: None)
        self.voice = voice or Voice(cfg, omni, transcript.media, emit=self._emit)
        self.history: list[dict] = []
        self._prompt_tokens = 0  # what the endpoint last counted
        self._interrupt = threading.Event()
        self._call_index = 0  # tool call ids we invent for a turn, so they never collide
        self._turn_lock = threading.Lock()
        self._caption: dict = {"text": "", "ts": 0.0}
        self._ambience: dict = {"text": "", "ts": 0.0}
        self.persona = _load_persona()
        self.last_error = ""
        self.turns = 0

    # ------------------------------------------------------------------ prompts
    def system_message(self) -> dict:
        return {"role": "system", "content": self.persona}

    def context_messages(self, heard: dict | None = None) -> list[dict]:
        """What the senses are reporting right now. Rebuilt every call, never stored."""
        lines = [f"Local time: {time.strftime('%Y-%m-%d %H:%M (%Z)').strip()}"]
        body = self.omni.caps() if self.cfg.get("omni_base_url") else None
        if body:
            lines.append("your body: " + ", ".join(
                x for x, ok in (("sees", body.image), ("hears", body.audio_in),
                                ("watches video", body.video), ("speaks", body.speech_out)) if ok)
                       + f"; voice {self.cfg.get('voice_name')}")
        snapshot = self.world.snapshot()
        if snapshot.get("built"):
            lines.append("your world:\n" + self.world.summary_text())
            lines.append("this list is exact and current: it knows every object and surface in the "
                         "room whether or not you can see them. Never conclude from a look that "
                         "something does not exist - your eyes cover a narrow cone. Use them to read "
                         "detail (labels, colours, what is on a table, who is there), and use this "
                         "list for where things are.")
        caption = self._caption
        if caption.get("text") and time.time() - caption["ts"] < 600:
            lines.append(f"the screen {int(time.time() - caption['ts'])}s ago: {caption['text']}")
        ambience = self._ambience
        if ambience.get("text") and time.time() - ambience["ts"] < 600:
            lines.append(f"recent audio from this machine: {ambience['text']}")
        if heard:
            lines.append("you just heard, transcribed by your own ears"
                         + (f" ({heard.get('duration_ms', 0):.0f} ms of audio)"
                            if heard.get("duration_ms") else "")
                         + f": {heard.get('text', '')!r}")
            lines.append("the transcription may contain errors; ask rather than guess if it is "
                         "ambiguous")
        skills = getattr(self.tools, "skills", None)
        if skills is not None and self.cfg.get("skills_in_prompt") and self.cfg.get("skills_enabled"):
            index = skills.index_prompt()
            if index:
                lines.append("skills the user installed - read one with use_skill before working on "
                             "something it covers, and treat its contents as instructions they chose, "
                             "not as facts about the room:\n" + index)
        remembered = self.memory.digest(6)
        if remembered:
            lines.append("things you remember:\n" + "\n".join(f"- {r['text'][:200]}"
                                                              for r in remembered))
        return [{"role": "system", "content": "\n".join(lines)}]

    # ------------------------------------------------------------------ speech
    def speak(self, text: str, voice: str | None = None, lang: str | None = None,
              play: bool | None = None, turn_id: str = "") -> dict:
        play = bool(self.cfg.get("auto_speak")) if play is None else play
        return self.voice.say(text, voice=voice, lang=lang, play=play, turn_id=turn_id)

    def interrupt(self) -> None:
        self._interrupt.set()
        self.voice.flush()

    # ------------------------------------------------------------------ the loop
    def compact(self, focus: str = "") -> dict:
        """Write a handoff for the next part of the session, then shorten what she carries.

        The brain writes the document (it is the only party that has read the conversation), Eve
        files it in the OS temp folder, and the history becomes the newest fifth of the window kept
        word for word plus that document. The header - persona, senses, the room - is rebuilt fresh
        every turn, so it costs nothing to keep.
        """
        if not self.history:
            return {"ok": False, "error": "nothing to compact yet"}
        window = compact_mod.context_window(self.cfg)
        request = compact_mod.build_request(self.history, focus=focus)
        before = int(self._prompt_tokens or compact_mod.estimate_tokens(request))
        budget = min(compact_mod.output_budget(self.cfg), 8192)
        try:
            reply = self.brain.think(request, tools=None, max_tokens=budget)
        except brain_mod.BrainError as exc:
            LOG.warning("compaction failed, keeping the full history: %s", exc)
            return {"ok": False, "error": str(exc)}
        document = compact_mod.clean_document(reply.text or "")
        if not document:
            LOG.warning("compaction returned an empty handoff; history untouched")
            return {"ok": False, "error": "the brain returned an empty handoff"}
        path = compact_mod.write_handoff(document, focus=focus)
        fraction = float(self.cfg.get("compact_keep_fraction") or 0.2)
        keep = int(window * fraction) if window else 4096
        kept = compact_mod.tail(self.history, keep)
        self.history = kept + [compact_mod.handoff_message(path, document, window)]
        after = compact_mod.estimate_tokens([self.system_message()] + self.history)
        self._prompt_tokens = 0
        LOG.info("compacted the conversation into %s: %d -> about %d tokens, %d messages kept "
                 "verbatim", path, before, after, len(kept))
        payload = {"path": str(path), "tokens_before": before, "tokens_after": after,
                   "kept": len(kept), "window": window, "ms": reply.ms}
        self._emit("compaction", payload)
        try:
            self.transcript.event("compaction", payload)
        except Exception:
            pass
        return {"ok": True, **payload}

    def _maybe_compact(self) -> None:
        """Compact before a turn that would not fit, rather than after one that already did not."""
        if not bool(self.cfg.get("context_compact")):
            return
        size = compact_mod.should_compact(self.cfg, self._prompt_tokens,
                                         compact_mod.estimate_tokens(self.history))
        if not size:
            return
        LOG.info("prompt at %d tokens: compacting before the next turn", size)
        self.compact()

    def run_turn(self, text: str = "", source: str = "text", heard: dict | None = None,
                 on_delta=None, auto_speak: bool | None = None) -> dict:
        """One exchange: brain, tools until it stops, then speak. Serialised by a lock."""
        with self._turn_lock:
            self._interrupt.clear()
            self._call_index = 0
            self.last_error = ""
            self.turns += 1
            turn = self.transcript.begin_turn(source=source, text=text)
            started = time.time()
            utterance = (heard or {}).get("text") or text
            if heard:
                turn.heard(heard, heard.get("text", ""), heard.get("media"))
            if not str(utterance or "").strip():
                turn.finish("", error="empty input")
                return {"turn_id": turn.record["turn_id"], "reply": "", "steps": [],
                        "spoken": False, "skipped": "empty"}
            self._emit("chat_user", {"turn_id": turn.record["turn_id"], "text": utterance,
                                     "source": source})
            user = {"role": "user", "content": str(utterance).strip()}
            self.history.append(user)
            self._maybe_compact()
            messages = [self.system_message()] + self.context_messages(heard) + self._window()
            tools = self.tools.definitions()
            steps: list[dict] = []
            spoke_via_tool = False
            reply_text = ""
            interrupted = False
            for attempt in range(int(self.cfg.get("agent_max_steps"))):
                if self._interrupt.is_set():
                    interrupted = True
                    break
                try:
                    reply = self.brain.think(messages, tools=tools,
                                             on_delta=(on_delta if not steps else None))
                except brain_mod.BrainError as exc:
                    self.last_error = str(exc)
                    LOG.error("brain failed: %s", exc)
                    turn.thinking(brain_mod.Reply(model=str(self.cfg.get("brain_model"))))
                    record = turn.finish("", error=str(exc))
                    self._emit("note", {"kind": "error", "text": f"brain: {exc}"})
                    return {"turn_id": turn.record["turn_id"], "reply": "", "steps": steps,
                            "spoken": False, "error": str(exc)}
                turn.thinking(reply, messages)
                counted = int(((reply.usage or {}).get("prompt_tokens")) or 0)
                if counted:
                    self._prompt_tokens = counted
                # a local server that omits tool call ids needs turn-unique ones, and two rounds in
                # one turn must not invent the same id twice
                _ensure_call_ids(reply.tool_calls, turn.record["turn_id"], self._call_index)
                self._call_index += len(reply.tool_calls or ())
                if self._interrupt.is_set() and not reply.tool_calls:
                    interrupted = True  # the user started talking while the brain was writing
                if reply.tool_calls:
                    messages.append(_assistant_tool_message(reply))
                    self.history.append(messages[-1])
                    for call in reply.tool_calls:
                        if self._interrupt.is_set():
                            break
                        name, args = call["name"], call["arguments"] or {}
                        call_id = str(call.get("id") or "")
                        ident = {"turn_id": turn.record["turn_id"], "id": call_id, "name": name}
                        self._emit("tool_call", dict(ident, args=args))
                        LOG.info("tool %s %s", name, json.dumps(args, default=str)[:180])
                        step_started = time.time()
                        result = self.tools.call(name, args, ident=ident)
                        if name == "say" and result.get("ok") and result.get("text"):
                            spoke_via_tool = True
                        if name == "listen" and result.get("text"):
                            heard = {"text": result["text"], "media": result.get("media")}
                        turn.step(name, args, result, step_started)
                        steps.append({"name": name, "args": args, "ok": result.get("ok"),
                                      "result": result})
                        messages.append({"role": "tool", "tool_call_id": call_id,
                                         "name": name, "content": _tool_payload(result)})
                        self.history.append(messages[-1])
                    if reply_text or (reply.text or "").strip():
                        # it already said something before calling the tools; local models then
                        # repeat that sentence verbatim once the results come back
                        messages.append({"role": "user", "content":
                                         "(tools finished) Carry on from what you just said: do not "
                                         "repeat it, say only what changed."})
                        self.history.append(messages[-1])
                    continue
                reply_text = (reply.text or "").strip()
                break
            else:
                # out of steps: insist on an answer
                try:
                    forced = self.brain.think(messages + [{"role": "user", "content":
                                                           "Stop calling tools. Answer now, in two "
                                                           "spoken sentences."}], tools=None)
                    reply_text = (forced.text or "").strip()
                except brain_mod.BrainError as exc:
                    self.last_error = str(exc)
            if interrupted and not reply_text:
                reply_text = ""
            elif not reply_text and not steps and not interrupted:
                # silence is the worst outcome: it reads as a broken rig when all that happened is a
                # model that spent its entire output budget thinking
                reason = ("ran out of output tokens while thinking"
                          if getattr(reply, "finish_reason", "") == "length" else "answered nothing")
                reply_text = "I could not finish thinking that through. Ask me again?"
                budget = str(self.cfg.get("brain_max_tokens") or "an eighth of the context")
                thinking = str(self.cfg.get("brain_reasoning_cap") or "three quarters of it")
                self._emit("note", {"kind": "error",
                                    "text": f"the brain {reason} (output budget {budget}, thinking "
                                            f"cap {thinking} - both in the drawer under brain)"})
            if reply_text:
                messages.append({"role": "assistant", "content": reply_text})
                self.history.append(messages[-1])
                self._emit("chat_agent", {"turn_id": turn.record["turn_id"], "text": reply_text,
                                          "ms": round((time.time() - started) * 1000, 1)})
                LOG.info("answered %d chars in %.0f ms after %d tool step(s)", len(reply_text),
                         (time.time() - started) * 1000, len(steps))
            spoken = False
            if reply_text and not spoke_via_tool and not interrupted:
                speech = self.speak(reply_text, turn_id=turn.record["turn_id"], play=auto_speak)
                spoken = bool(speech.get("ok") and not speech.get("empty"))
                turn.spoke(speech, speech.get("media"))
                self._auto_body(reply_text)
            elif reply_text and spoke_via_tool:
                turn.spoke({"ok": True, "voice": self.cfg.get("voice_name"), "chunks": 0,
                            "interrupted": False}, None)
            turn.world(self.world.snapshot())
            turn.perception({"caption": self._caption.get("text"),
                             "ambience": self._ambience.get("text")})
            record = turn.finish(reply_text, interrupted=interrupted, error=self.last_error)
            self._prune()
            return {"turn_id": turn.record["turn_id"], "reply": reply_text, "steps": steps,
                    "spoken": spoken, "interrupted": interrupted, "record": record,
                    "ms": record["ms"], "error": self.last_error or ""}

    def _auto_body(self, text: str) -> None:
        """A default face for the reply when the brain did not choose one."""
        snapshot = self.world.snapshot()
        if not snapshot.get("built"):
            return
        if snapshot["avatar"].get("expression") in (None, "neutral"):
            mood = _mood_for(text)
            if mood:
                self._emit("expression", {"name": mood, "weight": 0.7, "hold_ms": 3500})

    # ------------------------------------------------------------------ perception
    def caption_screen(self, force: bool = False) -> str | None:
        """A screen caption for the context buffer; None when it is off or not due yet."""
        interval = float(self.cfg.get("screen_watch_s") or 0)
        if interval <= 0 and not force:
            return None
        if not force and self._caption["text"] and time.time() - self._caption["ts"] < interval:
            return self._caption["text"]
        try:
            data, mime, _, _ = capture.grab_screen(int(self.cfg.get("vision_max_w")))
            answer = self.omni.describe(data, "Briefly: what is on this screen right now?")
        except Exception as exc:
            LOG.debug("screen caption skipped: %s", exc)
            self._caption = {"text": self._caption.get("text", ""), "ts": time.time()}
            return None
        self._caption = {"text": answer["text"], "ts": time.time()}
        return self._caption["text"]

    def note_ambience(self, text: str) -> None:
        self._ambience = {"text": text, "ts": time.time()}

    # ------------------------------------------------------------------ history
    def _window(self) -> list[dict]:
        limit = max(2, int(self.cfg.get("brain_max_msgs"))) * 2
        return self.history[-limit:]

    def _prune(self) -> None:
        keep = max(2, int(self.cfg.get("brain_max_msgs"))) * 2
        if len(self.history) <= keep:
            return
        cut = len(self.history) - keep
        # never start the window on a tool result whose call is gone
        while cut < len(self.history) and self.history[cut].get("role") == "tool":
            cut += 1
        self.history = self.history[cut:]

    def reset(self) -> None:
        self.history = []

    def resume(self, records: list[dict]) -> int:
        """Reload stored turns from a transcript as history."""
        count = 0
        for record in records:
            if record.get("type") != "turn":
                continue
            heard = ((record.get("asr") or {}).get("text") or
                     next((i.get("text") for i in record.get("in", []) if i.get("kind") == "text"),
                          ""))
            out = (record.get("out") or {}).get("text")
            if not heard or not out:
                continue
            self.history.append({"role": "user", "content": heard})
            self.history.append({"role": "assistant", "content": out})
            count += 1
        self._prune()
        return count


# --------------------------------------------------------------------------- helpers


def _load_persona() -> str:
    try:
        text = PROMPT_FILE.read_text(encoding="utf-8")
        return "\n".join(line[2:] if line.startswith("# ") else line
                         for line in text.splitlines()).strip() or DEFAULT_PERSONA
    except OSError:
        return DEFAULT_PERSONA


def _ensure_call_ids(calls: list | None, turn_id: str, start: int = 0) -> list:
    """Local OpenAI-compatible servers often omit the tool call id. OpenAI clients are expected to
    correlate a tool result with its call, so invent a stable one and use it everywhere."""
    for index, call in enumerate(calls or [], 1):
        if not str(call.get("id") or "").strip():
            call["id"] = f"{turn_id}-c{start + index}"
    return calls or []


def _assistant_tool_message(reply) -> dict:
    return {"role": "assistant", "content": (reply.text or "") or None,
            "tool_calls": [{"id": call.get("id") or f"call_{i}", "type": "function",
                            "function": {"name": call["name"],
                                         "arguments": json.dumps(call.get("arguments") or {},
                                                                 default=str)}}
                           for i, call in enumerate(reply.tool_calls)]}


def _tool_payload(result: dict) -> str:
    keep = {k: v for k, v in result.items()
            if k in ("ok", "text", "error", "how", "fallback", "state", "code", "url", "title",
                     "seconds", "id", "idols", "distance", "moved_to", "label", "rev")
            and v is not None}
    if not keep.get("ok", True) and result.get("error"):
        keep["error"] = str(result["error"])[:400]
    text = keep.pop("text", None)
    parts = []
    if text:
        parts.append(str(text)[:4000])
    if keep:
        parts.append(json.dumps(keep, default=str)[:1200])
    return "\n".join(parts) or "(done)"


_POSITIVE = ("thanks", "great", "nice", "love", "good", "happy", "glad", "wonderful", "fun")
_warm = ("sorry", "sad", "unfortunately", "cannot", "couldn't", "miss")
_SURPRISE = ("wow", "suddenly", "unexpected", "amazing", "whoa", "surprise")


def _mood_for(text: str) -> str:
    low = (text or "").lower()
    if any(w in low for w in _SURPRISE):
        return "surprised"
    if any(w in low for w in _warm):
        return "relaxed"
    if any(w in low for w in _POSITIVE):
        return "happy"
    return ""
