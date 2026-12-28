"""Public demo: every visitor gets a hub of their own, held in memory and thrown away afterwards.

There is no PIN and no shared state, so strangers cannot see or disturb each other's night. All hubs
share one solver, because a small server has no room for one each."""
import secrets
import threading
import time

from .contracts import ErrorCode, Refused
from .engine import Engine
from .eventlog import sha
from .supervisor import Supervisor

MOST_HUBS = 20
MOST_ENTRIES = 500            # log entries per hub, so that one visitor cannot fill the memory
AWAY, IDLE = 60, 600          # seconds without a request before a hub may make room: screen closed, screen open


def patient_supervisor():
    """Free servers have a tenth of a processor, so each step may take longer than on a real hub."""
    return Supervisor(deadline=10.0, quote_deadline=45.0, start_limit=90.0)


class DemoHubs:
    def __init__(self, new_hub, supervisor=None, start_plugs=True, monotonic=time.monotonic):
        self.new_hub, self.start_plugs, self.monotonic = new_hub, start_plugs, monotonic
        self.own_supervisor = supervisor is None
        self.supervisor = supervisor or patient_supervisor()
        self.hubs, self.lock = {}, threading.Lock()   # hash of the cookie -> hub

    def open(self):
        """Start a hub and return the secret that opens it."""
        token = secrets.token_urlsafe(32)
        with self.lock:
            old = self._make_room()
            hub = self.new_hub(Engine(":memory:", self.supervisor))
            hub.touched = self.monotonic()
            hub.engine.plugs.watched = lambda: bool(hub.stream.readers)
            self.hubs[sha(token)] = hub
        if old:
            self._discard(old)
        if self.start_plugs:
            hub.engine.plugs.start()
        return token

    def _make_room(self):
        """Take out the hub that was left alone the longest, if there is no space. The caller holds the lock."""
        if len(self.hubs) < MOST_HUBS:
            return None
        now = self.monotonic()
        free = [(hub.touched, key) for key, hub in self.hubs.items()
                if now - hub.touched > (IDLE if hub.stream.readers else AWAY)]
        if not free:
            raise Refused(ErrorCode.RATE_LIMITED, "Every demo place is taken right now. Try again in a few minutes.")
        return self.hubs.pop(min(free)[1])

    def find(self, token, touch=True):
        with self.lock:
            hub = self.hubs.get(sha(token or ""))
            if hub and touch:
                hub.touched = self.monotonic()
            return hub

    def leave(self, token):
        with self.lock:
            hub = self.hubs.pop(sha(token or ""), None)
        if hub:
            self._discard(hub)

    def ticket(self, code):
        with self.lock:
            hubs = list(self.hubs.values())
        for hub in hubs:
            if any(secrets.compare_digest(p.ticket.encode(), code.encode()) for p in hub.engine.state.people.values()):
                return hub.engine.ticket(code)
        raise Refused(ErrorCode.NOT_FOUND, "This ticket is not valid.")

    @staticmethod
    def _discard(hub):
        hub.stream.end()
        hub.engine.close()

    def end(self):
        """Close every open stream, so that a stopping server does not have to cut them off."""
        with self.lock:
            hubs = list(self.hubs.values())
        for hub in hubs:
            hub.stream.end()

    def close(self):
        with self.lock:
            hubs, self.hubs = list(self.hubs.values()), {}
        for hub in hubs:
            self._discard(hub)
        if self.own_supervisor:
            self.supervisor.close()
