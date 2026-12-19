"""One-off: README bullets, anchored on single lines only."""
import pathlib

p = pathlib.Path("README.md")
t = p.read_text(encoding="utf-8")

heading = "## Verified on this machine (2026-17, Arc A770M, Python 3.14)"
if "## Verified on this machine (2026-12-17, Arc A770M, Python 3.14)" in t:
    t = t.replace("## Verified on this machine (2026-12-17, Arc A770M, Python 3.14)",
                  "## Verified on this machine (2026-12-17 and 12-18, Arc A770M, Python 3.14)", 1)

intro = "`\\.scripts\\selftest.ps1` re-runs all of this. What it proved the day it was built:"
assert intro in t, "intro line not found"
addition = intro + """

Using it for real turned up three more things, each now fixed and tested:

* **what the brain is shown about the room** is grouped by kind - `stool x13 (stool_1, stool_2,
  stool_3, ..., tops 0.55-0.58m)` - because a flat list truncated at eight surfaces hid thirteen
  stools, and the agent reported, quite honestly, that there was no stool in the room to put a
  bottle on.
* **`speech_chunk` and physics `world_patch` are ephemeral events**: they reach every open tab, carry
  no SSE `id:`, and never take a replay-ring slot. One spoken sentence is ~167 chunks, which pushed
  the conversation out of the 512 event ring, so a reconnecting tab redrew the whole chat.
* **tool rows close**: `tool_result` carries the `tool_call` id and the turn id, and a provider that
  omits call ids gets `{turn_id}-c{n}` issued for it - otherwise the page opens a second blank row
  beside the real one and every tool looks like it never finished."""
t = t.replace(intro, addition, 1)

p.write_text(t, encoding="utf-8")
raw = p.read_bytes()
print("README updated; CRLF", raw.count(b"\r\n"), "LF-only", raw.count(b"\n") - raw.count(b"\r\n"))
