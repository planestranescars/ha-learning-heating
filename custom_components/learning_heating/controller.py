"""Learns each room and drives its valve or heater setpoints."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import statistics
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.components.climate import HVACMode
from homeassistant.components.recorder import get_instance, history
from homeassistant.const import (
    ATTR_TEMPERATURE,
    EVENT_HOMEASSISTANT_STARTED,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CoreState, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SIGNAL_UPDATE
from .levels import LevelLearner
from .model import RoomLearner
from .quiet import calling, round_to_step, window
from .schedule import points_for_day, scheduled_temps
from .valves import shut_gap
from .weather import sky as weather_sky
from .weather import sun_height

_LOGGER = logging.getLogger(__name__)

TICK = timedelta(minutes=5)
EFF_MIN_KWH = 0.05     # a spell using less than this is too small to measure
EFF_MAX_H = 3.0        # nor is one whose settling took longer than this
FIRST_TICK_DELAY_S = 60
FORECAST_REFRESH = timedelta(minutes=30)
SAVE_DELAY_S = 600
SAVE_INTERVAL = timedelta(minutes=15)
WRITE_RETRY = timedelta(minutes=10)
OWN_WRITE_WINDOW = timedelta(minutes=15)
OVERRIDE_FALLBACK = timedelta(hours=4)
FALLBACK_LEAD_H = 1.0
# Until a room's model predicts well, a room with its own heater learns how many degrees an
# hour its warm-ups manage, and starts each one from how far the room has to go.
RATE_WEIGHT = 0.3
# Each warm-up is also checked against what the room's model said it would take; the
# start time follows whichever of the two has been nearer lately.
LEAD_ERR_WEIGHT = 0.3
RATE_SLACK_H = 0.25
# A warm-up aims to arrive on time, not early: a room warming while people are still
# asleep wakes them, and a little short at the change does less harm.
LEAD_MARGIN = 1.0
LEAD_SLACK_H = 0.0
COAST_MAX_H = 1.0
COAST_TOLERANCE = 0.5
WARM_WINDOW_H = 3
WARM_HYSTERESIS = 1.0
DEFAULT_OUTDOOR = 8.0
MIN_TARGET, MAX_TARGET = 5.0, 30.0
COMFORT_STEP = 0.5
COMFORT_LIMIT = 3.0
MAX_FEEDBACK_JUMP = 1.5
CYCLE_BAND = 0.5
CYCLE_SOAK_MIN = 120
CYCLE_SETTLE = timedelta(seconds=90)
LEAD_STEP_H = 0.5
MAX_EXTRA_LEAD_H = 3.0
MIN_EXTRA_LEAD_H = -2.5
# A valve reports the room's temperature only when it moves, so one left wide open through
# a warm-up can show the reading from hours before. A warm-up is judged short or flat only
# on a reading at most this old.
JUDGE_FRESH = timedelta(minutes=30)
FLAT_NOTE = "starting earlier would not help"
# A valve answers a change of setting with its reading. One wide open with a reading this
# old, or a warm-up about to be judged on an old one, is set a step higher for a minute.
NUDGE_STALE = timedelta(minutes=45)
NUDGE_EVERY = timedelta(minutes=60)
NUDGE_BEFORE = timedelta(minutes=10)
NUDGE_BACK_S = 60
MIN_LEAD_H = 0.5
WARM_REACHED = 0.3        # within this of the target counts as having arrived
EARLY_REACH_H = 0.25      # arriving this early means the warm-up started too soon
LATE_BY = 0.7             # still this far short at the change means it started too late
# Heating all but flat out for the whole warm-up, and barely rising in its last hour: the
# room is as warm as it can get in this weather, and starting earlier only burns fuel.
FULL_ON = 0.8
FLAT_RISE = 0.3
MIN_WATCH = timedelta(minutes=20)
TIMING_WINDOW_MIN = 90    # a hand change this close to a schedule step says something about it
TIMING_NEEDED = 3         # consistent signals before a step moves
TIMING_MIN_SHIFT = 20
TIMING_STEP = 15
TIMING_LIMIT = 60
TIMING_KEEP = timedelta(days=28)
AUTO_LOG_SIZE = 10
CYCLE_RATE = 0.1          # degC per minute of heating until learnt
CYCLE_MIN_HEAT = 8
SENSOR_STALE = timedelta(hours=6)  # a steady reading is not reported again, so be patient
COAST_DEFAULT = 0.3
SENSED_BAND = 0.3     # a room with its own sensor heats again this far below target
# A heat pump runs worst, and wears most, in its first minutes, and its fan cools the room
# before the heat comes: a spell lasts at least this long...
SENSED_MIN_HEAT = 15
# ...stops no sooner than this far below target, however much rise is still to come, so
# it always stops warmer than it started...
SENSED_STOP_EARLY = 0.2
# ...and stops at once if the room is this far above target, whatever warmed it.
SENSED_OVER = 0.5
COAST_SAMPLES = 7     # the rise after the heat stops is the middle of the last few seen
COAST_CAP = 1.0
COAST_WATCH = timedelta(minutes=30)
BEHIND_TARGET = 0.5
REPEAT_PRESS = timedelta(minutes=10)
NORMAL_SHUT_GAP = 1.0
MIN_VALVE_CORRECTION = 0.5
MAX_VALVE_CORRECTION = 4.0
EASING_EXIT = 0.5
VALVE_LEARN_INTERVAL = timedelta(hours=24)
COLD_MARGIN = 1.0
AWAY_DELAY = timedelta(minutes=20)
LONG_AWAY = timedelta(hours=12)
AWAY_DROP = 2.0
STATE_HOME = "home"
QUIET_PREP = timedelta(minutes=20)
ROOM_AWAY = timedelta(hours=2)
# Out for less than this while a room warms up for the next step: carry on, as people
# out shortly before a room is wanted are usually on their way back.
SHORT_OUT = timedelta(hours=2)
# A room turned right down overnight is kept no colder than it can warm up from in
# max_preheat_hours: a warm-up that needed longer raises that floor, one with an hour to
# spare lowers it.
FLOOR_AHEAD = timedelta(hours=12)   # the floor holds only this close to a warmer step
FLOOR_UP, FLOOR_DOWN = 1.0, 0.5
FLOOR_BELOW_TARGET = 2.0            # never higher than this below the step it warms up for
FLOOR_SPARE_H = 1.0
REASON_FLOOR = "night floor"
TRIAL_STEP = 0.5
TRIAL_DAYS = 7
TRIAL_CALM = timedelta(days=7)
TRIAL_LIMIT = 2.0
FLOOR_HOLD = timedelta(days=30)
IDLE_REASONS = ("unoccupied", "out", "away", "warm outside")
BOOST_GAP = 2.0
DEFAULT_HEATER_W = 1000.0
FEEDBACK_LOG_SIZE = 20
FEEDBACK_MAX_AGE = timedelta(days=2)
# A bedroom warms up gently: its valve is set only this far above the room, rising with
# it, so the radiator runs warm rather than flat out beside someone still asleep.
RAMP_AHEAD = 1.0
RAMP_MIN, RAMP_MAX, RAMP_STEP = 0.5, 3.0, 0.5
NIGHT_HOUR = 3            # "last night" is judged by the schedule in force at 03:00
NIGHT_EARLY = timedelta(minutes=30)  # a warm-up begun this long before the morning step ran while asleep
BAD_STATES = (STATE_UNAVAILABLE, STATE_UNKNOWN)
REASON_VALVE_OFF = "valve switched off by hand"
REASON_QUIET = "quiet hours"
HAND_LEARN_REASONS = ("schedule", REASON_QUIET, "manual override")
# Turned up by hand while the room is normally left at its minimum: someone using it for
# once (a rest in the afternoon), not a schedule that is too cold. Learnt only when it
# happens again on another day within this long.
ONE_OFF_REPEAT = timedelta(days=7)
# Electric heaters only holding a room at its minimum are switched off instead, while the
# room stays warmer than this. The rest of the house keeps it from getting colder.
PARK_ABOVE = 10.0


# Measured in a garden office: a high fan gets the heat to the room, a slower one leaves
# it round the unit; the setting is what limits how hard the unit works.
GENTLE_SETTINGS = (24.0, 26.0, 28.0)


def cycle_levels(cycle: dict[str, Any] | None) -> list[tuple[str, float]]:
    """Outputs a heat pump room can run at, gentlest first; the configured one is the top."""
    if not cycle:
        return []
    top = (cycle["heat_fan"], float(cycle["heat_target"]))
    return [(top[0], setting) for setting in GENTLE_SETTINGS if setting < top[1]] + [top]


def _round_target(value: float) -> float:
    return max(MIN_TARGET, min(MAX_TARGET, round(value * 2) / 2))


def _when(at: datetime) -> str:
    at = dt_util.as_local(at)
    days = (at.date() - dt_util.now().date()).days
    if days == 0:
        return f"{at:%H:%M}"
    if days == 1:
        return f"tomorrow {at:%H:%M}"
    return f"{at:%a %H:%M}"


# What a lesson can change in a room, so that it can be taken back. Numbers in the first
# group are undone by the amount the lesson moved them, keeping later lessons; the
# others go back to what they were only if nothing has changed them since.
LESSON_DICTS = ("comfort", "time_shift")
LESSON_NUMBERS = ("extra_lead", "ramp_ahead")
LESSON_VALUES = ("night_floor", "warm_rate", "output_cap")
REASON_KEEP_WARM = "keep warm"
KEEP_WARM_HOURS = (1, 2, 3, 4, 6, 8)
UNDO_HOLD = timedelta(hours=12)   # a hand setting this recent is dropped with its lesson


def lesson_state(room: "Room") -> dict[str, Any]:
    state: dict[str, Any] = {f: dict(getattr(room, f)) for f in LESSON_DICTS}
    state.update({f: getattr(room, f) for f in LESSON_NUMBERS + LESSON_VALUES})
    return state


def _reverted(current: Any, old: Any, new: Any, numeric: bool) -> tuple[bool, Any]:
    """The value once a change from `old` to `new` is taken back from `current`."""
    if current == new:
        return True, old
    if not numeric:
        return False, current
    return True, round((current or 0) - ((new or 0) - (old or 0)), 2)


def lesson_text(item: dict[str, Any]) -> str:
    return str(item.get("text") or item.get("action") or "")


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class Room:
    def __init__(self, slug: str, conf: dict, default_setback: float) -> None:
        self.slug = slug
        self.name: str = conf["name"]
        self.climate: str = conf["climate"]
        self.sensor: str | None = conf.get("sensor")
        # Power of the room's other electrical load (computers and the like), which warms it.
        self.gains_power: str | None = conf.get("gains_power")
        # A power reading that includes the room's own heater (it may be the same sensor as
        # gains_power): how hard the heater works, as a share of the most it has drawn.
        self.heater_power: str | None = conf.get("heater_power")
        self.heater_peak: float | None = None
        self.background_w = 0.0
        self.lead_err: dict[str, float] = {}   # how far out each way of timing warm-ups has been
        self.bedroom: bool = conf.get("bedroom", False)
        self.reads_high: dict[str, Any] | None = conf.get("valve_reads_high")
        self.warm_up_started: str | None = None   # when the last warm-up began
        self.last_reply: dict[str, str] | None = None   # the reply to the latest press
        self.ramp_ahead: float = RAMP_AHEAD   # how far above the room a bedroom warm-up sets the valve
        self.valve: str | None = conf.get("valve")
        self.zone: str | None = conf.get("zone")
        self.boost: str | None = conf.get("boost")
        self.power: float | None = conf.get("power")
        self.boost_power: float | None = conf.get("boost_power")
        quiet = conf.get("quiet")
        self.quiet = (quiet["from"], quiet["to"]) if quiet else None
        self.quiet_until: datetime | None = None
        self.cycle: dict[str, Any] | None = conf.get("cycle")
        self.cycle_phase: str | None = None
        self.cycle_since: datetime | None = None
        self.cycle_trusted = False
        self.cycle_lost: datetime | None = None
        self.cycle_retries = 0
        self.cycle_expect: str | None = None
        self.cycle_pause_until: datetime | None = None
        self.true_temp: float | None = None
        self.true_temp_at: datetime | None = None
        self.boost_wanted: bool | None = None
        self.energy = 0.0
        self.energy_yesterday: float | None = None
        self.people: list[str] = conf["people"]
        self.out_since: datetime | None = None
        self.who = ""
        self.trial: dict[str, Any] | None = None
        self.floors: dict[str, str] = {}
        self.tried: dict[str, str] = {}
        self.calm_since: str | None = None
        self.schedule = conf["schedule"]
        self.setback: float = conf.get("setback", default_setback)
        self.occupied: bool = conf["occupied"]
        self.thermostat: bool = conf["thermostat"]
        self.learner = RoomLearner()
        self.valve_open = 0.0
        self.target: float | None = None
        self.wanted: float | None = None
        self.setpoint: float | None = None
        self.shut_gap: float | None = None
        self.easing = False
        self.cold_hours = 0.0
        self.reason = "starting"
        self.next_change: datetime | None = None
        self.next_target: float | None = None
        self.lead_hours: float | None = None
        self.warm_rate: float | None = None   # degrees an hour a warm-up has managed
        self.lead_by_rate = False
        self.lead_source: str | None = None   # what timed the next warm-up: model, rate or fixed
        self.extra_for: str | None = None     # which of those extra_lead was learnt against
        self.override_until: datetime | None = None
        self.keep_warm_hours: int | None = None   # a hold asked for with "keep warm"
        self.last_write: tuple[float, datetime] | None = None
        self.recent_writes: list[tuple[float, datetime]] = []
        self.nudged_at: datetime | None = None
        self.resume_requested = False
        self.event_at: datetime | None = None
        self.plan_hold: tuple[str, datetime] | None = None
        self.watch: dict[str, Any] | None = None
        self.time_shift: dict[str, int] = {}
        self.timing: list[dict[str, Any]] = []
        self.auto_log: list[dict[str, str]] = []
        self.cycle_heat_min: float | None = None
        self.cycle_start: tuple[float, float] | None = None
        self.cycle_rate: float | None = None
        self.cycle_coast: float | None = None
        self.coast_seen: list[float] = []   # recent rises after the heat stopped
        self.coast_watch: tuple[float, datetime, float] | None = None
        self.cycle_lock = asyncio.Lock()
        self.levels = LevelLearner(len(cycle_levels(self.cycle))) if self.cycle else None
        self.cycle_level: int | None = None
        self.cycle_level_since: datetime | None = None
        self.spell: dict[str, Any] | None = None
        self.eff_watch: dict[str, Any] | None = None   # a finished spell, until the room settles
        self.comfort: dict[str, float] = {}
        self.extra_lead = 0.0
        self.night_floor: float | None = None   # learnt: kept at least this warm overnight
        self.feedback_log: list[dict[str, Any]] = []
        self.parked = False      # heaters switched off by us while only the minimum is wanted
        self.lift_checked = False
        self.unparking = False
        self.seen: dict[str, Any] | None = None   # learnt settings when last logged

    @property
    def summary(self) -> str:
        """What the room is doing, in plain words."""
        text = self._plan_summary
        if self.cycle is None or self.cycle_phase is None or self.reason == REASON_VALVE_OFF:
            return text
        if self.cycle_pause_until is not None:
            return f"{text}. Left to you until {_when(self.cycle_pause_until)}"
        since = self.cycle_since
        if self.cycle_phase == "heat" and self.sensor and self.true_temp is not None:
            if self.cycle_level is not None and self.levels is not None:
                fan, setting = cycle_levels(self.cycle)[self.cycle_level]
                return (
                    f"{text}. Heating at output {self.cycle_level + 1} of {self.levels.count} "
                    f"({fan} fan, {setting:g}°): the room is {self.true_temp:.1f}°"
                )
            return f"{text}. Heating: the room is {self.true_temp:.1f}°"
        if self.cycle_phase == "heat" and since:
            end = since + timedelta(minutes=self.cycle_heat_min or self.cycle["heat_minutes"])
            return f"{text}. Heating until about {end:%H:%M}, then a fan-only check"
        if self.cycle_phase == "purge" and since:
            end = since + timedelta(minutes=self.cycle["purge_minutes"])
            return f"{text}. Fan only until about {end:%H:%M} to read the room's real temperature"
        if self.cycle_phase == "idle" and self.true_temp is not None and self.target is not None:
            if self.target > self.cycle["off_at_or_below"]:
                return f"{text}. Off: the room is {self.true_temp:.1f}°"
        return text

    @property
    def _plan_summary(self) -> str:
        if self.reason == REASON_VALVE_OFF:
            return "Switched off by hand"
        if self.target is None or self.reason == "starting":
            return "Starting up"
        temp = f"{self.target:g}°"
        if self.override_until is not None and self.keep_warm_hours:
            return f"Kept warm at {temp} until {_when(self.override_until)}"
        if self.override_until is not None:
            return f"Set by hand to {temp} until {_when(self.override_until)}"
        if self.parked:
            until = f" until {_when(self.next_change)}" if self.next_change is not None else ""
            return f"Heaters off{until}: nobody needs it warmer than {temp}"
        if self.reason == "unoccupied":
            return f"Not in use, kept at {temp}"
        if self.reason == "out":
            return f"{self.who + ' out' if self.who else 'Nobody home'}, so eased off to {temp}"
        if self.reason == "away":
            return f"{self.who + ' out' if self.who else 'Nobody home'} for a while, kept at {temp}"
        if self.reason == "warm outside":
            return f"Mild outside, so eased off to {temp}"
        if self.reason == REASON_FLOOR:
            return f"Kept at {temp} overnight, so the morning warm-up fits"
        if self.reason == REASON_QUIET and self.quiet_until:
            return f"Quiet hours: left at {temp} until {_when(self.quiet_until)}"
        if self.reason.startswith("pre-heating") and self.event_at:
            return f"Warming up to {temp} for {_when(self.event_at)}"
        if self.reason.startswith("coasting") and self.event_at:
            return f"Easing off to {temp}; it'll stay warm until {_when(self.event_at)}"
        if self.next_change is not None:
            return f"Keeping {temp} until {_when(self.next_change)}"
        return f"Keeping {temp}"

    @property
    def output_cap(self) -> int | None:
        """Most output while the room is in use, for a heat pump that learns its outputs."""
        return self.levels.cap if self.levels is not None else None

    @output_cap.setter
    def output_cap(self, value: int | None) -> None:
        if self.levels is not None:
            self.levels.cap = value

    @property
    def in_use(self) -> bool:
        """Wanted warm now, as opposed to warming up for later."""
        return not str(self.reason).startswith("pre-heating")

    @property
    def valve_correction(self) -> float:
        """How much lower to set a valve that stays open well above its setpoint."""
        if self.shut_gap is None:
            return 0.0
        extra = self.shut_gap - NORMAL_SHUT_GAP
        return min(MAX_VALVE_CORRECTION, extra) if extra >= MIN_VALVE_CORRECTION else 0.0

    def quiet_window(
        self, now: datetime, lead: timedelta = timedelta()
    ) -> tuple[datetime, datetime] | None:
        """The quiet hours `now` is in, or within `lead` of. Nothing is sent during them."""
        return window(now, *self.quiet, lead) if self.quiet else None

    @property
    def held(self) -> bool:
        """Overridden by hand, or its valve switched off by hand."""
        return self.override_until is not None or self.reason == REASON_VALVE_OFF

    @property
    def trial_summary(self) -> str | None:
        if self.trial is None:
            return None
        return (
            f"Trying {TRIAL_STEP:g}° less from {self.trial['period']}: "
            f"{len(self.trial['days'])} of {TRIAL_DAYS} days without complaint"
        )

    def comfort_as_dict(self) -> dict[str, Any]:
        return {
            "offsets": self.comfort, "extra_lead": self.extra_lead, "log": self.feedback_log,
            "night_floor": self.night_floor,
            "trial": self.trial, "floors": self.floors, "tried": self.tried,
            "calm_since": self.calm_since, "time_shift": self.time_shift, "timing": self.timing,
            "auto_log": self.auto_log, "cycle_rate": self.cycle_rate,
            "cycle_coast": self.cycle_coast, "warm_up_started": self.warm_up_started,
            "coast_seen": self.coast_seen,
            "ramp_ahead": self.ramp_ahead, "parked": self.parked, "one_off_checked": True,
            "warm_rate": self.warm_rate, "lead_err": self.lead_err, "extra_for": self.extra_for,
            "heater_peak": self.heater_peak,
            "stale_checked": True,
            "lift_checked": True,
            "levels": self.levels.as_dict() if self.levels else None,
            "hold": (
                {"until": self.override_until.isoformat(), "target": self.target, "keep_warm": self.keep_warm_hours}
                if self.override_until is not None and self.target is not None else None
            ),
        }

    def _forget_one_offs(self) -> None:
        """Once, on upgrading: undo turn-ups learnt from a single afternoon in a room
        normally left at its minimum, as they would not be learnt now."""
        now = dt_util.now()
        for item in self.feedback_log:
            if (
                item.get("feeling") != "too_cold" or item.get("one_off")
                or not str(item.get("action", "")).startswith("turned up by hand")
                or item.get("target") is None or float(item["target"]) > self.setback
            ):
                continue
            when = dt_util.parse_datetime(item.get("time") or "")
            if when is None or now - when > ONE_OFF_REPEAT:
                continue
            others = [
                other for other in self.feedback_log
                if other is not item and other.get("feeling") == "too_cold"
                and other.get("period") == item.get("period")
                and (parsed := dt_util.parse_datetime(other.get("time") or "")) is not None
                and dt_util.as_local(parsed).date() != dt_util.as_local(when).date()
                and abs(parsed - when) <= ONE_OFF_REPEAT
            ]
            found = re.search(r"target by ([+-]?[\d.]+)C", item["action"])
            if others or found is None:
                continue
            period = item.get("period")
            offset = self.comfort.get(period, 0.0) - float(found.group(1))
            if abs(offset) < 0.01:
                self.comfort.pop(period, None)
            else:
                self.comfort[period] = offset
            item["one_off"] = True
            item["action"] += " (since taken as a one-off: undone)"

    def load_comfort(self, data: dict[str, Any]) -> None:
        self.comfort = {k: float(v) for k, v in data.get("offsets", {}).items()}
        self.extra_lead = float(data.get("extra_lead", 0.0))
        self.night_floor = _float(data.get("night_floor"))
        self.feedback_log = list(data.get("log", []))
        self.parked = bool(data.get("parked"))
        if not data.get("one_off_checked"):
            self._forget_one_offs()
        if not data.get("stale_checked") and any(
            FLAT_NOTE in str(item.get("text")) for item in data.get("auto_log", [])
        ):
            # Once, on upgrading: warm-ups judged on readings hours old moved this room's
            # start time; begin again from what the room's model alone says.
            self.extra_lead = 0.0
        self.lift_checked = bool(data.get("lift_checked"))
        self.trial = data.get("trial")
        self.floors = dict(data.get("floors", {}))
        self.tried = dict(data.get("tried", {}))
        self.calm_since = data.get("calm_since")
        self.time_shift = {k: int(v) for k, v in data.get("time_shift", {}).items()}
        self.timing = list(data.get("timing", []))
        self.auto_log = list(data.get("auto_log", []))
        self.cycle_rate = data.get("cycle_rate")
        self.cycle_coast = data.get("cycle_coast")
        self.coast_seen = [float(v) for v in data.get("coast_seen") or []][-COAST_SAMPLES:]
        if not self.coast_seen and self.cycle_coast is not None:
            self.coast_seen = [min(COAST_CAP, float(self.cycle_coast))]
            self.cycle_coast = self.coast_seen[0]
        self.warm_up_started = data.get("warm_up_started")
        self.ramp_ahead = float(data.get("ramp_ahead", RAMP_AHEAD))
        self.warm_rate = data.get("warm_rate")
        self.heater_peak = data.get("heater_peak")
        self.lead_err = {k: float(v) for k, v in (data.get("lead_err") or {}).items()}
        self.extra_for = data.get("extra_for")
        if self.levels is not None:
            self.levels.load(data.get("levels"))
        self.seen = lesson_state(self)
        # A temperature set by hand outlives a restart.
        hold = data.get("hold") or {}
        until = dt_util.parse_datetime(hold.get("until") or "")
        if until is not None and until > dt_util.now() and hold.get("target") is not None:
            self.override_until = until
            self.target = self.setpoint = float(hold["target"])
            self.reason = "manual override"
            if hold.get("keep_warm"):
                self.keep_warm_hours = int(hold["keep_warm"])
                self.reason = REASON_KEEP_WARM
        # Forget what was learnt about parts of the day the schedule no longer has.
        known = scheduled_temps(self.schedule)
        self.comfort = {k: v for k, v in self.comfort.items() if k in known}
        self.floors = {k: v for k, v in self.floors.items() if k in known}
        self.tried = {k: v for k, v in self.tried.items() if k in known}
        self.time_shift = {k: v for k, v in self.time_shift.items() if k in known and v}
        self.timing = [e for e in self.timing if e.get("key") in known]
        if self.trial is not None and self.trial.get("period") not in known:
            self.trial = None


class HeatingController:
    def __init__(self, hass: HomeAssistant, conf: dict) -> None:
        self.hass = hass
        self.weather: str = conf["weather"]
        self.zones: dict[str, str] = conf["zones"]
        self.warm_cutoff: float = conf["warm_cutoff"]
        self.max_preheat: float = conf["max_preheat_hours"]
        self.history_days: int = conf["history_days"]
        self.people: list[str] = conf["people"]
        self.energy_price: float | None = conf.get("energy_price")
        self.guests = False
        self.out_since: datetime | None = None
        self.rooms = {
            slug: Room(slug, room, conf["setback"]) for slug, room in conf["rooms"].items()
        }
        self.enabled = True
        self.outdoor: float | None = None
        self.forecast: list[tuple[float, float]] = []
        self.sky: tuple[float, float] = (0.5, 0.0)
        self.forecast_sky: list[tuple[float, float, float]] = []
        self.warm = False
        self._zone_on: dict[str, bool] = {zone: False for zone in self.zones}
        self._store: Store = Store(hass, 1, f"{DOMAIN}.models")
        self._lock = asyncio.Lock()
        self._ticking = False
        self._written: dict[str, float] = {}
        self._unchecked = set(self.rooms)
        self.score_date: str | None = None
        self.cold_yesterday: float | None = None
        self._last_scored: datetime | None = None
        self.nights: Any = None   # the morning question about last night, if set up

    # ---- lifecycle -------------------------------------------------------

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self._written: dict[str, float] = data.get("written", {})
        for slug, gap in data.get("valve_gaps", {}).items():
            if slug in self.rooms and gap is not None:
                self.rooms[slug].shut_gap = float(gap)
        score = data.get("score", {})
        self.score_date = score.get("date")
        self.cold_yesterday = score.get("yesterday")
        for slug, hours in score.get("cold", {}).items():
            if slug in self.rooms:
                self.rooms[slug].cold_hours = float(hours)
        for slug, kwh in score.get("energy", {}).items():
            if slug in self.rooms:
                self.rooms[slug].energy = float(kwh)
        for slug, kwh in score.get("energy_yesterday", {}).items():
            if slug in self.rooms and kwh is not None:
                self.rooms[slug].energy_yesterday = float(kwh)
        for slug, saved in data.get("comfort", {}).items():
            if slug in self.rooms:
                self.rooms[slug].load_comfort(saved)
        for slug, saved in data.get("rooms", {}).items():
            if slug in self.rooms:
                room = self.rooms[slug]
                if room.sensor and not saved.get("anchored"):
                    # Once, on upgrading: this room's model only ever learnt from the room
                    # standing still (its sensor's frequent reports dropped every warm-up), and
                    # its warm-up lead was learnt on top of a fixed guess. Start both afresh.
                    room.extra_lead = 0.0
                    _LOGGER.info("%s: learning how the room warms afresh", room.name)
                    continue
                try:
                    self.rooms[slug].learner = RoomLearner.from_dict(saved)
                except (KeyError, TypeError, ValueError):
                    _LOGGER.warning("Discarding unreadable saved model for %s", slug)

    @callback
    def async_start(self) -> None:
        if self.hass.state is CoreState.running:
            self._async_started()
        else:
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._async_started)

    @callback
    def _async_started(self, _event: Event | None = None) -> None:
        now = dt_util.now().timestamp()
        self._seed_inputs(now)
        for room in self.rooms.values():
            state = self.hass.states.get(room.climate)
            temp = _float(state.attributes.get("current_temperature")) if state else None
            if room.sensor:
                sensed = self.hass.states.get(room.sensor)
                temp = _float(sensed.state) if sensed is not None else None
                if temp is not None:
                    room.true_temp, room.true_temp_at = temp, dt_util.now()
                    room.learner.observe(now, temp)
            elif temp is not None and not room.cycle:
                room.learner.observe(now, temp)

        climates = {room.climate: room for room in self.rooms.values()}
        valves = {room.valve: room for room in self.rooms.values() if room.valve}
        heaters = {
            entity: room
            for room in self.rooms.values() if room.zone is None
            for entity in (room.climate, room.boost) if entity
        }
        zones = {entity: zone for zone, entity in self.zones.items()}
        track = partial(async_track_state_change_event, self.hass)
        track(list(climates), callback(lambda e: self._on_climate(climates[e.data["entity_id"]], e)))
        sensors = {room.sensor: room for room in self.rooms.values() if room.sensor}
        gains = {room.gains_power: room for room in self.rooms.values() if room.gains_power}
        drawn = {
            room.heater_power: room for room in self.rooms.values()
            if room.heater_power and room.heater_power != room.gains_power
        }
        if drawn:
            track(list(drawn), callback(lambda e: self._on_drawn(drawn[e.data["entity_id"]], e)))
        if gains:
            track(list(gains), callback(lambda e: self._on_gains(gains[e.data["entity_id"]], e)))
            for entity, room in gains.items():
                self._set_gains(room, self.hass.states.get(entity), now)
        if sensors:
            track(list(sensors), callback(lambda e: self._on_sensor(sensors[e.data["entity_id"]], e)))
        track(list(valves), callback(lambda e: self._on_valve(valves[e.data["entity_id"]], e)))
        track(list(heaters), callback(lambda e: self._on_heater(heaters[e.data["entity_id"]], e)))
        track(list(zones), callback(lambda e: self._on_zone(zones[e.data["entity_id"]], e)))
        track([self.weather], self._on_weather)
        people = set(self.people) | {p for room in self.rooms.values() for p in room.people}
        if people:
            track(list(people), self._on_person)

        async_track_time_interval(self.hass, self._async_tick, TICK)
        async_track_time_interval(self.hass, self._async_refresh_forecast, FORECAST_REFRESH)
        async_track_time_interval(self.hass, self._async_save, SAVE_INTERVAL)
        async_track_time_interval(self.hass, self._async_learn_valves, VALVE_LEARN_INTERVAL)
        self.hass.async_create_background_task(self._async_learn_valves(), f"{DOMAIN} valve learning")
        self.hass.async_create_task(self._async_refresh_forecast())
        async_call_later(self.hass, FIRST_TICK_DELAY_S, self._async_first_tick)

        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        untrained = [
            r for r in self.rooms.values()
            if r.zone is not None and all(m.samples == 0 for m in r.learner.models)
        ]
        if untrained:
            self.hass.async_create_background_task(
                self._async_bootstrap(untrained), f"{DOMAIN} history bootstrap"
            )

    async def _async_first_tick(self, _now: datetime) -> None:
        self._ticking = True
        await self.async_tick()

    def _adopt_change_made_while_stopped(self, room: Room, state: State, now: datetime) -> bool:
        """On the first write after startup, treat a valve that differs from what we last set
        (or, the very first time, from what we would set) as changed by hand."""
        self._unchecked.discard(room.slug)
        current = _float(state.attributes.get(ATTR_TEMPERATURE))
        expected = self._written.get(room.slug, room.setpoint)
        if state.state != HVACMode.HEAT or current is None or abs(current - expected) < 0.25:
            return False
        room.override_until = room.next_change or now + OVERRIDE_FALLBACK
        room.target = current
        room.reason = "manual override"
        room.keep_warm_hours = None
        _LOGGER.info(
            "%s is at %.1f, not %.1f as last set; holding until %s",
            room.name, current, expected, room.override_until.strftime("%a %H:%M"),
        )
        return True

    def _seed_inputs(self, now: float) -> None:
        weather = self.hass.states.get(self.weather)
        self.outdoor = _float(weather.attributes.get(ATTR_TEMPERATURE)) if weather else None
        if weather is not None:
            self.sky = weather_sky(weather.state, weather.attributes)
        for zone, entity in self.zones.items():
            state = self.hass.states.get(entity)
            self._zone_on[zone] = state is not None and state.state == STATE_ON
        for room in self.rooms.values():
            state = self.hass.states.get(room.valve) if room.valve else None
            room.valve_open = (_float(state.state) or 0.0) / 100 if state else 0.0
            if self.outdoor is not None:
                room.learner.set_outdoor(now, self.outdoor)
            room.learner.set_valve(now, self._effective_valve(room))
        self._set_sky(now)

    def _set_sky(self, now: float) -> None:
        clear, wind = self.sky
        sun = sun_height(self.hass.config.latitude, self.hass.config.longitude, now) * clear
        for room in self.rooms.values():
            room.learner.set_sky(now, sun, wind)

    # ---- inputs ----------------------------------------------------------

    def _effective_valve(self, room: Room) -> float:
        """How hard the room is being heated, from 0 to 1."""
        if room.zone is None:
            share = self._heater_output(room)[0]
            measured = self._measured_heater(room) if share > 0 else None
            return share if measured is None else measured
        return room.valve_open if self._zone_on.get(room.zone) else 0.0

    def _heater_watts(self, room: Room) -> float | None:
        """What the heater alone is drawing, from its own power sensor."""
        if not room.heater_power:
            return None
        watts = self._watts(self.hass.states.get(room.heater_power))
        if watts is None:
            return None
        if room.heater_power == room.gains_power:
            watts -= room.background_w
        return max(0.0, watts)

    def _meter(self, room: Room, ts: float) -> None:
        """Add up the energy the heater uses during a spell of heat."""
        spell = room.spell
        if spell is None or "began" not in spell:
            return
        watts = self._heater_watts(room)
        last = spell.get("t")
        if last is not None and ts > last:
            spell["wh"] = spell.get("wh", 0.0) + spell.get("w", 0.0) * (ts - last) / 3600
        if watts is not None:
            spell["t"], spell["w"] = ts, watts

    def _measured_heater(self, room: Room) -> float | None:
        """The heater's draw as a share of the most it has been seen to draw."""
        watts = self._heater_watts(room)
        if watts is None:
            return None
        if room.heater_peak is None or watts > room.heater_peak:
            room.heater_peak = watts
        return min(1.0, watts / room.heater_peak) if room.heater_peak > 0 else None

    @staticmethod
    def _watts(state: State | None) -> float | None:
        if state is None or state.state in BAD_STATES:
            return None
        watts = _float(state.state)
        if watts is not None and str(state.attributes.get("unit_of_measurement", "W")).lower() == "kw":
            watts *= 1000
        return watts

    def _heater_output(self, room: Room) -> tuple[float, float]:
        """For a room of self-regulating heaters: share of full output, and estimated watts."""

        def share(entity: str | None) -> float:
            state = self.hass.states.get(entity) if entity else None
            if state is None:
                return 0.0
            return calling(
                state.state == HVACMode.HEAT,
                _float(state.attributes.get("current_temperature")),
                _float(state.attributes.get(ATTR_TEMPERATURE)),
            )

        main, boost = share(room.climate), share(room.boost)
        main_w = room.power or DEFAULT_HEATER_W
        boost_w = (room.boost_power or main_w) if room.boost else 0.0
        watts = main * (room.power or 0.0) + boost * (room.boost_power or 0.0)
        return (main * main_w + boost * boost_w) / (main_w + boost_w), watts

    def heater_watts(self, room: Room) -> float:
        return self._heater_output(room)[1]

    @callback
    def _on_heater(self, room: Room, event: Event) -> None:
        new: State | None = event.data["new_state"]
        if new is not None:
            room.learner.set_valve(new.last_updated.timestamp(), self._effective_valve(room))

    @callback
    def _on_valve(self, room: Room, event: Event) -> None:
        new: State | None = event.data["new_state"]
        value = _float(new.state) if new else None
        if value is None:
            return
        room.valve_open = max(0.0, min(1.0, value / 100))
        room.learner.set_valve(new.last_updated.timestamp(), self._effective_valve(room))

    @callback
    def _on_zone(self, zone: str, event: Event) -> None:
        new: State | None = event.data["new_state"]
        if new is None or new.state in BAD_STATES:
            return
        self._zone_on[zone] = new.state == STATE_ON
        now = new.last_updated.timestamp()
        for room in self.rooms.values():
            if room.zone == zone:
                room.learner.set_valve(now, self._effective_valve(room))

    @callback
    def _on_weather(self, event: Event) -> None:
        new: State | None = event.data["new_state"]
        value = _float(new.attributes.get(ATTR_TEMPERATURE)) if new else None
        if value is None:
            return
        self.outdoor = value
        self.sky = weather_sky(new.state, new.attributes)
        for room in self.rooms.values():
            room.learner.set_outdoor(new.last_updated.timestamp(), value)
        self._set_sky(new.last_updated.timestamp())

    @callback
    def _on_person(self, event: Event) -> None:
        """Someone came or went: re-plan straight away rather than at the next tick."""
        old: State | None = event.data["old_state"]
        new: State | None = event.data["new_state"]
        if self._ticking and (old is None or new is None or old.state != new.state):
            self.hass.async_create_task(self.async_tick())

    def _out_since(
        self, people: list[str], previous: datetime | None, now: datetime
    ) -> datetime | None:
        """Since when all of these people have been out. Unknown counts as home."""
        states = [self.hass.states.get(person) for person in people]
        everyone_out = bool(states) and all(
            state is not None and state.state not in BAD_STATES and state.state != STATE_HOME
            for state in states
        )
        if not everyone_out:
            return None
        return previous or min(now, max(state.last_changed for state in states))

    def _update_presence(self, now: datetime) -> None:
        self.out_since = self._out_since(self.people, self.out_since, now)
        for room in self.rooms.values():
            if room.people:
                room.out_since = self._out_since(room.people, room.out_since, now)
                names = [s.name for p in room.people if (s := self.hass.states.get(p)) is not None]
                room.who = " and ".join(names)

    def _room_out(self, room: Room, now: datetime, quiet: bool) -> tuple[timedelta | None, timedelta]:
        """How long the people a room follows have been out, and how long counts as away.

        A room with its own people ignores everyone else. Going into quiet hours, only a
        long absence counts: a brief one must not leave the room cold all night.
        """
        since, long_away = (room.out_since, ROOM_AWAY) if room.people else (self.out_since, LONG_AWAY)
        if self.guests or since is None or now - since < AWAY_DELAY:
            return None, long_away
        out = now - since
        return (None if quiet and out < long_away else out), long_away

    def _set_gains(self, room: Room, state: State | None, now: float) -> None:
        """The room's other electrical load, in kW. A reading taken while the room's own
        heater runs is skipped, as it may include the heater itself."""
        if self._heater_output(room)[0] > 0:
            return
        watts = self._watts(state)
        if watts is None:
            return
        room.background_w = max(0.0, watts)
        room.learner.set_equip(now, room.background_w / 1000)

    @callback
    def _on_gains(self, room: Room, event: Event) -> None:
        new: State | None = event.data["new_state"]
        if new is not None:
            self._set_gains(room, new, new.last_updated.timestamp())
            if room.heater_power == room.gains_power:
                self._meter(room, new.last_updated.timestamp())
                room.learner.set_valve(new.last_updated.timestamp(), self._effective_valve(room))

    @callback
    def _on_drawn(self, room: Room, event: Event) -> None:
        new: State | None = event.data["new_state"]
        if new is not None:
            self._meter(room, new.last_updated.timestamp())
            room.learner.set_valve(new.last_updated.timestamp(), self._effective_valve(room))

    @callback
    def _on_sensor(self, room: Room, event: Event) -> None:
        """A room thermometer of its own: the temperature the room is really at."""
        new: State | None = event.data["new_state"]
        if new is None or new.state in BAD_STATES:
            return
        temp = _float(new.state)
        if temp is None:
            return
        room.true_temp, room.true_temp_at = temp, dt_util.now()
        room.learner.observe(new.last_updated.timestamp(), temp)
        self._store.async_delay_save(self._data, SAVE_DELAY_S)
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        if room.cycle and self._ticking and self.enabled and room.target is not None:
            # React to the room as it changes rather than at the next tick.
            self.hass.async_create_task(self._async_cycle_now(room))

    async def _async_cycle_now(self, room: Room) -> None:
        if room.cycle_lock.locked():
            return
        async with room.cycle_lock:
            await self._async_cycle(room, dt_util.now())
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def _sensor_reading(self, room: Room, now: datetime) -> float | None:
        """The room thermometer's reading, if it has one that is still reporting."""
        if room.sensor is None:
            return None
        state = self.hass.states.get(room.sensor)
        if state is None or state.state in BAD_STATES:
            return None
        value = _float(state.state)
        seen = getattr(state, "last_reported", None) or state.last_updated
        if value is None or now - seen > SENSOR_STALE:
            return None
        return value

    @callback
    def _on_climate(self, room: Room, event: Event) -> None:
        new: State | None = event.data["new_state"]
        old: State | None = event.data["old_state"]
        if room.cycle and new is not None and new.state == STATE_UNAVAILABLE:
            room.cycle_lost = dt_util.now()
        if new is None or new.state in BAD_STATES:
            return
        temp = _float(new.attributes.get("current_temperature"))
        old_temp = _float(old.attributes.get("current_temperature")) if old else None
        if room.cycle:
            return
        if temp is not None and temp != old_temp and not room.sensor:
            room.learner.observe(new.last_updated.timestamp(), temp)
            self._store.async_delay_save(self._data, SAVE_DELAY_S)
            async_dispatcher_send(self.hass, SIGNAL_UPDATE)

        if old is None or old.state in BAD_STATES:
            return
        if room.parked and new.state == HVACMode.OFF:
            return   # a setting on a heater we switched off means nothing
        target = _float(new.attributes.get(ATTR_TEMPERATURE))
        if target is None or target == _float(old.attributes.get(ATTR_TEMPERATURE)):
            return
        now = dt_util.now()
        room.recent_writes = [w for w in room.recent_writes if now - w[1] < OWN_WRITE_WINDOW]
        if any(abs(value - target) < 0.25 for value, _ in room.recent_writes):
            return
        if room.target is not None and abs(target - room.target) < 0.25:
            return
        upcoming = [at for at, _ in self.timeline(room, now) if at > now]
        room.override_until = upcoming[0] if upcoming else now + OVERRIDE_FALLBACK
        self._hand_change(room, now, target, room.target)
        room.target = target
        room.reason = "manual override"
        room.keep_warm_hours = None
        self._store.async_delay_save(self._data, SAVE_DELAY_S)
        _LOGGER.info(
            "%s set to %.1f outside the controller; holding until %s",
            room.name, target, room.override_until.strftime("%a %H:%M"),
        )
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    async def _async_refresh_forecast(self, _now: datetime | None = None) -> None:
        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": self.weather, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not fetch forecast from %s: %s", self.weather, err)
            return
        points = []
        skies = []
        current = self.hass.states.get(self.weather)
        unit = current.attributes.get("wind_speed_unit", "km/h") if current else "km/h"
        for item in (response or {}).get(self.weather, {}).get("forecast", []):
            when = dt_util.parse_datetime(str(item.get("datetime", "")))
            temp = _float(item.get("temperature"))
            if when is not None and temp is not None:
                points.append((when.timestamp(), temp))
                clear, wind = weather_sky(item.get("condition"), {**item, "wind_speed_unit": unit})
                skies.append((when.timestamp(), clear, wind))
        self.forecast = sorted(points)
        self.forecast_sky = sorted(skies)

    # ---- decisions -------------------------------------------------------

    def _outdoor_fn(self, now: datetime):
        start = now.timestamp()
        current = self.outdoor if self.outdoor is not None else DEFAULT_OUTDOOR
        points = self.forecast

        def outdoor_at(hours: float) -> float:
            t = start + hours * 3600
            if not points or t <= points[0][0]:
                return current
            for (t0, v0), (t1, v1) in zip(points, points[1:]):
                if t0 <= t <= t1:
                    return v0 + (v1 - v0) * (t - t0) / (t1 - t0)
            return points[-1][1]

        return outdoor_at

    def _sky_fn(self, now: datetime):
        """(sun, wind) at a number of hours from now, from the forecast."""
        start = now.timestamp()
        current = self.sky
        points = self.forecast_sky
        lat, lon = self.hass.config.latitude, self.hass.config.longitude

        def sky_at(hours: float) -> tuple[float, float]:
            t = start + hours * 3600
            clear, wind = current
            for t0, c0, w0 in points:
                if t0 > t:
                    break
                clear, wind = c0, w0
            return sun_height(lat, lon, t) * clear, wind

        return (lambda h: sky_at(h)[0]), (lambda h: sky_at(h)[1])

    def _update_warm(self, now: datetime) -> None:
        outdoor_at = self._outdoor_fn(now)
        mean = sum(outdoor_at(h) for h in range(WARM_WINDOW_H + 1)) / (WARM_WINDOW_H + 1)
        threshold = self.warm_cutoff - WARM_HYSTERESIS if self.warm else self.warm_cutoff
        self.warm = mean > threshold

    def _points(self, room: Room, day) -> list[tuple[datetime, float, str]]:
        """A day's schedule, with any step the room has learnt to move."""
        return [
            (at + timedelta(minutes=room.time_shift.get(key, 0)), temp, key)
            for at, temp, key in points_for_day(self.hass, day, room.schedule)
        ]

    def timeline(self, room: Room, now: datetime) -> list[tuple[datetime, float]]:
        today = now.date()
        points: list[tuple[datetime, float]] = []
        for offset in (-1, 0, 1, 2):
            for at, temp, key in self._points(room, today + timedelta(days=offset)):
                points.append((at, temp + room.comfort.get(key, 0.0)))
        return sorted(points)

    def _period_at(self, room: Room, when: datetime) -> str | None:
        points: list[tuple[datetime, float, str]] = []
        for offset in (-1, 0):
            points += self._points(room, when.date() + timedelta(days=offset))
        past = [key for at, _, key in sorted(points) if at <= when]
        return past[-1] if past else None

    def _scheduled_at(self, room: Room, when: datetime) -> float | None:
        """The scheduled temperature at a moment, with what feedback has already changed."""
        points: list[tuple[datetime, float, str]] = []
        for offset in (-1, 0):
            points += self._points(room, when.date() + timedelta(days=offset))
        past = [(temp, key) for at, temp, key in sorted(points) if at <= when]
        return past[-1][0] + room.comfort.get(past[-1][1], 0.0) if past else None

    def _model_leads(self, room: Room) -> bool:
        model, rate = room.lead_err.get("model"), room.lead_err.get("rate")
        return model is not None and (rate is None or model < rate)

    def _lead_guesses(self, room: Room, now: datetime, temp: float | None) -> dict[str, float]:
        """How long the room's model and its warm-up speed each say this warm-up will take."""
        if not room.cycle or temp is None or room.target is None:
            return {}
        goal = room.target - WARM_REACHED
        guesses: dict[str, float] = {}
        if room.warm_rate:
            guesses["rate"] = max(0.0, goal - temp) / room.warm_rate
        if room.learner.model.trained:
            sun_at, wind_at = self._sky_fn(now)
            need = room.learner.hours_to_reach(goal, self._outdoor_fn(now), 6.0, sun_at, wind_at)
            guesses["model"] = 6.0 if need is None else need
        return guesses

    def _lift_awake(self, room: Room, felt: float, when: datetime, pressed: str) -> list[str]:
        """Someone found `felt` too cold: no waking part of the day should aim below it.

        Every schedule entry warmer than the room's overnight level whose learnt target is
        at or below the temperature just called too cold is raised to above it. Newer word
        from whoever is in the room outweighs an older turn-down at another time of day.
        """
        points = self._points(room, when.date())
        if not points:
            return []
        night = min(temp for _, temp, _ in points)
        lifted: list[str] = []
        for _, base, key in points:
            if key == pressed or base <= night or key in lifted:
                continue
            offset = room.comfort.get(key, 0.0)
            if base + offset > felt:
                continue
            wanted = min(COMFORT_LIMIT, math.ceil((felt + COMFORT_STEP - base) * 2) / 2)
            if wanted <= offset:
                continue
            room.comfort[key] = wanted
            if room.trial is not None and room.trial["period"] == key:
                self._end_trial(room, dt_util.now(), failed=True, revert=False)
            lifted.append(key)
        return lifted

    def _replay_lift(self, room: Room, now: datetime) -> None:
        """Once, on upgrading: apply the latest recent 'too cold' to the rest of the day."""
        room.lift_checked = True
        for item in reversed(room.feedback_log):
            when = dt_util.parse_datetime(item.get("time") or "")
            if when is None or now - when > FEEDBACK_MAX_AGE:
                break
            if item.get("feeling") != "too_cold" or item.get("night") or item.get("one_off"):
                continue
            if item.get("temperature") is None or item.get("period") is None:
                continue
            lifted = self._lift_awake(room, float(item["temperature"]), when, item["period"])
            if lifted:
                text = (
                    f"{float(item['temperature']):.1f}° was called too cold, so "
                    f"{', '.join(lifted)} now aims above it too"
                )
                room.auto_log = (room.auto_log + [
                    {"time": now.isoformat(timespec="minutes"), "text": text}
                ])[-AUTO_LOG_SIZE:]
                _LOGGER.info("%s: %s", room.name, text)
            return

    def _warmer_period_before(self, room: Room, when: datetime) -> str | None:
        """The most recent earlier schedule entry that was warmer than the one in force at `when`."""
        points: list[tuple[datetime, float, str]] = []
        for offset in (-1, 0):
            for at, temp, key in self._points(room, when.date() + timedelta(days=offset)):
                points.append((at, temp + room.comfort.get(key, 0.0), key))
        past = [p for p in sorted(points) if p[0] <= when]
        if len(past) < 2:
            return None
        current = past[-1][1]
        for _, temp, key in reversed(past[:-1]):
            if temp > current:
                return key
        return None

    def _decide(self, room: Room, now: datetime) -> None:
        points = self.timeline(room, now)
        # Nothing can be sent in quiet hours, so shortly before them the room is set for
        # the schedule as it stands when they begin, and left there until they end.
        quiet = room.quiet_window(now, QUIET_PREP)
        room.quiet_until = quiet[1] if quiet else None
        at = quiet[0] if quiet else now
        past = [p for p in points if p[0] <= at]
        upcoming = [p for p in points if p[0] > now]
        base = past[-1][1] if past else room.setback
        room.next_change, room.next_target = upcoming[0] if upcoming else (None, None)
        room.lead_hours = None
        room.lead_by_rate = False
        room.lead_source = None

        if room.override_until is not None:
            if now < room.override_until:
                room.wanted = room.setpoint = room.target
                room.easing = False
                return
            room.override_until = None
            room.keep_warm_hours = None

        out, long_away = self._room_out(room, now, quiet is not None)
        if not room.occupied:
            target, reason = room.setback, "unoccupied"
        elif out is not None and out >= long_away:
            target, reason = min(base, room.setback), "away"
        elif out is not None:
            # Out while warming up for the next step: ease off from that step, as being
            # out after it would, rather than letting the room fall back to the night.
            planned, why = self._plan(room, now, base, upcoming)
            if why.startswith("pre-heating") and out < SHORT_OUT:
                target, reason = planned, why
            else:
                aim = max(base, planned) if why.startswith("pre-heating") else base
                target, reason = max(min(base, room.setback), aim - AWAY_DROP), "out"
        elif self.warm:
            target, reason = min(base, room.setback), "warm outside"
        elif quiet:
            target, reason = base, REASON_QUIET
        else:
            target, reason = self._plan(room, now, base, upcoming)
            floor = self._floor_now(room, now, base, upcoming)
            if reason == "schedule" and floor is not None and floor > target:
                target, reason = floor, REASON_FLOOR

        room.target = _round_target(target)
        room.reason = reason
        # What the room is meant to be at right now, ignoring early warm-up or easing off.
        room.wanted = min(base, room.target) if reason.startswith("pre-heating") else (
            base if reason.startswith("coasting") else room.target
        )

    def _reads_high_now(self, room: Room) -> float:
        """How far above the room this valve's own thermometer reads, if set for now."""
        conf = room.reads_high
        if not conf:
            return 0.0
        local = dt_util.as_local(dt_util.now())
        if conf.get("until") is not None and local.date() > conf["until"]:
            return 0.0
        start, end = conf.get("from"), conf.get("to")
        if start is not None and end is not None:
            now_t = local.time()
            inside = start <= now_t < end if start <= end else (now_t >= start or now_t < end)
            if not inside:
                return 0.0
        return float(conf["by"])

    def _update_setpoint(self, room: Room, state: State) -> None:
        """What to send the valve: the target, or lower for a valve that won't shut by itself."""
        room.setpoint = room.target
        step = _float(state.attributes.get("target_temp_step"))
        if room.target is not None:
            room.setpoint = round_to_step(room.target, step)
        temp = _float(state.attributes.get("current_temperature"))
        high = self._reads_high_now(room)
        if (
            room.bedroom and room.zone is not None and room.target is not None
            and str(room.reason).startswith("pre-heating")
        ):
            now_temp = room.learner.estimate if room.learner.estimate is not None else temp
            if now_temp is not None:
                now_temp -= high
                floor = room.wanted if room.wanted is not None else now_temp
                gentle = min(room.target, max(floor, now_temp + room.ramp_ahead))
                room.setpoint = round_to_step(gentle, _float(state.attributes.get("target_temp_step")))
        if high and room.setpoint is not None:
            # The valve judges by its own reading, so ask it for that much more.
            room.setpoint = round_to_step(room.setpoint + high, step)
            room.easing = False
            return
        correction = room.valve_correction
        if room.target is None or not correction or temp is None:
            room.easing = False
            return
        if temp >= room.target:
            room.easing = True
        elif temp < room.target - EASING_EXIT:
            room.easing = False
        if room.easing:
            room.setpoint = _round_target(room.target - correction)

    # ---- trying less heat ------------------------------------------------

    def _trials(self, room: Room, now: datetime) -> None:
        """Slowly find the lowest comfortable temperatures.

        After a week with no complaint or hand change, one part of the room's day is set
        half a degree lower. Seven days in use without a complaint keeps it. A "too cold"
        or a hand turn-up puts it back and leaves that part of the day alone for a month.
        """
        if room.trial is not None:
            today = now.date().isoformat()
            if (
                room.occupied and room.override_until is None
                and room.reason not in IDLE_REASONS and room.reason != REASON_VALVE_OFF
                and today not in room.trial["days"]
                and self._period_at(room, now) == room.trial["period"]
            ):
                room.trial["days"].append(today)
            if len(room.trial["days"]) >= TRIAL_DAYS:
                self._end_trial(room, now, failed=False, revert=False)
            return
        if not room.occupied:
            return
        if room.calm_since is None:
            room.calm_since = now.isoformat()
            return
        if now - datetime.fromisoformat(room.calm_since) < TRIAL_CALM:
            return
        options = []
        for key, temp in scheduled_temps(room.schedule).items():
            offset = room.comfort.get(key, 0.0)
            floor = room.floors.get(key)
            if (
                temp + offset - TRIAL_STEP <= room.setback
                or offset - TRIAL_STEP < -TRIAL_LIMIT
                or (floor is not None and now < datetime.fromisoformat(floor))
            ):
                continue
            options.append((room.tried.get(key, ""), -(temp + offset), key))
        if not options:
            return
        period = min(options)[2]
        room.comfort[period] = room.comfort.get(period, 0.0) - TRIAL_STEP
        room.trial = {"period": period, "started": now.isoformat(timespec="minutes"), "days": []}
        _LOGGER.info("%s: trying %.1f less from %s", room.name, TRIAL_STEP, period)

    def _end_trial(self, room: Room, now: datetime, failed: bool, revert: bool) -> None:
        period = room.trial["period"]
        if revert:
            room.comfort[period] = room.comfort.get(period, 0.0) + TRIAL_STEP
            if room.comfort[period] == 0.0:
                room.comfort.pop(period)
        room.tried[period] = now.isoformat(timespec="minutes")
        if failed:
            room.floors[period] = (now + FLOOR_HOLD).isoformat(timespec="minutes")
        room.trial = None
        _LOGGER.info(
            "%s: less heat from %s %s", room.name, period,
            "was too cold; left alone for a month" if failed else "went unnoticed; kept",
        )

    def _hand_change(
        self, room: Room, now: datetime, target: float, before: float | None
    ) -> None:
        """Someone changed the room by hand: a sign the temperature was not right.

        The part of the day it happened in moves toward what they chose, by up to 1.5C.
        A change of more than 3C from the plan is a different need, not a correction,
        and is not learnt. Changes while pre-heating, coasting, or when the room is
        not in use say nothing about the schedule.
        """
        room.calm_since = now.isoformat()
        if (
            before is not None and abs(target - before) >= COMFORT_STEP
            and not str(room.reason).startswith("pre-heating")
        ):
            self._note_timing(room, now, 1 if target > before else -1)
        period = self._period_at(room, now)
        if before is not None and target > before and room.trial is not None and period == room.trial["period"]:
            self._end_trial(room, now, failed=True, revert=True)
        scheduled = self._scheduled_at(room, now)
        if period is None or scheduled is None or room.reason not in HAND_LEARN_REASONS:
            return
        gap = target - scheduled
        if abs(gap) < COMFORT_STEP or abs(gap) > COMFORT_LIMIT:
            return
        feeling = "too_cold" if gap > 0 else "too_hot"
        if any(
            item["feeling"] == feeling and item.get("period") == period
            and abs(now - datetime.fromisoformat(item["time"])) < REPEAT_PRESS
            for item in room.feedback_log
        ):
            return
        base = scheduled - room.comfort.get(period, 0.0)
        if gap > 0 and base <= room.setback and not self._turned_up_before(room, period, now):
            entry = {
                "pressed": now.isoformat(timespec="seconds"),
                "reply": (
                    "Noted as a one-off: this room is normally left at its minimum now, so "
                    "it only learns from this if it happens again on another day"
                ),
                "time": now.isoformat(timespec="minutes"),
                "feeling": feeling,
                "temperature": room.learner.last_temp,
                "target": scheduled,
                "period": period,
                "one_off": True,
                "action": (
                    f"turned up by hand to {target:g}C while normally at its minimum: "
                    "a one-off, learnt only if it happens again another day"
                ),
            }
            self._add_feedback(room, entry)
            self._store.async_delay_save(self._data, SAVE_DELAY_S)
            _LOGGER.info("%s: %s", room.name, entry["action"])
            return
        step = math.copysign(min(MAX_FEEDBACK_JUMP, round(abs(gap) * 2) / 2), gap)
        offset = room.comfort.get(period, 0.0)
        new = max(-COMFORT_LIMIT, min(COMFORT_LIMIT, offset + step))
        if new == offset:
            return
        room.comfort[period] = new
        if new == 0.0:
            room.comfort.pop(period)
        change = new - offset
        word = "up" if gap > 0 else "down"
        entry = {
            "pressed": now.isoformat(timespec="seconds"),
            "reply": (
                f"Noted: you turned it {word} by hand, so this room will be {abs(change):g}° "
                f"{'warmer' if change > 0 else 'cooler'} at this time of day from now on"
            ),
            "time": now.isoformat(timespec="minutes"),
            "feeling": feeling,
            "temperature": room.learner.last_temp,
            "target": scheduled,
            "period": period,
            "action": (
                f"turned {word} by hand to {target:g}C: "
                f"{'raised' if change > 0 else 'lowered'} the {period} target by {change:+.1f}C"
            ),
        }
        self._add_feedback(room, entry)
        self._store.async_delay_save(self._data, SAVE_DELAY_S)
        _LOGGER.info("%s: %s", room.name, entry["action"])

    def _turned_up_before(self, room: Room, period: str, now: datetime) -> bool:
        """Turned up (or said too cold) at this part of the day on another recent day?"""
        today = dt_util.as_local(now).date()
        for item in room.feedback_log:
            if item.get("feeling") != "too_cold" or item.get("period") != period:
                continue
            when = dt_util.parse_datetime(item.get("time") or "")
            if when is not None and dt_util.as_local(when).date() != today and now - when <= ONE_OFF_REPEAT:
                return True
        return False

    def _score(self, now: datetime) -> None:
        """Count the hours each room in use spent more than a degree colder than wanted."""
        today = now.date().isoformat()
        if self.score_date != today:
            if self.score_date is not None:
                self.cold_yesterday = round(sum(r.cold_hours for r in self.rooms.values()), 2)
            for room in self.rooms.values():
                if self.score_date is not None:
                    room.energy_yesterday = round(room.energy, 3)
                room.cold_hours = room.energy = 0.0
            self.score_date = today
        elapsed = min(now - self._last_scored, 2 * TICK) if self._last_scored else timedelta()
        self._last_scored = now
        for room in self.rooms.values():
            temp = room.learner.last_temp
            if (
                room.occupied and room.wanted is not None and temp is not None
                and room.reason != REASON_VALVE_OFF and temp < room.wanted - COLD_MARGIN
            ):
                room.cold_hours += elapsed.total_seconds() / 3600
            if room.zone is None and room.power:
                room.energy += self._heater_output(room)[1] / 1000 * elapsed.total_seconds() / 3600

    def _floor_now(
        self, room: Room, now: datetime, base: float, upcoming: list[tuple[datetime, float]]
    ) -> float | None:
        """The learnt overnight floor, if it applies now: a room down at its setback,
        within a night of a warmer step."""
        if room.night_floor is None or room.bedroom or base > room.setback:
            return None
        nxt = next(((at, t) for at, t in upcoming if t > base), None)
        if nxt is None or nxt[0] - now > FLOOR_AHEAD:
            return None
        return min(room.night_floor, nxt[1] - FLOOR_BELOW_TARGET)

    def _learn_floor(self, room: Room, now: datetime, watch: dict[str, Any]) -> None:
        """Keep a room switched off overnight warm enough that its warm-up fits."""
        start = watch.get("from")
        if room.bedroom or watch.get("interrupted") or start is None:
            return
        if watch.get("base") is None or watch["base"] > room.setback:
            return
        reached = watch["reached"]
        needed = ((reached or watch["at"]) - watch["started"]).total_seconds() / 3600
        ceiling = watch["target"] - FLOOR_BELOW_TARGET
        before = room.night_floor
        if needed > self.max_preheat + 0.25:
            low = before if before is not None else max(room.setback, math.floor(start * 2) / 2)
            room.night_floor = min(ceiling, low + FLOOR_UP)
        elif reached is not None and before is not None and needed < self.max_preheat - FLOOR_SPARE_H:
            room.night_floor = before - FLOOR_DOWN
            if room.night_floor <= room.setback:
                room.night_floor = None
        if room.night_floor == before:
            return
        took = f"{int(needed)} h {round(needed % 1 * 60)} min"
        if room.night_floor is None:
            text = f"warming up took only {took}, so it is no longer kept warm overnight"
        else:
            text = f"warming up took {took}, so it is now kept at {room.night_floor:g}° overnight"
        self._auto_note(room, now, text)

    def _plan(
        self, room: Room, now: datetime, base: float, upcoming: list[tuple[datetime, float]]
    ) -> tuple[float, str]:
        learner = room.learner
        outdoor_at = self._outdoor_fn(now)
        sun_at, wind_at = self._sky_fn(now)
        horizon = now + timedelta(hours=max(MIN_LEAD_H, self.max_preheat + room.extra_lead))
        target, reason = base, "schedule"
        room.event_at = None

        for at, temp in upcoming:
            if at > horizon or temp < base:
                break
            if temp <= target:
                continue
            if learner.reliable and not (room.cycle and room.warm_rate and not self._model_leads(room)):
                need = learner.hours_to_reach(temp, outdoor_at, self.max_preheat, sun_at, wind_at)
                lead = self.max_preheat if need is None else min(
                    self.max_preheat, need * LEAD_MARGIN + LEAD_SLACK_H
                )
                source = "model"
            elif room.cycle and room.warm_rate and learner.last_temp is not None:
                lead = max(0.0, temp - learner.last_temp) / room.warm_rate + RATE_SLACK_H
                room.lead_by_rate = True
                source = "rate"
            elif room.cycle:
                lead = room.cycle["lead_minutes"] / 60
                source = "fixed"
            else:
                lead = FALLBACK_LEAD_H
                source = "fixed"
            # A head start learnt on top of one way of timing says nothing about another.
            extra = room.extra_lead if room.extra_for in (None, source) else 0.0
            lead = max(MIN_LEAD_H, lead + extra)
            if room.lead_source is None:
                room.lead_source = source
            if room.lead_hours is None:
                room.lead_hours = lead
            if now >= at - timedelta(hours=lead):
                target, reason = temp, f"pre-heating for {at:%H:%M}"
                room.event_at = at

        if reason == "schedule" and learner.reliable and upcoming:
            at, temp = upcoming[0]
            hours = (at - now).total_seconds() / 3600
            if temp < base and hours <= COAST_MAX_H:
                predicted = learner.predict(hours, 0.0, outdoor_at, sun_at, wind_at)
                if predicted is not None and predicted >= base - COAST_TOLERANCE:
                    target, reason = temp, f"coasting to {at:%H:%M}"
                    room.event_at = at

        # Pre-heating and coasting change the room's temperature, and so the estimate they
        # were chosen by. Once started they carry on to the schedule change, or the
        # target would flip back and forth on every reading.
        if reason != "schedule":
            room.plan_hold = (reason, room.event_at)
        elif room.plan_hold is not None:
            held_reason, held_at = room.plan_hold
            held_temp = next((t for a, t in upcoming if a == held_at), None)
            warming = held_reason.startswith("pre-heating")
            last = learner.last_temp
            if (
                held_temp is not None
                and (held_temp > base if warming else held_temp < base)
                and (warming or last is None or last >= base - COAST_TOLERANCE - 0.5)
            ):
                room.event_at = held_at
                return held_temp, held_reason
            room.plan_hold = None
        return target, reason

    async def _async_tick(self, _now: datetime | None = None) -> None:
        if self._ticking:
            await self.async_tick()

    async def async_tick(self) -> None:
        async with self._lock:
            now = dt_util.now()
            for room in self.rooms.values():
                room.learner.advance(now.timestamp())
            self._set_sky(now.timestamp())
            self._update_warm(now)
            self._update_presence(now)
            for room in self.rooms.values():
                if not room.lift_checked:
                    self._replay_lift(room, now)
                self._decide(room, now)
                self._watch_warm_up(room, now)
                if self.enabled and room.cycle:
                    async with room.cycle_lock:
                        await self._async_cycle(room, now)
                    self._trials(room, now)
                elif self.enabled:
                    await self._async_apply(room, now)
                    await self._async_nudge(room, now)
                    await self._async_boost(room, now)
                    self._trials(room, now)
                if room.zone is None and not room.cycle:
                    room.learner.set_valve(now.timestamp(), self._effective_valve(room))
            self._score(now)
            for room in self.rooms.values():
                room.seen = lesson_state(room)
            async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    def _watch_warm_up(self, room: Room, now: datetime) -> None:
        """Check each warm-up against what happened, and start the next one sooner or later.

        A room that reached its temperature well before it was wanted could have started
        later; one still short when the change came could have started earlier.
        """
        if room.cycle:
            fresh = room.true_temp_at is not None and now - room.true_temp_at < timedelta(minutes=30)
            temp = room.true_temp if fresh else None
        else:
            temp = room.learner.last_temp
        seen = room.true_temp_at if room.cycle else (
            None if room.learner.last_temp_time is None
            else dt_util.utc_from_timestamp(room.learner.last_temp_time)
        )
        watch = room.watch
        if watch is not None and now >= watch["at"]:
            room.watch = None
            fresh = room.cycle is not None or (seen is not None and now - seen <= JUDGE_FRESH)
            self._judge_warm_up(room, now, watch, temp if fresh else None)
            watch = None
        if room.override_until is not None or not room.occupied:
            room.watch = None
            return
        if watch is not None and room.reason in ("out", "away"):
            watch["interrupted"] = True   # eased off while out: a late arrival is not the lead's fault
        if str(room.reason).startswith("pre-heating") and room.event_at is not None:
            if watch is None or watch["at"] != room.event_at:
                watch = room.watch = {
                    "at": room.event_at, "target": room.target, "reached": None, "started": now,
                    "from": temp, "base": self._scheduled_at(room, now),
                    "by_rate": room.lead_by_rate, "source": room.lead_source,
                    "guess": self._lead_guesses(room, now, temp),
                }
                room.warm_up_started = now.isoformat(timespec="minutes")
            if room.cycle is None:
                watch["ticks"] = watch.get("ticks", 0) + 1
                if self._effective_valve(room) >= FULL_ON:
                    watch["full"] = watch.get("full", 0) + 1
                if (
                    "hour_before" not in watch and temp is not None and seen is not None
                    and now >= watch["at"] - timedelta(hours=1) and now - seen <= JUDGE_FRESH
                ):
                    watch["hour_before"] = temp
            if watch["reached"] is None and temp is not None and room.target is not None \
                    and seen is not None and seen > watch["started"] \
                    and temp >= room.target - WARM_REACHED:
                watch["reached"] = now

    def _judge_warm_up(
        self, room: Room, now: datetime, watch: dict[str, Any], temp: float | None
    ) -> None:
        if watch["at"] - watch["started"] < MIN_WATCH:
            return
        floor = room.night_floor
        self._learn_floor(room, now, watch)
        reached = watch["reached"]
        at = watch["at"]
        early_by = (at - reached).total_seconds() / 3600 if reached is not None else 0.0
        if room.cycle and reached is not None and watch.get("from") is not None:
            took = (reached - watch["started"]).total_seconds() / 3600
            rise = watch["target"] - WARM_REACHED - watch["from"]
            for way, guess in (watch.get("guess") or {}).items():
                miss = abs(guess - took)
                old = room.lead_err.get(way)
                room.lead_err[way] = miss if old is None else old + LEAD_ERR_WEIGHT * (miss - old)
            if took >= 0.25 and rise >= 0.5:
                rate = rise / took
                before = room.warm_rate
                room.warm_rate = rate if before is None else before + RATE_WEIGHT * (rate - before)
                self._auto_note(
                    room, now, f"warmed {rise + WARM_REACHED:.1f}° in {round(took * 60)} min: "
                    f"now reckons on {room.warm_rate:.1f}° an hour",
                )
                if watch.get("by_rate") or before is None:
                    # The start time comes from the rate now; no separate head start.
                    room.extra_lead = 0.0
                    self._store.async_delay_save(self._data, SAVE_DELAY_S)
                    return
        if (
            room.cycle and reached is None and temp is not None and watch.get("from") is not None
            and not watch.get("interrupted")
        ):
            # Still short when wanted, after heating all along: how far it got in that time
            # is its warm-up speed too.
            took = (at - watch["started"]).total_seconds() / 3600
            rise = temp - watch["from"]
            if took >= 0.5 and rise >= 0.5:
                before = room.warm_rate
                rate = rise / took
                room.warm_rate = rate if before is None else before + RATE_WEIGHT * (rate - before)
                self._auto_note(
                    room, now, f"warmed only {rise:.1f}° in {round(took * 60)} min: "
                    f"now reckons on {room.warm_rate:.1f}° an hour",
                )
        source = watch.get("source")
        if source and room.extra_for != source:
            if room.extra_for is not None:
                room.extra_lead = 0.0
            room.extra_for = source
        if room.night_floor != floor and early_by < EARLY_REACH_H:
            # A warmer night changes how long the warm-up needs: learn the lead afresh
            # from there rather than from what the colder night needed. Arriving early
            # is still learnt: a room that never cooled to the floor started far too soon.
            self._store.async_delay_save(self._data, SAVE_DELAY_S)
            return
        if reached is not None:
            early = (at - reached).total_seconds() / 3600
            if early >= EARLY_REACH_H and room.extra_lead > MIN_EXTRA_LEAD_H:
                before = room.extra_lead
                room.extra_lead = max(MIN_EXTRA_LEAD_H, room.extra_lead - round(early * 12) / 12)
                self._auto_note(
                    room, now,
                    f"it reached {watch['target']:g}° {round(early * 60)} min before {at:%H:%M}, "
                    f"so warm-up for that change now starts {round((before - room.extra_lead) * 60)} min later",
                )
        elif (
            temp is not None and temp < watch["target"] - LATE_BY
            and watch.get("ticks", 0) >= 6 and watch.get("full", 0) >= FULL_ON * watch["ticks"]
            and watch.get("hour_before") is not None and temp - watch["hour_before"] < FLAT_RISE
        ):
            if room.extra_lead <= MIN_EXTRA_LEAD_H:
                return
            room.extra_lead = max(MIN_EXTRA_LEAD_H, room.extra_lead - LEAD_STEP_H)
            self._auto_note(
                room, now,
                f"it got no warmer than {temp:g}° by {at:%H:%M} with the heating full on, short of "
                f"{watch['target']:g}°: {FLAT_NOTE}, so it now starts "
                f"{round(LEAD_STEP_H * 60)} min later",
            )
        elif (
            temp is not None and temp < watch["target"] - LATE_BY and room.extra_lead < MAX_EXTRA_LEAD_H
            and not watch.get("interrupted")
            # A bedroom a little short in the morning is as asked: warming sooner would wake
            # people. Only "too cold" from someone who slept there makes it start earlier.
            and not (room.bedroom and dt_util.as_local(at).hour < 12)
        ):
            room.extra_lead = min(MAX_EXTRA_LEAD_H, room.extra_lead + LEAD_STEP_H)
            self._auto_note(
                room, now,
                f"it was only {temp:g}° at {at:%H:%M}, short of {watch['target']:g}°, "
                f"so warm-up now starts {round(LEAD_STEP_H * 60)} min earlier",
            )
        else:
            return
        self._store.async_delay_save(self._data, SAVE_DELAY_S)

    async def _async_apply(self, room: Room, now: datetime) -> None:
        if room.override_until is not None or room.target is None or room.quiet_window(now):
            return
        state = self.hass.states.get(room.climate)
        if state is None or state.state in BAD_STATES:
            return
        resume = room.resume_requested
        room.resume_requested = False
        if room.parked and state.state != HVACMode.OFF:
            room.parked = False
            if not room.unparking and not resume:
                # Switched back on by hand: hold what it was set to until the next change.
                room.override_until = room.next_change or now + OVERRIDE_FALLBACK
                room.target = _float(state.attributes.get(ATTR_TEMPERATURE)) or room.target
                room.reason = "manual override"
                room.keep_warm_hours = None
                self._store.async_delay_save(self._data, SAVE_DELAY_S)
                _LOGGER.info("%s switched back on by hand; holding until %s", room.name, _when(room.override_until))
                return
            room.unparking = False
            self._store.async_delay_save(self._data, SAVE_DELAY_S)
        if (state.state != HVACMode.OFF or room.parked) and self._park_wanted(room, state, now):
            if state.state != HVACMode.OFF:
                await self._async_park(room)
            return
        if room.parked and state.state == HVACMode.OFF:
            room.unparking = resume = True
        if state.state == HVACMode.OFF and not resume:
            room.reason = REASON_VALVE_OFF
            return
        self._update_setpoint(room, state)
        if resume:
            self._unchecked.discard(room.slug)
        elif room.slug in self._unchecked and self._adopt_change_made_while_stopped(room, state, now):
            return
        current = _float(state.attributes.get(ATTR_TEMPERATURE))
        if state.state == HVACMode.HEAT and current is not None and abs(current - room.setpoint) < 0.25:
            return
        if not resume and room.last_write and room.last_write[0] == room.setpoint and now - room.last_write[1] < WRITE_RETRY:
            return
        await self._async_write(room, state, now)

    async def _async_nudge(self, room: Room, now: datetime) -> None:
        """Get a fresh reading from a valve whose own has not changed for a while."""
        if room.zone is None or room.sensor or room.cycle or room.override_until is not None:
            return
        if room.target is None or room.quiet_window(now):
            return
        state = self.hass.states.get(room.climate)
        if state is None or state.state != HVACMode.HEAT:
            return
        seen = room.learner.last_temp_time
        age = now - dt_util.utc_from_timestamp(seen) if seen is not None else NUDGE_STALE * 10
        watch = room.watch
        judging = (
            watch is not None and str(room.reason).startswith("pre-heating")
            and timedelta() < watch["at"] - now <= NUDGE_BEFORE and age > NUDGE_BEFORE
        )
        stuck = room.valve_open >= FULL_ON and age > NUDGE_STALE
        if not (judging or stuck):
            return
        if room.nudged_at is not None and now - room.nudged_at < (NUDGE_BEFORE if judging else NUDGE_EVERY):
            return
        current = _float(state.attributes.get(ATTR_TEMPERATURE))
        if current is None:
            return
        step = _float(state.attributes.get("target_temp_step")) or 0.5
        nudge = current + step if current + step <= 30 else current - step
        room.nudged_at = now
        room.recent_writes += [(nudge, now), (current, now)]
        try:
            await self.hass.services.async_call(
                "climate", "set_temperature", {"entity_id": room.climate, ATTR_TEMPERATURE: nudge},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.debug("Could not nudge %s: %s", room.name, err)
            return
        _LOGGER.debug("%s: nudged for a fresh reading (last one %s old)", room.name, age)
        async_call_later(self.hass, NUDGE_BACK_S, partial(self._async_nudge_back, room, nudge))

    async def _async_nudge_back(self, room: Room, nudge: float, _now: datetime) -> None:
        state = self.hass.states.get(room.climate)
        if state is None or state.state in BAD_STATES or room.override_until is not None:
            return
        current = _float(state.attributes.get(ATTR_TEMPERATURE))
        value = room.setpoint if room.setpoint is not None else room.target
        if current is None or value is None or abs(current - nudge) >= 0.25:
            return   # changed since, by us or by hand: leave it
        room.recent_writes.append((value, dt_util.now()))
        try:
            await self.hass.services.async_call(
                "climate", "set_temperature", {"entity_id": room.climate, ATTR_TEMPERATURE: value},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not set %s back after a nudge: %s", room.name, err)

    def _park_wanted(self, room: Room, state: State, now: datetime) -> bool:
        """Electric heaters with nothing to do but hold the minimum: better off."""
        if room.zone is not None or not room.power or room.cycle or room.override_until is not None:
            return False
        if room.target is None or room.target > room.setback or str(room.reason).startswith("pre-heating"):
            return False
        if str(room.reason).startswith("coasting"):
            return False   # easing off before the drop: switching off and on again would beep
        if room.quiet_window(now, QUIET_PREP) is not None:
            return False   # left as it should be for the quiet hours
        temp = _float(state.attributes.get("current_temperature"))
        if temp is None:
            return False
        return temp > PARK_ABOVE if room.parked else temp >= room.target

    async def _async_park(self, room: Room) -> None:
        try:
            await self.hass.services.async_call(
                "climate", "set_hvac_mode",
                {"entity_id": room.climate, "hvac_mode": HVACMode.OFF}, blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not switch %s off: %s", room.name, err)
            return
        room.parked = True
        self._store.async_delay_save(self._data, SAVE_DELAY_S)
        _LOGGER.info("%s: heaters off while only %.1f is wanted", room.name, room.target)

    async def _async_cycle(self, room: Room, now: datetime) -> None:
        """Keep a room warm with a heat pump whose own sensor cannot be trusted.

        The unit's reading follows its own output, and stays high for an hour after it
        stops. So it heats for a spell, runs the fan alone for a few minutes until the
        reading is the room's, and heats again only if the room is then too cold. A cold
        room heats flat out; a warm one is left off.
        """
        cycle = room.cycle
        state = self.hass.states.get(room.climate)
        if state is None or state.state in BAD_STATES or room.target is None:
            return
        resume = room.resume_requested
        room.resume_requested = False
        if resume:
            room.cycle_phase = room.cycle_pause_until = None
        if room.cycle_pause_until is not None:
            if now < room.cycle_pause_until:
                return
            room.cycle_pause_until = None
            room.cycle_phase = None
        if room.cycle_phase == "hand_off":
            room.reason = REASON_VALVE_OFF
            return
        mode = state.state
        if room.cycle_phase is None:
            room.cycle_phase = {HVACMode.HEAT: "heat", HVACMode.FAN_ONLY: "purge"}.get(mode, "idle")
            room.cycle_since = min(now, state.last_changed)
            room.cycle_expect, room.cycle_trusted = mode, False
            if (
                room.cycle_phase == "idle" and room.target > cycle["off_at_or_below"]
                and now - room.cycle_since < timedelta(minutes=CYCLE_SOAK_MIN)
                and self._sensor_reading(room, now) is None
            ):
                # Off, but perhaps only just: its reading is not to be trusted yet.
                await self._async_cycle_to(room, "purge", now)
                return
        elif mode != room.cycle_expect and now - room.cycle_since > CYCLE_SETTLE:
            lost = room.cycle_lost is not None and room.cycle_lost >= room.cycle_since - CYCLE_SETTLE
            if lost and room.cycle_retries < 2:
                # The unit dropped off the network and came back switched off, or ignored the
                # command: say it again rather than take it for a person at the wall.
                room.cycle_retries += 1
                room.cycle_lost = None
                _LOGGER.warning("%s did not stay in %s; trying again", room.name, room.cycle_phase)
                await self._async_cycle_to(
                    room, room.cycle_phase, now, keep_trust=True,
                    heat=self._level_setting(room, room.cycle_level),
                )
                return
            if mode == HVACMode.OFF:
                room.cycle_phase = "hand_off"
                room.reason = REASON_VALVE_OFF
                _LOGGER.info("%s switched off by hand", room.name)
                return
            upcoming = [at for at, _ in self.timeline(room, now) if at > now]
            room.cycle_pause_until = upcoming[0] if upcoming else now + OVERRIDE_FALLBACK
            _LOGGER.info("%s changed by hand to %s; left alone until %s", room.name, mode,
                         room.cycle_pause_until.strftime("%a %H:%M"))
            return
        wanted = room.target
        elapsed = now - room.cycle_since
        phase = room.cycle_phase
        if wanted <= cycle["off_at_or_below"]:
            if phase != "idle":
                await self._async_cycle_to(room, "idle", now)
            return
        sensed = self._sensor_reading(room, now)
        if sensed is not None:
            await self._async_cycle_sensed(room, now, sensed)
            return
        slack = timedelta(minutes=1)
        if phase == "heat":
            if elapsed + slack >= timedelta(minutes=room.cycle_heat_min or cycle["heat_minutes"]):
                await self._async_cycle_to(room, "purge", now)
            return
        # After a fan-only check, or after being off long enough, the reading is the room's.
        if phase == "purge":
            if elapsed + slack < timedelta(minutes=cycle["purge_minutes"]):
                return
        elif not (room.cycle_trusted or elapsed >= timedelta(minutes=CYCLE_SOAK_MIN)):
            return
        temp = _float(state.attributes.get("current_temperature"))
        if temp is None:
            return
        room.true_temp, room.true_temp_at = temp, now
        if phase == "purge" and room.cycle_start is not None:
            start_temp, minutes = room.cycle_start
            room.cycle_start = None
            rise = temp - start_temp
            if minutes >= CYCLE_MIN_HEAT and rise >= 0.3:
                seen = max(0.02, min(0.3, rise / minutes))
                room.cycle_rate = seen if room.cycle_rate is None else 0.5 * room.cycle_rate + 0.5 * seen
                self._store.async_delay_save(self._data, SAVE_DELAY_S)
        if temp < wanted - CYCLE_BAND:
            await self._async_cycle_to(room, "heat", now)
        elif phase == "purge":
            await self._async_cycle_to(room, "idle", now)

    async def _async_cycle_sensed(self, room: Room, now: datetime, temp: float) -> None:
        """With a thermometer in the room no fan-only checks are needed.

        Heat until the room plus the rise still to come after the unit stops reaches the
        target; that rise is learnt by watching the room after each spell of heat. Heating
        starts 0.3 degC below target and never stops more than 0.2 degC below it, so every
        spell ends warmer than it began, and lasts long enough to be worth starting.
        """
        wanted = room.target
        phase = room.cycle_phase
        self._learn_coast(room, now, temp)
        coast = room.cycle_coast if room.cycle_coast is not None else COAST_DEFAULT
        if phase == "heat":
            ran = now - room.cycle_since >= timedelta(minutes=SENSED_MIN_HEAT)
            over = temp >= wanted + SENSED_OVER
            if over or (ran and temp + min(coast, SENSED_STOP_EARLY) >= wanted):
                if ran:
                    self._spell_done(room, now)
                else:
                    # Warmed by something else (people, sun): says nothing about the output.
                    room.spell = room.cycle_level = None
                await self._async_cycle_to(room, "idle", now)
                room.coast_watch = (temp, now, temp)
                return
            level, since = room.cycle_level, room.cycle_level_since
            if level is not None and since is not None and room.levels is not None:
                minutes = (now - since).total_seconds() / 60
                if room.levels.step_up(level, minutes, temp + coast < wanted, room.in_use):
                    await self._async_set_level(room, level + 1, now)
        elif temp < wanted - SENSED_BAND and not (
            room.coast_watch is not None and temp >= room.coast_watch[0]
        ):
            self._learn_coast(room, now, temp, done=True)
            level, warm_up = (
                room.levels.start(
                    self.outdoor, wanted - temp, room.in_use, dt_util.as_local(now).date().isoformat(),
                ) if room.levels else (None, False)
            )
            spell = None
            if level is not None:
                spell = {
                    "start": level, "warm_up": warm_up, "from": temp, "began": now.timestamp(),
                    "wh": 0.0, "t": now.timestamp(), "w": 0.0,
                }
            await self._async_cycle_to(
                room, "heat", now, heat=self._level_setting(room, level), level=level, spell=spell,
            )
        elif phase == "purge":
            await self._async_cycle_to(room, "idle", now)

    def _level_setting(self, room: Room, level: int | None) -> tuple[str, float] | None:
        levels = cycle_levels(room.cycle)
        return levels[level] if level is not None and 0 <= level < len(levels) else None

    async def _async_set_level(self, room: Room, level: int, now: datetime) -> None:
        """Change how hard the unit runs without stopping it."""
        setting = self._level_setting(room, level)
        if setting is None:
            return
        fan, target = setting
        entity = {"entity_id": room.climate}
        try:
            await self.hass.services.async_call(
                "climate", "set_fan_mode", {**entity, "fan_mode": fan}, blocking=True
            )
            await self.hass.services.async_call(
                "climate", "set_temperature", {**entity, ATTR_TEMPERATURE: target}, blocking=True
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not change %s output: %s", room.name, err)
            return
        if room.spell is not None and level != room.cycle_level:
            room.spell["mixed"] = True   # two outputs in one spell: not a measure of either
        more = room.cycle_level is None or level > room.cycle_level
        room.cycle_level, room.cycle_level_since = level, now
        _LOGGER.info("%s: %s output, %s fan at %s", room.name, "more" if more else "less", fan, target)

    def _spell_done(self, room: Room, now: datetime) -> None:
        """Learn from a spell of heat how hard to run next time in this weather."""
        self._meter(room, now.timestamp())
        spell, room.spell = room.spell, None
        level, room.cycle_level = room.cycle_level, None
        if spell is None or level is None or room.levels is None or room.cycle_since is None:
            return
        if "began" in spell and not spell.get("mixed") and level == spell["start"]:
            room.eff_watch = {
                "level": level, "from": spell["from"], "began": spell["began"],
                "wh": spell.get("wh", 0.0),
            }
        minutes = (now - room.cycle_since).total_seconds() / 60
        note = room.levels.spell_done(
            self.outdoor, spell["start"], level, minutes, spell["warm_up"],
            dt_util.as_local(now).date().isoformat(),
        )
        if note:
            self._auto_note(room, now, note)
        self._store.async_delay_save(self._data, SAVE_DELAY_S)

    def _learn_coast(self, room: Room, now: datetime, temp: float, done: bool = False) -> None:
        """How far the room still rises once the unit stops heating."""
        watch = room.coast_watch
        if watch is None:
            return
        at_stop, since, peak = watch
        peak = max(peak, temp)
        if not done and now - since < COAST_WATCH and room.cycle_phase == "idle":
            room.coast_watch = (at_stop, since, peak)
            return
        room.coast_watch = None
        self._measure_spell(room, now, peak)
        # The middle of the last few, so one jump from something else warming the room
        # (someone sitting by the sensor, the sun) does not move it.
        seen = round(max(0.0, min(COAST_CAP, peak - at_stop)), 2)
        before = room.cycle_coast
        room.coast_seen = (room.coast_seen + [seen])[-COAST_SAMPLES:]
        room.cycle_coast = statistics.median(room.coast_seen)
        if before is None or round(before, 1) != round(room.cycle_coast, 1):
            self._auto_note(room, now, f"rises {room.cycle_coast:.1f}° after the heat stops")
        self._store.async_delay_save(self._data, SAVE_DELAY_S)

    def _measure_spell(self, room: Room, now: datetime, peak: float) -> None:
        """How much a spell at one output warmed the room per kWh it used.

        The warmth is the room's peak after the spell against where the room's model
        says it would have been with no heat at all, so a cold night and a mild one
        measure the output alike.
        """
        watch, room.eff_watch = room.eff_watch, None
        if watch is None or room.levels is None or not room.learner.reliable:
            return
        kwh = watch["wh"] / 1000
        hours = (now.timestamp() - watch["began"]) / 3600
        if kwh < EFF_MIN_KWH or not 0 < hours < EFF_MAX_H:
            return
        best = room.learner.best
        sun_at, wind_at = self._sky_fn(now)
        unheated = best.model.simulate(
            watch["from"], 0.0, hours, 0.0, self._outdoor_fn(now), sun_at, wind_at,
            best.equip, best.fabric,
        )
        warmth = peak - unheated
        if warmth <= 0:
            return
        room.levels.measured(watch["level"], warmth / kwh)
        self._store.async_delay_save(self._data, SAVE_DELAY_S)

    def _heat_length(self, room: Room, now: datetime) -> tuple[float, tuple[float, float] | None]:
        """Minutes to heat: as long as the gap to the target needs at the rate learnt so far."""
        full = float(room.cycle["heat_minutes"])
        fresh = room.true_temp_at is not None and now - room.true_temp_at < timedelta(minutes=20)
        if not fresh or room.true_temp is None or room.target is None:
            return full, None
        need = room.target - 0.25 - room.true_temp
        minutes = max(CYCLE_MIN_HEAT, min(full, need / (room.cycle_rate or CYCLE_RATE)))
        return minutes, (room.true_temp, minutes)

    async def _async_cycle_to(
        self, room: Room, phase: str, now: datetime, keep_trust: bool = False,
        heat: tuple[str, float] | None = None, level: int | None = None,
        spell: dict[str, Any] | None = None,
    ) -> None:
        cycle = room.cycle
        entity = {"entity_id": room.climate}
        fan, setting = heat or (cycle["heat_fan"], cycle["heat_target"])
        calls = {
            "heat": [
                ("set_hvac_mode", {"hvac_mode": HVACMode.HEAT}),
                ("set_fan_mode", {"fan_mode": fan}),
                ("set_temperature", {ATTR_TEMPERATURE: setting}),
            ],
            "purge": [
                ("set_fan_mode", {"fan_mode": cycle["purge_fan"]}),
                ("set_hvac_mode", {"hvac_mode": HVACMode.FAN_ONLY}),
            ],
            "idle": [("set_hvac_mode", {"hvac_mode": HVACMode.OFF})],
        }[phase]
        try:
            for service, data in calls:
                await self.hass.services.async_call("climate", service, {**entity, **data}, blocking=True)
        except HomeAssistantError as err:
            _LOGGER.warning("Could not switch %s to %s: %s", room.name, phase, err)
            return
        if phase == "heat":
            room.cycle_heat_min, room.cycle_start = self._heat_length(room, now)
        if not keep_trust:
            room.cycle_level, room.cycle_level_since = level, now
            room.spell = spell if phase == "heat" else None
            if phase != "heat":
                room.cycle_level = None
            room.cycle_trusted = phase == "idle" and room.cycle_phase == "purge"
            room.cycle_retries = 0
        room.cycle_phase, room.cycle_since = phase, now
        room.cycle_expect = {
            "heat": HVACMode.HEAT, "purge": HVACMode.FAN_ONLY, "idle": HVACMode.OFF,
        }[phase]
        _LOGGER.info(
            "%s: %s (wants %s, room %s)", room.name, phase, room.target,
            room.true_temp if room.true_temp is not None else "unknown",
        )

    async def _async_boost(self, room: Room, now: datetime) -> None:
        """Run a room's second heater only to help it warm up, and never into quiet hours."""
        if room.boost is None or room.quiet_window(now):
            return
        state = self.hass.states.get(room.boost)
        main = self.hass.states.get(room.climate)
        if state is None or state.state in BAD_STATES or main is None:
            return
        temp = _float(main.attributes.get("current_temperature"))
        preparing = room.quiet_window(now, QUIET_PREP) is not None
        want = False
        if (
            not preparing and room.override_until is None and room.occupied
            and main.state == HVACMode.HEAT and temp is not None
            and room.target is not None and room.target > room.setback
        ):
            if room.boost_wanted or room.reason.startswith("pre-heating"):
                want = temp < room.target
            else:
                want = temp <= room.target - BOOST_GAP
        changed = want != room.boost_wanted
        room.boost_wanted = want
        if not (changed or preparing) or (state.state == HVACMode.HEAT) == want:
            return
        try:
            await self.hass.services.async_call(
                "climate", "set_hvac_mode",
                {"entity_id": room.boost, "hvac_mode": HVACMode.HEAT if want else HVACMode.OFF},
                blocking=True,
            )
            if want:
                step = _float(state.attributes.get("target_temp_step"))
                await self.hass.services.async_call(
                    "climate", "set_temperature",
                    {"entity_id": room.boost, ATTR_TEMPERATURE: round_to_step(room.target, step)},
                    blocking=True,
                )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not switch %s boost heater: %s", room.name, err)
            return
        _LOGGER.info("%s boost heater %s (%s)", room.name, "on" if want else "off", room.reason)

    async def _async_write(self, room: Room, state: State, now: datetime) -> None:
        if room.quiet_window(now):
            return
        current = _float(state.attributes.get(ATTR_TEMPERATURE))
        value = room.setpoint if room.setpoint is not None else room.target
        room.last_write = (value, now)
        room.recent_writes.append(room.last_write)
        self._written[room.slug] = value
        self._store.async_delay_save(self._data, 30)
        try:
            if state.state != HVACMode.HEAT:
                await self.hass.services.async_call(
                    "climate", "set_hvac_mode",
                    {"entity_id": room.climate, "hvac_mode": HVACMode.HEAT}, blocking=True,
                )
            await self.hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": room.climate, ATTR_TEMPERATURE: value}, blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not set %s to %.1f: %s", room.name, value, err)
            return
        _LOGGER.info("%s: %s -> %.1f (%s)", room.name, current, value, room.reason)

    # ---- comfort feedback -----------------------------------------------

    async def async_feedback(
        self, room: Room, feeling: str, when: datetime | None = None, nudge: float = 0.0
    ) -> dict[str, Any]:
        """Learn from 'too hot' / 'too cold' at a moment, now or in the last two days.

        Too cold while the room was still short of its target means heating started too
        late, so the room's warm-up lead grows. Too hot while the room was already well
        above its target means the heat was left over from an earlier, warmer part of the
        day, so that part is lowered. Otherwise the target for that part of the day was
        wrong and moves by 0.5C, or by up to 1.5C where that is what it takes to put the
        target on the right side of the temperature the room was at: a room that feels
        cold at 17.3C is not helped by a target of 17. A second press within a few minutes
        of the first is not learnt twice. A non-zero `nudge` also moves the room by that much straight
        away, held until its next schedule change.
        """
        now = dt_util.now()
        if when is None:
            when = now
        elif when.tzinfo is None:
            when = when.replace(tzinfo=dt_util.get_default_time_zone())
        if when > now + timedelta(minutes=1) or now - when > FEEDBACK_MAX_AGE:
            raise HomeAssistantError("Feedback must be about the last two days")
        temp, target = await self._async_conditions_at(room, when)
        period = self._period_at(room, when)
        if period is None:
            raise HomeAssistantError(f"{room.name} has no schedule entry before {when}")

        repeat = any(
            item["feeling"] == feeling
            and abs(when - datetime.fromisoformat(item["time"])) < REPEAT_PRESS
            for item in room.feedback_log
        )
        behind = temp is not None and target is not None and temp < target - BEHIND_TARGET
        overshot = temp is not None and target is not None and temp > target + BEHIND_TARGET
        leftover = self._warmer_period_before(room, when) if feeling == "too_hot" and overshot else None
        if leftover is not None:
            period = leftover
        offset = room.comfort.get(period, 0.0)
        lead_before = room.extra_lead
        step = COMFORT_STEP
        scheduled = self._scheduled_at(room, when)
        if leftover is None and temp is not None and scheduled is not None:
            gap = temp - scheduled if feeling == "too_cold" else scheduled - temp
            step = max(step, min(MAX_FEEDBACK_JUMP, math.ceil((gap + COMFORT_STEP) * 2) / 2))
        gentle_reply: str | None = None
        recent = now - when < REPEAT_PRESS
        if repeat:
            action = "already noted"
        elif feeling == "too_hot" and behind and room.levels is not None and recent and room.in_use:
            # Still below its target: what felt too hot was the heating, not the setpoint.
            cap = room.levels.gentler(room.cycle_level)
            count = room.levels.count
            if cap is None:
                action = f"too warm at {temp:.1f}C, below its {target:.1f}C target: already at its gentlest"
                gentle_reply = "Noted: it's already heating as gently as it can, so nothing more to change"
            else:
                action = (
                    f"too warm at {temp:.1f}C, below its {target:.1f}C target: the heating felt too "
                    f"strong, so while in use it now runs at no more than output {cap + 1} of {count}"
                )
                gentle_reply = (
                    f"Noted: the room's still below {target:g}°, so rather than aim cooler it'll "
                    f"heat more gently while you're here"
                )
                if room.cycle_phase == "heat" and room.cycle_level is not None and room.cycle_level > cap:
                    await self._async_set_level(room, cap, now)
        elif feeling == "too_hot" and behind and room.cycle is None and not self._in_warm_up(room, when):
            action = f"too warm at {temp:.1f}C, below its {target:.1f}C target: not the target, so nothing changed"
            gentle_reply = (
                f"Noted: the room was still below {target:g}°, so the target stays as it is"
            )
        elif (
            feeling == "too_cold" and behind and room.levels is not None
            and room.levels.cap is not None and room.in_use
        ):
            allowed = room.levels.stronger()
            if allowed is None or room.levels.cap is None:
                action = "too cold while heating gently: back to full output when needed"
            else:
                action = f"too cold while heating gently: now up to output {allowed + 1} of {room.levels.count}"
            gentle_reply = "Noted: it'll heat harder again while you're here"
        elif feeling == "too_hot" and self._in_warm_up(room, when) and room.extra_lead > MIN_EXTRA_LEAD_H:
            room.extra_lead = max(MIN_EXTRA_LEAD_H, room.extra_lead - LEAD_STEP_H)
            action = (
                f"too warm while warming up for the next change: "
                f"now starts heating {round(LEAD_STEP_H * 60)} min later"
            )
        elif feeling == "too_cold" and behind and room.extra_lead < MAX_EXTRA_LEAD_H:
            room.extra_lead = min(MAX_EXTRA_LEAD_H, room.extra_lead + LEAD_STEP_H)
            action = (
                f"room was {temp:.1f}C, short of its {target:.1f}C target: "
                f"now starts heating {round(room.extra_lead * 60)} min earlier"
            )
        elif feeling == "too_cold":
            room.comfort[period] = min(COMFORT_LIMIT, offset + step)
            action = f"raised the {period} target by {room.comfort[period] - offset:+.1f}C"
            if step > COMFORT_STEP:
                action += f", to above the {temp:.1f}C the room was at"
            lifted = self._lift_awake(room, temp, when, period) if temp is not None else []
            if lifted:
                action += f"; {', '.join(lifted)} raised to above {temp:.1f}C too"
        else:
            room.comfort[period] = max(-COMFORT_LIMIT, offset - step)
            action = f"lowered the {period} target by {room.comfort[period] - offset:+.1f}C"
            if step > COMFORT_STEP:
                action += f", to below the {temp:.1f}C the room was at"
            if leftover is not None:
                action = (
                    f"room was {temp:.1f}C, above its {target:.1f}C target, so the heat was left "
                    f"over from earlier: {action}"
                )
            elif overshot and room.extra_lead > 0:
                room.extra_lead = max(0.0, room.extra_lead - LEAD_STEP_H)
                action += f"; warm-up lead cut to {round(room.extra_lead * 60)} min"
        if not repeat:
            room.calm_since = now.isoformat()
            if gentle_reply is None and not (when >= now - REPEAT_PRESS and str(room.reason).startswith("pre-heating")):
                self._note_timing(room, when, 1 if feeling == "too_cold" else -1)
            if feeling == "too_cold" and room.trial is not None and room.trial["period"] == period:
                raised = room.comfort.get(period, 0.0) > offset
                self._end_trial(room, now, failed=True, revert=not raised)
                action += "; stopped trying less heat here for a month"
        if room.comfort.get(period) == 0.0:
            room.comfort.pop(period)

        # The same thing in plain words, for whoever pressed the button.
        change = room.comfort.get(period, 0.0) - offset
        then = "at this time of day" if now - when < REPEAT_PRESS else "at that time of day"
        if repeat:
            reply = "Already noted a few minutes ago"
        elif gentle_reply is not None:
            reply = gentle_reply
        elif change and leftover is not None:
            reply = f"Noted: the earlier, warmer part of the day will be {-change:g}° cooler from now on"
        elif change:
            reply = (
                f"Noted: this room will be {abs(change):g}° "
                f"{'warmer' if change > 0 else 'cooler'} {then} from now on"
            )
        elif room.extra_lead > lead_before:
            reply = "Noted: this room will start warming up earlier from now on"
        elif room.extra_lead < lead_before:
            reply = "Noted: this room will start warming up later from now on"
        else:
            reply = "Noted"

        entry = {
            "pressed": now.isoformat(timespec="seconds"),
            "reply": reply,
            "time": when.isoformat(timespec="minutes"),
            "feeling": feeling,
            "temperature": temp,
            "target": target,
            "period": period,
            "action": action,
        }
        entry["changed"] = self._take_changes(room)
        await self.async_tick()
        if nudge and room.quiet_window(now):
            entry["action"] = action = f"{action}; nothing changed now, as it is quiet hours"
            entry["reply"] = f"{reply}. Nothing changes right now, as the heaters are left alone at night"
        elif nudge and room.target is not None:
            held_at = room.target + (nudge if feeling == "too_cold" else -nudge)
            await self._async_hold(room, held_at)
            entry["action"] = action = (
                f"{action}; set to {room.target:g}°C until {_when(room.override_until)}"
            )
            entry["reply"] = f"{reply}. Set to {room.target:g}° until {_when(room.override_until)}"
        self._add_feedback(room, entry)
        _LOGGER.info("%s feedback %s at %s: %s", room.name, feeling, entry["time"], action)
        await self._async_save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        return entry

    async def async_night_feedback(self, room: Room, feeling: str) -> dict[str, Any]:
        """Learn from how last night was in a bedroom.

        Too hot after heating that came on while people were still asleep means it came
        on too soon, so it comes on later; otherwise the room was kept too warm overnight
        and the night's temperature comes down. Too cold with the room still short when
        the morning step came means the warm-up began too late; otherwise the night's
        temperature goes up. "Fine" changes nothing.

        The latest answer about a night is the one that counts: a different answer
        undoes what the earlier one changed, and the same answer again changes nothing.
        """
        now = dt_util.now()
        local = dt_util.as_local(now)
        night = local.replace(hour=NIGHT_HOUR, minute=0, second=0, microsecond=0)
        if local < night:
            night -= timedelta(days=1)
        key = night.date().isoformat()
        label = {"too_hot": "Too warm", "too_cold": "Too cold", "fine": "Fine"}[feeling]
        earlier = next((i for i in reversed(room.feedback_log) if i.get("night") == key), None)
        if earlier is not None and earlier["feeling"] == feeling:
            return self._night_reply(room, now, key, feeling, f"{label}: already noted. {earlier['reply']}")
        undone = ""
        if earlier is not None:
            undo = earlier.get("undo") or {}
            if undo.get("period"):
                if undo.get("offset"):
                    room.comfort[undo["period"]] = undo["offset"]
                else:
                    room.comfort.pop(undo["period"], None)
            if "lead" in undo:
                room.extra_lead = undo["lead"]
            if "ramp" in undo:
                room.ramp_ahead = undo["ramp"]
            room.feedback_log = [i for i in room.feedback_log if i is not earlier]
            undone = "the earlier answer is undone"
        if feeling == "fine":
            reply = f"Fine: thanks, {undone}" if undone else "Fine: thanks, nothing to change"
            entry = self._night_reply(room, now, key, feeling, reply)
            await self._async_night_done(room)
            return entry

        period = self._period_at(room, night)
        if period is None:
            raise HomeAssistantError(f"{room.name} has no schedule entry for the night")
        morning = next((at for at, _ in self.timeline(room, night) if at > night), None)
        started = await self._async_warm_up_began(room, night, morning)
        early_start = morning is not None and started is not None and started < morning - NIGHT_EARLY
        offset = room.comfort.get(period, 0.0)
        undo = {"period": period, "offset": offset, "lead": room.extra_lead, "ramp": room.ramp_ahead}
        minutes = round(LEAD_STEP_H * 60)
        if (
            feeling == "too_hot" and early_start and room.bedroom and room.zone is not None
            and room.ramp_ahead > RAMP_MIN
        ):
            room.ramp_ahead = max(RAMP_MIN, room.ramp_ahead - RAMP_STEP)
            began = f"{dt_util.as_local(started):%H:%M}"
            action = (
                f"too warm overnight; warm-up began at {began}: valve now kept "
                f"{room.ramp_ahead:g}C above the room while warming"
            )
            reply = (
                f"the heating came on at {began}; from now on the radiator warms up more gently "
                f"(set {room.ramp_ahead:g}° above the room instead of full on)"
            )
        elif feeling == "too_hot" and early_start and room.extra_lead > MIN_EXTRA_LEAD_H:
            room.extra_lead = max(MIN_EXTRA_LEAD_H, room.extra_lead - LEAD_STEP_H)
            began = f"{dt_util.as_local(started):%H:%M}"
            action = f"too warm overnight; warm-up began at {began}: now starts {minutes} min later"
            reply = f"the heating came on at {began}; from now on it comes on {minutes} min later"
        elif feeling == "too_hot":
            room.comfort[period] = max(-COMFORT_LIMIT, offset - COMFORT_STEP)
            action = f"too warm overnight: lowered the {period} target by {room.comfort[period] - offset:+.1f}C"
            reply = f"this room will be {COMFORT_STEP:g}° cooler at night from now on"
        else:
            temp = target = None
            if morning is not None and morning <= now:
                temp, target = await self._async_conditions_at(room, morning)
            if (
                temp is not None and target is not None and temp < target - BEHIND_TARGET
                and room.extra_lead < MAX_EXTRA_LEAD_H
            ):
                room.extra_lead = min(MAX_EXTRA_LEAD_H, room.extra_lead + LEAD_STEP_H)
                at = f"{dt_util.as_local(morning):%H:%M}"
                action = f"too cold overnight; only {temp:.1f}C at {at}: warm-up now starts {minutes} min earlier"
                reply = f"it was only {temp:.1f}° at {at}; from now on it warms up {minutes} min earlier"
            else:
                room.comfort[period] = min(COMFORT_LIMIT, offset + COMFORT_STEP)
                action = f"too cold overnight: raised the {period} target by {room.comfort[period] - offset:+.1f}C"
                reply = f"this room will be {COMFORT_STEP:g}° warmer at night from now on"
            if room.trial is not None and room.trial["period"] == period:
                self._end_trial(room, now, failed=True, revert=room.comfort.get(period, 0.0) <= offset)
                action += "; stopped trying less heat here for a month"
        if room.comfort.get(period) == 0.0:
            room.comfort.pop(period)
        reply = f"{label}: " + (f"{undone}, and " if undone else "noted, ") + reply
        entry = self._night_reply(room, now, key, feeling, reply)
        entry.update({
            "time": night.isoformat(timespec="minutes"), "period": period,
            "action": action, "undo": undo,
        })
        room.calm_since = now.isoformat()
        self._add_feedback(room, entry)
        _LOGGER.info("%s night feedback %s: %s", room.name, feeling, action)
        await self._async_night_done(room)
        return entry

    def _night_reply(
        self, room: Room, now: datetime, key: str, feeling: str, reply: str
    ) -> dict[str, Any]:
        room.last_reply = {"reply": reply, "pressed": now.isoformat(timespec="seconds")}
        return {"pressed": now.isoformat(timespec="seconds"), "night": key, "feeling": feeling, "reply": reply}

    async def _async_night_done(self, room: Room) -> None:
        await self.async_tick()
        await self._async_save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    async def _async_warm_up_began(
        self, room: Room, night: datetime, morning: datetime | None
    ) -> datetime | None:
        """When the heating came on for the morning: the first rise of a degree or more in
        what the heater was set to after midnight, from history, or the last warm-up noted."""
        if morning is None:
            return None
        start = night - timedelta(hours=NIGHT_HOUR)
        try:
            states = await get_instance(self.hass).async_add_executor_job(
                partial(
                    history.get_significant_states, self.hass, start, morning,
                    entity_ids=[room.climate], significant_changes_only=True,
                )
            )
        except Exception:  # noqa: BLE001 - history only sharpens the answer
            states = {}
        first = None
        for state in states.get(room.climate, []):
            value = _float(state.attributes.get(ATTR_TEMPERATURE))
            if value is None:
                continue
            if first is None:
                first = value
            elif value >= first + 1.0:
                return state.last_updated
        noted = dt_util.parse_datetime(room.warm_up_started or "")
        return noted if noted is not None and start < noted < morning else None

    def _note_timing(self, room: Room, when: datetime, direction: int) -> None:
        """A press or hand change near a schedule step may mean the step is at the wrong time.

        Warming up just before a warmer step, or cooling down just before a cooler one,
        says the step should come earlier. Doing the opposite of a step just after it
        says the step should come later. Enough consistent signals move the step.
        """
        points = sorted(
            p for off in (-1, 0, 1) for p in self._points(room, when.date() + timedelta(days=off))
        )
        best: tuple[float, str] | None = None
        for i in range(1, len(points)):
            at, temp, key = points[i]
            if temp == points[i - 1][1]:
                continue
            step = 1 if temp > points[i - 1][1] else -1
            gap = (when - at).total_seconds() / 60
            if abs(gap) > TIMING_WINDOW_MIN:
                continue
            if (gap < 0 and direction == step) or (gap > 0 and direction == -step):
                if best is None or abs(gap) < abs(best[0]):
                    best = (gap, key)
        if best is None:
            return
        gap, key = best
        horizon = when - TIMING_KEEP
        room.timing = [
            e for e in room.timing if datetime.fromisoformat(e["time"]) > horizon
        ] + [{"time": when.isoformat(timespec="minutes"), "key": key, "shift": round(gap)}]
        room.timing = room.timing[-40:]
        mine = [e["shift"] for e in room.timing if e["key"] == key]
        if len(mine) < TIMING_NEEDED:
            return
        recent = mine[-TIMING_NEEDED:]
        if not (all(v < 0 for v in recent) or all(v > 0 for v in recent)):
            return
        typical = sorted(abs(v) for v in recent)[len(recent) // 2]
        if typical < TIMING_MIN_SHIFT:
            return
        sign = -1 if recent[0] < 0 else 1
        move = sign * max(TIMING_STEP, round(typical / TIMING_STEP) * TIMING_STEP)
        current = room.time_shift.get(key, 0)
        new = max(-TIMING_LIMIT, min(TIMING_LIMIT, current + move))
        if new == current:
            return
        room.time_shift[key] = new
        if not new:
            room.time_shift.pop(key)
        room.timing = [e for e in room.timing if e["key"] != key]
        name = key.split(" ")[-1]
        self._auto_note(
            room, now=when,
            text=f"the {name} step now comes {abs(new - current)} min {'earlier' if new < current else 'later'}"
            f" (from {len(recent)} similar hand changes and presses)",
        )

    def _auto_note(self, room: Room, now: datetime, text: str) -> None:
        entry: dict[str, Any] = {"time": now.isoformat(timespec="minutes"), "text": text}
        changed = self._take_changes(room)
        if changed:
            entry["changed"] = changed
        room.auto_log = (room.auto_log + [entry])[-AUTO_LOG_SIZE:]
        self._store.async_delay_save(self._data, SAVE_DELAY_S)
        _LOGGER.info("%s: %s", room.name, text)

    def _in_warm_up(self, room: Room, when: datetime) -> bool:
        """Was the room, at that moment, in the run-up to a warmer part of the day?"""
        scheduled = self._scheduled_at(room, when)
        following = [(at, temp) for at, temp in self.timeline(room, when) if at > when][:1]
        if scheduled is None or not following or following[0][1] <= scheduled:
            return False
        lead = room.lead_hours if room.lead_hours is not None else FALLBACK_LEAD_H
        return following[0][0] - when <= timedelta(hours=lead)

    async def async_set_target(self, room: Room, temp: float) -> None:
        """The temperature was asked for on the room's own thermostat: a hand change."""
        temp = _round_target(temp)
        if room.target is not None and abs(temp - room.target) < 0.25:
            return
        self._hand_change(room, dt_util.now(), temp, room.target)
        await self._async_hold(room, temp)
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    async def _async_hold(self, room: Room, temp: float) -> None:
        """Hold a room at a temperature until its next schedule change, as a manual change would."""
        async with self._lock:
            now = dt_util.now()
            upcoming = [at for at, _ in self.timeline(room, now) if at > now]
            room.override_until = upcoming[0] if upcoming else now + OVERRIDE_FALLBACK
            room.target = room.setpoint = _round_target(temp)
            room.easing = False
            room.reason = "manual override"
            room.keep_warm_hours = None
            self._store.async_delay_save(self._data, SAVE_DELAY_S)
            state = self.hass.states.get(room.climate)
            if self.enabled and state is not None and state.state not in BAD_STATES and not room.cycle:
                self._unchecked.discard(room.slug)
                await self._async_write(room, state, now)

    def keep_warm_target(self, room: Room, now: datetime) -> float | None:
        """The warmest the room's schedule has it today (with what it has learnt), or on
        its nearest day with a schedule; never cooler than it is meant to be now."""
        points = self.timeline(room, now)
        today = [temp for at, temp in points if at.date() == now.date()]
        warmest = max(today or [temp for _, temp in points] or [room.target or room.setback])
        return _round_target(max(warmest, room.target or warmest))

    async def async_keep_warm(self, room: Room, hours: int) -> None:
        """Hold the room at its warmest scheduled temperature for some hours, through any
        schedule change, away or unoccupied. Nothing is learnt from it; "resume schedule",
        a change by hand or hours 0 ends it."""
        if not hours:
            if room.keep_warm_hours:
                await self.async_resume(room)
            return
        async with self._lock:
            now = dt_util.now()
            room.override_until = now + timedelta(hours=hours)
            room.target = room.setpoint = self.keep_warm_target(room, now)
            room.keep_warm_hours = int(hours)
            room.easing = False
            room.reason = REASON_KEEP_WARM
            self._store.async_delay_save(self._data, SAVE_DELAY_S)
            _LOGGER.info("%s kept warm at %.1f until %s", room.name, room.target, _when(room.override_until))
            state = self.hass.states.get(room.climate)
            if self.enabled and state is not None and state.state not in BAD_STATES and not room.cycle:
                self._unchecked.discard(room.slug)
                await self._async_write(room, state, now)
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        await self.async_tick()

    async def async_resume(self, room: Room) -> None:
        """Drop a manual override (or hand-set Off) and go back to the plan now."""
        room.override_until = None
        room.keep_warm_hours = None
        room.resume_requested = True
        _LOGGER.info("%s resumed its schedule", room.name)
        await self.async_tick()

    def _take_changes(self, room: Room) -> dict[str, Any]:
        """What the room's learnt settings changed by since the last lesson was logged."""
        before, after = room.seen, lesson_state(room)
        room.seen = after
        if before is None:
            return {}
        changed: dict[str, Any] = {}
        for field in LESSON_DICTS:
            diff = {
                key: [before[field].get(key), after[field].get(key)]
                for key in set(before[field]) | set(after[field])
                if before[field].get(key) != after[field].get(key)
            }
            if diff:
                changed[field] = diff
        for field in LESSON_NUMBERS + LESSON_VALUES:
            if before[field] != after[field]:
                changed[field] = [before[field], after[field]]
        return changed

    def _add_feedback(self, room: Room, entry: dict[str, Any]) -> None:
        changed = entry.pop("changed", None)
        if changed is None:
            changed = self._take_changes(room)
        if changed:
            entry["changed"] = changed
        room.feedback_log = (room.feedback_log + [entry])[-FEEDBACK_LOG_SIZE:]

    @staticmethod
    def lesson_id(room: Room, item: dict[str, Any]) -> str:
        if item.get("id"):
            return str(item["id"])
        text = item.get("text") or item.get("action") or ""
        return hashlib.sha1(f"{room.slug}|{item.get('time')}|{text}".encode()).hexdigest()[:8]

    def lessons_since(self, since: datetime) -> list[tuple[datetime, Room, dict[str, Any]]]:
        """Everything learnt since then, oldest first, leaving out what was undone."""
        found = []
        for room in self.rooms.values():
            for item in room.auto_log + room.feedback_log:
                at = dt_util.parse_datetime(item.get("time") or "")
                if at is not None and at > since and lesson_text(item) and not item.get("undone"):
                    found.append((at, room, item))
        return sorted(found, key=lambda found: found[0])

    @staticmethod
    def _guess_changes(room: Room, item: dict[str, Any]) -> dict[str, Any]:
        """For lessons logged before changes were recorded: read it from the words."""
        found = re.search(r"target by ([+-]?[\d.]+)C", lesson_text(item))
        period = item.get("period")
        moved = re.search(r"starts (\d+) min (later|earlier)", lesson_text(item))
        if moved is not None:
            step = int(moved.group(1)) / 60 * (1 if moved.group(2) == "earlier" else -1)
            return {"extra_lead": [round(room.extra_lead - step, 4), room.extra_lead]}
        if found is None or period is None:
            return {}
        now = room.comfort.get(period, 0.0)
        return {"comfort": {period: [round(now - float(found.group(1)), 2), now]}}

    def _change_back(self, room: Room, changed: dict[str, Any]) -> bool:
        undid = False
        for field in LESSON_DICTS:
            values = getattr(room, field)
            limit = COMFORT_LIMIT if field == "comfort" else TIMING_LIMIT
            for key, (old, new) in (changed.get(field) or {}).items():
                ok, value = _reverted(values.get(key), old, new, numeric=True)
                if not ok:
                    continue
                value = max(-limit, min(limit, value or 0))
                if field == "time_shift":
                    value = int(round(value))
                if value:
                    values[key] = value
                else:
                    values.pop(key, None)
                undid = True
        for field in LESSON_NUMBERS + LESSON_VALUES:
            if field not in changed:
                continue
            old, new = changed[field]
            ok, value = _reverted(getattr(room, field), old, new, field in LESSON_NUMBERS)
            if not ok:
                continue
            if field == "ramp_ahead":
                value = max(RAMP_MIN, min(RAMP_MAX, value))
            setattr(room, field, value)
            undid = True
        return undid

    def undo_lesson(self, lesson_id: str) -> str | None:
        """Take back one lesson: what it changed, and its weight as evidence later on."""
        now = dt_util.now()
        for room in self.rooms.values():
            for item in room.auto_log + room.feedback_log:
                if self.lesson_id(room, item) != lesson_id:
                    continue
                text = lesson_text(item)
                if item.get("undone"):
                    return f"{room.name}: {text} (already undone)"
                changed = item.get("changed") or self._guess_changes(room, item)
                undid = self._change_back(room, changed) if changed else False
                item["id"] = lesson_id
                item["undone"] = now.isoformat(timespec="minutes")
                item["text" if "text" in item else "action"] = f"{text} (undone)"
                if "feeling" in item:
                    # No longer counts towards repeats, one-offs or a step's timing.
                    item["feeling"] = "undone"
                    item.pop("undo", None)
                    room.timing = [e for e in room.timing if e.get("time") != item.get("time")]
                at = dt_util.parse_datetime(item.get("time") or "")
                if (
                    "by hand" in text and room.override_until is not None
                    and at is not None and now - at < UNDO_HOLD
                ):
                    room.override_until = None
                    room.keep_warm_hours = None
                    room.resume_requested = True
                room.seen = lesson_state(room)
                _LOGGER.info("%s: undid '%s'", room.name, text)
                return f"{room.name}: {text}" + ("" if undid else " (it had changed no setting)")
        return None

    async def async_undo(self, lesson_ids: list[str]) -> list[str]:
        done = [text for text in map(self.undo_lesson, lesson_ids) if text]
        if done:
            await self._async_save()
            await self.async_tick()
        return done

    async def async_undo_in_room(self, room: Room, when: datetime | None) -> str | None:
        """Undo the room's latest lesson, or the one learnt nearest a given time."""
        items = [
            (at, item) for item in room.auto_log + room.feedback_log
            if not item.get("undone") and lesson_text(item)
            and (at := dt_util.parse_datetime(item.get("time") or "")) is not None
        ]
        if not items:
            return None
        if when is None:
            _, item = max(items, key=lambda pair: pair[0])
        else:
            when = dt_util.as_utc(when if when.tzinfo else when.replace(tzinfo=dt_util.get_default_time_zone()))
            gap, item = min(((abs(at - when), item) for at, item in items), key=lambda pair: pair[0])
            if gap > timedelta(minutes=30):
                return None
        done = await self.async_undo([self.lesson_id(room, item)])
        return done[0] if done else None

    async def async_reset_feedback(self, room: Room) -> None:
        room.comfort = {}
        room.extra_lead = 0.0
        room.feedback_log = []
        room.trial = None
        room.floors = {}
        room.tried = {}
        room.time_shift = {}
        room.timing = []
        room.auto_log = []
        await self._async_save()
        await self.async_tick()

    async def _async_conditions_at(self, room: Room, when: datetime) -> tuple[float | None, float | None]:
        """Valve-reported temperature and setpoint at a moment."""
        if room.cycle:
            return room.true_temp, room.target
        if dt_util.now() - when < timedelta(minutes=10):
            state = self.hass.states.get(room.climate)
            estimate = room.learner.estimate
            temp = estimate if estimate is not None else room.learner.last_temp
            return temp, _float(state.attributes.get(ATTR_TEMPERATURE)) if state else None
        states = await get_instance(self.hass).async_add_executor_job(
            partial(
                history.get_significant_states, self.hass,
                when - timedelta(hours=6), when + timedelta(seconds=1),
                entity_ids=[room.climate], significant_changes_only=True,
            )
        )
        temp = target = None
        for state in states.get(room.climate, []):
            if state.last_updated > when or state.state in BAD_STATES:
                continue
            value = _float(state.attributes.get("current_temperature"))
            temp = value if value is not None else temp
            value = _float(state.attributes.get(ATTR_TEMPERATURE))
            target = value if value is not None else target
        return temp, target

    # ---- learning from history ------------------------------------------

    async def _async_bootstrap(self, rooms: list[Room]) -> None:
        end = dt_util.utcnow()
        start = end - timedelta(days=self.history_days)
        recorder = get_instance(self.hass)
        rooms = [r for r in rooms if r.zone is not None]
        zone_entities = {self.zones[r.zone]: r.zone for r in rooms}
        ids = [r.climate for r in rooms] + list(zone_entities)
        _LOGGER.info("Learning %d rooms from %d days of history", len(rooms), self.history_days)
        try:
            states = await recorder.async_add_executor_job(
                partial(
                    history.get_significant_states, self.hass, start, end,
                    entity_ids=ids, significant_changes_only=True,
                )
            )
            weather = await recorder.async_add_executor_job(
                partial(
                    history.get_significant_states, self.hass, start, end,
                    entity_ids=[self.weather], significant_changes_only=False,
                )
            )
        except Exception:  # noqa: BLE001 - history is optional, live learning carries on
            _LOGGER.exception("Could not read heating history; learning from live data only")
            return

        events: list[tuple[float, str, Any, Any]] = []
        for state in weather.get(self.weather, []):
            value = _float(state.attributes.get(ATTR_TEMPERATURE))
            if value is not None:
                events.append((state.last_updated.timestamp(), "outdoor", None, value))
                events.append(
                    (state.last_updated.timestamp(), "sky", None, weather_sky(state.state, state.attributes))
                )
        stamp = start.timestamp() if hasattr(start, "timestamp") else float(start)
        while stamp < end.timestamp():
            events.append((stamp, "skytick", None, None))
            stamp += 1800
        for entity, zone in zone_entities.items():
            for state in states.get(entity, []):
                if state.state not in BAD_STATES:
                    events.append((state.last_updated.timestamp(), "zone", zone, state.state == STATE_ON))
        for room in rooms:
            for state in states.get(room.climate, []):
                if state.state in BAD_STATES:
                    continue
                when = state.last_updated.timestamp()
                opening = _float(state.attributes.get("valve"))
                if opening is not None:
                    events.append((when, "valve", room, opening / 100))
                value = _float(state.attributes.get("current_temperature"))
                if value is not None:
                    events.append((when, "temp", room, value))
        events.sort(key=lambda e: e[0])

        learners = {room.slug: RoomLearner() for room in rooms}
        zone_on = dict.fromkeys(self.zones, False)
        valve = {room.slug: 0.0 for room in rooms}
        last_temp: dict[str, float] = {}
        history_sky = self.sky
        lat, lon = self.hass.config.latitude, self.hass.config.longitude
        for when, kind, key, value in events:
            if kind == "sky":
                history_sky = value
            if kind in ("sky", "skytick"):
                sun = sun_height(lat, lon, when) * history_sky[0]
                for learner in learners.values():
                    learner.set_sky(when, sun, history_sky[1])
            elif kind == "outdoor":
                for learner in learners.values():
                    learner.set_outdoor(when, value)
            elif kind == "zone":
                zone_on[key] = value
                for room in rooms:
                    if room.zone == key:
                        learners[room.slug].set_valve(when, valve[room.slug] if value else 0.0)
            elif kind == "valve":
                valve[key.slug] = value
                learners[key.slug].set_valve(when, value if zone_on[key.zone] else 0.0)
            elif last_temp.get(key.slug) != value:
                last_temp[key.slug] = value
                learners[key.slug].observe(when, value)

        now = dt_util.now().timestamp()
        for room in rooms:
            learner = learners[room.slug]
            if self.outdoor is not None:
                learner.set_outdoor(now, self.outdoor)
            learner.set_sky(
                now, sun_height(lat, lon, now) * self.sky[0], self.sky[1]
            )
            learner.set_valve(now, self._effective_valve(room))
            room.learner = learner
            best = learner.model
            _LOGGER.info(
                "%s learnt from %d days of history: warm-up %.2f C/h, loss %.3f/h, "
                "gains %.2f C/h, radiator lag %.1fh, %d samples, reliable=%s",
                room.name, self.history_days, best.a, best.k, best.gains, best.lag,
                best.samples, learner.reliable,
            )
        await self._async_save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    async def _async_learn_valves(self, _now: datetime | None = None) -> None:
        """Learn from history how far above its setpoint each valve stops calling for heat."""
        end = dt_util.utcnow()
        start = end - timedelta(days=self.history_days)
        try:
            states = await get_instance(self.hass).async_add_executor_job(
                partial(
                    history.get_significant_states, self.hass, start, end,
                    entity_ids=[room.climate for room in self.rooms.values()],
                    significant_changes_only=True,
                )
            )
        except Exception:  # noqa: BLE001 - optional; valves are simply left uncorrected
            _LOGGER.exception("Could not read valve history")
            return
        for room in self.rooms.values():
            if room.valve is None:
                continue
            samples = [
                (
                    state.last_updated.timestamp(),
                    _float(state.attributes.get("current_temperature")),
                    _float(state.attributes.get(ATTR_TEMPERATURE)),
                    _float(state.attributes.get("valve")),
                )
                for state in states.get(room.climate, [])
                if state.state not in BAD_STATES
            ]
            gap = shut_gap(samples)
            if gap is not None:
                room.shut_gap = gap
        await self._async_save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    async def _async_save(self, _now: datetime | None = None) -> None:
        await self._store.async_save(self._data())

    @callback
    def _data(self) -> dict:
        return {
            "rooms": {slug: room.learner.as_dict() for slug, room in self.rooms.items()},
            "comfort": {slug: room.comfort_as_dict() for slug, room in self.rooms.items()},
            "written": self._written,
            "valve_gaps": {slug: room.shut_gap for slug, room in self.rooms.items()},
            "score": {
                "date": self.score_date,
                "yesterday": self.cold_yesterday,
                "cold": {slug: round(room.cold_hours, 3) for slug, room in self.rooms.items()},
                "energy": {s: round(r.energy, 4) for s, r in self.rooms.items() if r.power},
                "energy_yesterday": {s: r.energy_yesterday for s, r in self.rooms.items() if r.power},
            },
        }
