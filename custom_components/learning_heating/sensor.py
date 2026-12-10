from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfEnergy, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_UPDATE
from .controller import HeatingController, Room


async def async_setup_platform(
    hass: HomeAssistant, config, async_add_entities: AddEntitiesCallback, discovery_info=None
) -> None:
    if discovery_info is None:
        return
    controller: HeatingController = hass.data[DOMAIN]
    entities: list[SensorEntity] = [ColdHoursSensor(controller)]
    for room in controller.rooms.values():
        entities += [
            TargetSensor(controller, room),
            TemperatureSensor(controller, room),
            WarmUpSensor(controller, room),
        ]
        if room.zone is None and room.power:
            entities.append(EnergySensor(controller, room))
    async_add_entities(entities)


class _RoomSensor(SensorEntity):
    _attr_should_poll = False
    key = ""

    def __init__(self, controller: HeatingController, room: Room) -> None:
        self.controller = controller
        self.room = room
        self._attr_unique_id = f"{DOMAIN}_{room.slug}_{self.key}"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self.async_write_ha_state)
        )


class TargetSensor(_RoomSensor):
    key = "target"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:thermostat-auto"

    def __init__(self, controller: HeatingController, room: Room) -> None:
        super().__init__(controller, room)
        self._attr_name = f"{room.name} heating target"

    @property
    def native_value(self) -> float | None:
        return self.room.target

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        room = self.room
        estimate = room.learner.estimate
        return {
            "summary": room.summary,
            "reason": room.reason,
            "occupied": room.occupied,
            "next_change": room.next_change.isoformat() if room.next_change else None,
            "next_target": room.next_target,
            "preheat_lead_minutes": round(room.lead_hours * 60) if room.lead_hours is not None else None,
            "override_until": room.override_until.isoformat() if room.override_until else None,
            "estimated_temperature": round(estimate, 1) if estimate is not None else None,
            "learnt_timing": room.learner.reliable,
            "comfort_adjustments": dict(room.comfort),
            "extra_preheat_minutes": round(room.extra_lead * 60),
            "night_floor_c": room.night_floor,
            "gentle_warm_up_c": room.ramp_ahead if room.bedroom and room.zone is not None else None,
            "last_feedback": room.feedback_log[-1]["action"] if room.feedback_log else None,
            "last_auto_change": room.auto_log[-1] if room.auto_log else None,
            "schedule_shifts": dict(room.time_shift),
            "rise_after_heat_c": room.cycle_coast,
            "output_level": room.cycle_level + 1 if room.cycle_level is not None else None,
            "output_levels_learnt": (
                {k: v + 1 for k, v in room.levels.table.items()} if room.levels else None
            ),
            "most_output_while_in_use": (
                room.levels.cap + 1 if room.levels and room.levels.cap is not None else None
            ),
            "warmth_per_kwh_by_output": (
                {str(int(k) + 1): {"c_per_kwh": round(v[0], 2), "spells": v[1]}
                 for k, v in room.levels.eff.items()} if room.levels else None
            ),
            "last_feedback_reply": _reply(room)[0],
            "last_feedback_at": _reply(room)[1],
            "feedback_count": len(room.feedback_log),
            "valve_setting": room.setpoint,
            "valve_shuts_above_setting_by": room.shut_gap,
            "valve_correction": room.valve_correction,
            "cold_hours_today": round(room.cold_hours, 1),
            "quiet_until": room.quiet_until.isoformat() if room.quiet_until else None,
            "follows": room.people or None,
            "trying_less": room.trial_summary,
            "left_alone_until": dict(room.floors),
            "boost_heater_on": room.boost_wanted if room.boost else None,
        }


class ColdHoursSensor(SensorEntity):
    """Room-hours today that rooms in use were more than a degree colder than wanted."""

    _attr_should_poll = False
    _attr_name = "Heating cold room hours today"
    _attr_unique_id = f"{DOMAIN}_cold_room_hours"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:snowflake-thermometer"

    def __init__(self, controller: HeatingController) -> None:
        self.controller = controller

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self.async_write_ha_state)
        )

    @property
    def native_value(self) -> float:
        return round(sum(room.cold_hours for room in self.controller.rooms.values()), 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rooms = {
            room.name: round(room.cold_hours, 1)
            for room in self.controller.rooms.values()
            if room.cold_hours >= 0.05
        }
        out = self.controller.out_since
        return {
            "rooms": rooms,
            "yesterday": self.controller.cold_yesterday,
            "everyone_out_since": out.isoformat() if out else None,
        }


class EnergySensor(_RoomSensor):
    """Estimated electricity used today by a room's own heaters, from their rated power."""

    key = "energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_icon = "mdi:lightning-bolt"

    def __init__(self, controller: HeatingController, room: Room) -> None:
        super().__init__(controller, room)
        self._attr_name = f"{room.name} heating energy today"

    @property
    def native_value(self) -> float:
        return round(self.room.energy, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        room = self.room
        price = self.controller.energy_price

        def cost(kwh: float | None) -> float | None:
            return round(kwh * price, 2) if price is not None and kwh is not None else None

        return {
            "estimated": True,
            "yesterday": room.energy_yesterday,
            "cost_today": cost(room.energy),
            "cost_yesterday": cost(room.energy_yesterday),
            "power_now_w": round(self.controller.heater_watts(room)),
        }


class TemperatureSensor(_RoomSensor):
    key = "temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, controller: HeatingController, room: Room) -> None:
        super().__init__(controller, room)
        self._attr_name = f"{room.name} temperature"

    @property
    def native_value(self) -> float | None:
        if self.room.cycle:
            return self.room.true_temp
        return self.room.learner.last_temp


class WarmUpSensor(_RoomSensor):
    key = "warm_up_rate"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "°C/h"
    _attr_icon = "mdi:radiator"

    def __init__(self, controller: HeatingController, room: Room) -> None:
        super().__init__(controller, room)
        self._attr_name = f"{room.name} warm-up rate"

    @property
    def native_value(self) -> float:
        return round(self.room.learner.model.a, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        learner = self.room.learner
        model = learner.model
        naive = learner.naive_mse
        return {
            "heat_loss_per_hour": round(model.k, 3),
            "cooling_time_constant_hours": round(1 / model.k, 1),
            "steady_gains_c_per_hour": round(model.gains, 2),
            "sun_warmth_c_per_hour": round(model.sun_gain, 2),
            "wind_extra_loss_per_hour_per_10kmh": round(model.wind_loss, 3),
            "radiator_lag_hours": model.lag,
            "fabric_hours": model.tau,
            "pull_towards_fabric_per_hour": round(model.fabric_pull, 3),
            "warmth_per_kw_equipment_c_per_hour": round(model.equip_gain, 2),
            "samples": model.samples,
            "prediction_error_c": round(model.rms_error, 2) if model.rms_error is not None else None,
            "no_change_error_c": round(naive**0.5, 2) if naive is not None else None,
            "reliable": learner.reliable,
        }


def _reply(room: Room) -> tuple[str | None, str | None]:
    """The reply to the latest press, night answers included."""
    logged = room.feedback_log[-1] if room.feedback_log else None
    candidates = [r for r in (room.last_reply, logged) if r and r.get("pressed")]
    if not candidates:
        return None, None
    latest = max(candidates, key=lambda r: r["pressed"])
    return latest.get("reply"), latest["pressed"]
