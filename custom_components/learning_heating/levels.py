"""Learning how hard a heat pump needs to run.

A heat pump uses less energy when it is asked for no more than the room needs. How much
that is depends on the weather: on a mild day a low setting is plenty, in a cold snap
only full output keeps up.

So each spell starts at the output learnt for weather like today's. If the room is not
getting there, the output is stepped up during the spell, and next time in such weather
starts higher; that weather then does not go back to the output that failed for a
fortnight. If spells at an output keep reaching the room's temperature quickly, it was
more than needed, and next time starts lower. A room far below its target, as at the start of a morning warm-up,
gets full output.

Someone who finds the room too hot while it is still below its target is feeling the
heating itself, not the temperature: while the room is in use the output is then kept
at or below a learnt cap, which "too cold" raises again. Warm-ups before the room is
wanted are not capped.

Each spell at one output also measures how much it warmed the room per kWh, against
what the room would have done without heat. Where a neighbouring output has clearly
done better, it is started at instead, so the choice follows the unit's measured
efficiency as well as what keeps up.
"""
from __future__ import annotations

import math
from typing import Any

BIN_C = 3.0            # outdoor temperatures within 3 degC count as the same weather
FAR_GAP = 1.5          # this far below target: full output
STEP_UP_MIN = 20       # minutes at an output without getting there before stepping up
SHORT_SPELL_MIN = 20   # there this soon at an output (spells last at least 15) means more than needed
SHORT_NEEDED = 2       # short spells in a row before starting lower
DEFAULT_LEVEL = 1
VERSION = 3            # what the outputs are; a new set of outputs starts learning afresh
FLOOR_DAYS = 14        # how long an output that failed stays ruled out for that weather
EFF_WEIGHT = 0.2       # how fast each output's measured warmth per kWh follows new spells
EFF_SPELLS = 5         # spells measured at an output before its efficiency counts
EFF_BETTER = 1.1       # a neighbouring output must do this much better to be preferred


def weather_bin(outdoor: float | None) -> str:
    if outdoor is None:
        return "unknown"
    return str(int(math.floor(outdoor / BIN_C) * BIN_C))


class LevelLearner:
    """Which output each kind of weather needs, learnt from how spells went."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.table: dict[str, int] = {}
        self.short: dict[str, int] = {}
        self.floor: dict[str, tuple[int, str]] = {}
        self.cap: int | None = None   # most output while the room is in use, learnt from presses
        self.eff: dict[str, list[float]] = {}   # output -> [degC per kWh, spells measured]

    @property
    def top(self) -> int:
        return self.count - 1

    def learnt(self, outdoor: float | None) -> int:
        return min(self.top, self.table.get(weather_bin(outdoor), DEFAULT_LEVEL))

    def ceiling(self, in_use: bool) -> int:
        return min(self.top, self.cap) if in_use and self.cap is not None else self.top

    def start(
        self, outdoor: float | None, gap: float, in_use: bool = False, today: str | None = None,
    ) -> tuple[int, bool]:
        """Output to start a spell at, and whether it is a warm-up from well below target."""
        ceiling = self.ceiling(in_use)
        if gap >= FAR_GAP:
            return ceiling, True
        level = self.learnt(outdoor)
        lowest = self._floor(weather_bin(outdoor), today)
        mine = self.efficiency(level)
        best = mine
        for other in (level - 1, level + 1):
            seen = self.efficiency(other)
            if lowest <= other <= ceiling and seen is not None and (
                mine is None or seen >= EFF_BETTER * mine
            ) and (best is None or seen > best):
                level, best = other, seen
        return min(level, ceiling), False

    def step_up(
        self, level: int, minutes_at_level: float, rising_short: bool, in_use: bool = False,
    ) -> bool:
        """Raise the output during a spell that is not getting the room there."""
        return level < self.ceiling(in_use) and minutes_at_level >= STEP_UP_MIN and rising_short

    def efficiency(self, level: int) -> float | None:
        seen = self.eff.get(str(level))
        return seen[0] if seen and seen[1] >= EFF_SPELLS else None

    def measured(self, level: int, per_kwh: float) -> None:
        """A spell at one output warmed the room this much per kWh."""
        seen = self.eff.get(str(level))
        if seen is None:
            self.eff[str(level)] = [per_kwh, 1]
        else:
            self.eff[str(level)] = [seen[0] + EFF_WEIGHT * (per_kwh - seen[0]), seen[1] + 1]

    def gentler(self, level: int | None) -> int | None:
        """Too hot while below target: cap the output one below what it is or could be."""
        now = level if level is not None else self.ceiling(True)
        new = max(0, min(now, self.ceiling(True)) - 1)
        if new == self.ceiling(True) and new == 0 and self.cap == 0:
            return None
        self.cap = new
        return new

    def stronger(self) -> int | None:
        """Too cold while held back: allow one more output, up to no cap at all."""
        if self.cap is None:
            return None
        self.cap += 1
        if self.cap >= self.top:
            self.cap = None
        return self.ceiling(True)

    def _floor(self, key: str, today: str | None) -> int:
        level, since = self.floor.get(key, (0, ""))
        if today and since:
            from datetime import date
            try:
                if (date.fromisoformat(today) - date.fromisoformat(since)).days > FLOOR_DAYS:
                    return 0
            except ValueError:
                return 0
        return level

    def spell_done(
        self, outdoor: float | None, start_level: int, end_level: int, minutes: float,
        warm_up: bool, today: str | None = None,
    ) -> str | None:
        """Learn from a finished spell; say what changed, if anything."""
        if warm_up:
            return None
        key = weather_bin(outdoor)
        before = self.table.get(key, DEFAULT_LEVEL)
        if end_level > start_level:
            self.table[key] = min(self.top, max(before, end_level))
            self.floor[key] = (start_level + 1, today or "")
            self.short[key] = 0
        elif minutes < SHORT_SPELL_MIN and start_level > self._floor(key, today):
            self.short[key] = self.short.get(key, 0) + 1
            if self.short[key] >= SHORT_NEEDED:
                self.table[key] = start_level - 1
                self.short[key] = 0
        else:
            self.short[key] = 0
        after = self.table.get(key, DEFAULT_LEVEL)
        if after == before:
            return None
        way = "more" if after > before else "less"
        return f"with {key}° to {int(key) + int(BIN_C)}° outside, starts with {way} output (level {after + 1} of {self.count})" if key != "unknown" else f"starts with {way} output (level {after + 1} of {self.count})"

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": VERSION, "table": self.table, "short": self.short,
            "floor": {k: list(v) for k, v in self.floor.items()},
            "cap": self.cap, "eff": self.eff,
        }

    def load(self, data: dict[str, Any] | None) -> None:
        data = data or {}
        if data.get("version") != VERSION:
            return
        self.floor = {
            str(k): (max(0, min(self.top, int(v[0]))), str(v[1]))
            for k, v in data.get("floor", {}).items()
        }
        self.table = {str(k): max(0, min(self.top, int(v))) for k, v in data.get("table", {}).items()}
        self.short = {str(k): int(v) for k, v in data.get("short", {}).items()}
        cap = data.get("cap")
        self.cap = None if cap is None else max(0, min(self.top, int(cap)))
        self.eff = {
            str(k): [float(v[0]), int(v[1])] for k, v in (data.get("eff") or {}).items()
            if isinstance(v, list) and len(v) == 2
        }
