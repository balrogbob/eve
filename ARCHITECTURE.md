# Architecture

One sentence: **Eve is a broker between a slow smart model and a fast dumb one, plus an authoritative
little world simulation that the fast one can look at and rearrange.**

```mermaid
flowchart LR
  subgraph machine
    MIC[Mic WASAPI capture] --> VAD[vad.py]
    LOOP[Desktop audio loopback] --> AMB[ambience buffer]
    SCREEN[Screen / dshow camera ffmpeg gdigrab|dshow] --> OMNI
    VAD --> OMNI[omni.py LFM3-Omni via llama-server Vulkan]
    OMNI -->|transcript| AG[agent.py loop]
    AMB --> AG
    AG <-->|chat completions + tools, SSE| BRAIN[(remote brain OpenAI-compatible)]
    AG -->|text| OMNI
    OMNI -->|24 kHz PCM chunks| VOICE[agent.Voice]
    VOICE --> SPK[audio/ miniaudio Speaker flush = barge-in]
    VOICE --> HUB[hub.py SSE]
    WORLD[world.py scene + 30Hz physics] --> HUB
    AG <--> WORLD
    PROC[procibridge.py Procibattle] --> WORLD
    HUB <-->|SSE in, REST out| BROWSER[web/ three.js r187 + three-vrm 3.6.1]
    BROWSER -->|render_done JPEG| WORLD
    WORLD -->|look_around| OMNI
    MEM[(memory.py SQLite FTS5)] <--> AG
    TR[(transcript.py JSONL + data/media)] <-- AG
 
```

## Processes

| process | who starts it | what it owns |
| --- | --- | --- |
| `llama-server.exe` (Vulkan, port 9931) | `omni.OmniProcess` (or `scripts/launch_omni.ps1` → `python -m eve omni start`) | the omni weights, the encoders, the speech generator. Stateless between requests; `logs/omni.log`, `logs/omni.pid` |
| `python -m eve gui` (port 8790) | the user | the agent loop, the world, memory, transcripts, the HTTP+SSE API, the native audio device handles |
| a browser tab | the user | rendering only: three.js, the VRM rig, the mic AudioWorklet, drag input |

Nothing in the browser is authoritative. A tab can die and be reopened: `GET /api/world` plus one
`world_init` event rebuilds it. The agent keeps acting with no tab at all; it just loses `look_around`
as *its own* eyes and falls back to the desktop.

## Module map

| module | responsibility | read me for |
| --- | --- | --- |
| `config.py` | typed config spec, `.env` + `data/config.json` precedence, redaction, live edits, restart keys | what every key means, and why the GUI can enumerate settings |
| `app.py` | the composition root (`Eve`), health aggregation, approvals, the frame-provider handshake | how everything is wired, one place |
| `omni.py` | the body client (ASR, describe, watch, speak-stream, capability probe) **and** the server command line | the exact llama.cpp requests and flags |
| `brain.py` | the remote client: model discovery, SSE parsing, tool-call fragment assembly, provider fallbacks | what happens with a non-OpenAI provider |
| `tools.py` | tool schemas (gated by what exists) and dispatch; workspace confinement; action policy | adding a capability |
| `agent.py` | the turn loop, `Voice` (TTS fan-out to speaker + SSE), history window, perception buffer, screen captions | conversation and speech flow |
| `world.py` | the authoritative scene, the op language, 30 Hz physics, surfaces/support heights, avatar state | anything about the 3D world |
| `procibridge.py` | the only module that imports Procibattle: catalogue, level build, prop build with measurements, atlas cache, surfaces from part matrices | changing the world generator |
| `ears.py` | mic + loopback threads, VAD to turns, barge-in, retry with backoff on device loss | the hands-free loop |
| `vad.py` | adaptive-noise-floor speech gate | utterance segmentation |
| `capture.py` | screen, camera, video trimming, ffmpeg record/play fallbacks, shell runner | hardware I/O without the DLL |
| `audio/` | `native.py` ctypes bindings for `eve_audio.dll`; `io.py` Recorder/Loopback/Speaker + codec helpers; `__main__.py` the CLI | the C ABI and its Python wrapper |
| `native/eve_audio.c` | miniaudio behind a flat C ABI (ring buffers, flush, resample, decode/encode) | portability: any FFI can use it |
| `hub.py` | the SSE bus: per-client queues, 512 event replay ring, render-owner bookkeeping | the server-push protocol |
| `server.py` | stdlib HTTP: routes, static with import-map injection, SSE, uploads | the API surface |
| `memory.py` | SQLite + FTS5 notes with a LIKE fallback | recall |
| `transcript.py` | JSONL sessions: `meta` then one `turn` each, media by reference | the training-data shape |
| `compact.py` | the compaction rules: window minus reply budget as the trigger, the user's own handoff prompt, the OS temp folder, and a verbatim tail | shortening a session about to hit the wall |
| `skills.py` | skill folders in `data/skills`: front matter, the one-line index, guided reads, uploads and zips | installed instructions that are not hard-coded persona |
| `motion.py` | the clip manifest: which verb triggers which clip, which names `set_gesture` may offer, which bodies the clips were authored for | why the body moves without the model asking |
| `browser.py` | finds an installed browser by name on Windows (the registry names installations `Firefox-308046B0AF4A39CB`, which defeats `webbrowser.get`) and opens the page in it; `auto` prefers Firefox, then Edge, then Chrome, because the 3D world wants hardware acceleration |
| `devices.py` | device *name* → device *id*, default fallback | why renaming a mic doesn't break config |
| `log.py` | console + rotating file + the ring that feeds `/api/logs` and the UI log | observability |
| `cli.py` | every subcommand, including `doctor` | the entry points |

`docs/CONTRACT.md` is the frozen wire contract (routes, events, `eve.world/1`, the C ABI). The web
app and the audio library were built against it in parallel; if you change one side, change it there
first.

## Three things that happen around a turn, not in it

**Compaction** is checked before the brain is called, using the token count the endpoint last
reported rather than a guess: at `trigger_tokens` - the window minus the reply budget - the agent
asks for a handoff document, files it in the OS temp folder, and rebuilds `history` as the newest
fifth kept verbatim plus that document as a message. The header (persona, senses, room) is rebuilt
fresh every turn anyway, so it survives for free. A failed or empty compaction changes nothing at
all, which matters more than the compaction working.

**Skills** cost one line each. `context_messages` appends the index and `use_skill` fetches the body
on demand, so twenty installed skills do not eat the window; the skill tools disappear from
`definitions()` when nothing is installed, so the brain is never offered a verb that returns nothing.

**Motion** is emitted by the tool layer, not by the brain: after a successful `lift_object` the tools
look up the clip the manifest associates with that verb and publish a `motion` event. That is
deliberate - the brain has enough to think about, the animation is a fact about which tool just ran,
and a model that has to remember to gesture will eventually stop gesturing.

## A turn, step by step

1. `ears.Ears` reads 30 ms frames from the mic; `vad.Vad` closes an utterance (450 ms preroll, 750 ms
   hangover trimmed to 150 ms, 30 s cap) and hands over `{pcm, ms, speech_ms, level_db}`.
2. The PCM is stored as a wav under `data/media`, and `omni.asr()` runs with the system prompt
   `Perform ASR in English.` on the *same* GPU the vision calls use — `omni._lock` serialises them.
3. `agent.run_turn(heard=…)` builds `messages = persona + live context + history + user`. Live
   context is regenerated every call (clock, body capabilities, the world digest, the last screen
   caption, the ambience note, what was just heard, memory digest) and is never stored.
4. `brain.think()` streams. Tool calls are assembled from fragments and executed **serially**
   (`world` mutations and one GPU make parallel tool calls a bad idea); each result becomes a
   `role: tool` message. The loop runs at most `EVE_AGENT_MAX_STEPS`, then re-asks with `tools=None`
   to force an answer.
5. The final text is printed, streamed to the browser as `chat_delta`/`chat_agent`, and sent to
   `omni.speak()`. PCM chunks fan out to the local `Speaker` and to every browser as `speech_chunk`;
   `speech_end` carries the finished wav URL.
6. One JSONL turn record is appended, with media names, prompts, timings, token usage and the world
   snapshot.

## The world

* `procibridge.build_level()` calls `registry.build(asset, variant, seed)` then
  `levelpack.write(engine="gltf")`. From the built model it also extracts, in the same lock, every
  part's world AABB (local box pushed through `world_matrix`) — that is where **surfaces** come from:
  furniture tops at real heights, filtered by name heuristics so walls and floors are never
  "surfaces".
* `scatter_props()` places `world_prop_count` items from `world_props` across those surfaces
  (72 % on furniture, the rest on floor points chosen away from the avatar's start), with per-object
  size, mass (volume × 260 kg/m³) and grip sockets from `build_prop()`.
* `World` holds the state; `apply_ops()` is the only mutator, bumps `rev`, wakes physics and emits
  `world_patch`. Ops are the whole vocabulary (`move`, `lift`, `place`, `nudge`, `spawn`, `light`,
  `avatar`, `camera`, `expression`, `gesture`, `face`, …) and the browser's own drag posts the same
  ops with `actor: "user"`.
* Physics runs at 30 Hz only while something is awake: gravity, support height (the highest surface
  top at or below the object's previous bottom — so it lands on a table, not under it), a single
  bounce, then sleep; walls clamp to `level.bounds`.
* `look_around` composes a camera from the avatar's head, `app.render_from()` asks the current
  render-owner tab for a JPEG, and the answer comes back through `POST /api/world/render_done` on a
  `threading.Event`. That's the only time the server waits on a browser.

## Events, replay and correlation

The hub is the only path from server to page, and three rules keep a page honest about what it has
already seen:

| rule | why it exists |
| --- | --- |
| `speech_chunk` and physics `world_patch` are **ephemeral**: no `id:` line, not appended to the ring | a 20 s sentence is ~167 chunks and a settling object emits a patch per tick; left in the ring they evicted the conversation, so a reconnecting tab lost its history and a fresh one re-rendered 500 events |
| a first-time listener (no `Last-Event-ID`) is **not** replayed the chat events | the page rebuilds the transcript from `GET /api/sessions`; replaying the ring's copy drew every bubble twice. `Last-Event-ID: 0` means "from the beginning" and does get them |
| `tool_result` echoes the `tool_call` `id` and `turn_id`; missing provider ids are replaced with `{turn_id}-c{n}` | the page matches a result to the row it opened. Without it every tool looked like it was still running, and a blank second row appeared beside it |
| Brain patience | `brain_timeout_s` is 300 s, and the read timeout is part of the brain client's
  cache key, so raising it takes effect on the next call instead of waiting for a restart |
| Room description budget | the injected description of the room is sized from `brain_context`, which
  is learned from `GET /v1/models` at boot and can be pinned with `world_context_chars`: at least
  128k tokens gets 9000 characters and every surface named, 32k gets 3500, 8k gets 1600, and an
  endpoint that will not say gets the cautious 900. We generated the room, so being verbose is free
  information - the only reason to trim is a small window. `python -m eve world describe` prints what
  the brain is actually told, and says when it cut the list short |
| Token budgets | output is `brain_max_tokens` or one eighth of `brain_context`; thinking is `brain_reasoning_cap` or three quarters of the output. The thinking cap goes out as both `reasoning.budget_tokens` and `thinking_budget` because servers disagree on the spelling and an unknown field is ignored harmlessly. If the model still spends everything reasoning (`finish_reason: length` with no text), `think` retries once with a doubled budget and an "answer now" nudge, and if that fails too the agent says so out loud rather than returning silence - 600 output tokens was the original setting and a reasoning model hit the wall before it said a word |
| Absence of evidence | `look_around` returns the bearing, cone angle and camera tilt it used, plus a
  standing note that anything outside the frame may still be in the room. A 2B model reading a narrow
  cone is for *reading* detail, never for proving that something does not exist |

Two related patience decisions: the transcript does not mirror physics patches either (one drag was
writing 24 noise lines into data meant for training), and `brain_timeout_s` is 300 s with the read
timeout folded into the brain client's cache key, so raising it for a queueing local model takes
effect on the next call rather than after a restart.

## Threading

| thread | what it does |
| --- | --- |
| HTTP handlers (`ThreadingHTTPServer`, one per connection) | API calls; an SSE handler blocks in its own thread for the life of the tab |
| `eve-physics` | 30 Hz world step, emits patches when anything moved |
| `eve-mic` | blocking `ea_read` → VAD → ASR → turn (reopens the device with capped backoff) |
| `eve-loopback` | optional ambience captioning every 45 s |
| miniaudio's own audio callbacks | ring-buffer pumping inside `eve_audio.dll` |

Locks: `omni._lock` (one model on one GPU), `procibridge.LOCK` (Procibattle keeps module state while
building, exactly as its own GUI does), `world.lock` (state + physics), `agent._turn_lock` (one turn
at a time), `config.lock`. `_turn_lock` is held while the ears thread waits, so barge-in uses
`interrupt()` + `Voice.flush()` rather than a second concurrent turn.

## Resource budget (16 GB Arc)

| thing | rough cost |
| --- | --- |
| `LFM3-Omni-2B-Q6_K` + BF16 mmproj | ~2.4 GB VRAM resident |
| KV cache at `-c 16384` | small (LFM3 is a hybrid recurrent/attention stack) |
| measured speech | 8.3 s, 16.7 s and 21.0 s of audio generated in about the same wall time (~1.0× realtime); **first chunk 247-303 ms**, so she begins speaking a quarter of a second after the brain stops |
| measured vision | 10.7 s for a 1280 px desktop frame with a long answer; 1.9 s for a 1024 px first-person frame with a short one |
| measured world build | `interior/room` tavern in 2.2 s: 5978 triangles, 4 lights, 23 real surfaces, then 8 props at 4-15 KB each against one 958 KB shared atlas |
| measured eyes | a 1024×576 frame from the avatar's head requested over SSE, answered by the browser and described by the vision model in 192 ms of round trip |
| the browser | level.glb 3.5 MB + ~8 props at 3-10 KB, one shared 64 px atlas; rendering is CPU/GPU work on the same Arc, throttled by `quality.fps_cap` and `resolution_scale` |

`EVE_OMNI_CTX` and the quality presets exist to trade against each other: a bigger context for
longer video, or a cheaper renderer, or both at 8192.

## Extension points

* **A new tool**: add the `fn(...)` spec in `tools.py`, a `_tool_<name>(self, args)` that returns
  `{"ok": ..., "text": ...}`, and (only if it is expensive or hardware-bound) gate it in
  `definitions()`. Nothing else: the schema, the UI feed, the transcript and the loop pick it up.
* **A new room/kit**: set `EVE_WORLD_ASSET`/`_VARIANT`; `eve world kits` lists what Procibattle can
  build and which are level-capable. New kits arrive with `scripts/sync_procibattle.ps1`.
* **A new body model**: swap `EVE_OMNI_MODEL_PATH`/`_MMPROJ_PATH`; `omni.caps()` tells you which
  modalities the new pair actually has, and `doctor` fails loudly if speech or audio-in is missing.
* **A new renderer surface** (WebXR, a second viewport): it is a normal SSE client — `world_init`
  in, `world_patch` out, `render_request` if it wants to be the avatar's eyes.
* **Echo cancellation**: `eve_audio` can open a duplex stream; miniaudio ships an echo-canceller
  node, so barge-in could feed on the playback reference instead of a level gate.

## Deliberate choices

* Stdlib HTTP, not FastAPI: Python 3.14 is new and every dependency is a wheel that must exist.
* ctypes over the C ABI, not a C extension module: no build-system coupling to CPython's version,
  and the same DLL serves a future Rust or C# host.
* Server-authoritative physics: the agent must be able to reason about the world when nobody is
  looking, and a reconnecting tab must not resurrect an old scene.
* The brain sees text, never bytes: keeping media out of the context is what makes 16 GB and a
  32K-token model workable.
* No `--jinja` on the body: the omni model does not do tool calling here, so the brain's parser is
  the only one that has to be right.
