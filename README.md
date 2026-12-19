# Eve

An agent with a body. **LFM3-Omni-2B runs locally on the Intel Arc** and is the eyes, ears and mouth;
a big model reached over an **OpenAI-compatible API** is the brain. In between is a browser-rendered
**VRM avatar** standing in a **procedurally generated room full of objects the agent can pick up,
move, drop and look at with its own eyes**.

```
             words, feelings, intentions
  remote LLM  <----------------------->  Eve (python)  ----  llama-server (Vulkan, LFM3-Omni-2B)
  (brain)          OpenAI-compatible         |                        |
                                   mic, screen, camera, loopback   hears (ASR)  sees (image, video
                                   world state, browser frames     + soundtrack)  speaks (24 kHz)
```

The local model is *not* asked to reason. It transcribes, describes and speaks. Every answer the
brain gets about the physical world is a witness statement from a small, fast, fallible sense organ.

---

## Run it

Everything below is already installed on this machine (Python 3.14, numpy, Pillow, ffmpeg 8.1.1,
MSVC 2022, `llama-b13368` Vulkan build, the two GGUF files, `Procibattle/`).

```powershell
cd C:\Users\Threadripper.DESKTOP-T4FLU2E\Downloads\eve

# 1. the brain: already configured on this machine (data/config.json holds the LAN endpoint
#    http://192.168.1.86:1234/v1 with qwen3.8-flash-next-iq3_s). On a fresh machine either
#    copy .env.example to .env and fill it in, or set it live in the controls drawer.
copy .env.example .env          # optional; the drawer writes data/config.json instead
notepad .env                    # EVE_BRAIN_BASE_URL / EVE_BRAIN_API_KEY / EVE_BRAIN_MODEL

# 2. build the native audio library (miniaudio -> eve_audio.dll)
.\scripts\build_audio.ps1

# 3. vendor three.js + three-vrm for the avatar (offline; copy + jsDelivr)
.\scripts\fetch_assets.ps1

# 4. start the body: LFM3-Omni on the Arc over Vulkan (~30 s, logs/omni.log)
.\scripts\launch_omni.ps1

# 5. check everything, then run it
python -m eve doctor --wait 300
python -m eve gui --voice
```

`eve gui` prints `http://127.0.0.1:8790/` and opens it. That page **is** the product: the avatar in
her room, the chat, the microphone button, and the engine controls (omni URL, brain provider, base
URL, API key, model picker, quality settings, the `.vrm` file to load, world seed, audio devices).

Without a browser:

```powershell
python -m eve chat "what is on my screen?"   # one turn, text in, speech out
python -m eve voice                          # hands-free: VAD -> ASR -> brain -> speech
python -m eve see / listen 5 / watch clip.mp4 "what happens?" / say "hello"
python -m eve doctor --start                 # check every part, start the body if needed
.\scripts\selftest.ps1                       # end-to-end proof of all nine layers
```

---

## The four moving parts

### 1. The body — LFM3-Omni-2B through llama.cpp (`eve/omni.py`)

`llama-server` is started by `eve/omni.py:server_args()` (the flags live in one place;
`scripts/launch_omni.ps1` just calls `python -m eve omni start`):

```
llama-server.exe -m LFM3-Omni-2B-Abliter8-Q6_K.gguf -mm mmproj-LFM3-Omni-2B-Abliter8-BF16.gguf \
  -dev Vulkan0 -ngl 99 -fa on -c 16384 -np 1 -a eve-omni --alias eve-omni \
  --host 127.0.0.1 --port 9931 --reasoning off --timeout 600 --media-path . --no-webui \
  --log-file logs\omni.log
```

Vulkan, not CUDA or SYCL: `llama-server --list-devices` here reports `Vulkan0: Intel(R) Arc(TM)
A770M Graphics (15488 MiB free)` and Vulkan is measurably faster than SYCL on this box. Build
`b13368` (>= the `b11960` the model requires) already carries the LFM3-Omni vision encoder, causal
audio encoder and LiquidCodec speech generator in `mtmd`.

| sense | call | notes |
| --- | --- | --- |
| hear | `POST /v1/chat/completions` with a `input_audio` part | the system prompt **must** be `Perform ASR in English.`; as a plain prompt the model *describes* the audio instead of transcribing it |
| see | same, with an `image_url` data URL | `Answer questions about the image. Base every answer only on what can be seen.` |
| watch | same, with an `input_video` part | llama.cpp samples 2 fps, 4 to 384 frames, fixed in the binary; the soundtrack is interleaved with the frames automatically |
| speak | `POST /v1/audio/speech` (`response_format: pcm`, `stream_format: audio`) | raw 24 kHz s16 chunks stream out, so playback starts before generation finishes; audio sampling (temp 0.4, rep penalty 1.2 / 64) is baked into the GGUF |

Capabilities are probed, not assumed: `GET /v1/models` gives `architecture.input_modalities` and
`output_modalities`, `GET /props` gives the `voices`. `eve doctor` prints what the server actually
claims.

### 2. The brain — any OpenAI-compatible endpoint (`eve/brain.py`)

`EVE_BRAIN_PROVIDER` picks a base URL (`openai`, `openrouter`, `zai`, `opencode`) or
`EVE_BRAIN_BASE_URL` overrides it entirely; `EVE_BRAIN_API_KEY` is the bearer token.
`python -m eve models` (or the drawer's model picker) polls `GET /v1/models` and lists what the
provider really offers, with context length and tool support when advertised.

Streaming chat completions with tool calls; the fragments of a tool call are reassembled across SSE
chunks. Providers that reject `tools` are retried without them and the call is parsed back out of
the answer; providers that reject `stream` fall back to a single response.

### 3. Ears and eyes that are not the model (`eve/ears.py`, `capture.py`, `audio/`)

* **Native audio**: `native/eve_audio.c` wraps the miniaudio single header behind a flat C ABI,
  loaded with `ctypes` (`eve/audio/native.py`). Microphone capture, **WASAPI loopback** (what the PC
  itself is hearing) and playback with an instant `flush()` for barge-in, plus WAV/MP3/FLAC decode
  and WAV encode. No PortAudio, no wheel-compilation worries on Python 3.14.
* **VAD**: adaptive noise floor + RMS gate in pure Python (`eve/vad.py`), 30 ms frames, 450 ms
  preroll so onsets survive, ~150 ms kept after the last loud frame, 30 s cap, split when longer.
* **Screen**: Pillow `ImageGrab`, ffmpeg `gdigrab` as fallback; frames are downscaled to
  `EVE_VISION_MAX_W` before they become vision tokens.
* **Camera**: ffmpeg dshow. There is no physical webcam here — the Meta Quest headsets register as
  virtual cameras (`Meta Quest 3`, `3S`, `2`, `Pro`), so `EVE_CAMERA_DEVICE="Meta Quest 3"` works
  when the headset is streaming.

### 4. The body's room — Procibattle + three-vrm (`eve/procibridge.py`, `world.py`, `web/`)

`Procibattle/` (a separate, actively developed checkout) generates the geometry in Python:

* `registry.build("interior/room", "tavern", 7)` then `levelpack.write(..., engine="gltf")` gives
  `level.glb` (atlas embedded, 3.5 MB, ~6k triangles, 1.7 s), `level.json` (`procibattle.level/1`:
  start, lights, doors, rooms, navmesh), `navmesh.obj`, `map.png`.
* furniture tops are measured from the model's part matrices, so Eve gets real surfaces:
  `long_table_1 top 0.92 m`, `bar_counter_1 top 1.23 m`, `barrel_1 top 1.0 m` ...
* props are individual `items/*` builds (lantern, goblet, coin stack, medkit, pouch) exported as
  3-10 KB GLBs that reference one shared cached atlas, each with size, mass and grip socket.
* **the server owns the world** (`eve/world.py`): a 30 Hz physics tick (gravity, landing on a
  surface, the room's walls), the object registry, and the op language
  `move/lift/drop/place/nudge/rotate/scale/spawn/delete/hide/open/light/avatar/camera/expression/
  gesture/face/clear`. The browser just draws it, interpolates it, and sends back intent when the
  user drags something.
* the browser renders it with **three.js r187 + @pixiv/three-vrm 3.6.1**, both vendored locally.
  Lip-sync is driven from the 24 kHz speech stream by an AnalyserNode (three band energies + RMS ->
  the VRM1 `aa/ih/ou/ee/oh` blendshapes), with procedural blink, breathing, `lookAt` and the
  expression/gesture vocabulary the agent calls.
* **its own eyes**: `look_around` asks the connected browser for a frame from the avatar's head,
  and feeds that JPEG to the omni vision model. If no tab is open, it says so and falls back to the
  desktop screen.

Sync Procibattle when new kits land (new assets, new level features):

```powershell
.\scripts\sync_procibattle.ps1        # git pull, then rebuild a room to prove the bridge works
```

---

## Configuration

`.env` (start from `.env.example`) plus a `data/config.json` written by the GUI. Environment
variables win over the file; `EVE_<KEY>` is the name of every key. The settings drawer edits the
same values live, and `python -m eve config <key> <value>` does it from a terminal.

Two settings exist because of how this rig actually behaves. `gui_browser` defaults to `auto`,
which prefers **Firefox, then Edge, then Chrome**: the 3D world wants hardware acceleration, and
Python's own browser lookup fails on Windows because the registry names the install
`Firefox-308046B0AF4A39CB`. `brain_timeout_s` is **300 s** because a local model that is also
serving something else queues your request behind it; do not turn it down to a "sensible" API
timeout, that is exactly the case it exists for.

The token budgets follow the model instead of guessing: `brain_context` is learned from the endpoint's `GET /v1/models` at boot (it is editable, and a value you set by hand is never overwritten), the output budget defaults to one eighth of it, and the thinking budget to three quarters of that. All three are number fields in the drawer's brain section, so a model that needs more thinking gets it without a restart - and the seven eighths left over are what the room description and the history are written into.

Motion and skills add: `avatar_motion`, `motion_idle`, `motion_blend`, `avatar_body`,
`skills_enabled`, `skills_in_prompt`, `context_compact`, `compact_trigger_fraction` and
`compact_keep_fraction` - all of them in the drawer as well as in the env file.

Grouped keys: body (`omni_*`), interface (`gui_host`, `gui_port`, `gui_browser` `auto|firefox|chrome|edge|none`, `log_level`), brain (`brain_*`, brain (`brain_*`), voice (`voice_*`, `vad_gain`, `barge_gain`,
`barge_in`, `mic_device`, `output_device`, `loopback_*`), sight (`screen_watch_s`, `vision_max_w`,
`video_max_s`, `camera_device`), agency (`action_policy` `ask|auto|off`, `workspace`,
`search_url`/`search_key`), world (`world_asset`, `world_variant`, `world_seed`, `world_props`,
`world_prop_count`), render (`quality` as JSON, or the Low/Medium/High/Ultra presets in the drawer).

## What Eve can do, as the brain sees it

`see_screen`, `look_at_image`, `watch_video`, `listen`, `say`,
`world_state`, `look_around`, `move_object`, `lift_object`, `drop_object`, `place_object`,
`push_object`, `rotate_object`, `spawn_object`, `delete_object`, `open_object`, `set_light`,
`walk_to`, `face`, `set_expression`, `set_gesture`, `set_view`, `rebuild_world`,
`run_command`, `read_file`, `write_file`, `list_dir`, `web_search`, `web_fetch`,
`memory_write`, `memory_recall`.

World tools disappear from the schema until a world exists, and `web_search` until a search
provider is configured — the brain is never offered a tool that cannot run.

## Sessions you can train on

Every turn appends one JSON object to `data/sessions/<utc>.jsonl` and its bytes to
`data/media/`. A turn keeps the verbatim ASR text, the exact ASR/vision prompts the body used, each
tool call with its result, the brain's model, timings and token usage, the world snapshot, and the
spoken wav with its duration. The first line records the model files, quantisations, sample rates,
VAD settings and a fingerprint of the system prompt.

```json
{"type":"turn","turn_id":"20261217-133010-0001","source":"voice",
 "asr":{"text":"what is on the table","wav":"20261217-133012-mic-0007.wav","duration_ms":2130},
 "brain":{"model":"...","ms":3410,"first_ms":712,"usage":{...}},
 "steps":[{"name":"look_around","ok":true,"ms":1180,"summary":"a lantern and a goblet..."}],
 "out":{"text":"A lantern, a goblet and some coins.","wav":"...-speech-0012.wav",
        "voice":"female","rate":24000,"duration_ms":1840,"first_ms":210}}
```

`python -m eve sessions` lists them, `--show <id>` prints one readably.

## Layout

```
eve/
  eve/                  the runtime (see ARCHITECTURE.md for the module map)
  native/               eve_audio.c + CMake: the miniaudio based audio library
  web/                  index.html, js/, css/, vendor/ (three r187, three-vrm 3.6.1), samples/
  scripts/              launch_omni, stop_omni, build_audio, fetch_assets, sync_procibattle, selftest
  tests/                pytest suite: contract, world physics, agent loop, HTTP API, audio
  data/                 media, sessions, uploads, world builds, memory.sqlite, config.json
  logs/                 eve.log, omni.log, omni.pid
  Procibattle/          world and prop generator (git, sync it)
  llama.cpp-b13368/     source, read-only (its AGENTS.md upstream rules apply)
  llama-b13368-bin-win-vulkan-x64/   the binaries that actually run
```

## Verified on this machine (2026-12-17, Arc A770M, Python 3.14)

`.\scripts\selftest.ps1` re-runs all of this. What it proved the day it was built:

* **body**: `llama-server` b13368 on `Vulkan0` reports `image, audio, video` in and `speech` out with
  voices `female, male`; `eve doctor` passes every check.
* **mouth**: two 17-21 s lines generated locally and streamed, first audio 277-303 ms after the
  request, played out through the native device *and* into the page, where the VRM's mouth moves.
* **eyes**: the 2B model read this very session's transcript off a 1280 px screenshot — including its
  own mistakes, "Vukan" for Vulkan and "hexia" for a filename, which is why the persona tells the
  brain the senses are fallible.
* **its own eyes**: the server asked the open tab for a frame from the avatar's head, got a 1024×576
  JPEG back in 192 ms, and the vision model correctly reported "small cups and a white bottle with a
  yellow cap on the round table" — the objects the server actually spawned there.
* **ears**: mic capture, framing and levels are proven, and loopback genuinely hears the speakers
  (a 440 Hz tone played by the same process came back at peak 8999 against an amplitude of 9000).
  Both physical inputs on this box are silent, so a 3 s recording of nothing transcribed as "Okay." —
  the omni ASR model does not stay quiet on silence, which is worth knowing before trusting it.
* **world**: `interior/room` tavern, seed 7, 2.2 s: 5978 triangles, 4 lights, and 23 surfaces with
  measured tops (`long_table_1` 0.92 m, `bar_counter_1` 1.23 m, `round_table_2` 1.03 m). Eight props
  were scattered onto named surfaces, a dropped object fell and settled, and `look_around` described
  what was in front of her.
* **body and page**: 144 fps in the tavern with the VRM rig, the world inspector listing live
  server-side state at the settled positions, and the controls drawer changing quality and models
  without a reload.
* **brain**: one local model on the LAN (`http://192.168.1.86:1234/v1`, 524 k context) drives the
  whole loop. A real turn took 65.9 s and six tool steps — `world_state`, `look_around` (her own
  eyes, 3.1 s), `walk_to`, `lift_object`, `place_object`, `set_expression` — and she said *"I looked
  around, picked up the blue bottle from the small round table, and set it down on the long table."*
  The server's own state says `bottle_1 on_surface long_table_1` and the avatar had walked to it, so
  the sentence was true. Token counts, per-step timings and the spoken wav went into the transcript.
* **tests**: 169 pytest tests across 12 files covering the wire contract, the VAD, the agent loop,
  world physics, the HTTP API and SSE, the transcript and memory formats, the Procibattle bridge
  and the native audio ABI. `.\scripts\selftest.ps1` reports **11 passed, 0 failed, 0 skipped**.

## Troubleshooting

| symptom | what to do |
| --- | --- |
| `omni_up: MISS` in doctor | `.\scripts\stop_omni.ps1` then `.\scripts\launch_omni.ps1`; read `logs/omni.log`. `-dev Vulkan0` must appear in `llama-server --list-devices` |
| audio is silent | `python -m eve.audio --list` then set `EVE_OUTPUT_DEVICE` to the name you actually hear; the default here is `Speakers (Steam Streaming Speakers)`, a virtual device |
| Eve hears nothing | `EVE_MIC_DEVICE` is a substring match; the physical mic is `Microphone (2- High Definition Audio Device)`. The default endpoint is `Microphone (Virtual Desktop Audio)` (the Quest) |
| barge-in cuts her off constantly | there is no acoustic echo cancellation: leave `EVE_BARGE_IN=false`, or raise `EVE_BARGE_GAIN` |
| avatar does not appear | run `.\scripts\fetch_assets.ps1`, then check `GET /api/avatar`; drop your own `.vrm` onto the page or pick it in the drawer |
| she insists something is not in the room | `python -m eve world describe` prints exactly what the brain is told about the room and how much space it was given. If the list ends in `(...)` then raise `EVE_BRAIN_CONTEXT` (what the endpoint should have reported) or `EVE_WORLD_CONTEXT_CHARS` |
| she answers and then says nothing | a reasoning model spent the whole output budget thinking and never started the answer. The drawer's brain section has `context`, `output tokens` and `thinking cap`; the defaults are an eighth of the context and three quarters of that, a truncation is retried once with more room, and if it happens twice she says so out loud instead of going quiet |
| her arms point at the sky or she will not stop walking | the clips were authored for the pack's own rigs: choose one in the drawer's body picker, or lower `motion_blend` |
| a skill does nothing | the folder needs `SKILL.md` (or a README) at its top level; `GET /api/skills` says which folders are loadable |
| room looks empty | `python -m eve world build --asset interior/room --variant tavern --seed 7`, or press Load in the drawer |
| a new Procibattle asset breaks things | `.\scripts\sync_procibattle.ps1` verifies the bridge; `eve/procibridge.py` is the only file to adjust |
| VRAM pressure | `EVE_OMNI_CTX=8192`; the level and props live in browser VRAM/system RAM, not the Arc |

## The motion pack, skills, and a long session

**Motion.** `scripts/fetch_vrm_pack.ps1` downloads 36 BVH clips and the six VRM rigs they were
authored for (from https://github.com/balrogbob/VRM-Assets-Pack-For-eve - Mixamo animations
converted by SystemAnimatorOnline, models shared by Nitral; provenance in
`web/animations/CREDITS.md`). `scripts/bvh_pack.py` turns each one into a few tens of kilobytes of
quantised joint tracks, keeping the animation's own euler order rather than assuming one, and
records the authored body (hips to head 0.544 m, hips to floor 1.123 m) so the renderer can fit its
stride instead of trusting a unit. Clips are grouped as idle, posture, move, action and emotion, and
the manifest says which verb triggers which: lifting a bottle makes her reach for it, placing one
makes her set it down, `look_around` gives her the curious lean, and an expression drags the
shoulders with it. **She does not have to ask.** The clip names also become the choices in
`set_gesture`, so a machine without the pack offers fewer gestures rather than names that do nothing.

**Skills.** Drop a folder with a `SKILL.md` (front matter with `name`, `description`, `use_when`,
then the instructions) into `data/skills/`, or install one from the drawer - a folder upload, or a
zip. Every prompt carries one line per skill; the body is only read when she calls `use_skill`, and
the guides beside it with `skill_file`. That is the whole cost model: an index is cheap, a document
is not.

**A long session.** When the prompt reaches seven eighths of the model's advertised context, Eve
asks the brain to write a handoff document, saves it to the **OS temp folder** (not the workspace),
and continues with the newest fifth of the window kept word for word plus that document. The fraction
follows your reply budget rather than a fixed number: at a quarter spent on output, the trigger
moves to three quarters. If a compaction returns nothing, the history is left exactly as it was.

## Limits, honestly

* The omni model is a non-reasoning 2B: it labels, transcribes and speaks. Judgment is the brain's job.
* Its view is one narrow cone from the top of her head, so it is used for *reading* detail and never
  for proving absence. We generate the room, so the injected world list is the authority on what is
  there; the list is sized by the brain's advertised context window (`eve world describe` shows it).
* No acoustic echo cancellation, so the default is half-duplex: the mic is ignored while she talks.
* Prop physics is gravity plus surfaces plus walls: no stacking, no jointed objects, no navmesh
  pathfinding yet (`walk_to` is a straight line, clamped to the room).
* `open_object` only works where Procibattle exported movable parts; a tavern has none, a dungeon
  or a spaceship has many.
* `web_search` needs a provider URL and key; without one only `web_fetch` is offered.
* Memory is keyword search (SQLite FTS5), not embeddings.
