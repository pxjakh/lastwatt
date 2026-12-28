"""Simulated smart plugs. Each powered device sends one reading a second through engine.submit,
the same door a real plug would use."""
import logging
import random
import secrets
import threading

from .contracts import BIGGEST, Refused

TYPICAL = 0.96            # devices usually draw a little less than their label says


class Plugs:
    def __init__(self, engine, seed=7, every=1.0):
        self.engine, self.every = engine, every
        self.true_watts: dict[int, float] = {}        # outlet -> what the device really draws
        self.muted: set[int] = set()                  # outlets that send nothing
        self.watched = lambda: True                   # the public demo rests its plugs while nobody looks
        self._noise = random.Random(seed)
        self._owner: dict[int, str] = {}
        self._seq: dict[int, int] = {}
        self._run = secrets.token_hex(4)              # keeps keys unique across restarts
        self._stop, self._thread = threading.Event(), None

    def sync(self, people, fresh=False):
        """Follow who is plugged in where. `fresh` forgets the previous night."""
        if fresh:
            self._owner.clear()
            self.muted.clear()
        now = {p.outlet: p for p in people}
        for outlet in set(self.true_watts) - set(now):
            del self.true_watts[outlet]
            self._owner.pop(outlet, None)
            self.muted.discard(outlet)
        for outlet, p in now.items():
            if self._owner.get(outlet) != p.id:
                self._owner[outlet] = p.id
                self.true_watts[outlet] = TYPICAL * p.request.watts
                self.muted.discard(outlet)

    def tick(self):
        """One reading from every device that has power in the current half-hour."""
        for outlet in self.engine.powered():
            true = self.true_watts.get(outlet)
            if true is None or outlet in self.muted:
                continue
            channel = self.engine.meters.channels.get(outlet)
            seq = 1 + max(self._seq.get(outlet, 0), channel.seq if channel else 0)
            if seq > BIGGEST:
                continue                              # someone used up this outlet's numbers: it will go silent
            self._seq[outlet] = seq
            watts = self._noise.gauss(true, 0.5 + 0.01 * true)
            try:
                self.engine.submit({
                    "idempotency_key": f"plug-{self._run}-{outlet}-{seq}",
                    "body": {"type": "meter_reading", "outlet": outlet, "seq": seq,
                             "watts": round(min(5000.0, max(0.0, watts)), 1)}}, "smart plug")
            except Refused:
                pass                                  # already counted as quarantined

    def _loop(self):
        while not self._stop.wait(self.every):
            if not self.watched():
                continue
            for step in (self.tick, self.engine.check_meters,
                         lambda: self.engine.emit("meters", self.engine.meter_rows())):
                try:
                    step()
                except Exception:                     # one bad step must not end the telemetry
                    logging.getLogger("lastwatt").exception("smart plug loop")

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="plugs")
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(10)
