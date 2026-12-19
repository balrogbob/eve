"""The Eve command line.

`gui` is the normal way to run it: web app, avatar, world, voice loop and the agent in one process.
The one-shot commands (see, watch, listen, say, chat, world, memory, models, doctor) are for testing
a single sense or wiring up automation.
"""

from __future__ import annotations

import argparse
import json
import httpx
import sys
import threading
import time
from pathlib import Path

from . import config as config_mod
from . import log, media as M
from .app import Eve
from .brain import BrainError
from .omni import OmniError

LOG = log.get("cli")


def _print(payload) -> None:
    if isinstance(payload, (dict, list)):
        print(json.dumps(payload, indent=1, ensure_ascii=False, default=str))
    else:
        print(payload)


def _bool(text: str) -> bool:
    return str(text).strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- commands


def cmd_doctor(args) -> int:
    eve = Eve(world_build=False)
    try:
        if args.start and not args.no_omni:
            print("starting llama-server (this loads 2.4 GB onto the GPU, be patient)...")
            ready = eve.omni_process.start(wait=args.wait)
            print("  omni:", "ready" if ready else "NOT READY (see logs/omni.log)")
        checks = _status_report(eve)
        if args.json:
            _print(checks)
        return 0 if checks["ok"] or args.lenient else 1
    finally:
        eve.shutdown()


def _live_status(eve: Eve) -> dict | None:
    """Ask an Eve that is already serving the GUI. `doctor` should describe the running body, not
    this throwaway process, which by definition has no world built and no browser attached."""
    url = f"http://{eve.cfg.get('gui_host')}:{eve.cfg.get('gui_port')}/api/health"
    try:
        response = httpx.get(url, timeout=2.0)
        return response.json() if response.status_code == 200 else None
    except Exception:
        return None


def _status_report(eve: Eve) -> dict:
    from .server import _doctor
    report = _doctor(eve)
    status, checks = report["status"], report["checks"]
    live = _live_status(eve)
    if live:
        for section in ("world", "body"):
            if isinstance(live.get(section), dict):
                status[section] = {**status.get(section, {}), **live[section]}
        checks["world_built"] = bool(status["world"].get("built"))
        checks["avatar"] = bool(status["body"].get("avatar"))
        report["live"] = live.get("url") or status.get("url")
    width = max(len(k) for k in checks) + 2
    print("\nEve doctor")
    print("-" * 58)
    for key, ok in checks.items():
        mark = "ok  " if ok else "MISS"
        print(f"  [{mark}] {key:<{width}}")
    omni = status["omni"]
    print(f"\nbody   {omni['state']:<8} {omni['url']}")
    if omni.get("caps"):
        caps = omni["caps"]
        print(f"       sees={caps['image']} hears={caps['audio']} video={caps['video']} "
              f"speaks={caps['speech']} voices={caps['voices']} build={caps.get('build')}")
        missing = omni.get("missing") or []
        if missing:
            print(f"       missing: {', '.join(missing)}")
    brain = status["brain"]
    print(f"brain  {brain['provider']:<8} {brain['base_url']} model={brain['model'] or '(none)'} "
          f"key={'set' if brain['key_set'] else 'MISSING'}")
    audio = status["audio"]
    print(f"audio  backend={audio['backend']} native={audio.get('built')} "
          f"ffmpeg={audio.get('ffmpeg')} mic={audio.get('mic') or 'default'}")
    if audio.get("devices"):
        for kind, rows in audio["devices"].items():
            names = ", ".join(("%s*" % r["name"] if r.get("is_default") else r["name"])
                              for r in rows[:6])
            print(f"       {kind:<9}{names or '(none)'}")
    world = status["world"]
    print(f"world  built={world['built']} asset={world.get('asset')} objects={world['objects']} "
          f"procibattle={world.get('procibattle')}")
    print(f"web    {report['url']} (three={checks['vendor_three']} three-vrm="
          f"{checks['vendor_three_vrm']} avatar={checks['avatar']})")
    motion = (status.get("body") or {}).get("motion") or {}
    skills = status.get("skills") or {}
    kinds = ", ".join(sorted((motion.get("categories") or {}).keys()))
    print(f"motion {motion.get('clips', 0)} clip(s)"
          + (f" in {kinds}" if kinds else " (no pack: run scripts\\fetch_vrm_pack.ps1)")
          + f", {motion.get('bodies', 0)} body(ies) | skills {skills.get('skills', 0)}")
    print(f"cams   {', '.join(report.get('cameras') or []) or 'none'}")
    report["ok"] = all(checks.values()) or (omni["state"] == "up" and checks["web_root"])
    if omni["state"] == "up":
        try:
            caps_obj = eve.omni.caps()
            report["ok"] = not caps_obj.missing()
        except Exception:
            pass
    return report


def cmd_omni(args) -> int:
    eve = Eve(world_build=False)
    try:
        if args.action == "start":
            print("launching", eve.cfg.get("omni_binary"))
            ready = eve.omni_process.start(wait=args.wait)
            caps = eve.omni.caps()
            print("ready" if ready else "not healthy")
            print("modalities:", caps.summary())
            if caps.missing():
                print("missing:", ", ".join(caps.missing()))
            return 0 if ready else 1
        if args.action == "stop":
            eve.omni_process.stop()
            print("stopped")
            return 0
        if args.action == "restart":
            report = eve.restart_omni()
            _print(report["omni"])
            return 0 if report["omni"]["state"] == "up" else 1
        health = eve.omni.health()
        print(health)
        return 0 if health == "up" else 1
    finally:
        eve.shutdown()


def cmd_models(args) -> int:
    eve = Eve(world_build=False)
    try:
        models = eve.brain.list_models(refresh=True)
        print(f"{eve.brain.base_url()}  ({len(models)} models)")
        chosen = str(eve.cfg.get("brain_model") or "")
        for model in models:
            star = "*" if model["id"] == chosen else " "
            note = f"{model['context']} ctx" if model.get("context") else ""
            tools = {True: "tools", False: "no tools", None: ""}[model.get("tool_calling")]
            print(f" {star} {model['id']:<58} {note} {tools}")
        if args.set:
            eve.cfg.set("brain_model", args.set)
            print(f"\nbrain_model = {args.set}")
        return 0
    except BrainError as exc:
        print(f"cannot list models: {exc}", file=sys.stderr)
        print("set EVE_BRAIN_API_KEY / EVE_BRAIN_BASE_URL in .env first", file=sys.stderr)
        return 1
    finally:
        eve.shutdown()


def cmd_config(args) -> int:
    cfg = config_mod.load()
    if args.key is None:
        _print(cfg.as_dict(redact=not args.plain))
        return 0
    if args.value is None:
        _print(cfg.get(args.key))
        return 0
    if args.key not in config_mod.SPEC:
        print(f"unknown key {args.key!r}", file=sys.stderr)
        return 2
    cfg.set(args.key, _bool(args.value) if config_mod.SPEC[args.key][0] is bool else args.value)
    print(f"{args.key} = {cfg.get(args.key)}")
    return 0


def cmd_say(args) -> int:
    eve = Eve(world_build=False)
    try:
        text = args.text or sys.stdin.read()
        result = eve.agent.speak(text.strip(), voice=args.voice, play=not args.no_play)
        if not result.get("ok"):
            print(f"speech failed: {result.get('error')}", file=sys.stderr)
            return 1
        print(f"spoke {result['duration_ms']:.0f} ms of {result['rate']} Hz audio in "
              f"{result['ms']:.0f} ms (first chunk {result['first_ms']:.0f} ms)")
        print((result.get("media") or {}).get("path", ""))
        return 0
    except OmniError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        eve.shutdown()


def cmd_see(args) -> int:
    eve = Eve(world_build=False)
    try:
        from . import capture
        data, mime, _, _ = (capture.grab_camera(args.camera, int(eve.cfg.get("vision_max_w")))
                            if args.camera else
                            capture.grab_screen(int(eve.cfg.get("vision_max_w"))))
        ref = eve.media.save(data, "camera" if args.camera else "screen",
                             "jpg" if mime.endswith("jpeg") else "png")
        answer = eve.omni.describe(data, args.question or "Describe what you see.", mime)
        print(answer["text"])
        print(f"\n[{answer['ms']:.0f} ms] {ref['path']}")
        return 0
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        eve.shutdown()


def cmd_watch(args) -> int:
    eve = Eve(world_build=False)
    try:
        answer = eve.omni.watch_video(Path(args.path), args.question,
                                      media_dir=eve.paths["media"])
        print(answer["text"])
        print(f"\n[{answer['ms']:.0f} ms]")
        return 0
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        eve.shutdown()


def cmd_listen(args) -> int:
    eve = Eve(world_build=False)
    try:
        from . import capture
        from .audio import io as audio_io
        seconds = float(args.seconds)
        pcm, how = b"", ""
        usable, why = audio_io.available()
        if usable:
            try:  # the native backend is the one with a real default device and a clean flush
                from . import devices as devices_mod
                wanted = str(eve.cfg.get("mic_device") or "")
                if wanted:
                    device = devices_mod.resolve(audio_io, wanted, "capture")
                else:
                    base = audio_io.default_device("capture")
                    device = base["id"] if base else None
                recorder = audio_io.Recorder(device=device, rate=16000)
                try:
                    pcm = recorder.read_seconds(seconds)
                finally:
                    recorder.close()
                how = f"native ({device or 'default endpoint'})"
            except Exception as exc:
                print(f"native capture failed ({exc}); trying ffmpeg", file=sys.stderr)
        else:
            print(f"native audio unavailable ({why}); using ffmpeg", file=sys.stderr)
        if not pcm:
            pcm = capture.ffmpeg_record(seconds, eve.cfg.get("mic_device") or "")
            how = "ffmpeg (dshow)"
        wav = M.pcm16_to_wav(pcm, 16000)
        ref = eve.media.save(wav, "mic", "wav")
        answer = eve.omni.asr(wav)
        print(answer["text"] or "(nothing heard)")
        print(f"\n[{answer['ms']:.0f} ms, {len(pcm) / 32000:.2f}s captured by {how}] {ref['path']}")
        return 0
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        eve.shutdown()


def cmd_chat(args) -> int:
    eve = Eve(world_build=not args.no_world)
    try:
        text = args.text or " ".join(args.rest).strip()
        if not text:
            text = input("you> ").strip()
        started = time.time()

        def on_delta(piece: str) -> None:
            if not args.quiet:
                print(piece, end="", flush=True)

        result = eve.agent.run_turn(text=text, source="cli", on_delta=None if args.quiet else
                                    on_delta, auto_speak=not args.no_speak)
        if args.quiet or not result.get("reply"):
            print(result.get("reply", ""))
        if not args.verbose:
            return 0 if not result.get("error") else 1
        for step in result.get("steps", []):
            print(f"\n[tool] {step['name']} {json.dumps(step['args'], default=str)[:160]}")
            print(f"       -> {str(step['result'])[:400]}")
        print(f"\nturn {result['turn_id']} in {result['ms']:.0f} ms, spoken={result['spoken']}")
        return 0 if not result.get("error") else 1
    finally:
        eve.shutdown()


def cmd_world(args) -> int:
    eve = Eve(world_build=False)
    try:
        if args.action == "build":
            snapshot = eve.build_world(asset=args.asset, variant=args.variant, seed=args.seed,
                                       prop_count=args.props)
            level = snapshot["level"]
            print(f"built {level['asset']} {level.get('variant') or ''} seed {level['seed']}: "
                  f"{level['triangles']} triangles, {len(snapshot['surfaces'])} surfaces, "
                  f"{len(snapshot['lights'])} lights, {len(snapshot['objects'])} props")
            print(f"glb: {eve.paths['world'] / 'current' / 'level.glb'}")
            return 0
        if args.action == "describe":
            eve.build_world(asset=args.asset, variant=args.variant, seed=args.seed,
                            prop_count=args.props)
            cfg = config_mod.load()
            budget = eve.world.context_budget()
            text = eve.world.summary_text()
            tokens = int(cfg.get("brain_context") or 0)
            print(f"what the brain is told about the room - {len(text)} of {budget} chars, "
                  f"brain_context {tokens or 'unknown'}")
            print()
            print(text)
            if len(text) >= budget:
                print("\n(truncated. Raise world_context_chars, or let the model advertise a "
                      "bigger window, and the rest of the room appears.)")
            return 0
        if args.action == "spawn":
            result = eve.tools.call("spawn_object", {"asset": args.asset, "variant": args.variant,
                                                     "seed": args.seed or int(time.time()) % 9973})
            _print(result)
            return 0 if result.get("ok") else 1
        if args.action == "call":
            _print(eve.tools.call(args.name, json.loads(args.args_json or "{}")))
            return 0
        snapshot = eve.world.build() if args.action == "state" and not eve.world.snapshot()["built"] \
            else eve.world.snapshot()
        if args.action == "state":
            print(eve.world.summary_text(limit=8000))
            return 0
        if args.action == "kits":
            catalogue = eve.bridge.catalogue()
            for kit in catalogue["kits"]:
                if kit["kit"] in (args.kit or "*").split(","):
                    for asset in kit["assets"]:
                        flag = "level" if asset["level"] else ("prop" if asset["prop"] else "")
                        print(f"{asset['id']:<26} {','.join(asset['variants'])[:44]:<46} {flag}")
            print("\nlevel-capable:", ", ".join(catalogue["levels"]))
            return 0
        print(f"unknown world command {args.action!r}", file=sys.stderr)
        return 2
    finally:
        eve.shutdown()


def cmd_motion(args) -> int:
    """What the body can do, and which bodies the clips were authored for."""
    eve = Eve(world_build=False)
    try:
        pack = eve.motion
        if args.action == "list":
            for entry in sorted(pack.clips(), key=lambda c: (str(c.get("category") or ""),
                                                             str(c.get("name") or ""))):
                tools = ",".join(sorted(entry.get("tools") or {}))
                print(f"{str(entry.get('category')):<9}{str(entry.get('name')):<30}"
                      f"{int(entry.get('duration_ms') or 0):>7} ms "
                      f"{'loop' if entry.get('loop') else '    '} "
                      f"{int(entry.get('bytes') or 0) / 1024:>7.1f} KB"
                      + (f"  {entry.get('file')}" if getattr(args, "verbose", False) else "")
                      + (f"  <- {tools}" if tools else ""))
            summary = pack.summary()
            kinds = ", ".join(f"{k}:{v}" for k, v in sorted(summary["categories"].items()))
            print(f"\n{summary['clips']} clips ({kinds}) in {summary['dir'] or '(absent)'}")
            if summary.get("error"):
                print(f"  error: {summary['error']}")
            if not summary["clips"]:
                print("  no pack: run scripts\\fetch_vrm_pack.ps1 - she still works, just without "
                      "clips")
            return 0
        if args.action == "bodies":
            for entry in pack.bodies():
                print(f"{entry['name']:<44}{entry['url']:<40}{entry['bytes'] / 1e6:>6.1f} MB  "
                      f"{'clips authored for this rig' if entry['tuned_for_motion'] else 'stock rig: '
                                   'expect to dial the blend down'}")
            print(f"\n{len(pack.bodies())} bodies; set one with `eve config set avatar_body <name>`")
            return 0
        clip = pack.clip_json(args.name)
        if clip is None:
            print(f"no clip {args.name!r}; `eve motion list` shows what exists")
            return 1
        author = clip.get("author") or {}
        print(f"{clip['name']}: {clip['frames']} frames at {clip['fps']} fps = "
              f"{clip['duration_ms']} ms, {len(clip['joints'])} joints, "
              f"loop={clip['loop']}, root motion {clip['root_motion_m']} m")
        print(f"  euler order {sorted({t['order'] for t in clip['tracks'].values()})}, "
              f"units {clip.get('source_units')} ({clip.get('source_unit_m')} m each)")
        print(f"  authored body: {author}")
        canonical = (pack.manifest().get("bind") or {})
        overrides = clip.get("bind_overrides") or {}
        print(f"  bone frames: {len(canonical)} in the manifest, "
              f"{len(overrides)} overridden by this clip")
        for joint in (overrides or list(canonical)[:8]):
            entry = overrides.get(joint) or canonical.get(joint)
            if entry:
                print(f"    {joint:<16} axis {str(entry.get('axis')):<24} "
                      f"second {str(entry.get('second')):<24} {entry.get('second_from')}")
        return 0
    finally:
        eve.shutdown()


def cmd_skills(args) -> int:
    """The folders of instructions the user installs, from the terminal."""
    eve = Eve(world_build=False)
    try:
        skills = eve.skills
        if args.action == "list":
            for entry in skills.listing():
                print(f"{entry['name']:<30}{entry.get('bytes', 0) / 1024:>7.1f} KB  "
                      f"{entry.get('files', 0) - 1} extra  {entry.get('description', '')[:70]}")
            print(f"\n{len(skills.listing())} skills in {skills.root}"
                  + ("" if skills.listing() else
                     " (drop a folder with a SKILL.md in there, or `eve skills add <path>`)"))
            index = skills.index_prompt()
            if index and getattr(args, "verbose", False):
                print("\nwhat the brain is told about them:\n" + index)
            return 0
        if args.action == "add":
            source = Path(args.path or "")
            if not source.exists():
                print(f"nothing at {source}")
                return 1
            try:
                if source.suffix.lower() == ".zip":
                    folder = skills.add_zip(source.read_bytes())
                elif source.is_dir():
                    files = {str(p.relative_to(source)).replace("\\", "/"): p.read_bytes()
                             for p in sorted(source.rglob("*")) if p.is_file()}
                    folder = skills.save_files(source.name, files)
                else:
                    folder = skills.save_files(source.stem, {"SKILL.md": source.read_bytes()})
            except ValueError as exc:
                print(f"refused: {exc}")
                return 1
            print(f"installed {folder.name} at {folder}"
                  f"{'' if skills.loadable(folder.name) else ' (no SKILL.md, so it will not load)'}")
            return 0
        name = args.path or ""
        if args.action == "show":
            try:
                found, body = skills.read(name)
            except ValueError as exc:
                print(exc)
                return 1
            print(body)
            return 0
        try:
            print(f"removed {skills.delete(name)}")
        except ValueError as exc:
            print(exc)
            return 1
        return 0
    finally:
        eve.shutdown()


def cmd_memory(args) -> int:
    eve = Eve(world_build=False)
    try:
        if args.action == "add":
            print("noted", eve.memory.write(" ".join(args.words), args.tags or ""))
            return 0
        if args.action == "del":
            print("forgotten" if eve.memory.forget(args.words[0]) else "no such note")
            return 0
        rows = eve.memory.recall(" ".join(args.words), args.k)
        for row in rows:
            print(f"{row['id']:>5}  {row['text'][:120]}")
        if not rows:
            print("(nothing remembered yet)")
        return 0
    finally:
        eve.shutdown()


def cmd_sessions(args) -> int:
    eve = Eve(world_build=False)
    try:
        if args.show:
            for record in eve.transcript.load(args.show):
                if record.get("type") == "meta":
                    print(f"# {record['session']}  brain={record.get('brain', {}).get('model')} "
                          f"body={record.get('body', {}).get('quant')}")
                elif record.get("type") == "turn":
                    heard = (record.get("asr") or {}).get("text") or ""
                    typed = ((record.get("in") or [{}])[0] or {}).get("text", "")
                    print(f"\n[{record.get('source')}] {typed}"
                          + (f"  |  heard: {heard}" if heard else ""))
                    for step in record.get("steps", []):
                        print(f"  - {step['name']} ok={step['ok']} {str(step['summary'])[:100]}")
                    out = record.get("out") or {}
                    print(f"eve> {out.get('text', '')}")
                    if out.get("wav"):
                        print(f"     speech: {out['wav']} ({out.get('duration_ms')} ms)")
            return 0
        rows = eve.transcript.list_all()
        for row in rows[:20]:
            print(f"{row['id']}  {row['turns']:>4} turns  {row['bytes'] // 1024:>6} KB  "
                  f"{row['path']}")
        return 0
    finally:
        eve.shutdown()


def cmd_voice(args) -> int:
    eve = Eve(world_build=not args.no_world)
    ears = None
    try:
        from .ears import Ears
        ears = Ears(eve, barge_in=args.barge_in or None, loopback=args.loopback or None)
        if not ears.start():
            return 1
        print("Eve is listening. Speak; Ctrl-C to stop."
              + ("  (barge-in on)" if ears.barge_in else ""))
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nstopping")
        return 0
    finally:
        if ears:
            ears.stop()
        eve.shutdown()


def cmd_open(args) -> int:
    from . import browser as browser_mod
    cfg = config_mod.load()
    url = args.url or f"http://{cfg.get('gui_host')}:{cfg.get('gui_port')}/"
    opened, how = browser_mod.open_url(url, args.browser or cfg.get("gui_browser") or "auto")
    print(f"{'opened' if opened else 'could not open'}  {url}\n  via {how}")
    return 0 if opened else 1


def cmd_gui(args) -> int:
    eve = Eve(world_build=not args.no_world, session=args.session)
    ears = None
    server = None
    try:
        from .server import Server
        server = Server(eve, host=args.host, port=args.port)
        try:
            url = server.start(background=True)
        except OSError as exc:
            print(f"\n  {exc}\n  stop the other Eve, or pick another port: "
                  f"python -m eve gui --port {int(args.port) + 1}", file=sys.stderr)
            return 1
        if args.voice:
            from .ears import Ears
            ears = Ears(eve, barge_in=args.barge_in or None, loopback=args.loopback or None)
            ears.start()
        status = eve.status()
        print(f"\n  Eve      {url}")
        print(f"  body     {status['omni']['state']}  {status['omni']['url']}")
        print(f"  brain    {status['brain']['provider']}  {status['brain']['base_url']}  "
              f"{status['brain']['model'] or '(no model chosen: eve models)'}")
        print(f"  world    {status['world']['asset'] if status['world']['built'] else 'not built'}")
        print(f"  voice    {'listening' if ears else 'off (add --voice)'}   "
              f"avatar {'loaded' if status['body']['avatar'] else 'none yet'}")
        print(f"\n  Ctrl-C to stop\n")
        # find out how big this brain's window is; the description of the room is sized from it, and
        # the answer is worth having before the first turn rather than after it
        threading.Thread(target=eve.poll_brain, name="brain-discovery", daemon=True).start()
        if not args.no_browser:
            from . import browser as browser_mod
            choice = str(args.browser or eve.cfg.get("gui_browser") or "auto")
            opened, how = browser_mod.open_url(url, choice)
            print(f"  page     {'opened in ' + how if opened else 'NOT opened: ' + how}")
            if not opened:
                print(f"           open it yourself: {url}")
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nstopping")
        return 0
    finally:
        if ears:
            ears.stop()
        if server:
            server.stop()
        eve.shutdown()


# --------------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eve", description=__doc__.splitlines()[0])
    parser.add_argument("--env", help="use a different .env path")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="check every part of the system")
    doctor.add_argument("--start", action="store_true", help="start llama-server if needed")
    doctor.add_argument("--no-omni", action="store_true", help="skip the model load")
    doctor.add_argument("--wait", type=float, default=600.0)
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--lenient", action="store_true", help="exit 0 even with problems")
    doctor.set_defaults(func=cmd_doctor)

    omni = sub.add_parser("omni", help="start/stop/status of the local LFM3-Omni server")
    omni.add_argument("action", choices=["start", "stop", "restart", "status"])
    omni.add_argument("--wait", type=float, default=600.0)
    omni.set_defaults(func=cmd_omni)

    models = sub.add_parser("models", help="list the brain's models")
    models.add_argument("--set", help="store this model id as EVE_BRAIN_MODEL")
    models.set_defaults(func=cmd_models)

    config = sub.add_parser("config", help="get or set one config key")
    config.add_argument("key", nargs="?")
    config.add_argument("value", nargs="?")
    config.add_argument("--plain", action="store_true", help="do not redact the api key")
    config.set_defaults(func=cmd_config)

    say = sub.add_parser("say", help="text to speech through the local voice")
    say.add_argument("text", nargs="?", help="or pipe it on stdin")
    say.add_argument("--voice", choices=["female", "male"])
    say.add_argument("--no-play", action="store_true", help="write the wav, do not play it")
    say.set_defaults(func=cmd_say)

    see = sub.add_parser("see", help="describe the screen (or a dshow camera) with the body")
    see.add_argument("question", nargs="?")
    see.add_argument("--camera", help="dshow device name, e.g. 'Meta Quest 3'")
    see.set_defaults(func=cmd_see)

    watch = sub.add_parser("watch", help="describe a video file, soundtrack included")
    watch.add_argument("path")
    watch.add_argument("question", nargs="?")
    watch.set_defaults(func=cmd_watch)

    listen = sub.add_parser("listen", help="record the microphone and transcribe it")
    listen.add_argument("seconds", nargs="?", type=float, default=5.0)
    listen.set_defaults(func=cmd_listen)

    chat = sub.add_parser("chat", help="one turn with the brain and the body")
    chat.add_argument("text", nargs="?")
    chat.add_argument("rest", nargs="*")
    chat.add_argument("--no-speak", action="store_true")
    chat.add_argument("--no-world", action="store_true", help="skip building the 3D world")
    chat.add_argument("--quiet", action="store_true", help="no streaming to the console")
    chat.add_argument("-v", "--verbose", action="store_true", help="show tool calls")
    chat.set_defaults(func=cmd_chat)

    world = sub.add_parser("world", help="build or inspect the local world")
    world.add_argument("action",
                       choices=["build", "state", "describe", "kits", "spawn", "call"])
    world.add_argument("--asset")
    world.add_argument("--variant")
    world.add_argument("--seed", type=int)
    world.add_argument("--props", type=int)
    world.add_argument("--kit", help="comma separated kit filter for `kits`")
    world.add_argument("--name", help="tool name for `call`")
    world.add_argument("args_json", nargs="?", default="{}", help="tool arguments as JSON")
    world.set_defaults(func=cmd_world)

    motion = sub.add_parser("motion", help="list the motion pack, its bodies, one clip's frames")
    motion.add_argument("action", choices=["list", "bodies", "frames"])
    motion.add_argument("--name", help="clip name for `frames`")
    motion.set_defaults(func=cmd_motion)

    skills = sub.add_parser("skills", help="list, install, show or remove skill folders")
    skills.add_argument("action", choices=["list", "add", "show", "rm"])
    skills.add_argument("path", nargs="?", default="",
                        help="folder or .zip to install for `add`, or the skill name")
    skills.set_defaults(func=cmd_skills)

    memory = sub.add_parser("memory", help="remember, recall, forget")
    memory.add_argument("action", choices=["list", "add", "del", "recall"])
    memory.add_argument("--tags", default="")
    memory.add_argument("--k", type=int, default=20)
    memory.add_argument("words", nargs="*")
    memory.set_defaults(func=cmd_memory)

    sessions = sub.add_parser("sessions", help="list or show JSONL transcripts")
    sessions.add_argument("--show", help="session id to print")
    sessions.set_defaults(func=cmd_sessions)

    voice = sub.add_parser("voice", help="hands-free voice loop, no browser")
    voice.add_argument("--barge-in", action="store_true", help="let speech interrupt Eve")
    voice.add_argument("--loopback", action="store_true", help="also listen to PC audio")
    voice.add_argument("--no-world", action="store_true")
    voice.set_defaults(func=cmd_voice)

    gui = sub.add_parser("gui", help="web app with the avatar, the world and the agent")
    gui.add_argument("--host")
    gui.add_argument("--port", type=int)
    gui.add_argument("--voice", action="store_true", help="also open the microphone")
    gui.add_argument("--barge-in", action="store_true")
    gui.add_argument("--loopback", action="store_true")
    gui.add_argument("--no-browser", action="store_true")
    gui.add_argument("--browser", help="firefox, chrome, edge, brave, auto or none "
                                       "(default: the gui_browser setting)")
    gui.add_argument("--no-world", action="store_true")
    gui.add_argument("--session", help="append to this session id")
    gui.set_defaults(func=cmd_gui)

    open_page = sub.add_parser("open", help="open Eve's page in the browser you chose")
    open_page.add_argument("url", nargs="?", help="default: the configured gui url")
    open_page.add_argument("--browser", help="firefox, chrome, edge, auto or none")
    open_page.set_defaults(func=cmd_open)
    return parser


def main(argv: list[str] | None = None) -> int:
    # a model answer can contain a non-breaking hyphen or an emoji; cp1252 would crash the print
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.env:
        config_mod.load().env_path = Path(args.env)
        config_mod._DEFAULT = config_mod.Config(config_mod.ROOT)
        config_mod._DEFAULT.env_path = Path(args.env)
        config_mod._DEFAULT.reload()
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
