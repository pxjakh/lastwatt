"""Typed boundary: every command, error, plan and problem that crosses a module."""
from enum import StrEnum
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

BIGGEST = 2**53     # largest whole number every JSON client can hold exactly
SLOTS = 48          # half-hour slots, slot 0 starts at 16:00
START_HOUR = 16


def clock(slot: int) -> str:
    minutes = (START_HOUR * 60 + slot * 30) % 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Exact(Strict):
    """What a client sends. Numbers must be numbers: "290" and true are refused."""
    model_config = ConfigDict(strict=True)


# ---- what a device needs -------------------------------------------------------------
class Block(Exact):
    """One unbroken run."""
    kind: Literal["block"] = "block"
    slots: int = Field(ge=1, le=SLOTS)


class Total(Exact):
    """Any slots that add up."""
    kind: Literal["total"] = "total"
    slots: int = Field(ge=1, le=SLOTS)


class Cycle(Exact):
    """At least `slots` powered in every stretch of `every` slots."""
    kind: Literal["cycle"] = "cycle"
    slots: int = Field(ge=1, le=SLOTS)
    every: int = Field(ge=2, le=SLOTS)


Need = Annotated[Union[Block, Total, Cycle], Field(discriminator="kind")]


# ---- commands ------------------------------------------------------------------------
class OpenOutage(Exact):
    type: Literal["open_outage"] = "open_outage"


class AddRequest(Exact):
    type: Literal["add_request"] = "add_request"
    label: str = Field(min_length=1, max_length=40)
    device: str = Field(min_length=1, max_length=40)
    watts: int = Field(ge=1, le=5000)
    tier: Literal[1, 2, 3]
    arrive: int = Field(ge=0, le=SLOTS - 1)
    depart: int = Field(ge=1, le=SLOTS)
    need: Need

    @model_validator(mode="after")
    def fits(self):
        stay = self.depart - self.arrive
        if stay <= 0:
            raise ValueError("The leaving time must be after the arrival time.")
        if self.need.slots > stay:
            raise ValueError("The device needs more hours than this person is staying.")
        if self.need.kind == "cycle" and not self.need.slots < self.need.every <= stay:
            raise ValueError("The repeat period must be longer than each run and fit inside the stay.")
        return self


class RemoveRequest(Exact):
    type: Literal["remove_request"] = "remove_request"
    request_id: str


class MeterReading(Exact):
    type: Literal["meter_reading"] = "meter_reading"
    outlet: int = Field(ge=1, le=64)
    seq: int = Field(ge=0, le=BIGGEST)
    watts: float = Field(ge=0, le=5000, allow_inf_nan=False)


class SetForecast(Exact):
    """How many remaining half-hours may turn cloudy."""
    type: Literal["set_forecast"] = "set_forecast"
    cloudy_slots: int = Field(ge=0, le=SLOTS)


class ChangeBattery(Exact):
    """Positive: a charged portable battery joins. Negative: a module fails."""
    type: Literal["change_battery"] = "change_battery"
    wh: int = Field(ge=-20_000, le=20_000)


class ReadBattery(Exact):
    type: Literal["read_battery"] = "read_battery"
    percent: int = Field(ge=0, le=100)


class PublishPlan(Exact):
    type: Literal["publish_plan"] = "publish_plan"
    plan_id: int = Field(ge=0, le=BIGGEST)
    told: list[str] = []


class Advance(Exact):
    type: Literal["advance"] = "advance"
    to: int = Field(ge=1, le=SLOTS)


CommandBody = Annotated[
    Union[OpenOutage, AddRequest, RemoveRequest, MeterReading, SetForecast,
          ChangeBattery, ReadBattery, PublishPlan, Advance],
    Field(discriminator="type"),
]


class Command(Exact):
    schema_version: Literal[1] = 1
    idempotency_key: str = Field(min_length=8, max_length=64)
    expected_version: int | None = Field(default=None, ge=0, le=BIGGEST)
    body: CommandBody

    @model_validator(mode="after")
    def versioned(self):
        if self.expected_version is None and self.body.type != "meter_reading":
            raise ValueError("expected_version is required for this command.")
        return self


# ---- errors --------------------------------------------------------------------------
class ErrorCode(StrEnum):
    INVALID = "INVALID"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    NOT_FOUND = "NOT_FOUND"
    STALE_VERSION = "STALE_VERSION"
    KEY_REUSED = "KEY_REUSED"
    NEEDS_HOSPITAL = "NEEDS_HOSPITAL"
    UNSAFE_PLAN = "UNSAFE_PLAN"
    TELL_PEOPLE_FIRST = "TELL_PEOPLE_FIRST"
    RATE_LIMITED = "RATE_LIMITED"
    NO_SAFE_PLAN = "NO_SAFE_PLAN"
    SOLVER_UNAVAILABLE = "SOLVER_UNAVAILABLE"
    INTERNAL = "INTERNAL"


HTTP = {
    ErrorCode.INVALID: 422, ErrorCode.UNAUTHENTICATED: 401, ErrorCode.NOT_FOUND: 404,
    ErrorCode.STALE_VERSION: 409, ErrorCode.KEY_REUSED: 409, ErrorCode.NEEDS_HOSPITAL: 422,
    ErrorCode.UNSAFE_PLAN: 409, ErrorCode.TELL_PEOPLE_FIRST: 409, ErrorCode.RATE_LIMITED: 429,
    ErrorCode.NO_SAFE_PLAN: 409, ErrorCode.SOLVER_UNAVAILABLE: 503,
    ErrorCode.INTERNAL: 500,
}


class Refused(Exception):
    def __init__(self, code: ErrorCode, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ---- the normalised planning problem and its answer ----------------------------------
class Load(Strict):
    id: str
    tier: Literal[1, 2, 3]
    watts: int
    arrive: int
    depart: int
    need: Need
    history: tuple[int, ...]      # slots 0..now-1, 1 where it had power


class Problem(Strict):
    now: int
    cap: int                      # Wh
    reserve: int                  # Wh no plan may touch
    inverter: int                 # W
    outlets: int
    soc: int                      # Wh now
    hi: tuple[int, ...]           # Wh arriving per slot in normal weather
    lo: tuple[int, ...]           # Wh arriving per slot under cloud
    gamma: int                    # how many remaining slots may be cloudy
    loads: tuple[Load, ...]


class Plan(Strict):
    admitted: tuple[str, ...]
    x: dict[str, tuple[int, ...]]
    engine: Literal["cp-sat", "greedy"]
    optimal: bool = False


class Violation(Strict):
    rule: Literal["MALFORMED", "PROMISE_NOT_MET", "OUTSIDE_STAY", "REWRITES_HISTORY",
                  "POWER_WITHOUT_PROMISE", "INVERTER_OVERLOAD", "TOO_MANY_OUTLETS", "BELOW_RESERVE"]
    who: str | None = None
    slot: int | None = None
    margin: int = 0               # how far past the limit, in the rule's unit


class Report(Strict):
    violations: tuple[Violation, ...]
    normal: tuple[int, ...] = ()  # battery at each slot start from now, no clouds
    worst: tuple[int, ...] = ()   # exact worst case over every allowed cloud pattern
    slack: dict[str, int] = {}    # distance to each limit at its tightest moment

    @property
    def safe(self):
        return not self.violations
