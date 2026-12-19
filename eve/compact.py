"""Conversation compaction: when the window is nearly full, hand the older part to the brain to write
a handoff document, then continue with the newest tail plus that document.

A long session at 20-40 k tokens of prompt per turn eventually reaches a wall, and a model that is
asked a question it cannot fit is not slow, it is stuck: it answers from the tail it can see, or it
says nothing. So Eve watches the size and cuts the conversation *before* the overflowing turn, in the
same way a person writes a shift note rather than trying to remember four days of them.

The rules, which are the ones the user asked for:

* the trigger is a fraction of the model's advertised context: seven eighths by default, which is the
  inverse of an output budget of one eighth. If you raise the output cap to a quarter of the window,
  the trigger moves to three quarters on its own, because the point is headroom, not a fixed number;
* the model is asked, in the user's own words, to write a handoff for the next agent, and the document
  is saved into the **OS temp directory** rather than the workspace - the room she lives in is not a
  filing cabinet, and the handoff is disposable by design;
* the newest fifth of the window is kept **verbatim**, because a summary of what just happened is a
  worse record than what just happened.

The rebuilt prompt is therefore: the header (persona, senses, the room, which are rebuilt fresh every
turn anyway), then the kept tail, then the handoff as a message.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

#: the instruction the user wrote, kept verbatim so the document reads the way they expect. The
#: "another agent" it addresses is the next Eve turn, which has the same hands but no memory.
HANDOFF_PROMPT = """Compact the current conversation into a handoff for another agent to pick up.

Write a handoff document summarising the current conversation so a fresh agent can continue the work. Save to the temporary directory of the user's OS (`$TMPDIR`, else `/tmp`; `%TEMP%` on Windows) - not the current workspace.

Include a "suggested skills" section in the document, naming which skills the next agent should call the Skill tool for.

Do not duplicate content already captured in other artifacts (specs, plans, ADRs, issues, commits, diffs). Reference them by path or URL instead.

Redact any sensitive information, such as API keys, passwords, or personally identifiable information.

If the user passed arguments, treat them as a description of what the next session will focus on and tailor the doc accordingly."""

#: Eve has no shell for the compactor to write with, so the document comes back as the reply and the
#: program files it. Stating that in the request keeps the model from narrating a save it did not do.
WRITE_INSTRUCTION = ("Reply with the handoff document itself and nothing else - no preamble, no code "
                     "fence. The program will save it to the temporary directory for you and tell "
                     "you the path.")


def context_window(cfg) -> int:
    """The window the brain is working in: what it advertised, or what the user pinned."""
    try:
        return max(0, int(cfg.get("brain_context") or 0))
    except (TypeError, ValueError):
        return 0


def output_budget(cfg) -> int:
    """The reply budget, resolved the way eve.brain does, so the trigger and the cap agree."""
    try:
        pinned = int(cfg.get("brain_max_tokens") or 0)
    except (TypeError, ValueError):
        pinned = 0
    if pinned > 0:
        return pinned
    window = context_window(cfg)
    return max(1024, window // 8) if window >= 8192 else 8196


def trigger_tokens(cfg) -> int:
    """Prompt size at which compaction fires: the window minus the reply budget, floored at the
    seven-eighths default so a model that will not advertise a window still gets protected."""
    window = context_window(cfg)
    fraction = float(cfg.get("compact_trigger_fraction") or 0.0)
    if window <= 0:
        return 0                                    # unknown window: judge by estimate instead
    if fraction > 0:
        return max(1024, int(window * min(0.95, fraction)))
    headroom = max(int(window * 0.125), output_budget(cfg))
    return max(1024, window - headroom)


def estimate_tokens(messages) -> int:
    """A cheap token count for a message list. English prose is near four characters to a token;
    undercounting is fine because the trigger has headroom baked into it."""
    total = 0
    for message in messages or []:
        if isinstance(message, str):
            total += len(message) // 4
            continue
        total += len(str(message.get("content") or "")) // 4
        for call in message.get("tool_calls") or []:
            total += len(json.dumps(call, ensure_ascii=False)) // 4
    return total


def should_compact(cfg, prompt_tokens: int, estimated: int = 0) -> int:
    """0 means do not compact; otherwise the number of prompt tokens that says it is time."""
    if not bool(cfg.get("context_compact")):
        return 0
    limit = trigger_tokens(cfg)
    if limit <= 0:
        # no advertised window: fall back to the estimate so a hand-set trigger still works
        limit = int(float(cfg.get("compact_trigger_fraction") or 0.0) * 8192) or 6144
        return estimated if estimated >= limit else 0
    seen = max(int(prompt_tokens or 0), int(estimated or 0))
    return seen if seen >= limit else 0


def temp_dir() -> Path:
    """Where the handoff goes: the OS temp directory, honouring $TMPDIR and %TEMP%."""
    for candidate in (os.environ.get("TMPDIR"), os.environ.get("TEMP"), os.environ.get("TMP")):
        if candidate and Path(candidate).is_dir():
            return Path(candidate)
    return Path(tempfile.gettempdir())


def write_handoff(text: str, directory: Path | None = None, focus: str = "") -> Path:
    path = (directory or temp_dir()) / f"eve-handoff-{time.strftime('%Y%m%d-%H%M%S')}.md"
    body = str(text or "").strip()
    if focus:
        body = f"> Focus for the next session: {focus}\n\n{body}"
    path.write_text(body + "\n", encoding="utf-8")
    return path


_FENCE = re.compile(r"^\s*```(?:markdown|md)?\s*\n(.*)\n```\s*$", re.S)


def clean_document(text: str) -> str:
    """Models like to wrap a document in a fence they were never asked for."""
    body = str(text or "").strip()
    match = _FENCE.match(body)
    return match.group(1).strip() if match else body


def tail(history, keep_tokens: int) -> list:
    """The newest messages that fit in `keep_tokens`, never starting on a tool result whose call is
    gone, and never dropping the most recent message."""
    messages = list(history or [])
    if not messages:
        return []
    budget = max(512, int(keep_tokens or 0))
    total = 0
    start = len(messages)
    while start > 0:
        candidate = messages[start - 1]
        cost = estimate_tokens([candidate]) + 8
        if total + cost > budget and start != len(messages):
            break
        total += cost
        start -= 1
    while start < len(messages) and messages[start].get("role") == "tool":
        start += 1
    if start >= len(messages):
        start = max(0, len(messages) - 1)
    return messages[start:]


def handoff_message(path: Path, document: str, window: int) -> dict:
    """The message that replaces the forgotten part of the conversation."""
    return {
        "role": "user",
        "content": (
            f"(earlier conversation compacted: {window} token window, this is the handoff)\n"
            f"saved to: {path}\n\n{document}"
        ),
    }


def build_request(messages, focus: str = "") -> list:
    """The compaction call itself: the instruction, then the conversation as material."""
    prompt = HANDOFF_PROMPT if not focus else f"{HANDOFF_PROMPT}\n\nArguments: {focus}"
    transcript = "\n\n".join(
        f"{m.get('role', '?')}: {str(m.get('content') or '')[:2000]}"
        + (f"\n  (called {m.get('name') or 'a tool'} with "
           f"{json.dumps(m.get('arguments') or {}, ensure_ascii=False)[:300]})"
           if m.get("role") == "assistant" and m.get("tool_calls") else "")
        for m in messages or [] if isinstance(m, dict))
    return [{"role": "user", "content": prompt},
            {"role": "user", "content": WRITE_INSTRUCTION},
            {"role": "user", "content": "Conversation to compact:\n\n" + (transcript or "(empty)")}]
