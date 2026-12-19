"""Eve's HTTP server: the web app, the agent's API, and the shared SSE event stream.

Stdlib only (ThreadingHTTPServer), because Python 3.14 is new and every dependency added is a wheel
that has to exist. The routes and event names are exactly the ones in docs/CONTRACT.md.
"""

from __future__ import annotations

import json
import mimetypes
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import capture as _capture  # noqa: F401  (kept for symmetry with _doctor)
from . import log, media as M, procibridge
from . import skills as skills_mod
from .agent import _load_persona
from .brain import BrainError
from .omni import OmniError

LOG = log.get("server")
MAX_BODY = 64 * 1024 * 1024  # a minute of 24 kHz speech plus headroom, or a video upload
MIME = {".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".html": "text/html; charset=utf-8",
        ".json": "application/json; charset=utf-8", ".glb": "model/gltf-binary",
        ".gltf": "model/gltf+json", ".obj": "text/plain; charset=utf-8",
        ".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac", ".ogg": "audio/ogg",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
        ".svg": "image/svg+xml", ".wasm": "application/wasm", ".vrm": "application/octet-stream",
        ".map": "application/json", ".txt": "text/plain; charset=utf-8"}
CDN_IMPORTMAP = ('<script type="importmap">{"imports":{"three":'
                 '"https://cdn.jsdelivr.net/npm/three@0.187.0/build/three.module.js",'
                 '"three/addons/":"https://cdn.jsdelivr.net/npm/three@0.187.0/examples/jsm/",'
                 '"@pixiv/three-vrm":"https://cdn.jsdelivr.net/npm/@pixiv/three-vrm@3.6.1/'
                 'lib/three-vrm.module.js"}}</script>')
LOCAL_IMPORTMAP = ('<script type="importmap">{"imports":{"three":"/vendor/three/build/'
                   'three.module.js","three/addons/":"/vendor/three/examples/jsm/",'
                   '"@pixiv/three-vrm":"/vendor/three-vrm/three-vrm.module.js"}}</script>')


class _QuietHTTPServer(ThreadingHTTPServer):
    """A browser or a test client that vanishes mid-request is normal: socketserver would print a
    whole traceback for it, which makes a clean selftest look broken."""

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)):
            LOG.debug("%s went away: %s", client_address, exc)
            return
        LOG.debug("handler error from %s", client_address, exc_info=True)


class Server:
    def __init__(self, eve, host: str | None = None, port: int | None = None):
        self.eve = eve
        self.host = host or str(eve.cfg.get("gui_host"))
        # port 0 means "any free port" (the tests), so it must not be treated as "unset"
        self.port = int(eve.cfg.get("gui_port")) if port is None else int(port)
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.url = f"http://{self.host}:{self.port}/"

    def start(self, background: bool = True) -> str:
        handler = make_handler(self.eve)
        # HTTPServer sets SO_REUSEADDR by default, and on Windows that lets a second process bind a
        # port that is already being listened on: two Eves then answer requests on the same URL at
        # random, one of them running stale code. Only ask for reuse when taking any free port.
        try:
            self.httpd = _QuietHTTPServer((self.host, self.port), handler, bind_and_activate=False)
            self.httpd.allow_reuse_address = int(self.port == 0)
            self.httpd.daemon_threads = True
            self.httpd.server_bind()
            self.httpd.server_activate()
        except OSError as exc:
            self.httpd = None
            raise OSError(f"cannot listen on {self.host}:{self.port} - another Eve is already "
                          f"running there ({exc.strerror or exc})") from None
        self.port = self.httpd.server_address[1]
        self.url = f"http://{self.host}:{self.port}/"
        if background:
            self.thread = threading.Thread(target=self.httpd.serve_forever, name="eve-http",
                                           daemon=True)
            self.thread.start()
            LOG.info("Eve is listening on %s", self.url)
        else:
            LOG.info("Eve is listening on %s", self.url)
            try:
                self.httpd.serve_forever()
            except KeyboardInterrupt:
                pass
        return self.url

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


def make_handler(eve):
    web_root = Path(eve.paths["web"])

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "Eve/0.1"
        read_timeout = 30.0
        _counter = 0
        _counter_lock = threading.Lock()

        # ---------------------------------------------------------------- plumbing
        def log_message(self, fmt, *args):  # route the access log through eve.log
            text = str(args[0]) if args else fmt
            if "/api/media/" in text or "/vendor/" in text:
                return
            LOG.debug("%s - %s", self.address_string(), fmt % args)

        def handle_one_request(self):
            # one request, one body: BaseHTTPRequestHandler reuses this instance for every request
            # on a keep-alive connection, and a stale cached body would be read as the new one
            self._raw_body = None
            super().handle_one_request()

        def send(self, body, ctype="application/json; charset=utf-8", status=200, cache=None,
                 extra: dict | None = None):
            if not isinstance(body, (bytes, bytearray)):
                body = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", cache if cache is not None else "no-store")
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if body:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def json_out(self, payload, status=200):
            self.send(payload, status=status)

        def fail(self, status, message):
            self.json_out({"error": str(message)}, status=status)

        def _take_body(self) -> bytes:
            """Read the whole request body before routing. An unread body stays in the socket and
            the next request on this keep-alive connection arrives as garbage ({}GET /...)."""
            cached = getattr(self, "_raw_body", None)
            if cached is not None:
                return cached
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError(f"body too large ({length} bytes)")
            self._raw_body = self.rfile.read(length) if length else b""
            return self._raw_body

        def body_json(self) -> dict:
            raw = self._take_body() or b"{}"
            if not raw:
                return {}
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f"body is not JSON: {exc}") from None
            return data if isinstance(data, dict) else {"value": data}

        def body_bytes(self) -> bytes:
            return self._take_body()

        def client_id(self) -> str:
            with self._counter_lock:
                Handler._counter += 1
                return f"{self.address_string()}-{Handler._counter:05d}"

        # ---------------------------------------------------------------- GET
        def do_GET(self):
            url = urlparse(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            path = url.path
            try:
                if path == "/api/health":
                    self.json_out(eve.status())
                elif path == "/api/config":
                    self.json_out(eve.cfg.as_dict(redact=True))
                elif path == "/api/motion":
                    # the clip index in API shape, so a client does not have to know where on disk
                    # the generated JSON lives
                    self.json_out(eve.motion.manifest())
                elif path.startswith("/api/motion/"):
                    clip = eve.motion.clip_json(path.rsplit("/", 1)[-1].removesuffix(".json"))
                    if clip is None:
                        self.fail(404, "no such clip")
                    else:
                        self.json_out(clip)
                elif path == "/api/bodies":
                    # the pack bodies are on disk or they are not, and the picker should say which
                    self.json_out({"bodies": eve.motion.bodies(),
                                   "clips": len(eve.motion.clips()),
                                   "authored_for": [b["name"] for b in eve.motion.bodies()
                                                    if b.get("tuned_for_motion")]})
                elif path == "/api/skills":
                    self.json_out({"enabled": bool(eve.cfg.get("skills_enabled")),
                                   "skills": eve.skills.listing(),
                                   "index": eve.skills.index_prompt(),
                                   "dir": str(eve.paths["skills"])})
                elif path.startswith("/api/skill/"):
                    try:
                        # the browser percent-encodes, so `Ledger%20Watch` has to unquote to
                        # `Ledger Watch` or a skill you can install is a skill you cannot address
                        found, body = eve.skills.read(unquote(path.rsplit("/", 1)[-1]))
                    except ValueError as exc:
                        self.fail(404, exc)
                    else:
                        self.json_out({"name": found, "body": body})
                elif path == "/api/providers":
                    self.json_out([{"id": k, "base_url": v} for k, v in
                                   _presets().items()])
                elif path == "/api/models":
                    self._models()
                elif path == "/api/persona":
                    self.json_out({"text": _load_persona()})
                elif path == "/api/events":
                    self._events(query)
                elif path == "/api/world":
                    self.json_out(eve.world.snapshot())
                elif path == "/api/world/level.glb":
                    self._world_file("level.glb")
                elif path == "/api/world/level.json":
                    self._world_file("level.json")
                elif path == "/api/world/eve_level.json":
                    self._world_file("eve_level.json")
                elif path == "/api/world/navmesh.obj":
                    self._world_file("navmesh.obj")
                elif path == "/api/world/map.png":
                    self._world_file("map.png")
                elif path == "/api/assets/kits":
                    self._kits()
                elif path.startswith("/api/atlas/"):
                    self._atlas(path, query)
                elif path.startswith("/api/media/"):
                    self._media_file(path[len("/api/media/"):])
                elif path == "/api/avatar":
                    self._avatar()
                elif path.startswith("/api/uploads/"):
                    self._upload_file(unquote(path[len("/api/uploads/"):]))
                elif path == "/api/sessions":
                    self.json_out(eve.transcript.list_all())
                elif path.startswith("/api/sessions/"):
                    self.json_out(eve.transcript.load(Path(path.split("/")[-1]).stem))
                elif path == "/api/logs":
                    self.json_out(log.recent(int(query.get("limit", 200)),
                                             int(query.get("since", 0))))
                elif path == "/api/memory":
                    self.json_out(eve.memory.recall(query.get("q", ""),
                                                    int(query.get("k", 20))))
                elif path in ("/", "/index.html"):
                    self._static(path)
                else:
                    self._static(path)
            except ValueError as exc:
                self.fail(400, exc)  # e.g. an atlas layout the generator does not know
            except BrokenPipeError:
                self.close_connection = True
            except Exception as exc:  # never leak a stack trace into the browser console
                LOG.exception("GET %s failed", path)
                try:
                    self.fail(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    self.close_connection = True

        # ---------------------------------------------------------------- POST
        def do_POST(self):
            path = urlparse(self.path).path
            try:
                self._take_body()
                if path == "/api/config":
                    self._set_config()
                elif path == "/api/skills/zip":
                    params = {k: v[-1] for k, v in parse_qs(urlparse(self.path).query).items()}
                    try:
                        folder = eve.skills.add_zip(self.body_bytes(),
                                                    params.get("name", ""))
                    except ValueError as exc:
                        self.fail(400, exc)
                    else:
                        eve.emit("note", {"kind": "hint",
                                          "text": f"installed skill {folder.name}"})
                        self.json_out({"ok": True, "name": folder.name,
                                       "skills": eve.skills.listing()})
                elif path == "/api/compact":
                    body = self.body_json()
                    self.json_out(eve.agent.compact(focus=str(body.get("focus") or "")))
                elif path == "/api/config/key":
                    body = self.body_json()
                    eve.cfg.set("brain_api_key", str(body.get("key", "")))
                    eve.brain.reset()
                    self.json_out({"ok": True, "config": eve.cfg.as_dict()})
                elif path == "/api/persona":
                    body = self.body_json()
                    eve.agent.persona = str(body.get("text", "")) or _load_persona()
                    self.json_out({"ok": True, "chars": len(eve.agent.persona)})
                elif path == "/api/models/refresh":
                    self._models(refresh=True)
                elif path == "/api/omni/restart":
                    self.json_out(eve.restart_omni())
                elif path == "/api/omni/stop":
                    eve.omni_process.stop()
                    eve.omni.close()
                    self.json_out(eve.status())
                elif path == "/api/chat":
                    self._chat()
                elif path == "/api/speak":
                    self._speak()
                elif path == "/api/interrupt":
                    eve.agent.interrupt()
                    self.json_out({"ok": True})
                elif path == "/api/asr":
                    self._asr()
                elif path == "/api/vision":
                    self._vision()
                elif path == "/api/video":
                    self._video()
                elif path == "/api/approve":
                    body = self.body_json()
                    ok = eve.approve(body.get("id"), bool(body.get("ok", True)))
                    self.json_out({"ok": ok})
                elif path == "/api/world/patch":
                    body = self.body_json()
                    applied = eve.world.apply_ops(body.get("ops") or [], actor=body.get("actor",
                                                                                        "user"))
                    self.json_out({"ops": applied, "world": eve.world.snapshot()})
                elif path == "/api/world/load":
                    self._world_load()
                elif path == "/api/world/render_done":
                    body = self.body_json()
                    self.json_out({"ok": eve.render_done(body.get("render_id"),
                                                         body.get("image_b64", ""))})
                elif path == "/api/world/render":
                    self._render_wait()
                elif path == "/api/assets/preview":
                    self._preview()
                elif path == "/api/memory":
                    body = self.body_json()
                    self.json_out({"id": eve.memory.write(body.get("text", ""),
                                                          body.get("tags", ""))})
                elif path == "/api/doctor":
                    self.json_out(_doctor(eve))
                else:
                    self.fail(404, f"no such endpoint {path}")
            except ValueError as exc:
                self.fail(400, exc)
            except (OmniError, BrainError) as exc:
                # a body or brain that refuses bad input is the caller's problem, not ours
                self.fail(400 if "HTTP 400" in str(exc) else 502, exc)
            except BrokenPipeError:
                self.close_connection = True
            except Exception as exc:
                LOG.exception("POST %s failed", path)
                try:
                    self.fail(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    self.close_connection = True

        def do_PUT(self):
            path = urlparse(self.path).path
            query = {k: v[-1] for k, v in parse_qs(urlparse(self.path).query).items()}
            try:
                self._take_body()
                if path == "/api/skill":
                    data = self.body_bytes()
                    try:
                        # the skill folder namespace is ours, and a skill named "Crate Ledger" is a
                        # perfectly ordinary thing to install: use eve.skills' rule here, not the
                        # uploaded-file rule that forbids spaces. Two rules for one folder was the
                        # bug: PUT refused a name that POST /api/skills/zip created happily.
                        name = skills_mod.safe_name(query.get("name", ""))
                        if not data:
                            raise ValueError("empty upload")
                        folder = eve.skills.save_files(
                            name, {str(query.get("path") or "SKILL.md"): data},
                            require_document=False)
                    except ValueError as exc:
                        self.fail(400, exc)
                    else:
                        self.json_out({"ok": True, "name": folder.name,
                                       "loadable": eve.skills.loadable(folder.name),
                                       "skills": eve.skills.listing()})
                elif path == "/api/file":
                    # read the body before validating anything: a rejected upload that leaves bytes
                    # in the socket corrupts the next request on this keep-alive connection
                    data = self.body_bytes()
                    name = eve.cfg.safe_name(query.get("name", ""))
                    if not data:
                        raise ValueError("empty upload")
                    target = Path(eve.paths["uploads"]) / name
                    target.write_bytes(data)
                    if name.lower().endswith(".vrm"):
                        eve.emit("config", {"avatar": {"url": f"/api/uploads/{name}",
                                                       "bytes": len(data)}})
                        eve.emit("note", {"kind": "hint", "text": f"avatar set: {name} "
                                                                  f"({len(data) // 1024} KB)"})
                    self.json_out({"ok": True, "name": name, "bytes": len(data),
                                   "url": f"/api/uploads/{name}"})
                else:
                    self.fail(404, "no such endpoint")
            except ValueError as exc:
                self.fail(400, exc)
            except Exception as exc:
                LOG.exception("PUT %s failed", path)
                self.fail(500, str(exc))

        def do_DELETE(self):
            path = urlparse(self.path).path
            if path.startswith("/api/memory/"):
                ok = eve.memory.forget(path.rsplit("/", 1)[-1])
                self.json_out({"ok": ok})
            elif path.startswith("/api/skill/"):
                try:
                    removed = eve.skills.delete(unquote(path.rsplit("/", 1)[-1]))
                except ValueError as exc:
                    self.fail(404, exc)
                else:
                    eve.emit("note", {"kind": "hint", "text": f"removed skill {removed}"})
                    self.json_out({"ok": True, "removed": removed})
            else:
                self.fail(404, "no such endpoint")

        # ---------------------------------------------------------------- routes
        def _models(self, refresh: bool = False):
            try:
                models = eve.brain.list_models(refresh=refresh)
                self.json_out({"models": models, "base_url": eve.brain.base_url(),
                               "provider": eve.cfg.get("brain_provider")})
            except BrainError as exc:
                self.json_out({"error": str(exc), "models": getattr(eve.brain, "_models", []),
                               "base_url": eve.brain.base_url()}, status=502)

        def _set_config(self):
            updates = self.body_json()
            changed, restart = eve.cfg.set_many(updates)
            if "brain_base_url" in changed or "brain_api_key" in changed or \
                    "brain_provider" in changed or "brain_model" in changed:
                eve.brain.reset()
            payload = {"ok": True, "changed": changed, "restart_needed": restart,
                       "config": eve.cfg.as_dict()}
            if "quality" in changed or "avatar" in changed or "voice_name" in changed or \
                    "brain_model" in changed:
                eve.emit("config", {"quality": eve.cfg.get("quality"),
                                    "brain": {"model": eve.cfg.get("brain_model"),
                                              "provider": eve.cfg.get("brain_provider")}})
            self.json_out(payload)

        def _events(self, query):
            client_id = self.headers.get("X-Eve-Client") or self.client_id()
            client = eve.hub.join(client_id)
            # an absent header means a tab that has never connected; "0" means "from the beginning",
            # and the two must not be confused or a fresh page gets the chat replayed twice
            last = self.headers.get("Last-Event-ID") or query.get("last_event_id")
            try:
                last_event_id = int(last) if last not in (None, "") else None
            except ValueError:
                last_event_id = None
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("X-Eve-Client", client_id)
                self.end_headers()
                for block in client.stream(last_event_id):
                    self.wfile.write(block.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                client.close()

        def _chat(self):
            body = self.body_json()
            text = str(body.get("text", "")).strip()
            turn_id = eve.agent.run_turn(
                text=text, source=str(body.get("source") or "ui"),
                auto_speak=body.get("auto_speak"))
            self.json_out({"turn_id": turn_id.get("turn_id"), "reply": turn_id.get("reply", ""),
                           "steps": [{"name": s["name"], "ok": s.get("ok"),
                                      "ms": (s.get("result") or {}).get("ms"),
                                      "summary": str((s.get("result") or {}).get("text")
                                                     or (s.get("result") or {}).get("error")
                                                     or "")[:200]}
                                     for s in turn_id.get("steps", [])],
                           "spoken": turn_id.get("spoken"), "ms": turn_id.get("ms"),
                           "error": turn_id.get("error", "")})

        def _speak(self):
            body = self.body_json()
            result = eve.agent.speak(str(body.get("text", "")), voice=body.get("voice"),
                                     lang=body.get("lang"), play=bool(body.get("play", True)))
            self.json_out({k: v for k, v in result.items() if k != "media"} |
                          {"wav_url": (result.get("media") or {}).get("url")})

        def _asr(self):
            raw = self.body_bytes()
            if not raw:
                raise ValueError("no audio in the body")
            answer = eve.omni.asr(raw)
            ref = eve.media.save(raw, "mic", "wav")
            self.json_out({"text": answer["text"], "ms": answer.get("ms"), "media": ref["name"],
                           "url": ref["url"]})

        def _vision(self):
            body = self.body_json()
            image = None
            mime = "image/jpeg"
            if body.get("image_b64"):
                image = M.unb64(body["image_b64"])
            elif body.get("path"):
                image = Path(body["path"]).read_bytes()
            elif body.get("media"):
                image = eve.media.read(body["media"])
            if image is None:
                raise ValueError("need image_b64, path or media")
            image, mime = M.downscale_image(image, int(eve.cfg.get("vision_max_w")))
            answer = eve.omni.describe(image, str(body.get("question") or "Describe this image."),
                                       mime, system=body.get("system"))
            ref = eve.media.save(image, "vision", "jpg" if mime.endswith("jpeg") else "png")
            self.json_out({"text": answer["text"], "ms": answer.get("ms"), "media": ref["name"],
                           "url": ref["url"]})

        def _video(self):
            body = self.body_json()
            path = Path(str(body.get("path", "")))
            if not path.is_absolute():
                path = Path(eve.cfg.get("workspace")) / path
            answer = eve.omni.watch_video(path, str(body.get("question") or "What happens here?"),
                                          media_dir=eve.paths["media"])
            self.json_out({"text": answer["text"], "ms": answer.get("ms"),
                           "source": str(path)})

        def _kits(self):
            try:
                self.json_out(eve.bridge.catalogue())
            except procibridge.BridgeError as exc:
                self.json_out({"error": str(exc), "kits": []}, status=503)

        def _atlas(self, path, query):
            layout = path[len("/api/atlas/"):-4]
            png = eve.bridge.atlas_png(layout, int(query.get("tile", 64)),
                                       query.get("style", "textured"))
            self.send(png, "image/png", cache="public, max-age=86400")

        def _preview(self):
            body = self.body_json()
            png = eve.bridge.thumbnail(str(body["asset"]), body.get("variant"),
                                       int(body.get("seed", 0)), int(body.get("size", 256)))
            self.send(png, "image/png", cache="public, max-age=3600")

        def _world_load(self):
            body = self.body_json()
            snapshot = eve.build_world(asset=body.get("asset"), variant=body.get("variant"),
                                       seed=body.get("seed"),
                                       encounters=body.get("encounters"),
                                       props=body.get("props"), prop_count=body.get("prop_count"))
            self.json_out({"ok": True, "summary": {"rooms": len(snapshot["level"].get("rooms", [])),
                                                   "doors": len(snapshot["level"].get("doors", [])),
                                                   "lights": len(snapshot["lights"]),
                                                   "objects": len(snapshot["objects"])},
                           "world": snapshot})

        def _world_file(self, name: str):
            path = Path(eve.paths["world"]) / "current" / name
            if not path.is_file():
                self.fail(404, f"the world is not built ({name} missing)")
                return
            self.send(path.read_bytes(), MIME.get(path.suffix.lower(), "application/octet-stream"),
                      cache="no-cache")

        def _media_file(self, name: str):
            name = unquote(name)
            if name.startswith("/api/atlas/"):
                # a loader that prefixed its own media path onto an already absolute URI asks for
                # /api/media//api/atlas/x.png; the atlas is shared, so answer it instead of a 404
                return self._atlas(name, {k: v[-1] for k, v in
                                        parse_qs(urlparse(self.path).query).items()})
            try:
                path = eve.media.path_for(name)
            except (FileNotFoundError, ValueError) as exc:
                self.fail(404, exc)
                return
            self.send(path.read_bytes(), MIME.get(path.suffix.lower(), "application/octet-stream"),
                      cache="public, max-age=604800")

        def _upload_file(self, name: str):
            try:
                path = Path(eve.paths["uploads"]) / eve.cfg.safe_name(name)
            except ValueError as exc:
                self.fail(400, exc)
                return
            if not path.is_file():
                self.fail(404, f"no upload named {name!r}")
                return
            self.send(path.read_bytes(), MIME.get(path.suffix.lower(), "application/octet-stream"),
                      cache="no-cache")

        def _avatar(self):
            for candidate in (Path(eve.paths["uploads"]) / "avatar.vrm",
                              Path(eve.paths["uploads"]) / "avatar.vrm.zip"):
                if candidate.is_file():
                    self.send(candidate.read_bytes(),
                              MIME.get(candidate.suffix.lower(), "application/octet-stream"),
                              cache="no-cache")
                    return
            sample = web_root / "samples"
            if sample.is_dir():
                for candidate in sorted(sample.glob("*.vrm")):
                    self.send(candidate.read_bytes(), "application/octet-stream",
                              cache="public, max-age=3600")
                    return
            self.fail(404, "no avatar loaded; pick one in the settings drawer")

        def _render_wait(self):
            body = self.body_json()
            png = eve.render_from(body.get("camera") or {}, int(body.get("width", 1024)),
                                  int(body.get("height", 576)), float(body.get("wait_ms", 8000)) / 1000)
            if png is None:
                self.fail(504, "no frame")
                return
            self.send(png, "image/jpeg", extra={"X-Eve-Rendered": "avatar"})

        def _static(self, path: str):
            rel = (path or "/").lstrip("/") or "index.html"
            candidate = (web_root / rel).resolve()
            root = web_root.resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                self.fail(403, "outside the web root")
                return
            if not candidate.is_file():
                if rel in ("", "index.html"):
                    self.fail(404, "web/index.html is missing")
                    return
                self.fail(404, f"no such file: {rel}")
                return
            ctype = MIME.get(candidate.suffix.lower(),
                             mimetypes.guess_type(str(candidate))[0] or "application/octet-stream")
            body = candidate.read_bytes()
            if candidate.name.endswith(".html"):
                body = _inject_importmap(body.decode("utf-8"), web_root).encode("utf-8")
            self.send(body, ctype,
                      cache="public, max-age=86400" if "/vendor/" in str(candidate).replace("\\", "/")
                      else "no-cache")

    return Handler


def _presets() -> dict:
    from . import config as config_mod
    return config_mod.BRAIN_PRESETS


def procibridge_error():
    from . import procibridge
    return procibridge.BridgeError


def _inject_importmap(html: str, web_root: Path) -> str:
    """The page picks its own module source at load time (vendored /vendor first, the pinned CDN
    when asked with ?cdn=1), so the server only has to drop the authoring placeholder. Splicing a
    second map here would be fatal: a browser accepts exactly one import map per document."""
    if "<!--IMPORTMAP-->" in html:
        html = html.replace("<!--IMPORTMAP-->", "")
    if 'script type="importmap"' in html or "document.write" in html:
        return html
    vendored = (web_root / "vendor" / "three" / "build" / "three.module.js").is_file()
    return html.replace("<head>", "<head>\n" + (LOCAL_IMPORTMAP if vendored else CDN_IMPORTMAP), 1)
    if start >= 0:
        html = html[:start] + CDN_IMPORTMAP + html[end:]
    else:
        html = html.replace("<!--IMPORTMAP-->", CDN_IMPORTMAP)
    return html.replace("<!--IMPORTMAP-->", "")


def _doctor(eve) -> dict:
    """Everything `eve doctor` reports, in one JSON document."""
    from . import capture
    status = eve.status()
    checks = {"llama_server_binary": Path(str(eve.cfg.get("omni_binary"))).is_file(),
              "omni_model": Path(str(eve.cfg.get("omni_model_path"))).is_file(),
              "omni_mmproj": Path(str(eve.cfg.get("omni_mmproj_path"))).is_file(),
              "omni_up": status["omni"]["state"] == "up",
              "ffmpeg": capture.have_ffmpeg(),
              "audio_native": status["audio"].get("built"),
              "procibattle": status["world"].get("procibattle"),
              "brain_configured": status["brain"]["ok"],
              "web_root": (eve.paths["web"] / "index.html").is_file(),
              "vendor_three": (eve.paths["web"] / "vendor" / "three" / "build" /
                               "three.module.js").is_file(),
              "vendor_three_vrm": (eve.paths["web"] / "vendor" / "three-vrm" /
                                   "three-vrm.module.js").is_file(),
              "avatar": (eve.paths["uploads"] / "avatar.vrm").is_file(),
              # optional extras: reported so a user can see what is installed, but a missing pack
              # must not make `eve doctor` fail - the program runs fine without it
              "motion_pack": bool((status.get("body") or {}).get("motion", {}).get("clips")),
              "skills_installed": bool((status.get("skills") or {}).get("skills")),
              "world_built": status["world"]["built"]}
    return {"status": status, "checks": checks,
            "cameras": capture.list_cameras(), "url": f"http://{eve.cfg.get('gui_host')}:"
                                                      f"{eve.cfg.get('gui_port')}/"}
