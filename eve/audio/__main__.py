"""Command line for the native audio layer: `python -m eve.audio`.

    --list                       every capture, playback and loopback endpoint
    --record N --out file.wav    N seconds from the microphone (or --source loopback) into a WAV
    --play file.wav              play a WAV/MP3/FLAC, optional --device and --flush-after
    --tone                       0.5 s 440 Hz tone, proves that flush() stops playback early
    --roundtrip                  record, write the WAV, decode it back, play it

Exits non-zero with a plain message when the DLL is missing or a device cannot be opened.
"""
from __future__ import annotations

import argparse
import array
import math
import sys
import threading
import time
from pathlib import Path

from . import io as audio
from .native import EveAudioError

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_DEVICE = 2
EXIT_NO_DLL = 3

LIST_KINDS = (("capture", "microphones / capture"), ("playback", "speakers / playback"),
              ("loopback", "loopback (what the PC is playing)"))

CHUNK_SECONDS = 0.1


def peak_and_rms(pcm16: bytes) -> tuple[int, float]:
    """(peak, rms) of the absolute sample values, for an honest 'is it really recording' line."""
    n = len(pcm16) // 2
    if n == 0:
        return 0, 0.0
    samples = array.array("h", pcm16[: n * 2])
    peak = 0
    total = 0
    for sample in samples:
        value = -sample if sample < 0 else sample
        if value > peak:
            peak = value
        total += value * value
    return peak, math.sqrt(total / n)


def level_text(pcm16: bytes, rate: int, channels: int) -> str:
    frames = len(pcm16) // (2 * max(1, channels))
    seconds = frames / float(rate) if rate else 0.0
    peak, rms = peak_and_rms(pcm16)
    if peak == 0:
        return f"{len(pcm16)} bytes of s16, {seconds:.2f} s, peak 0 (SILENCE)"
    dbfs = 20.0 * math.log10(max(1.0, rms) / 32768.0)
    return f"{len(pcm16)} bytes of s16, {seconds:.2f} s, peak {peak}, rms {rms:.0f} ({dbfs:.1f} dBFS)"


# --------------------------------------------------------------------------- playing


def play_to_end(speaker, pcm: bytes) -> None:
    """Write everything, then wait for the device to drain what is still queued."""
    tone_ms = audio.pcm_ms(pcm, speaker.rate, speaker.channels)
    started = time.perf_counter()
    speaker.write(pcm)
    deadline = started + tone_ms / 1000.0 + 2.0
    while speaker.queued() > 0 and time.perf_counter() < deadline:
        time.sleep(0.02)
    print(f"played {tone_ms:.0f} ms of audio in {(time.perf_counter() - started) * 1000.0:.0f} ms "
          f"(output: {speaker.device or 'default'})")


def play_then_flush(speaker, pcm: bytes, flush_after_ms: float) -> None:
    """Play in a worker thread, flush from here after flush_after_ms, and measure the difference."""
    tone_ms = audio.pcm_ms(pcm, speaker.rate, speaker.channels)
    worker = {"ms": 0.0, "error": ""}

    def run() -> None:
        started = time.perf_counter()
        try:
            speaker.write(pcm)
        except EveAudioError as exc:
            worker["error"] = str(exc)
        worker["ms"] = (time.perf_counter() - started) * 1000.0

    started = time.perf_counter()
    thread = threading.Thread(target=run, name="eve-play", daemon=True)
    thread.start()

    time.sleep(flush_after_ms / 1000.0)
    elapsed_before = (time.perf_counter() - started) * 1000.0
    queued_ms = speaker.flush_ms()
    speaker.flush()
    elapsed_flush = (time.perf_counter() - started) * 1000.0
    thread.join(timeout=5.0)

    ring_ms = 1000.0 * speaker.capacity_frames / speaker.rate
    if worker["ms"] < elapsed_before - 20.0:
        why = "the whole tone had already reached the ring and the device buffer"
    elif abs(worker["ms"] - elapsed_flush) < 60.0:
        why = "the write had been blocking and the flush is what released it"
    else:
        why = "the device drained the ring as fast as the flush emptied it"
    print(f"audio length {tone_ms:.0f} ms, playback ring {ring_ms:.0f} ms")
    print(f"flush issued at {elapsed_before:.0f} ms dropped {queued_ms:.0f} ms that was still "
          f"queued, so at most {tone_ms - queued_ms:.0f} ms reached the device")
    print(f"write() returned {worker['ms']:.0f} ms after playback started ({why}); flush() was "
          f"back {elapsed_flush:.0f} ms after, {tone_ms - elapsed_flush:.0f} ms before the audio "
          f"would have ended")
    if worker["error"]:
        raise EveAudioError(worker["error"])


def play(speaker, pcm: bytes, flush_after_ms: float | None) -> None:
    if flush_after_ms:
        play_then_flush(speaker, pcm, flush_after_ms)
    else:
        play_to_end(speaker, pcm)


# --------------------------------------------------------------------------- commands


def cmd_list() -> int:
    ok, why = audio.available()
    if not ok:
        print(f"native audio unavailable: {why}", file=sys.stderr)
        return EXIT_NO_DLL
    print(f"eve.audio: {audio.version()}")
    try:
        support = "yes" if audio.loopback_supported() else "no"
    except EveAudioError as exc:
        support = f"no ({exc})"
    print(f"loopback support: {support}")

    found = 0
    for kind, label in LIST_KINDS:
        print(f"\n{label}:")
        try:
            devices = audio.list_devices(kind)
        except EveAudioError as exc:
            print(f"  (none: {exc})")
            continue
        if not devices:
            print("  (none)")
            continue
        for index, info in enumerate(devices):
            mark = "*" if info["is_default"] else " "
            shown = info["id"] if len(info["id"]) <= 24 else info["id"][:24] + "..."
            print(f" {mark}[{index}] {info['name']}")
            print(f"       id={shown}")
        found += len(devices)
    print("\n* = system default for that kind; --device takes an id or a name substring")
    return EXIT_OK if found else EXIT_DEVICE


def record(seconds: float, out_path: Path, device: str | None, rate: int, channels: int,
           source: str = "capture") -> bytes:
    label = "loopback" if source == "loopback" else "microphone"
    stream = (audio.Loopback if source == "loopback" else audio.Recorder)(
        device=device, rate=rate, channels=channels)
    chunks = []
    chunk_frames = max(1, int(round(rate * CHUNK_SECONDS)))
    total = int(round(seconds * rate))
    done = 0
    try:
        while done < total:
            want = min(chunk_frames, total - done)
            try:
                data = stream.read(want)
            except EveAudioError as exc:
                raise EveAudioError(f"the {label} produced nothing after {done / rate:.2f} s "
                                    f"of {total / rate:.2f} ({exc})") from exc
            chunks.append(data)
            done += len(data) // (2 * channels)
    finally:
        stream.close()

    pcm = b"".join(chunks)
    print(f"recorded {label} [{device or 'default'}]: {level_text(pcm, rate, channels)}")
    wav = audio.pcm_to_wav(pcm, rate, channels)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(wav)
    print(f"wrote {out_path}: {len(wav)} bytes of WAV, {rate} Hz x{channels}")
    return pcm


def cmd_record(args) -> int:
    seconds = args.record
    out_path = Path(args.out or f"data/tests/mic_{seconds:g}s.wav")
    pcm = record(seconds, out_path, args.device, args.rate, args.channels, args.source)
    return EXIT_OK if pcm else EXIT_DEVICE


def cmd_play(args) -> int:
    path = Path(args.play)
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return EXIT_USAGE
    try:
        pcm, rate, channels = audio.decode_audio(path.read_bytes())
    except EveAudioError as exc:
        print(f"cannot decode {path}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"decoded {path}: {audio.pcm_ms(pcm, rate, channels) / 1000.0:.2f} s of audio, "
          f"{rate} Hz x{channels}")
    speaker = audio.Speaker(device=args.output_device or args.device, rate=rate, channels=channels)
    try:
        play(speaker, pcm, args.flush_after)
    finally:
        speaker.close()
    return EXIT_OK


def cmd_tone(args) -> int:
    rate = args.tone_rate
    frames = int(round(rate * args.tone_seconds))
    amplitude = max(1, int(args.volume * 32767))
    samples = array.array("h", bytes(2 * frames))
    for i in range(frames):
        samples[i] = int(amplitude * math.sin(2.0 * math.pi * args.hz * i / rate))
    tone = samples.tobytes()
    print(f"tone: {args.hz:g} Hz, {audio.pcm_ms(tone, rate, 1):.0f} ms, s16 mono {rate} Hz, "
          f"amplitude {amplitude}")
    speaker = audio.Speaker(device=args.output_device or args.device, rate=rate, channels=1)
    try:
        play(speaker, tone, args.flush_after)
    finally:
        speaker.close()
    return EXIT_OK


def cmd_roundtrip(args) -> int:
    seconds = args.seconds or 3.0
    out_path = Path(args.out or "data/tests/roundtrip.wav")
    pcm = record(seconds, out_path, args.device, args.rate, args.channels, args.source)
    if not pcm:
        print("nothing was recorded, so there is nothing to play back", file=sys.stderr)
        return EXIT_DEVICE

    try:
        decoded, rate, channels = audio.decode_audio(out_path.read_bytes())
    except EveAudioError as exc:
        print(f"cannot decode what we just wrote ({out_path}): {exc}", file=sys.stderr)
        return EXIT_DEVICE
    same = decoded == pcm and rate == args.rate and channels == args.channels
    print(f"decoded {out_path} again: {level_text(decoded, rate, channels)}, "
          f"bit-identical to the recorded frames: {same}")
    if not same:
        print("warning: the decoded audio is not what was recorded", file=sys.stderr)

    speaker = audio.Speaker(device=args.output_device, rate=rate, channels=channels)
    try:
        play(speaker, decoded, args.flush_after)
    finally:
        speaker.close()
    return EXIT_OK


# --------------------------------------------------------------------------- entry point


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m eve.audio",
        description="Eve's native audio: list devices, record, play, flush, roundtrip.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--list", action="store_true",
                        help="print every capture, playback and loopback device")
    parser.add_argument("--record", type=float, metavar="SECONDS",
                        help="record SECONDS seconds into --out")
    parser.add_argument("--roundtrip", action="store_true",
                        help="record, write the WAV, decode it back, play it")
    parser.add_argument("--seconds", type=float, help="length for --roundtrip (default 3)")
    parser.add_argument("--out", type=str, help="WAV path for --record and --roundtrip")
    parser.add_argument("--play", type=str, metavar="PATH", help="play a WAV, MP3 or FLAC file")
    parser.add_argument("--tone", action="store_true", help="play a tone built in this process")
    parser.add_argument("--tone-seconds", type=float, default=0.5, help="tone length")
    parser.add_argument("--tone-rate", type=int, default=24000, help="tone sample rate")
    parser.add_argument("--hz", type=float, default=440.0, help="tone frequency")
    parser.add_argument("--volume", type=float, default=0.3, help="tone amplitude, 0..1")
    parser.add_argument("--device", type=str,
                        help="device id or name substring (input for --record, output for --play)")
    parser.add_argument("--output-device", type=str, help="output device id or name substring")
    parser.add_argument("--flush-after", type=float, metavar="MS",
                        help="after MS of playback drop the queued audio (barge-in test)")
    parser.add_argument("--rate", type=int, default=16000, help="record sample rate")
    parser.add_argument("--channels", type=int, default=1, help="record channel count")
    parser.add_argument("--source", choices=("capture", "loopback"), default="capture",
                        help="record from the microphone or from what the PC is playing")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    do_something = args.record or args.play or args.tone or args.roundtrip
    if not args.list and not do_something:
        build_parser().print_help()
        return EXIT_USAGE

    ok, why = audio.available()
    if not ok:
        print(f"native audio unavailable: {why}", file=sys.stderr)
        return EXIT_NO_DLL

    try:
        if args.list and not do_something:
            return cmd_list()
        list_rc = cmd_list() if args.list else EXIT_OK
        if args.tone:
            return cmd_tone(args)
        if args.play:
            return cmd_play(args)
        if args.roundtrip:
            return cmd_roundtrip(args)
        return cmd_record(args) or list_rc
    except EveAudioError as exc:
        print(f"audio error: {exc}", file=sys.stderr)
        return EXIT_DEVICE
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
