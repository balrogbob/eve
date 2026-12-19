"""One-off: an output budget a reasoning model can actually think with, no more silent turns, and
distances on the surfaces so she can say which one is nearest."""
import pathlib


def patch(path, pairs):
    p = pathlib.Path(path)
    t = p.read_text(encoding="utf-8")
    missing = []
    for old, new in pairs:
        if old not in t:
            missing.append(old.splitlines()[0][:70])
            continue
        t = t.replace(old, new, 1)
    p.write_text(t, encoding="utf-8")
    return missing


m = []

# ------------------------------------------------------------------ the budget
m += patch("eve/config.py", [
    ('''"brain_max_tokens": (int, 600, "brain", "reply length cap"),''',
     '''"brain_max_tokens": (int, 8196, "brain", "output budget, thinking included: a reasoning model "
                                          "spends most of it before it says anything, and a cap in "
                                          "the hundreds truncates the answer into silence"),'''),
])

# ------------------------------------------------------------------ no more silence
m += patch("eve/brain.py", [
    ("""        started = time.time()
        try:
            reply = self._stream(payload, on_delta)
        except BrainError as exc:
            reply = self._recover(payload, exc, on_delta, started)
        reply.ms = round((time.time() - started) * 1000, 1)
        if tools and reply.tools_dropped:""",
     """        started = time.time()
        try:
            reply = self._stream(payload, on_delta)
        except BrainError as exc:
            reply = self._recover(payload, exc, on_delta, started)
        reply.ms = round((time.time() - started) * 1000, 1)
        if not reply.text and not reply.tool_calls and reply.finish_reason == "length":
            reply = self._after_truncation(payload, messages, tools, on_delta, reply, started)
        if tools and reply.tools_dropped:"""),
    ("""    def _recover(self, payload: dict, error: BrainError, on_delta, started: float) -> Reply:""",
     '''    def _after_truncation(self, payload: dict, messages, tools, on_delta,
                          reply: Reply, started: float) -> Reply:
        """The model thought itself into the wall: the output budget went to reasoning and the answer
        never started. Say so, then ask once more with room - otherwise the user just gets silence."""
        wanted = min(max(int(payload.get("max_tokens") or 0) * 2, 16384), 65536)
        LOG.warning("brain used all %d output tokens on reasoning and answered nothing "
                    "(finish=length); retrying with %d and a nudge - raise brain_max_tokens "
                    "if this keeps happening", int(payload.get("max_tokens") or 0), wanted)
        nudge = [{"role": "user", "content":
                  "Your last answer was cut off before you said anything. Answer now, in two spoken "
                  "sentences, with as little further reasoning as you can."}]
        try:
            again = self._attempt({**payload, "max_tokens": wanted,
                                   "messages": list(messages) + nudge},
                                  on_delta, stream=bool(payload.get("stream")))
        except BrainError as exc:
            LOG.warning("the truncation retry failed too: %s", exc)
            return reply
        again.ms = round((time.time() - started) * 1000, 1)
        return again if (again.text or again.tool_calls) else reply

    def _recover(self, payload: dict, error: BrainError, on_delta, started: float) -> Reply:'''),
])

# ------------------------------------------------------------------ surfaces get distances
m += patch("eve/world.py", [
    ('''def _surface_digest(surfaces: list[dict], all_ids: bool = False, coords: bool = False) -> str:''',
     '''def _surface_digest(surfaces: list[dict], all_ids: bool = False, coords: bool = False,
                    here: tuple | None = None) -> str:'''),
    ('''        named = [f"{s.get('id')}{_fmt_centre(s)}" if coords else str(s.get("id")) for s in group]''',
     '''        named = [f"{s.get('id')}{_fmt_centre(s, here)}" if coords else str(s.get("id"))
                 for s in group]'''),
    ('''def _fmt_centre(surface: dict) -> str:
    centre = _surface_centre(surface)
    return " (%.2f, %.2f)" % centre if centre else ""''',
     '''def _fmt_centre(surface: dict, here: tuple | None = None) -> str:
    """Where a surface is, and - when we know where she is standing - how far and in which direction.
    The count alone let her say there were thirteen stools; the bearing is what lets her name one."""
    centre = _surface_centre(surface)
    if centre is None:
        return ""
    if here is None:
        return " (%.2f, %.2f)" % centre
    x, z, yaw = here
    dx, dz = centre[0] - float(x), centre[1] - float(z)
    distance = math.hypot(dx, dz)
    bearing = compass(math.degrees(math.atan2(dx, dz)) - math.degrees(yaw))
    return " (%.2f, %.2f) %.2f m %s" % (centre[0], centre[1], distance, bearing)'''),
    ('''            lines.append("surfaces: " + _surface_digest(state["surfaces"], all_ids=verbose,
                                                          coords=verbose))''',
     '''            lines.append("surfaces: " + _surface_digest(
                state["surfaces"], all_ids=verbose, coords=verbose,
                here=(float(avatar["x"]), float(avatar["z"]), float(avatar["yaw"]))
                if verbose else None))'''),
])

# ------------------------------------------------------------------ the agent stops being mute
m += patch("eve/agent.py", [
    ("""            if interrupted and not reply_text:
                reply_text = """"",
     """            if interrupted and not reply_text:
                reply_text = ""
            elif not reply_text and not steps and not interrupted:
                # silence is the worst outcome: it looks like the whole rig is broken when all that
                # happened is a model that spent its output budget thinking
                reason = ("ran out of output tokens while reasoning"
                          if getattr(reply, "finish_reason", "") == "length" else "answered nothing")
                reply_text = "I could not finish thinking that through. Ask me again?"
                self._emit("note", {"kind": "error", "text":
                                    f"the brain {reason} (brain_max_tokens "
                                    f"{self.cfg.get('brain_max_tokens')})"})"""),
])

print("unmatched:", m)
