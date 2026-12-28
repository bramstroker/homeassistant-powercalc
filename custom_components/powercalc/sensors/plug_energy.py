"""Cumulative smart plug energy with independent, restorable counter baselines."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, override

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorStateClass
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfEnergy
from homeassistant.core import Event, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import EventStateChangedData, async_track_state_change_event
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    CONF_DISABLE_EXTENDED_ATTRIBUTES,
    CONF_ENERGY_SENSOR_PRECISION,
    DEFAULT_ENERGY_SENSOR_PRECISION,
)
from custom_components.powercalc.sensors.energy import EnergySensor, VirtualEnergyExtraStoredData
from custom_components.powercalc.unit import convert_to_decimal, parse_decimal


@dataclass
class PlugEnergyData(VirtualEnergyExtraStoredData):
    """The integration fallback can restore this total, but writes no counter baselines."""

    readings: dict[str, str]

    @override
    def as_dict(self) -> dict[str, Any]:
        return {**super().as_dict(), "readings": self.readings}


class PlugEnergySensor(RestoreSensor, EnergySensor):
    """Count only changes since the last reading, including across entity renames."""

    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(
        self,
        name: str,
        entity_id: str,
        unique_id: str,
        sensor_config: ConfigType,
        counter: er.RegistryEntry,
        self_energy: str,
        total_power: str,
    ) -> None:
        self._attr_name = name
        self.entity_id = entity_id
        self._attr_unique_id = unique_id
        self._precision = int(sensor_config.get(CONF_ENERGY_SENSOR_PRECISION, DEFAULT_ENERGY_SENSOR_PRECISION))
        self._attr_suggested_display_precision = self._precision
        self._total_power = total_power
        self._total = Decimal(0)
        self._counter_device_id = counter.device_id
        self._keys = {counter.entity_id: counter.id, self_energy: "self"}
        self._readings: dict[str, Decimal] = {}
        if not sensor_config.get(CONF_DISABLE_EXTENDED_ATTRIBUTES):
            self._attr_extra_state_attributes = {ATTR_ENTITIES: set(self._keys)}

    @property
    def extra_restore_state_data(self) -> PlugEnergyData:
        return PlugEnergyData(
            self._total,
            self._attr_native_unit_of_measurement,
            self._total_power,
            self._total,
            {key: str(value) for key, value in self._readings.items()},
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        previous = await self.async_get_last_extra_data()
        if previous:
            data = previous.as_dict()
            self._total = parse_decimal(data.get("last_valid_state")) or Decimal(0)
            self._readings = {key: Decimal(value) for key, value in data.get("readings", {}).items()}
        self._read_meters(initial=previous is None)
        self.async_on_remove(async_track_state_change_event(self.hass, list(self._keys), self._on_state_change))

    def _read_meters(self, *, initial: bool = False) -> None:
        for entity_id in self._keys:
            self._update_reading(self.hass.states.get(entity_id), initial=initial)
        # A new virtual energy sensor starts at zero and stays unknown until its first interval.
        self._readings.setdefault("self", Decimal(0))
        self._attr_native_value = round(self._total, self._precision)

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        self._update_reading(event.data["new_state"])
        self._attr_native_value = round(self._total, self._precision)
        self.async_write_ha_state()

    def _update_reading(self, state: State | None, *, initial: bool = False) -> None:
        if state is None:
            return
        reading = convert_to_decimal(state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), UnitOfEnergy.KILO_WATT_HOUR)
        if reading is None:
            return
        key = self._keys[state.entity_id]
        if key != "self":
            counter = er.async_get(self.hass).async_get(state.entity_id)
            if not counter or counter.device_id != self._counter_device_id:
                return
            if counter.id != key:
                # A replacement can reuse the entity ID, but has its own lifetime reading.
                self._readings.pop(key, None)
                key = counter.id
                self._keys[state.entity_id] = key
        previous = self._readings.get(key, Decimal(0) if initial else reading)
        self._total += max(Decimal(0), reading - previous)
        self._readings[key] = reading

    async def async_reset(self) -> None:
        await self.async_calibrate("0")

    async def async_calibrate(self, value: str) -> None:
        # A missing meter must establish a new baseline when it comes back.
        self._total = Decimal(value)
        self._readings.clear()
        self._read_meters()
        self.async_write_ha_state()
