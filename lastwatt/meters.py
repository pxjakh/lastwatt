"""Finds devices that draw more than declared, meters that go silent, and bad readings.

One-sided CUSUM per outlet. z is the excess over the declared draw in noise units (3 W + 5%) and
    S = max(0, S + min(z, 6) - 0.5),   alarm when S > 15.
The cap of 6 means one reading adds at most 5.5, so an alarm takes at least three high readings
and a single spike of any size cannot raise it. Measured rates are in docs/ALGORITHM.md.
"""
from collections import deque
from dataclasses import dataclass, field
from statistics import median

DRIFT, LIMIT, SPIKE, STALE_AFTER, MOST_WATTS = 0.5, 15.0, 6.0, 60.0, 5000


@dataclass
class Channel:
    declared: int
    seq: int = -1
    seen: float | None = None
    score: float = 0.0
    watts: float = 0.0
    stale: bool = False
    recent: deque = field(default_factory=lambda: deque(maxlen=5))


@dataclass
class Meters:
    channels: dict[int, Channel] = field(default_factory=dict)
    accepted: int = 0
    quarantined: int = 0
    last_bad: str = ""

    def sync(self, declared: dict[int, int]):
        """Follow the current outlets and planning watts."""
        for outlet in list(self.channels):
            if outlet not in declared:
                del self.channels[outlet]
        for outlet, watts in declared.items():
            old = self.channels.get(outlet)
            if old is None:
                self.channels[outlet] = Channel(watts)
            elif old.declared != watts:
                old.declared, old.score = watts, 0.0
                old.recent.clear()

    def quarantine(self, why):
        self.quarantined += 1
        self.last_bad = why

    def read(self, outlet, seq, watts, at) -> int | None:
        """Take one reading. Returns corrected watts when the drift alarm fires."""
        ch = self.channels.get(outlet)
        if ch is None:
            return self.quarantine(f"outlet {outlet} is not in use")
        if seq <= ch.seq:
            return self.quarantine(f"outlet {outlet} sent reading {seq} after {ch.seq}")
        if not 0 <= watts <= MOST_WATTS:                  # also catches NaN
            return self.quarantine(f"outlet {outlet} sent an impossible value")
        self.accepted += 1
        ch.seq, ch.seen, ch.watts, ch.stale = seq, at, watts, False
        noise = 3 + 0.05 * ch.declared
        z = min(SPIKE, (watts - ch.declared) / noise)
        ch.score = max(0.0, ch.score + z - DRIFT)
        if ch.score == 0:
            ch.recent.clear()
        else:
            ch.recent.append(watts)
        if ch.score > LIMIT:       # the median ignores healthy readings from just before the change
            return min(MOST_WATTS, max(ch.declared + 1, round(1.05 * median(ch.recent))))
        return None

    def silent(self, at) -> list[int]:
        """Outlets that have just gone stale. A meter that never reported is timed from the first call."""
        for ch in self.channels.values():
            if ch.seen is None:
                ch.seen = at
        out = [o for o, ch in self.channels.items()
               if not ch.stale and at - ch.seen > STALE_AFTER]
        for o in out:
            self.channels[o].stale = True
        return out
