"""The SSE hub: one server-sent-event stream shared by every browser tab.

Eve publishes; tabs read. Each client gets its own bounded queue (a tab that stops reading is
dropped, not a memory leak) and every event also lands in a ring so a reconnect with
`Last-Event-ID` gets what it missed while the laptop slept.
"""

from __future__ import annotations

import itertools
import json
import queue
import threading
import time
from collections import deque

from . import log

LOG = log.get("hub")
QUEUE_SIZE = 400
RING_SIZE = 512


class Client:
    def __init__(self, hub, client_id: str):
        self.hub = hub
        self.id = client_id
        self.queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self.alive = True
        self.joined = time.time()
        self.render_owner_until = 0.0

    def send(self, entry: dict) -> None:
        if not self.alive:
            return
        try:
            self.queue.put_nowait(entry)
        except queue.Full:
            LOG.warning("client %s is not reading; dropping %s", self.id[:8], entry["event"])

    def stream(self, last_event_id: int | None = 0):
        """Yield SSE formatted blocks: who you are, then what you missed, then live events.

        last_event_id None means a tab that has never connected: it rebuilds the conversation from
        GET /api/sessions, so the ring's copy of the chat is skipped. 0 means "from the beginning"
        and a reconnecting tab that lost its cursor gets everything.
        """
        hello = {"id": 0, "event": "hello", "data": {"client_id": self.id,
                                                     "ts": round(time.time(), 3),
                                                     "clients": self.hub.count()}}
        yield _format(hello)
        for missed in self.hub.replay(last_event_id or 0):
            if last_event_id is None and missed["event"] in Hub.CONVERSATION:
                # a page that has never connected rebuilds the conversation from /api/sessions, so
                # replaying the ring's copy of it would draw every bubble a second time
                continue
            yield _format(missed)
        while self.alive:
            try:
                entry = self.queue.get(timeout=2.0)
            except queue.Empty:
                self._tick = getattr(self, "_tick", 0) + 1
                if self._tick % 3 == 0:  # a keepalive every ~6 s keeps proxies from cutting us off
                    yield f"event: ping\ndata: {{\"ts\": {round(time.time(), 3)}}}\n\n"
                continue
            yield _format(entry)

    def close(self) -> None:
        self.alive = False
        self.hub.leave(self)


class Hub:
    def __init__(self):
        self._seq = itertools.count(1)
        self._ring: deque = deque(maxlen=RING_SIZE)
        self._clients: dict[str, Client] = {}
        self._lock = threading.RLock()
        self.on_event = None  # set by the server to mirror events into the transcript

    def join(self, client_id: str) -> Client:
        client = Client(self, client_id)
        with self._lock:
            self._clients[client_id] = client
        return client  # the hello event is emitted by Client.stream, before any replay

    def leave(self, client: Client) -> None:
        with self._lock:
            self._clients.pop(client.id, None)

    def count(self) -> int:
        with self._lock:
            return len(self._clients)

    def clients(self) -> list[dict]:
        with self._lock:
            return [{"id": c.id, "joined": c.joined,
                     "render_owner": c.render_owner_until > time.time()} for c in
                    self._clients.values()]

    #: transport-only traffic: 30 Hz physics interpolation and TTS audio blocks. Every open tab
    #: needs them right now, nobody needs them later, and one spoken sentence is ~167 events, which
    #: would push the entire conversation out of the replay ring.
    EPHEMERAL = ("speech_chunk",)
    #: what a page rebuilds itself from GET /api/sessions, so a first-time listener must not be
    #: handed the ring copy of the same thing as well, or the bubbles appear twice
    CONVERSATION = ("chat_user", "chat_delta", "chat_agent", "tool_call", "tool_result",
                    "speech_start", "speech_chunk", "speech_end")

    @classmethod
    def is_ephemeral(cls, event: str, data) -> bool:
        if event in cls.EPHEMERAL:
            return True
        return (event == "world_patch" and isinstance(data, dict)
                and data.get("actor") == "physics")

    def publish(self, event: str, data=None, target: str | None = None,
                ephemeral: bool | None = None) -> dict:
        if ephemeral is None:
            ephemeral = self.is_ephemeral(event, data)
        entry = {"id": (None if ephemeral else next(self._seq)), "event": str(event),
                 "data": data if data is not None else {}, "ts": round(time.time(), 3)}
        with self._lock:
            if not ephemeral:
                self._ring.append(entry)
            if target:
                client = self._clients.get(target)
                if client:
                    client.send(entry)
            else:
                for client in list(self._clients.values()):
                    client.send(entry)
        if self.on_event:
            try:
                self.on_event(event, entry["data"])
            except Exception:
                pass
        return entry

    def request_render(self, client_id: str, payload: dict) -> None:
        with self._lock:
            client = self._clients.get(client_id)
            if client:
                client.render_owner_until = time.time() + 120.0
                self.publish("render_request", payload, target=client_id)

    def best_client(self) -> str | None:
        """Prefer the most recent renderer, since that tab is the one actually drawing."""
        with self._lock:
            if not self._clients:
                return None
            return max(self._clients.values(), key=lambda c: c.render_owner_until + c.joined).id

    def replay(self, last_event_id: int) -> list[dict]:
        with self._lock:
            return [e for e in self._ring if e["id"] > int(last_event_id or 0)]


def _format(entry: dict) -> str:
    data = json.dumps(entry["data"], ensure_ascii=False, separators=(",", ":"))
    # an ephemeral event carries no id on purpose: it must not move a client's replay cursor, and it
    # is never coming back, so there is nothing to resume from
    head = f"id: {entry['id']}\n" if entry.get("id") is not None else ""
    return f"{head}event: {entry['event']}\ndata: {data}\n\n"
