"""Turning a friendly device name from the config into the id the native layer wants.

`EVE_MIC_DEVICE=High Definition` should keep working after a reboot, when Windows renames the
endpoint id. Names are matched case-insensitively as a substring, the default device is the
fallback, and a name that no longer exists degrades to the default instead of refusing to start.
"""

from __future__ import annotations

from . import log

LOG = log.get("devices")
KINDS = ("capture", "playback", "loopback")


def _io():
    try:
        from .audio import io as io_module
    except Exception:
        return None
    ok, _reason = io_module.available()
    return io_module if ok else None


def resolve(io_module, name: str, kind: str = "capture") -> str | None:
    """id for `name` (a substring), or the default device id, or None for the system default."""
    if io_module is None:
        return None
    name = str(name or "").strip()
    if not name:
        return None
    try:
        found = io_module.find_device(name, kind)
    except Exception as exc:
        LOG.warning("no %s device matching %r: %s", kind, name, exc)
        found = None
    device_id = None
    if isinstance(found, dict):
        device_id = found.get("id")
    elif isinstance(found, str):
        device_id = found
    if device_id:
        return device_id
    try:  # a stale name should not be fatal: fall back to whatever is the default now
        default = io_module.default_device(kind)
        if isinstance(default, dict) and default.get("id"):
            LOG.info("falling back to the default %s device %r", kind, default.get("name"))
            return default["id"]
    except Exception:
        pass
    return None


def status(cfg=None) -> dict:
    """Everything the settings drawer needs: what is built, and what is plugged in."""
    io_module = _io()
    out = {"native": bool(io_module), "backend": getattr(cfg, "get", lambda _k: None) and
           cfg.get("audio_backend") if cfg else "native"}
    if io_module is None:
        out["devices"] = {}
        return out
    try:
        out["version"] = io_module.version()
        out["loopback_supported"] = io_module.loopback_supported()
        devices = {}
        for kind in KINDS:
            try:
                devices[kind] = io_module.list_devices(kind)
            except Exception as exc:
                devices[kind] = []
                out[f"{kind}_error"] = str(exc)
        out["devices"] = devices
    except Exception as exc:
        out["error"] = str(exc)
    return out
