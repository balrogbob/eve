"""Find and open a browser by name on Windows, where Python's own lookup is unreliable.

`webbrowser.get("firefox")` fails here because the StartMenuInternet key is written as
``Firefox-308046B0AF4A39CB``, a per-installation name, and the same happens for Chrome and Edge on
many machines. So this module reads the registration itself and also knows where browsers actually
install, then launches one with the page as an argument - which asks the running instance for a new
tab rather than starting a second process tree.

The page is meant to be viewed with hardware acceleration, so picking the browser matters: Chrome
with acceleration switched off falls back to a software rasteriser and the 3D world crawls.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import log

LOG = log.get("browser")

# what to look for, in the order a user would say it
ALIASES = {
    "firefox": ("firefox",),
    "chrome": ("chrome", "chromium"),
    "chromium": ("chromium",),
    "edge": ("edge", "msedge"),
    "brave": ("brave",),
    "opera": ("opera",),
    "vivaldi": ("vivaldi",),
    "safari": ("safari",),
}

# well-known install locations, expanded per machine
PATHS = {
    "firefox": (r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
                r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
                r"%LOCALAPPDATA%\Programs\Firefox\firefox.exe"),
    "chrome": (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
               r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
               r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    "chromium": (r"%LOCALAPPDATA%\Chromium\Application\chrome.exe",
                 r"%ProgramFiles%\Chromium\Application\chrome.exe"),
    "edge": (r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
             r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
    "brave": (r"%ProgramFiles(x86)%\BraveSoftware\Brave-Browser\Application\brave.exe",
              r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe"),
    "opera": (r"%LOCALAPPDATA%\Programs\Opera\opera.exe",
              r"%ProgramFiles%\Opera\Launcher\opera.exe"),
    "vivaldi": (r"%LOCALAPPDATA%\Vivaldi\Application\vivaldi.exe",
                r"%ProgramFiles%\Vivaldi\Application\vivalvi.exe"),
}

_COMMAND_KEY = ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER")
_CLIENTS_PATH = r"SOFTWARE\Clients\StartMenuInternet"


def name_for(text: str) -> str | None:
    """Map a registration name or path to one of our friendly names."""
    lowered = str(text).lower()
    for name, hints in ALIASES.items():
        if any(h in lowered for h in hints):
            return name
    return None


def from_registry(entries: dict[str, str]) -> dict[str, str]:
    """{StartMenuInternet child name: command value} -> {friendly name: exe path}.

    Windows writes the launch command in several shapes:
    ``"C:\\...\\firefox.exe" --url '%1'``, ``C:\\...\\chrome.exe %1``, or an unquoted path.
    """
    found: dict[str, str] = {}
    for child, command in (entries or {}).items():
        path = exe_from_command(command)
        if not path:
            continue
        friendly = name_for(child) or name_for(path)
        if friendly and friendly not in found:
            found[friendly] = path
    return found


def exe_from_command(command: str | None) -> str:
    """Pull the executable out of a shell\\open\\command value."""
    text = str(command or "").strip()
    if not text:
        return ""
    text = os.path.expandvars(text)
    if text.startswith('"'):
        end = text.find('"', 1)
        if end > 1:
            quoted = text[1:end]
            return quoted if quoted.lower().endswith(".exe") else ""
    # unquoted: cut at the first argument marker
    cut = re.split(r"\s+%1|\s+--|\s+'%1|\s+\$\{", text, maxsplit=1)
    candidate = cut[0].strip().strip('"')
    return candidate if candidate.lower().endswith(".exe") else ""


def registry_entries() -> dict[str, str]:
    """Read every StartMenuInternet registration on this machine, keyed by its child name."""
    if sys.platform != "win32":
        return {}
    import winreg

    out: dict[str, str] = {}
    roots = {"HKEY_LOCAL_MACHINE": winreg.HKEY_LOCAL_MACHINE,
             "HKEY_CURRENT_USER": winreg.HKEY_CURRENT_USER}
    for hive in _COMMAND_KEY:
        base = roots.get(hive)
        if base is None:
            continue
        try:
            with winreg.OpenKey(base, _CLIENTS_PATH) as clients:
                for index in range(winreg.QueryInfoKey(clients)[0]):
                    child = winreg.EnumKey(clients, index)
                    try:
                        with winreg.OpenKey(clients, rf"{child}\shell\open\command") as command:
                            value, _ = winreg.QueryValueEx(command, None)
                        display = child
                        try:
                            with winreg.OpenKey(clients, child) as key:
                                display, _ = winreg.QueryValueEx(key, None)
                        except OSError:
                            pass
                        out[child] = value if isinstance(value, str) else ""
                        if isinstance(display, str) and display:
                            out.setdefault(display, value if isinstance(value, str) else "")
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def from_paths(env: dict[str, str] | None = None) -> dict[str, str]:
    """{friendly name: exe path} for browsers found in their usual install folders."""
    variables = {k.upper(): str(v) for k, v in os.environ.items()}
    if env:
        variables.update({k.upper(): str(v) for k, v in env.items()})

    def expand(template: str) -> Path:
        def replace(match: re.Match) -> str:
            # Windows environment names are case insensitive, and so are the templates above
            return variables.get(match.group(1).upper(), match.group(0))

        text = re.sub(r"%([^%]+)%", replace, template)
        return Path(os.path.expandvars(text))

    found: dict[str, str] = {}
    for name, templates in PATHS.items():
        for template in templates:
            candidate = expand(template)
            if candidate.is_file():
                found[name] = str(candidate)
                break
    return found


def installed(prefer_registry: bool = True) -> dict[str, str]:
    """Everything usable, keyed by friendly name. The registry wins: it knows custom installs."""
    found: dict[str, str] = {}
    if prefer_registry:
        try:
            found.update(from_registry(registry_entries()))
        except Exception as exc:  # a locked or odd registry should never break the launcher
            LOG.debug("registry browser scan failed: %s", exc)
    for name, path in from_paths().items():
        found.setdefault(name, path)
    for name, hints in ALIASES.items():
        if name not in found:
            for hint in hints:
                on_path = shutil.which(f"{hint}.exe") or shutil.which(hint)
                if on_path:
                    found[name] = on_path
                    break
    return found


def resolve(choice: str = "auto", order: tuple[str, ...] = ("firefox", "edge", "chrome")
            ) -> tuple[str | None, str]:
    """Pick an executable for a request like "firefox" or "auto". Returns (path, what happened)."""
    wanted = str(choice or "auto").strip().lower()
    if wanted in ("none", "off", "no"):
        return None, "not opening a page"
    found = installed()
    if wanted not in ("", "auto", "default", "any"):
        path = found.get(wanted) or (found.get("chrome") if wanted == "chromium" else None)
        if path:
            return path, f"{wanted} at {path}"
        return None, (f"no {wanted} installed - found "
                      f"{', '.join(sorted(found)) or 'nothing'}")
    for name in order:                      # auto: prefer hardware-accelerated, predictable ones
        if name in found:
            return found[name], f"{name} at {found[name]}"
    return None, "no browser found; the page is waiting at the url above"


def open_url(url: str, choice: str = "auto", run=None) -> tuple[bool, str]:
    """Open the page. Returns (opened, explanation) and never raises."""
    exe, how = resolve(choice)
    if not exe:
        if str(choice or "auto").lower() in ("none", "off", "no"):
            return False, how
        try:
            os.startfile(url)  # the system default, better than nothing
            return True, "the system default browser"
        except Exception as exc:
            return False, f"{how}; startfile failed: {exc}"
    launch = run or _spawn
    try:
        launch([exe, url])
        return True, how
    except Exception as exc:
        LOG.warning("could not start %s: %s", exe, exc)
        return False, f"{how} failed to start: {exc}"


def _spawn(argv: list[str]) -> None:
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
