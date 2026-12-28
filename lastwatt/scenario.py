"""Seeded demo night. People are invented. Planning watts for CPAP, oxygen concentrator, medical
fridge and infusion pump follow the University of Colorado Denver battery programme. The other
figures are assumptions to edit on site."""
import math
import re
import unicodedata

from .contracts import SLOTS, START_HOUR

CLOUDS = (33, 36, 37)
LIFE_SUPPORT = ("ventilat", "respirator", "bipap", "vadpump", "heartpump", "dialysis", "dialyser", "dialyzer",
                "lifesupport", "ironlung")
# Short names count only as whole words, because they also hide inside people's names, such as Silva Dias.
ACRONYM = re.compile(r"(?<![^\W_])(l[\W_]*v[\W_]*a[\W_]*d|e[\W_]*c[\W_]*m[\W_]*o)(?![^\W_])")

CATALOG = [
    {"device": "Oxygen concentrator", "watts": 300, "tier": 1, "need": {"kind": "block", "slots": 24}, "stay_slots": 26},
    {"device": "Infusion pump", "watts": 60, "tier": 1, "need": {"kind": "block", "slots": 16}, "stay_slots": 20},
    {"device": "Medicine fridge", "watts": 75, "tier": 1, "need": {"kind": "cycle", "slots": 1, "every": 4}, "stay_slots": 28},
    {"device": "CPAP", "watts": 40, "tier": 2, "need": {"kind": "block", "slots": 16}, "stay_slots": 24},
    {"device": "Wheelchair charger", "watts": 200, "tier": 2, "need": {"kind": "total", "slots": 10}, "stay_slots": 26},
    {"device": "Phone table", "watts": 120, "tier": 3, "need": {"kind": "total", "slots": 6}, "stay_slots": 28},
    {"device": "Kettle or soup warmer", "watts": 1000, "tier": 3, "need": {"kind": "total", "slots": 3}, "stay_slots": 8},
    {"device": "Space heater", "watts": 1500, "tier": 3, "need": {"kind": "total", "slots": 12}, "stay_slots": 26},
]


def is_life_support(*texts):
    """A safety net for devices that belong in a hospital. It ignores case, accents, spacing and look-alike
    widths. It cannot know every product name, so the coordinator still has to ask."""
    for text in texts:
        plain = "".join(c for c in unicodedata.normalize("NFKD", text).lower()
                        if unicodedata.category(c) not in ("Mn", "Cf"))
        letters = "".join(c for c in plain if c.isalnum())
        if any(word in letters for word in LIFE_SUPPORT) or ACRONYM.search(plain):
            return True
    return False


def _p(label, device, watts, tier, arrive, depart, kind, slots, every=None):
    need = {"kind": kind, "slots": slots} | ({"every": every} if every else {})
    return {"type": "add_request", "label": label, "device": device, "watts": watts, "tier": tier,
            "arrive": arrive, "depart": depart, "need": need}


PEOPLE = [
    _p("Rosa", "Oxygen concentrator", 300, 1, 2, 32, "block", 30),
    _p("Shared insulin", "Medicine fridge", 75, 1, 0, 48, "cycle", 1, 4),
    _p("Theo", "Infusion pump", 60, 1, 4, 28, "block", 24),
    _p("Amir", "CPAP", 40, 2, 8, 32, "block", 16),
    _p("June", "CPAP", 40, 2, 8, 32, "block", 16),
    _p("Dev", "Wheelchair charger", 200, 2, 9, 34, "total", 10),
    _p("Marta", "Wheelchair charger", 200, 2, 9, 34, "total", 10),
    _p("Table A", "Phone table", 120, 3, 0, 48, "total", 6),
    _p("Table B", "Phone table", 120, 3, 1, 48, "total", 6),
    _p("Kitchen", "Kettle or soup warmer", 1000, 3, 2, 10, "total", 3),
    _p("Main hall", "Space heater", 1500, 3, 2, 30, "total", 12),
]
GRACE = _p("Grace", "Oxygen concentrator", 300, 1, 10, 36, "block", 24)


def clear_sky(kw):
    """Wh per slot from `kw` of panels: a half-sine day from 07:00 to 17:00, 95% charging efficiency."""
    out = []
    for t in range(SLOTS):
        h = (START_HOUR + t / 2) % 24
        out.append(int(1000 * kw * math.sin(math.pi * (h - 7) / 10) * 0.5 * 0.95) if 7 < h < 17 else 0)
    return out


def hub(kw=2.0):
    sky = clear_sky(kw)
    return {"hub": "Maple Street Library", "cap": 13500, "reserve": 1350, "inverter": 3000, "outlets": 8,
            "soc": 11000, "gamma": 4, "hi": [int(0.90 * w) for w in sky], "lo": [int(0.25 * w) for w in sky]}
