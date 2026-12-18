"""JSONL transcripts that can be replayed, audited, or used to fine-tune the omni model later.

One file per session in data/sessions. Every line is a small JSON object: one `meta` first, then a
`turn` per exchange. A turn keeps the exact prompts, the media file names, the model answers, the
tool calls with their results, timings and token counts, and the spoken wav - so the pair
(instruction, text, speech target) can be rebuilt without re-running anything. Media is never
inlined: it is referenced by name under data/media.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import log

LOG = log.get("transcript")
SCHEMA = "eve.transcript/1"


def session_id(started: float | None = None) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime(started or time.time()))


class Turn:
    """One exchange, assembled as it happens and written when it ends."""

    def __init__(self, transcript, turn_id: str, source: str, started: float):
        self.owner = transcript
        self.record = {"type": "turn", "turn_id": turn_id, "source": source,
                       "t0": round(started, 3), "in": [], "asr": None, "brain": None,
                       "steps": [], "out": None, "perception": None, "world": None,
                       "interrupted": False, "error": None}
        self.started = started

    def heard(self, event: dict, text: str, media_ref: dict | None = None) -> None:
        self.record["asr"] = {
            "text": text, "ms": event.get("ms"), "wav": (media_ref or {}).get("name"),
            "wav_url": (media_ref or {}).get("url"), "duration_ms": event.get("utter_ms"),
            "level_db": event.get("level_db"), "noise_db": event.get("noise_db"),
            "continues": event.get("continues", False)}

    def text_input(self, text: str) -> None:
        self.record["in"].append({"kind": "text", "text": text})

    def media_input(self, kind: str, ref: dict | None, note: str = "") -> None:
        self.record["in"].append({"kind": kind, "file": (ref or {}).get("name"),
                                  "url": (ref or {}).get("url"), "bytes": (ref or {}).get("bytes"),
                                  "note": note})

    def perception(self, items: dict) -> None:
        self.record["perception"] = items

    def world(self, snapshot: dict) -> None:
        self.record["world"] = {"rev": snapshot.get("rev"),
                                "level": snapshot.get("level"),
                                "objects": [{"id": o["id"], "label": o.get("label"),
                                             "pos": o.get("pos"), "on_surface": o.get("on_surface"),
                                             "attached_to": o.get("attached_to")}
                                            for o in snapshot.get("objects", [])][:40],
                                "avatar": snapshot.get("avatar"),
                                "lights": snapshot.get("lights")}

    def step(self, name: str, args: dict, result, started: float, summary: str = "") -> None:
        ok = not (isinstance(result, dict) and result.get("error"))
        self.record["steps"].append({
            "i": len(self.record["steps"]), "name": name, "args": args, "ok": ok,
            "ms": round((time.time() - started) * 1000, 1),
            "summary": (summary or _clip(result))[:2000],
            "media": (result.get("media") if isinstance(result, dict) else None) or
                     (result.get("glb") if isinstance(result, dict) else None),
            "error": (result.get("error") if isinstance(result, dict) else None)})

    def thinking(self, reply, messages_head: list | None = None) -> None:
        self.record["brain"] = {
            "model": getattr(reply, "model", "") or "", "ms": getattr(reply, "ms", 0),
            "first_ms": getattr(reply, "first_ms", 0), "usage": getattr(reply, "usage", {}),
            "finish": getattr(reply, "finish_reason", ""),
            "tools_dropped": getattr(reply, "tools_dropped", False),
            "steps": self.record["steps"], "prompt_head": _head(messages_head)}

    def spoke(self, speech: dict, wav_ref: dict | None) -> None:
        out = self.record["out"] or {}
        out.update({"wav": (wav_ref or {}).get("name"), "wav_url": (wav_ref or {}).get("url"),
                    "voice": speech.get("voice"), "rate": speech.get("rate"),
                    "speech_ms": speech.get("ms"), "first_ms": speech.get("first_ms"),
                    "duration_ms": speech.get("duration_ms"), "bytes": speech.get("bytes"),
                    "chunks": speech.get("chunks")})
        self.record["out"] = out

    def finish(self, text: str, interrupted: bool = False, error: str = "") -> dict:
        out = self.record["out"] or {}
        out["text"] = text
        self.record["out"] = out
        self.record["t"] = round(time.time(), 3)
        self.record["ms"] = round((time.time() - self.started) * 1000, 1)
        self.record["interrupted"] = bool(interrupted)
        self.record["error"] = error or None
        self.owner.write(self.record)
        return self.record


class Transcript:
    def __init__(self, sessions_dir: Path | str, ident: str | None = None, media=None):
        self.dir = Path(sessions_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.id = ident or session_id()
        self.media = media
        self.path = self.dir / f"{self.id}.jsonl"
        self.turns = 0
        self._started = time.time()

    def write(self, record: dict) -> None:
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:
            LOG.warning("cannot write transcript %s: %s", self.path.name, exc)

    def start(self, meta: dict) -> None:
        self.write({"type": "meta", "schema": SCHEMA, "session": self.id,
                    "started": round(self._started, 3), **meta})

    def begin_turn(self, source: str = "text", text: str = "") -> Turn:
        self.turns += 1
        turn = Turn(self, f"{self.id}-{self.turns:04d}", source, time.time())
        if text:
            turn.text_input(text)
        return turn

    def event(self, kind: str, data: dict) -> None:
        self.write({"type": "event", "kind": kind, "t": round(time.time(), 3), "data": data})

    # ------------------------------------------------------------------ reading
    def list_all(self) -> list[dict]:
        out = []
        for path in sorted(self.dir.glob("*.jsonl"), reverse=True):
            try:
                first = path.open(encoding="utf-8").readline()
                meta = json.loads(first) if first.strip() else {}
            except (OSError, ValueError):
                meta = {}
            out.append({"id": path.stem, "path": str(path), "bytes": path.stat().st_size,
                        "started": meta.get("started"), "turns": _count_turns(path),
                        "brain": meta.get("brain", {}).get("model") if isinstance(
                            meta.get("brain"), dict) else meta.get("brain_model")})
        return out

    def load(self, ident: str | None = None) -> list[dict]:
        path = self.dir / f"{ident or self.id}.jsonl"
        if not path.is_file():
            return []
        records = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
        return records


def _count_turns(path: Path) -> int:
    try:
        with path.open(encoding="utf-8") as handle:
            return sum(1 for line in handle if '"type": "turn"' in line or '"type":"turn"' in line)
    except OSError:
        return 0


def _clip(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("text", "output", "summary", "description", "answer", "reply"):
            if result.get(key):
                return str(result[key])
        return json.dumps({k: v for k, v in result.items() if k not in ("media", "pcm", "wav")},
                          ensure_ascii=False, default=str)
    return str(result)


def _head(messages: list | None, limit: int = 6) -> list[dict]:
    if not messages:
        return []
    out = []
    for message in messages[:limit]:
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(part.get("text", part.get("type"))) for part in content
                               if isinstance(part, dict))
        out.append({"role": message.get("role"), "text": str(content or "")[:400]})
    return out
