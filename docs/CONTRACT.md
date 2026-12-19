# Eve interface contract

Everything in this file is frozen while the parts are built in parallel. If a part needs a change
here, it says so in its result note instead of silently inventing a route.

Units and conventions: metres, y-up, right-handed (three.js default, matches `procibattle.level/1`);
yaw in radians about +Y with 0 facing +Z; time in Unix seconds (float); sample rates 16000 for
speech-in (ASR) and 24000 for speech-out (TTS), mono s16le on the wire unless stated.

## Process map

| Process | Default port | Role |
| --- | --- | --- |
| `llama-server.exe` (Vulkan) | 9931 | LFM3-Omni body: ASR, image/video understanding, TTS. OpenAI-compatible |
| `python -m eve gui` | 8790 | Eve: agent loop, world authority, HTTP+SSE server, static web app, native audio |
| remote brain | https | any OpenAI-compatible chat-completions endpoint |
| browser tab(s) | - | three.js renderer: VRM body + local world; mic capture; user input |

Eve owns the world and the conversation. The browser is a renderer plus an extra pair of eyes
(screenshots) and ears (mic). Nothing in the browser is authoritative except the pixels it draws.

## HTTP API served by Eve

All JSON bodies are UTF-8. Errors are `{"error": "<message>"}` with a 4xx/5xx status. Routes that
return audio or images return raw bytes with the right `Content-Type`.

### status and config

| Route | Body / result |
| --- | --- |
| `GET /api/health` | `{ok, ts, omni:{state, url, caps:{image,audio,video,voices}}, brain:{provider, base_url, model, ok}, audio:{backend, built, mic, output, loopback}, world:{built, asset, rev, objects}, body:{clients, avatar}}` |
| `GET /api/config` | the full config object (see keys below); `brain_api_key` is returned redacted as `"<set:…abc>"` |
| `POST /api/config` | partial config object; returns the new config. Applies live where possible: brain client is rebuilt, `quality`/`avatar`/`camera` are pushed to clients over SSE, `omni_base_url` only takes effect after `POST /api/omni/restart` (the reply says so in `"restart_needed"`) |
| `POST /api/config/key` | `{"key": "<brain api key>"}` sets only the secret, never logged |
| `GET /api/providers` | `[{id, base_url, label}]` from `config.BRAIN_PRESETS` |
| `GET /api/models` | proxies the brain's `GET /v1/models`, normalised to `[{id, label, context, tool_calling}]`, cached 300 s; on failure `{"error":…, "models":[…]}` with the raw list when parsable |
| `POST /api/omni/restart` | relaunches llama-server through `scripts/launch_omni.ps1`, waits for health, replies with `GET /api/health` content |
| `POST /api/omni/stop` | stops it (PID file) |

### motion, bodies and skills

| Route | Body / result |
| --- | --- |
| `GET /api/motion` | the clip manifest: `{schema, source, clips[], bind, bind_joints, bind_note, reach}`. `bind` is one entry per joint of the skeleton the clips were baked from - `axis` (where the bone points in its own frame), `second` (a non-collinear branch that resolves the roll about it), `second_from` (`authored`, `parent_projection`, or `degenerate`) and `length_mm`. It lives here because it belongs to the hierarchy, not to a clip, so a client has a basis before it fetches anything. `reach` gives the source chain lengths (hips to hand, thigh, shin) to fit bodies whose limbs are a different length - **for translation only; rotations are never scaled** |
| `GET /api/motion/<name>.json` | one clip's **frames** (`joints`, `tracks`, `bind_overrides`), never the manifest row: a route ending in `.json` that answers with an index entry looks like a working animation and renders a body frozen in its bind pose |
| `GET /api/bodies` | `{bodies: [{name, url, bytes, pack, tuned_for_motion}], clips, authored_for}`. The uploaded avatar leads when there is one; `web/animations/bodies.json` is the same list generated offline for mock mode, and the server is authoritative because it sees uploads made after the file was written |
| `GET /api/skills` | `{enabled, dir, index, skills[]}` where each skill has `name`, `title`, `description`, `document`, `url`, `bytes`, `files`, `extras[]`, `use_when`, `updated` |
| `GET /api/skill/<name>` | `{name, body}` - the skill document, as text the drawer can show |
| `PUT /api/skill?name=&path=` | raw bytes of one file inside a skill folder; the reply says `loadable`, which stays false until a `SKILL.md` or README arrives, so a multi-file folder upload can report progress |
| `POST /api/skills/zip` | a zip of one skill folder (a single wrapping directory is stripped and names the skill); `?name=` overrides |
| `DELETE /api/skill/<name>` | `{ok, removed}` |
| `POST /api/compact` | `{ok, path, tokens_before, tokens_after, kept, window, ms}` - or `{ok: false, error}` with the history untouched |

Two rules that were bugs once. **Skill names** follow one rule - the skill namespace (`eve.skills.safe_name`) allows letters, digits, dot, dash and spaces, *not* the uploaded-file rule that forbids them - and the routes `unquote` the path segment, so `Ledger Watch` can be installed, read and deleted by the same name; when PUT used the file rule, `POST /api/skills/zip` happily created folders that `GET` and `DELETE` could not address. **Clip files**: every manifest clip entry carries `file` (the static path, always served) and `routes` (static then API), because a manifest that 404s produces a still body and screenshots that look like an animation bug.

### talking and senses

| Route | Body / result |
| --- | --- |
| `POST /api/chat` | `{"text": "…", "source": "ui\|cli\|mic", "auto_speak": true}` runs one full agent turn; returns `{turn_id, reply, steps:[{name,args,ok,summary}], spoken: bool}` |
| `GET /api/stream/text?q=…` | SSE variant of `/api/chat` for a typed question, emits the same events as `/api/events` plus `chat_delta` for the reply |
| `POST /api/speak` | `{"text":"…","voice":"female","lang":"en","play":true}` → `{wav_url, ms, bytes}`; speech also streams to clients as `speech_chunk` events when `play` is true |
| `POST /api/interrupt` | `{"turn_id": null}` stops playback (flush) and asks the agent loop to abandon the current turn |
| `POST /api/asr` | raw WAV bytes in the body (`Content-Type: audio/wav`, sent by the browser mic path) → `{"text": "…", "ms": 812}` |
| `POST /api/vision` | `{"image_b64": "…", "question": "…", "context": "screen\|world\|file"}` → `{"text":"…"}`; `{"path": "…png"}` also accepted |
| `POST /api/video` | `{"path": "clip.mp4", "question": "…"}` → `{"text":"…","frames":120}` |
| `GET /api/media/<name>` | a stored media file (wav/png/glb), served with cache headers |
| `PUT /api/file?name=avatar.vrm` | raw bytes upload; `name` is restricted to `[A-Za-z0-9._-]` starting with alnum, stored under `data/uploads/`; for `*.vrm` pushes the SSE `avatar` event |
| `GET /avatar`, `GET /api/avatar` | `data/uploads/avatar.vrm` if present, otherwise the bundled `web/samples/*.vrm`; 404 only when neither exists |

### world

| Route | Body / result |
| --- | --- |
| `GET /api/world` | current `eve.world/1` snapshot (below) |
| `POST /api/world/patch` | `{"ops":[…], "actor":"user\|agent\|ui"}` same ops as the agent's tools; returns the new snapshot |
| `POST /api/world/load` | `{"asset":"interior/room","variant":"office","seed":7,"difficulty":"normal","encounters":false,"props":["items/tool","items/consumable"],"prop_count":8}` builds a level with Procibattle (this can take seconds) and returns `{ok, rev, glb_url, json_url, navmesh_url, summary:{rooms,doors,lights,markers,objects}}` |
| `GET /api/world/level.glb` | the built level GLB (atlas embedded) |
| `GET /api/world/level.json` | the `procibattle.level/1` data file Eve wrote |
| `GET /api/world/navmesh.obj` | navmesh as OBJ |
| `GET /api/world/map.png` | top-down navmesh image |
| `GET /api/assets/kits` | Procibattle catalogue filtered to world-usable assets `{kits:[{kit, assets:[{id,name,variants,params,doc,tri_est}]}], styles, world_kits}` |
| `POST /api/assets/preview` | `{"asset":"items/tool","variant":"mug","seed":3,"size":256}` → PNG thumbnail |
| `POST /api/world/render` | `{"render_id":"r7","camera":{…},"width":1024,"height":576,"wait_ms":8000}` blocks until the browser posts the frame (or times out with 504 `{"error":"no frame"}`) |
| `POST /api/world/render_done` | `{"render_id":"r7","image_b64":"…","w":1024,"h":576}` |

### memory, logs, transcripts

| Route | Body / result |
| --- | --- |
| `GET /api/memory?q=…&k=8` | `[{id, text, tags, ts, score}]` (FTS5 bm25; empty `q` lists the newest) |
| `POST /api/memory` | `{"text":"…","tags":["pref"]}` → `{id}` |
| `DELETE /api/memory/<id>` | `{ok}` |
| `GET /api/sessions` | `[{id, started, turns, path}]` |
| `GET /api/sessions/<id>` | the JSONL file as one JSON array |
| `GET /api/logs?limit=200&since=…` | `[{ts, level, msg}]` from the ring buffer |
| `GET /api/events` | SSE hub, see below |

Static: `/` → `web/index.html`, `/js/*`, `/css/*`, `/vendor/*`, `/favicon.ico`.

## SSE hub (`GET /api/events`)

`Content-Type: text/event-stream`, each event has `id: <n>` and `event: <type>`, data is one JSON
object. Eve keeps a 512 event ring so a reconnect with `Last-Event-ID` replays what it missed, and
sends `event: ping` roughly every 6 s so proxies do not cut the stream. The first thing any client
sees is `event: hello`; what was missed comes next, then live events.

Two rules keep a reconnecting tab honest without duplicating what it already has:

* **Ephemeral events carry no `id:` line** and never enter the ring: `speech_chunk`, and
  `world_patch` whose `actor` is `"physics"`. A spoken sentence is ~167 chunks and a settling object
  emits a patch per tick, which would otherwise push the conversation out of the 512 event ring.
  Because they are unnumbered they also never move a client's `Last-Event-ID` cursor.
* **A first-time listener is not handed the conversation.** Without a `Last-Event-ID` header the
  replay skips `chat_user`, `chat_delta`, `chat_agent`, `tool_call`, `tool_result` and `speech_*`:
  the page rebuilds the transcript from `GET /api/sessions`, so replaying them too drew every bubble
  twice. `Last-Event-ID: 0` means "from the beginning" and gets everything.

| Event | Data | Sent to |
| --- | --- | --- |
| `hello` | `{client_id, ts, clients}` | one client, before any replay |
| `state` | same object as `GET /api/health` | all, on any change |
| `config` | `{quality:{…}, avatar:{url,bytes}, camera:{…}, brain:{model,provider}}` | all, after `POST /api/config` |
| `chat_user` | `{turn_id, text, source}` | all |
| `chat_delta` | `{turn_id, text}` brain reply tokens while streaming | all |
| `chat_agent` | `{turn_id, text, ms, usage}` final agent text | all |
| `tool_call` | `{turn_id, id, name, args}` | all |
| `motion` | `{name, ms, loop, weight, category, file, source}` - a body clip to play; `source` says which verb asked for it. Emitted by the tool layer, so the brain does not have to remember to move |
| `compaction` | `{path, tokens_before, tokens_after, kept, window, ms}` - the older part of the conversation was summarised into a handoff document in the OS temp folder |
| `tool_result` | `{turn_id, id, name, ok, summary, ms}` | all; `id` is the `tool_call` id, and a call whose provider sent no id gets `{turn_id}-c{n}` so the row can still be closed |
| `speech_start` | `{turn_id, rate:24000, voice, lang, text}` | all |
| `speech_chunk` | `{turn_id, seq, pcm_b64, frames}` s16 mono 24 kHz, ~120 ms each | all |
| `speech_end` | `{turn_id, seq, wav_url, duration_ms, error?}` | all; `error` means playback failed |
| `expression` | `{name, weight, hold_ms}` | all |
| `gesture` | `{name, ms, loop}` | all |
| `head_look` | `{target:[x,y,z] \| object_id \| "user" \| "camera"}` | all |
| `listen_open` / `listen_close` | `{source, until}` native mic state | all |
| `world_init` | full snapshot | all clients, whenever the world is (re)built |
| `world_patch` | `{rev, ops:[…]}` | all clients, for every change after the build |

A rebuild emits **exactly one** `world_init` and no patches underneath it: the browser would start
loading the level and the props from the patch and then throw them away when the snapshot arrived.
| `render_request` | `{render_id, camera:{pos,look,fov,width,height}, deadline}` | the render-owner client only |
| `log` | `{ts, level, msg}` | all (INFO and up, capped) |
| `note` | `{text, kind:"hint\|warn\|error"}` | all, for UI toasts |

Status codes: a bad request (unreadable JSON, unsafe name, unknown atlas layout, no audio, missing
argument) is `400 {"error": "…"}`; a refused body or brain call is `400` when the upstream said 400
and `502` otherwise; anything else is `500` with the exception name in `error`. Request bodies are
always read before validation, so a rejected upload cannot desynchronise the keep-alive connection.

The client that answered a `render_request` becomes the render owner for 120 s; if no client is
connected, `POST /api/world/render` 504s and the agent falls back to desktop capture.

## World schema `eve.world/1`

```json
{
  "schema": "eve.world/1",
  "rev": 42,
  "built": true,
  "level": {"asset": "interior/room", "variant": "office", "seed": 7,
            "glb_url": "/api/world/level.glb", "json_url": "/api/world/level.json",
            "navmesh_url": "/api/world/navmesh.obj",
            "bounds": [[-4.0, 0.0, -4.0], [4.0, 3.0, 4.0]],
            "start": [0.0, 0.0, 0.0], "rooms": ["office"], "summary": {}},
  "avatar": {"x": 0.0, "y": 0.0, "z": 0.0, "yaw": 1.5708, "scale": 1.0,
             "expression": "neutral", "gesture": null, "holding": null,
             "look": "camera", "facing_object": null},
  "lights": [{"id": "lamp_1", "kind": "point", "pos": [1.0, 1.6, -1.0],
              "color": "#ffd9a0", "intensity": 1.2, "on": true}],
  "objects": [{"id": "mug_1", "label": "white mug", "asset": "items/tool", "variant": "mug",
               "seed": 3, "glb_url": "/api/media/obj_mug_1.glb",
               "pos": [1.1, 0.75, -0.9], "yaw": 0.4, "size": [0.09, 0.1, 0.09],
               "mass": 0.3, "kind": "prop", "rest_y": 0.0,
               "attached_to": null, "on_surface": "table_1", "state": {}, "hidden": false}],
  "surfaces": [{"id": "table_1", "label": "desk", "top_y": 0.74,
                "rect": [[0.6, -1.2], [1.8, -0.6]], "holder_id": "node:desk_top"}],
  "camera": {"mode": "third", "pos": [0.0, 1.6, 3.2], "look": [0.0, 1.1, 0.0], "fov": 55,
             "follow_avatar": true},
  "quality": {"pixel_ratio_cap": 1.5, "resolution_scale": 1.0, "fps_cap": 60,
              "shadows": true, "shadow_map": 1024, "msaa": 4, "bloom": false,
              "outline": true, "spring_bones": true, "anisotropy": 4,
              "tone_mapping": "aces", "background": "#0c0c10", "fog": false,
              "navmesh_visible": false, "show_grid": false}
}
```

Ops in `world_patch` / `POST /api/world/patch` (all fields optional except `op` and the ids):

| `op` | fields | meaning |
| --- | --- | --- |
| `move` | `id, pos:[x,y,z]` or `id, to:"<surface_id>"` | teleport to a point or onto a surface |
| `rotate` | `id, yaw` or `id, yaw_delta` | set or add yaw |
| `nudge` | `id, dir:"north\|south\|east\|west\|up\|down", dist` | push along a direction (physics applies) |
| `scale` | `id, size:[x,y,z]` | resize (recomputes AABB) |
| `lift` | `id` | avatar picks it up (attaches to the right hand) |
| `drop` | `id` | releases it to fall |
| `place` | `id, surface, offset?` | put on a named surface |
| `spawn` | `object:{…}` (full object record, `glb_url` may be `null` until generated) | add |
| `delete` | `id` | remove |
| `show` / `hide` | `id` | visibility |
| `state` | `id, state:{…}` | per-object state, e.g. `{"lid":"open"}`, `{"on":true}` |
| `open` / `close` | `id` | doors and lids from `level.json` (node-level, uses `state`) |
| `light` | `id, on?, intensity?, color?, pos?` | add or change a light |
| `avatar` | `x?, y?, z?, yaw?, scale?, look?` | move the body |
| `camera` | `mode?, pos?, look?, fov?, follow_avatar?` | view (`first`, `third`, `orbit`, `front`) |
| `expression` / `gesture` | `name, weight?, ms?` | body acting; also mirrored to SSE of the same name |
| `clear` | - | remove all spawned props, keep the architecture |

The server ticks movable props at 30 Hz: gravity 9.81, AABB against `level.bounds` and the floors
from the navmesh heights, rest on `surfaces[].top_y`, pairwise separation, sleep below 2 mm of
motion. Attached objects skip physics. A patch from the browser only ever sends user intent (drag,
context menu); the server is the one that emits `world_patch`.

## Agent tools (brain-facing JSON schema names, implemented in `eve/tools.py`)

`senses`: `see_screen`, `look_at_image`, `watch_video`, `listen`, `say`, `remember_seeing`
`world`: `world_state`, `look_around`, `move_object`, `lift_object`, `drop_object`, `place_object`,
`push_object`, `rotate_object`, `spawn_object`, `delete_object`, `open_object`, `set_light`,
`walk_to`, `face`, `set_expression`, `set_gesture`, `set_view`, `rebuild_world`
`doing`: `run_command`, `read_file`, `write_file`, `list_dir`
`web`: `web_search`, `web_fetch`
`memory`: `memory_write`, `memory_recall`

`look_around(yaw, pitch, fov)` is the avatar's own eyes: it asks the connected browser for a frame
from that camera, sends it to omni vision with the question, and returns the description. It says
so in the tool result when it had to fall back to the desktop screen instead.

## Native audio C ABI (`native/eve_audio.h`, built as `eve_audio.dll`)

Implemented over the miniaudio single header (0.11.x, the copy vendored in
`llama.cpp-b13368/vendor/miniaudio/miniaudio.h`, re-vendored to `native/vendor/`).

```c
typedef enum ea_kind {
  EA_CAPTURE = 1, EA_PLAYBACK = 2, EA_LOOPBACK = 4, EA_DUPLEX = 8
} ea_kind;
/* formats: 0 = f32, 1 = s16 */

int32_t     ea_context_init(int32_t backend_mask);   /* 0 = auto (wasapi, dsound, winmm) */
void        ea_context_uninit(void);
const char* ea_version_string(void);
int32_t     ea_is_loopback_supported(void);
int32_t     ea_device_count(int32_t kind);           /* kind is one of ea_kind */
int32_t     ea_device_get(int32_t kind, int32_t index, char* id_out, int32_t id_cap,
                          char* name_out, int32_t name_cap, int32_t* is_default_out);
int32_t     ea_device_find(const char* name_substring, int32_t kind,
                           char* id_out, int32_t id_cap);   /* case-insensitive */

int32_t     ea_stream_open(int32_t kind, const char* device_id_or_null,
                           int32_t sample_rate, int32_t channels, int32_t format);
int32_t     ea_stream_start(int32_t handle);
int32_t     ea_stream_stop(int32_t handle);
void        ea_stream_close(int32_t handle);
int32_t     ea_read(int32_t handle, void* pcm_out, int32_t n_frames);       /* blocks */
int32_t     ea_read_poll(int32_t handle, int32_t* frames_available_out);
int32_t     ea_write(int32_t handle, const void* pcm_in, int32_t n_frames); /* blocks */
int32_t     ea_write_room(int32_t handle, int32_t* frames_out);
int32_t     ea_flush(int32_t handle);                 /* drop queued playback now */
int32_t     ea_stream_rate(int32_t handle);           /* negotiated rate */
int32_t     ea_resample(const void* src, int32_t src_frames, int32_t src_rate,
                        void** dst_out, int32_t dst_rate, int32_t channels, int32_t format);

int32_t     ea_decode(const void* data, int32_t len, int32_t* rate_out, int32_t* ch_out,
                      int32_t* frames_out, void** pcm_out);           /* wav/mp3/flac -> s16 */
int32_t     ea_encode_wav(const void* pcm, int32_t frames, int32_t rate, int32_t ch,
                          void** out, int32_t* out_len);              /* s16 -> wav */
void        ea_free(void* p);
const char* ea_last_error(void);
```

Rules: `int32_t` return is a miniaudio `ma_result` (`MA_SUCCESS == 0` is success, others are
errors); handles are positive integers, `0` is invalid; all calls are thread-safe per device
except `ea_read`/`ea_write` on one handle from two threads at once; buffers from `ea_decode`,
`ea_resample`, `ea_encode_wav` are freed with `ea_free`. `ea_last_error` returns a pointer to a
thread-local static string, valid until the next failing call. `EA_LOOPBACK` uses
`ma_device_type_loopback` on the render device (WASAPI only; process filtering left off).

The Python layer (`eve/audio/native.py`) declares every `argtypes`/`restypes`, and
`eve/audio/io.py` exposes `list_devices(kind)`, `Recorder(device, rate=16000)`,
`Loopback(device=None, rate=16000)`, `Speaker(device=None, rate=24000)` with `.write(pcm16)`,
`.flush()`, `.room()`, plus `decode_audio(data) -> (pcm16, rate, ch)` and
`pcm_to_wav(pcm16, rate, ch) -> bytes`.

## Web app layout (`web/`)

ES modules, no build step. Import map (served by Eve, rewritten to local files when
`scripts/fetch_assets.ps1` has been run):

```html
<script type="importmap">{"imports":{
  "three": "/vendor/three/build/three.module.js",
  "three/addons/": "/vendor/three/examples/jsm/",
  "@pixiv/three-vrm": "/vendor/three-vrm/three-vrm.module.js"
}}</script>
```

Vendored from Procibattle (`Procibattle/procibattle/gui/static/vendor/three`, r187):
`build/three.module.js`, `build/three.core.js`, `examples/jsm/{controls/OrbitControls.js,
controls/TransformControls.js, loaders/GLTFLoader.js, loaders/DRACOLoader.js, utils/BufferGeometryUtils.js,
utils/SkeletonUtils.js}` and the postprocessing set (`EffectComposer`, `RenderPass`, `UnrealBloomPass`,
OutputPass`) plus `environments/RoomEnvironment.js` which Procibattle does not carry — those come from
`scripts/fetch_assets.ps1` (jsDelivr, pinned `three@0.187.0`). `@pixiv/three-vrm@3.6.1` is fetched by
the same script; the page must fall back to the CDN import map when local files are absent and must
still work without any avatar (draw a placeholder capsule and keep the world running).

Modules: `main.js` (boot, loop, wiring), `net.js` (SSE reader, fetch helpers, reconnect with
`Last-Event-ID`), `renderer.js` (scene, lights, quality settings application, screenshot),
`level.js` (level GLB + `level.json` → node registry, doors, navmesh overlay, surfaces), `avatar.js`
(VRM load, humanoid, spring bones, lookAt, expressions, gesture player), `lipsync.js` (viseme driver
from the playing 24 kHz buffer), `world.js` (object registry, interpolation of server transforms,
drag/select UI), `controls.js` (the engine settings drawer), `mic.js` (AudioWorklet capture → 16 kHz
mono WAV → `POST /api/asr`), `ui.js` (chat log, activity feed, world inspector, toasts).

Required UI, in one page:
- 3D viewport (dominant), with the avatar, the world, and an orbit/first/third/front camera switch.
- Engine controls drawer: omni base URL, brain provider select + base URL + API key + model picker
  (fed by `GET /api/models` with a manual entry field), quality group (all keys of `quality` above,
  plus a "low/medium/high/ultra" preset row), VRM file picker (`<input type=file>` + drag-drop →
  `PUT /api/file?name=avatar.vrm`, plus the stored URL shown), world group (asset/variant/seed/load,
  list from `GET /api/assets/kits`), audio group (mic device, output device, TTS voice, VAD slider),
  agency group (action policy, screen watch seconds, auto-speak toggle), and Apply/Restart-omni buttons.
- Chat panel: user and agent text, tool calls with arguments and results, latency chips, and a mic
  push-to-talk button (hold space or click) with a level meter.
- World inspector: the object list with live positions, click to select, drag to move (sends
  `move`), and context actions (lift, drop, place on X, hide, delete).
- Status bar: omni/brain/health state, VRAM/GPU line from `/api/health` if present, connected clients.

Every control writes through `POST /api/config` (server is the source of truth) and also mirrors to
`localStorage` under `eve.ui.*` for pure client preferences such as camera damping.

## Config keys (`eve/config.py`, `.env`, and the JSON shape of `GET /api/config`)

```
omni_base_url=http://127.0.0.1:9931/v1     omni_model=eve-omni        omni_timeout_s=180
brain_timeout_s=300
context_compact=true
compact_trigger_fraction=0
compact_keep_fraction=0.2
avatar_motion=true
motion_idle=neutral_idle
motion_blend=0
avatar_body=
skills_enabled=true
skills_in_prompt=true                            # a queued local model is slow on purpose
brain_context=524288                           # learned from GET /v1/models; sizes the room list
world_context_chars=0                          # 0 = scale with brain_context; set it to pin the size
brain_max_tokens=0                             # 0 = one eighth of brain_context (thinking included)
brain_reasoning_cap=0                          # 0 = three quarters of the output budget
brain_context_detected=524288                  # what the endpoint last claimed; brain_context is used
omni_binary=<abs path to llama-server.exe> omni_model_path=…Q6_K.gguf  omni_mmproj_path=…BF16.gguf
omni_device=Vulkan0                        omni_ctx=16384             omni_port=9931
brain_provider=openrouter                  brain_base_url=            brain_api_key=
brain_model=                               brain_max_msgs=24          brain_temperature=
voice_name=female                          voice_lang=en              asr_lang=English
audio_backend=native                       mic_device=                output_device=
loopback_device=                           loopback_enabled=false     vad_gain=8
barge_gain=18                              max_utter_s=30             auto_speak=true
screen_watch_s=0                           vision_max_w=1280          video_max_s=90
camera_device=                             action_policy=ask          workspace=./work
search_url=                                search_key=                data_dir=./data
gui_host=127.0.0.1                         gui_port=8790              procibattle_dir=./Procibattle
world_asset=interior/room                  world_variant=office       world_seed=7
world_props=items/tool,items/consumable,items/gear,items/resource     world_prop_count=8
quality={"pixel_ratio_cap":1.5,"resolution_scale":1.0,"fps_cap":60,"shadows":true,
         "shadow_map":1024,"msaa":4,"bloom":false,"outline":true,"spring_bones":true,
         "anisotropy":4,"tone_mapping":"aces","background":"#0c0c10","fog":false,
         "navmesh_visible":false,"show_grid":false}
```

`BRAIN_PRESETS = {"openai": "https://api.openai.com/v1", "openrouter":
"https://openrouter.ai/api/v1", "zai": "https://api.z.ai/api/paas/v4", "opencode":
"https://opencode.ai/zen/v1"}` — each is verified by polling `/v1/models` from `eve models`.

## Definition of done for each part

- audio: `python -m eve.audio --list` prints devices; `--record 3 --play` and `--flush-mid-play`
  work on real hardware; every symbol above is bound.
- web: page loads offline from `/vendor` when present, falls back to CDN otherwise; VRM appears in
  the world, talks with visible mouth movement, blinks, reacts to `expression`/`gesture` events,
  world objects can be dragged (server state changes and survives reload), the controls panel
  changes rendering live (pixel ratio, shadows, bloom, outline, fps cap) and persists.
- core: `POST /api/chat` with a mocked brain and mocked omni drives `see_screen` and `say` and
  writes one JSONL turn.
