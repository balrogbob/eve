"""Eyes and extra ears that do not need a model: the desktop, a dshow camera, video files.

ffmpeg is already on this machine and does the device and codec work; Pillow does the screen grab
because it is one call and needs no subprocess. Both are optional: each helper says what is missing
instead of raising at import time, so `eve doctor` can report a machine that has no camera.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

from . import log

LOG = log.get("capture")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class CaptureError(RuntimeError):
    pass


def have_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def run(args: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([str(a) for a in args], capture_output=True, timeout=timeout,
                              creationflags=CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise CaptureError(f"timed out after {timeout}s: {args[0]}") from exc
    except OSError as exc:
        raise CaptureError(f"cannot run {args[0]}: {exc}") from exc


# --------------------------------------------------------------------------- screen


def grab_screen(max_w: int = 1280) -> tuple[bytes, str, int, int]:
    """One desktop frame as (bytes, mime, width, height). Pillow first, ffmpeg gdigrab second."""
    try:
        from PIL import ImageGrab

        img = ImageGrab.grab(all_screens=True)
        return _encode(img, max_w)
    except Exception as exc:  # ImportError, OSError, or a headless session
        LOG.debug("Pillow screen grab failed (%s), trying gdigrab", exc)
    if not have_ffmpeg():
        raise CaptureError("no screen capture: install Pillow or put ffmpeg on PATH")
    tmp = Path(__file__).resolve().parent.parent / "data" / "media" / "_screen.png"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    result = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "gdigrab",
                  "-framerate", "1", "-i", "desktop", "-frames:v", "1", "-update", "1", str(tmp)],
                 timeout=20)
    if result.returncode != 0 or not tmp.is_file():
        raise CaptureError(f"gdigrab failed: {result.stderr.decode('utf-8', 'replace')[:300]}")
    from . import media as M
    data, mime = M.downscale_image(tmp.read_bytes(), max_w)
    return data, mime, 0, 0


def list_cameras() -> list[str]:
    """dshow video device names, empty when there is no camera or no ffmpeg."""
    if not have_ffmpeg():
        return []
    result = run([FFMPEG, "-hide_banner", "-f", "dshow", "-list_devices", "true", "-i", "dummy"],
                 timeout=20)
    text = (result.stderr or b"").decode("utf-8", "replace")
    names, in_video, depth = [], False, 0
    for line in text.splitlines():
        if "DirectShow video devices" in line:
            in_video, depth = True, 0
            continue
        if "DirectShow audio devices" in line:
            break
        if in_video and '"' in line:
            depth += 1
            if depth > 1:  # alternative names are indented second entries
                continue
            names.append(line.split('"')[1])
    return names


def list_microphones() -> list[str]:
    """dshow audio device names, in the order ffmpeg sees them."""
    if not have_ffmpeg():
        return []
    result = run([FFMPEG, "-hide_banner", "-f", "dshow", "-list_devices", "true", "-i", "dummy"],
                 timeout=20)
    text = (result.stderr or b"").decode("utf-8", "replace")
    names, in_audio, depth = [], False, 0
    for line in text.splitlines():
        if "DirectShow audio devices" in line:
            in_audio, depth = True, 0
            continue
        if in_audio and '"' in line:
            depth += 1
            if depth > 1:  # "Alternative name" lines are indented second entries
                continue
            names.append(line.split('"')[1])
    return names


def grab_camera(device: str, max_w: int = 1280, timeout: float = 30.0) -> tuple[bytes, str, int, int]:
    """One frame from a dshow camera. The Quest headset shows up here as a virtual webcam."""
    if not have_ffmpeg():
        raise CaptureError("camera capture needs ffmpeg on PATH")
    tmp = Path(__file__).resolve().parent.parent / "data" / "media" / "_camera.jpg"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    result = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "dshow",
                  "-rtbufsize", "64M", "-i", f"video={device}", "-frames:v", "1",
                  "-q:v", "3", str(tmp)], timeout=timeout)
    if result.returncode != 0 or not tmp.is_file():
        raise CaptureError(f"camera {device!r} gave no frame: "
                           f"{result.stderr.decode('utf-8', 'replace')[:300]}")
    from . import media as M
    data, mime = M.downscale_image(tmp.read_bytes(), max_w)
    return data, mime, 0, 0


# --------------------------------------------------------------------------- audio fallbacks


def ffmpeg_record(seconds: float, device: str = "", rate: int = 16000) -> bytes:
    """s16 mono pcm from a dshow microphone; the fallback when eve_audio.dll is not built."""
    if not have_ffmpeg():
        raise CaptureError("audio capture needs the native backend or ffmpeg")
    if not device or device.strip().lower() in ("default", "[default]"):
        # dshow has no "default" alias: it only accepts a device name from its own list
        device = (list_microphones() or [""])[0]
    if not device:
        raise CaptureError("ffmpeg found no dshow audio device; build the native backend "
                           "(scripts/build_audio.ps1) or name one with EVE_MIC_DEVICE")
    source = f"audio={device}"
    result = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "dshow",
                  "-i", source, "-t", f"{float(seconds):.2f}", "-vn", "-ac", "1", "-ar", str(rate),
                  "-f", "s16le", "-"], timeout=float(seconds) + 25)
    if result.returncode != 0 or not result.stdout:
        raise CaptureError(f"ffmpeg record failed: {result.stderr.decode('utf-8', 'replace')[:300]}")
    return result.stdout


def ffmpeg_play(wav: bytes, device: str = "", timeout: float = 180.0) -> None:
    """Write the wav and play it once. The native backend is preferred: this cannot be interrupted."""
    tmp = Path(__file__).resolve().parent.parent / "data" / "media" / "_play.wav"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(wav)
    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(tmp)]
    if device:
        args += ["-af", "anull"]  # device selection differs by build; let the OS choose
    args += ["-f", "autoexit", "-"]
    ffplay = shutil.which("ffplay")
    if ffplay:
        args = [ffplay, "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit"]
        args += (["-af", "anull"] if False else [])
        args += [str(tmp)]
    run(args, timeout=timeout)


# --------------------------------------------------------------------------- video


def trim_video(path: Path | str, max_s: float, out_dir: Path) -> Path:
    """llama.cpp samples 2 fps with at most 384 frames, so a very long clip only costs time."""
    src = Path(path)
    if not src.is_file():
        raise CaptureError(f"no such video: {src}")
    if max_s <= 0:
        return src
    duration = probe_duration(src)
    if duration and duration <= max_s:
        return src
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{src.stem}_trim.mp4"
    if out.is_file() and out.stat().st_mtime > src.stat().st_mtime:
        return out
    if not have_ffmpeg():
        return src
    result = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                  "-t", f"{float(max_s):.1f}", "-c", "copy", "-avoid_negative_ts", "1", str(out)],
                 timeout=180)
    if result.returncode != 0 or not out.is_file():
        LOG.warning("trim failed for %s, using the whole file", src.name)
        return src
    return out


def probe_duration(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    result = run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                  "-of", "default=noprint_wrappers=1:nokey=1", str(path)], timeout=25)
    try:
        return float(result.stdout.decode().strip())
    except ValueError:
        return 0.0


def run_shell(command: str, cwd: Path, timeout: float = 120.0,
              limit: int = 4000) -> dict:
    """The agent's hands: one command, its output tail, and no shell surprises on Windows."""
    started = time.time()
    try:
        result = subprocess.run(command, shell=True, cwd=str(cwd), capture_output=True,
                                timeout=timeout, text=True, encoding="utf-8", errors="replace",
                                creationflags=CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": -1, "output": f"(timed out after {timeout}s)",
                "ms": round((time.time() - started) * 1000)}
    out = ((result.stdout or "") + (("\n" + result.stderr) if result.stderr else "")).strip()
    if len(out) > limit:
        out = f"(…{len(out) - limit} chars dropped…)\n" + out[-limit:]
    return {"ok": result.returncode == 0, "code": result.returncode, "output": out or "(no output)",
            "ms": round((time.time() - started) * 1000)}
