"""Room thermal model learnt online from sparse temperature reports.

    dR/dt = (u - R) / lag                 radiator warmth, lagging the valve
    dT/dt = a * R + g + s * sun + e * P   air temperature: warmed by the heating, by steady
            - (k + kw * wind) * (T - T_out)    gains, the sun and other equipment, cooled
            - h * (T - F)                      by the outside and by the building
    dF/dt = (T - F) / tau                 the building's fabric, slowly following the air

u is the effective valve opening (0..1, zero while the zone pump is off), a the
warm-up rate with a fully hot radiator (degC/h), k the heat-loss coefficient
(1/h) and g steady gains from sun, people and appliances (degC/h). `sun` (0..1) is the
sun's height times how clear the sky is, so s is the warmth the room gets from full sun;
`wind` is the wind speed in units of 10 km/h, so kw is how much a breeze adds to the heat
loss. Where a room's other electrical load is measured (`gains_power`, P in kW), e is the
warmth per kW of it: computers and the like heat a small room.

F is the temperature of the walls, floor and furniture. Air warms quickly while the
heating runs and then settles towards F; F itself moves over hours. A well-insulated
room with heavy fabric therefore warms quickly and cools slowly, which one temperature
alone cannot describe. h is how strongly the air is pulled towards the fabric (1/h);
h = 0 is a room whose fabric does not matter.

With the radiator lag and the fabric's time constant fixed, integrating between two
reports gives one linear sample in (a, k, g, s, kw, e, h) however far apart the reports
are, fitted by recursive least squares. A few lags and fabric time constants are learnt
side by side and the best-predicting pair is used.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field

LAGS_H = (0.0, 0.25, 0.5, 1.5)
FABRIC_TAUS_H = (3.0, 12.0)
DEFAULT_LAG_H = 0.5
DEFAULT_TAU_H = 12.0
FABRIC_KEEP_S = 12 * 3600   # a saved fabric temperature older than this is not trusted
BOUNDS = (
    (0.1, 15.0), (0.01, 1.0), (-0.5, 2.0), (0.0, 3.0), (0.0, 0.3), (0.0, 10.0), (0.0, 5.0),
)
INITIAL = (1.5, 0.08, 0.0, 0.0, 0.0, 0.0, 0.0)
INITIAL_VARIANCE = (4.0, 0.01, 0.1, 0.5, 0.0004, 4.0, 1.0)
N = len(INITIAL)
FORGETTING = 0.997
MIN_INTERVAL_H = 0.15
MAX_INTERVAL_H = 6.0
MAX_ERROR = 1.5
TRAINED_SAMPLES = 20
STEP_H = 1 / 12
FABRIC_STEPS = 12

OutdoorFn = Callable[[float], float]


def _lag(r: float, u: float, hours: float, tau: float) -> tuple[float, float]:
    """Radiator state after `hours` at constant valve u, and its integral over the period."""
    if tau <= 0:
        return u, u * hours
    decay = math.exp(-hours / tau)
    return u + (r - u) * decay, u * hours + (r - u) * tau * (1 - decay)


def fabric_between(
    fabric: float, start: float, end: float, hours: float, tau: float
) -> tuple[float, float]:
    """The fabric's temperature after `hours` of air going steadily from start to end,
    and its mean over the period."""
    if hours <= 0:
        return fabric, fabric
    dt = hours / FABRIC_STEPS
    decay = 1 - math.exp(-dt / tau)
    total = 0.0
    for i in range(FABRIC_STEPS):
        air = start + (end - start) * (i + 0.5) / FABRIC_STEPS
        before = fabric
        fabric += (air - fabric) * decay
        total += (before + fabric) / 2
    return fabric, total / FABRIC_STEPS


@dataclass
class RoomModel:
    lag: float = DEFAULT_LAG_H
    tau: float = DEFAULT_TAU_H
    theta: list[float] = field(default_factory=lambda: list(INITIAL))
    p: list[list[float]] = field(
        default_factory=lambda: [
            [INITIAL_VARIANCE[i] if i == j else 0.0 for j in range(N)] for i in range(N)
        ]
    )
    samples: int = 0
    mse: float | None = None

    @property
    def a(self) -> float:
        return self.theta[0]

    @property
    def k(self) -> float:
        return self.theta[1]

    @property
    def gains(self) -> float:
        return self.theta[2]

    @property
    def sun_gain(self) -> float:
        return self.theta[3]

    @property
    def wind_loss(self) -> float:
        return self.theta[4]

    @property
    def equip_gain(self) -> float:
        return self.theta[5]

    @property
    def fabric_pull(self) -> float:
        return self.theta[6]

    @property
    def trained(self) -> bool:
        return self.samples >= TRAINED_SAMPLES

    @property
    def rms_error(self) -> float | None:
        return None if self.mse is None else math.sqrt(self.mse)

    def update(
        self, x_heat: float, x_loss: float, hours: float, rise: float,
        x_sun: float = 0.0, x_wind: float = 0.0, x_equip: float = 0.0, x_fabric: float = 0.0,
    ) -> float:
        """RLS step for
        rise = a*x_heat - k*x_loss + g*hours + s*x_sun - kw*x_wind + e*x_equip - h*x_fabric.

        Returns the a-priori error."""
        phi = (x_heat, -x_loss, hours, x_sun, -x_wind, x_equip, -x_fabric)
        p = self.p
        p_phi = [sum(p[i][j] * phi[j] for j in range(N)) for i in range(N)]
        denom = FORGETTING + sum(phi[i] * p_phi[i] for i in range(N))
        gain = [v / denom for v in p_phi]
        error = rise - sum(self.theta[i] * phi[i] for i in range(N))
        clipped = max(-MAX_ERROR, min(MAX_ERROR, error))
        for i in range(N):
            lo, hi = BOUNDS[i]
            self.theta[i] = max(lo, min(hi, self.theta[i] + gain[i] * clipped))
        self.p = [
            [(p[i][j] - gain[i] * p_phi[j]) / FORGETTING for j in range(N)]
            for i in range(N)
        ]
        if self.samples >= 5:
            sq = min(error * error, 9.0)
            self.mse = sq if self.mse is None else 0.97 * self.mse + 0.03 * sq
        self.samples += 1
        return error

    def step(
        self, temp: float, radiator: float, hours: float, u: float, outdoor: float,
        sun: float = 0.0, wind: float = 0.0, equip: float = 0.0, fabric: float | None = None,
    ) -> tuple[float, float, float]:
        """Air temperature, radiator warmth and fabric temperature after `hours`."""
        if fabric is None:
            fabric = temp
        radiator_end, heat = _lag(radiator, u, hours, self.lag)
        mean_radiator = heat / hours if hours > 0 else radiator
        k = self.k + self.wind_loss * wind
        h = self.fabric_pull
        warmth = self.a * mean_radiator + self.gains + self.sun_gain * sun + self.equip_gain * equip
        equilibrium = (warmth + k * outdoor + h * fabric) / (k + h)
        end = equilibrium + (temp - equilibrium) * math.exp(-(k + h) * hours)
        fabric += ((temp + end) / 2 - fabric) * (1 - math.exp(-hours / self.tau))
        return end, radiator_end, fabric

    def simulate(
        self, temp: float, radiator: float, hours: float, u: float, outdoor_at: OutdoorFn,
        sun_at: OutdoorFn | None = None, wind_at: OutdoorFn | None = None, equip: float = 0.0,
        fabric: float | None = None,
    ) -> float:
        elapsed = 0.0
        while elapsed < hours:
            dt = min(STEP_H, hours - elapsed)
            mid = elapsed + dt / 2
            temp, radiator, fabric = self.step(
                temp, radiator, dt, u, outdoor_at(mid),
                sun_at(mid) if sun_at else 0.0, wind_at(mid) if wind_at else 0.0, equip, fabric,
            )
            elapsed += dt
        return temp

    def hours_to_reach(
        self,
        temp: float,
        radiator: float,
        target: float,
        outdoor_at: OutdoorFn,
        max_hours: float,
        sun_at: OutdoorFn | None = None,
        wind_at: OutdoorFn | None = None,
        equip: float = 0.0,
        fabric: float | None = None,
    ) -> float | None:
        """Hours of full heating needed to reach target, or None if not within max_hours."""
        elapsed = 0.0
        while temp < target:
            if elapsed >= max_hours:
                return None
            mid = elapsed + STEP_H / 2
            temp, radiator, fabric = self.step(
                temp, radiator, STEP_H, 1.0, outdoor_at(mid),
                sun_at(mid) if sun_at else 0.0, wind_at(mid) if wind_at else 0.0, equip, fabric,
            )
            elapsed += STEP_H
        return elapsed

    def as_dict(self) -> dict:
        return {
            "lag": self.lag,
            "tau": self.tau,
            "theta": self.theta,
            "p": self.p,
            "samples": self.samples,
            "mse": self.mse,
        }

    @classmethod
    def from_dict(cls, data: dict, tau: float | None = None) -> RoomModel:
        theta = list(data["theta"])
        p = [list(row) for row in data["p"]]
        # Models saved before later terms existed have fewer parameters; the new ones
        # start where they change nothing (no sun, wind, equipment or fabric effect).
        known = len(theta)
        if known < N:
            theta += list(INITIAL[known:])
            p = [
                (p[i][:known] if i < known else [0.0] * known)
                + [0.0] * (N - known)
                for i in range(N)
            ]
            for i in range(known, N):
                p[i][i] = INITIAL_VARIANCE[i]
        return cls(
            lag=data["lag"],
            tau=tau if tau is not None else data.get("tau", DEFAULT_TAU_H),
            theta=theta,
            p=p,
            samples=data["samples"],
            mse=data.get("mse"),
        )


class Tracker:
    """Integrates valve and outdoor temperature between temperature reports for one model."""

    def __init__(self, model: RoomModel) -> None:
        self.model = model
        self.u = 0.0
        self.radiator = 0.0
        self.outdoor: float | None = None
        self.time: float | None = None
        self.last_temp: float | None = None
        self.last_temp_time: float | None = None
        # The report the current sample runs from. A sensor reporting every few minutes
        # moves the latest report on without ending the sample, so a warm-up of many
        # small steps still teaches the model how fast the room warms.
        self.anchor_temp: float | None = None
        self.anchor_time: float | None = None
        self.anchor_fabric: float | None = None
        self.estimate: float | None = None
        self.fabric: float | None = None      # the fabric now, carried along with the estimate
        self.sun = 0.0
        self.wind = 0.0
        self.equip = 0.0      # other electrical load in the room, kW
        self._equip_integral = 0.0
        self._heat = 0.0
        self._outdoor_integral = 0.0
        self._sun_integral = 0.0
        self._wind_integral = 0.0
        self._covered = 0.0

    def advance(self, now: float) -> None:
        if self.time is not None and now > self.time:
            hours = (now - self.time) / 3600
            if self.last_temp is not None and self.outdoor is not None:
                done = 0.0
                while done < hours:
                    dt = min(STEP_H, hours - done)
                    self.estimate, _, self.fabric = self.model.step(
                        self.estimate, _lag(self.radiator, self.u, done, self.model.lag)[0], dt,
                        self.u, self.outdoor, self.sun, self.wind, self.equip, self.fabric,
                    )
                    done += dt
                self._outdoor_integral += self.outdoor * hours
                self._equip_integral += self.equip * hours
                self._sun_integral += self.sun * hours
                self._wind_integral += self.wind * hours
                self._covered += hours
            self.radiator, heat = _lag(self.radiator, self.u, hours, self.model.lag)
            self._heat += heat
        if self.time is None or now > self.time:
            self.time = now

    def set_valve(self, now: float, u: float) -> None:
        self.advance(now)
        self.u = u

    def set_outdoor(self, now: float, outdoor: float) -> None:
        self.advance(now)
        self.outdoor = outdoor

    def set_sky(self, now: float, sun: float, wind: float) -> None:
        self.advance(now)
        self.sun = sun
        self.wind = wind

    def set_equip(self, now: float, kw: float) -> None:
        self.advance(now)
        self.equip = kw

    def observe(self, now: float, temp: float) -> float | None:
        """Record a temperature report; returns the a-priori error if it produced a sample."""
        self.advance(now)
        error = None
        self.last_temp = temp
        self.last_temp_time = now
        self.estimate = temp
        if self.anchor_temp is None or self.anchor_time is None or self.anchor_fabric is None:
            if self.fabric is None:   # unless carried over from before a restart
                self.fabric = temp
        else:
            hours = (now - self.anchor_time) / 3600
            if hours < MIN_INTERVAL_H:
                return None
            fabric_end, fabric_mean = fabric_between(
                self.anchor_fabric, self.anchor_temp, temp, min(hours, MAX_INTERVAL_H * 2),
                self.model.tau,
            )
            if hours <= MAX_INTERVAL_H and self._covered >= 0.95 * hours:
                mean = (self.anchor_temp + temp) / 2
                outdoor_mean = self._outdoor_integral / self._covered
                x_loss = (mean - outdoor_mean) * hours
                wind_mean = self._wind_integral / self._covered
                error = self.model.update(
                    self._heat, x_loss, hours, temp - self.anchor_temp,
                    self._sun_integral, x_loss * wind_mean, self._equip_integral,
                    (mean - fabric_mean) * hours,
                )
            self.fabric = fabric_end
        self.anchor_temp = temp
        self.anchor_time = now
        self.anchor_fabric = self.fabric
        self._heat = 0.0
        self._outdoor_integral = 0.0
        self._sun_integral = 0.0
        self._wind_integral = 0.0
        self._equip_integral = 0.0
        self._covered = 0.0
        return error


class RoomLearner:
    """Learns one model per candidate radiator lag and fabric time constant, and predicts
    with the best of them."""

    def __init__(
        self, models: list[RoomModel] | None = None, naive_mse: float | None = None
    ) -> None:
        self.models = models or [
            RoomModel(lag=lag, tau=tau) for lag in LAGS_H for tau in FABRIC_TAUS_H
        ]
        self.trackers = [Tracker(m) for m in self.models]
        self.naive_mse = naive_mse

    @property
    def reliable(self) -> bool:
        """True once the best model predicts reports better than assuming no change."""
        model = self.model
        return (
            model.trained
            and model.mse is not None
            and self.naive_mse is not None
            and model.mse < self.naive_mse
        )

    @property
    def best(self) -> Tracker:
        scored = [t for t in self.trackers if t.model.trained and t.model.mse is not None]
        if scored:
            return min(scored, key=lambda t: t.model.mse)
        return next(
            (t for t in self.trackers
             if t.model.lag == DEFAULT_LAG_H and t.model.tau == DEFAULT_TAU_H),
            self.trackers[0],
        )

    @property
    def model(self) -> RoomModel:
        return self.best.model

    @property
    def estimate(self) -> float | None:
        return self.best.estimate

    @property
    def last_temp(self) -> float | None:
        return self.trackers[0].last_temp

    @property
    def last_temp_time(self) -> float | None:
        return self.trackers[0].last_temp_time

    def advance(self, now: float) -> None:
        for t in self.trackers:
            t.advance(now)

    def set_valve(self, now: float, u: float) -> None:
        for t in self.trackers:
            t.set_valve(now, u)

    def set_outdoor(self, now: float, outdoor: float) -> None:
        for t in self.trackers:
            t.set_outdoor(now, outdoor)

    def set_sky(self, now: float, sun: float, wind: float) -> None:
        for t in self.trackers:
            t.set_sky(now, sun, wind)

    def set_equip(self, now: float, kw: float) -> None:
        for t in self.trackers:
            t.set_equip(now, kw)

    def observe(self, now: float, temp: float) -> None:
        first = self.trackers[0]
        if first.anchor_temp is not None and first.anchor_time is not None:
            hours = (now - first.anchor_time) / 3600
            if MIN_INTERVAL_H <= hours <= MAX_INTERVAL_H:
                sq = min((temp - first.anchor_temp) ** 2, 9.0)
                self.naive_mse = sq if self.naive_mse is None else 0.97 * self.naive_mse + 0.03 * sq
        for t in self.trackers:
            t.observe(now, temp)

    def hours_to_reach(
        self, target: float, outdoor_at: OutdoorFn, max_hours: float,
        sun_at: OutdoorFn | None = None, wind_at: OutdoorFn | None = None,
    ) -> float | None:
        best = self.best
        if best.estimate is None:
            return None
        return best.model.hours_to_reach(
            best.estimate, best.radiator, target, outdoor_at, max_hours, sun_at, wind_at,
            best.equip, best.fabric,
        )

    def predict(
        self, hours: float, u: float, outdoor_at: OutdoorFn,
        sun_at: OutdoorFn | None = None, wind_at: OutdoorFn | None = None,
    ) -> float | None:
        best = self.best
        if best.estimate is None:
            return None
        return best.model.simulate(
            best.estimate, best.radiator, hours, u, outdoor_at, sun_at, wind_at, best.equip,
            best.fabric,
        )

    def as_dict(self) -> dict:
        return {
            "models": [m.as_dict() for m in self.models], "naive_mse": self.naive_mse,
            "anchored": True,
            # The fabric's temperature is slow to learn again from the air alone, so it
            # outlives a restart.
            "fabric": [t.fabric for t in self.trackers], "fabric_at": self.trackers[0].time,
        }

    @classmethod
    def from_dict(cls, data: dict) -> RoomLearner:
        saved = data["models"]
        models = []
        for lag in LAGS_H:
            for tau in FABRIC_TAUS_H:
                # A model saved before the fabric existed seeds one per fabric time constant,
                # starting with no pull from the fabric, so nothing learnt is lost.
                match = next(
                    (m for m in saved if m["lag"] == lag and m.get("tau", tau) == tau), None
                )
                models.append(
                    RoomModel.from_dict(match, tau) if match else RoomModel(lag=lag, tau=tau)
                )
        learner = cls(models, data.get("naive_mse"))
        fabric, at = data.get("fabric"), data.get("fabric_at")
        if (
            isinstance(fabric, list) and len(fabric) == len(learner.trackers) and at is not None
            and 0 <= time.time() - float(at) <= FABRIC_KEEP_S
        ):
            for tracker, value in zip(learner.trackers, fabric):
                tracker.fabric = None if value is None else float(value)
        return learner
