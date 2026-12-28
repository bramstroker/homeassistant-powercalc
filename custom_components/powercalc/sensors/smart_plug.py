"""Combine a smart plug's self-consumption with its appliance meter."""

from decimal import Decimal

from homeassistant.components.sensor import (
    ATTR_STATE_CLASS,
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import EventStateChangedData
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from custom_components.powercalc.const import (
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_DISABLE_EXTENDED_ATTRIBUTES,
    CONF_ENERGY_INTEGRATION_METHOD,
    CONF_ENERGY_SENSOR_NAMING,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_POWER_UPDATE_INTERVAL,
    CONF_POWER_SENSOR_NAMING,
    CONF_POWER_SENSOR_PRECISION,
    DOMAIN,
    GroupType,
    UnitPrefix,
)
from custom_components.powercalc.sensor_naming import ENERGY_NAMING, POWER_NAMING, is_plug_total, plug_total_unique_id
from custom_components.powercalc.sensors.energy import EnergySensor, VirtualEnergySensor
from custom_components.powercalc.sensors.group.custom import GroupedPowerSensor
from custom_components.powercalc.sensors.plug_energy import PlugEnergySensor
from custom_components.powercalc.sensors.power import VirtualPowerSensor


def _find_device_meters(hass: HomeAssistant, device_id: str, device_class: SensorDeviceClass) -> list[er.RegistryEntry]:
    return [
        entity
        for entity in er.async_entries_for_device(er.async_get(hass), device_id)
        if entity.domain == SENSOR_DOMAIN
        and entity.platform not in {DOMAIN, "utility_meter"}
        and (entity.device_class or entity.original_device_class) == device_class
    ]


def find_appliance_power_sensors(hass: HomeAssistant, device_id: str | None) -> list[str]:
    if not device_id:
        return []
    return [
        entity.entity_id
        for entity in _find_device_meters(hass, device_id, SensorDeviceClass.POWER)
        if not entity.unit_of_measurement or entity.unit_of_measurement in PowerConverter.VALID_UNITS
    ]


def find_appliance_energy_sensor(hass: HomeAssistant, meter_id: str) -> str | None:
    """Pair meters only when there is exactly one possible pair on the plug."""
    meter = er.async_get(hass).async_get(meter_id)
    if not meter or not meter.device_id or find_appliance_power_sensors(hass, meter.device_id) != [meter_id]:
        return None

    counters = []
    for entity in _find_device_meters(hass, meter.device_id, SensorDeviceClass.ENERGY):
        if entity.unit_of_measurement not in EnergyConverter.VALID_UNITS:
            continue
        if entity.platform == "tasmota" and entity.entity_id.endswith(("_today", "_yesterday")):
            continue
        state_class = (entity.capabilities or {}).get(ATTR_STATE_CLASS)
        if not state_class and (state := hass.states.get(entity.entity_id)):
            state_class = state.attributes.get(ATTR_STATE_CLASS)
        if state_class in {SensorStateClass.TOTAL, SensorStateClass.TOTAL_INCREASING}:
            counters.append(entity.entity_id)
    return counters[0] if len(counters) == 1 else None


class PlugPowerSensor(GroupedPowerSensor):
    """Require both the measured load and the plug's own draw."""

    self_usage_fallback: VirtualPowerSensor | None = None

    @callback
    def on_state_change(self, event: Event[EventStateChangedData]) -> None:
        if event.data["new_state"] is None:
            # Both inputs are required. Discard the cached reading when an entity disappears.
            self._member_states.pop(event.data["entity_id"], None)
            self.set_new_state(STATE_UNAVAILABLE)
            return
        super().on_state_change(event)

    def get_summed_state(self) -> Decimal | str:
        if len(self._member_states) != len(self.entities):
            return STATE_UNAVAILABLE
        return super().get_summed_state()

    def _get_state_value_in_native_unit(self, state: State) -> Decimal:
        if self.self_usage_fallback and state.entity_id == self.self_usage_fallback.source_entity:
            return self.self_usage_fallback.fixed_self_usage(state)
        return super()._get_state_value_in_native_unit(state)


def create_plug_totals(
    hass: HomeAssistant,
    entry: ConfigEntry,
    sensor_config: ConfigType,
    self_power: VirtualPowerSensor,
    self_energy: EnergySensor | None,
) -> list[Entity]:
    """Create stable totals without changing the original sensors or their visibility."""
    meter_id = sensor_config[CONF_APPLIANCE_POWER_SENSOR]
    name = sensor_config.get(CONF_NAME) or entry.title
    config: ConfigType = {
        CONF_POWER_SENSOR_NAMING: "{} Total power",
        CONF_ENERGY_SENSOR_NAMING: "{} Total energy",
        CONF_GROUP_POWER_UPDATE_INTERVAL: 0,
    }
    for key in [
        CONF_DISABLE_EXTENDED_ATTRIBUTES,
        CONF_POWER_SENSOR_PRECISION,
        CONF_ENERGY_SENSOR_PRECISION,
        CONF_ENERGY_INTEGRATION_METHOD,
        CONF_ENERGY_UPDATE_INTERVAL,
    ]:
        if key in sensor_config:
            config[key] = sensor_config[key]

    registry = er.async_get(hass)
    own_power = registry.async_get(self_power.entity_id)
    own_energy = registry.async_get(self_energy.entity_id) if self_energy else None
    use_fixed_draw = bool(own_power and own_power.disabled)
    power_id = plug_total_unique_id(entry.entry_id)
    power = PlugPowerSensor(
        hass=hass,
        name=POWER_NAMING.generate_name(config, name=name),
        entities={meter_id, self_power.source_entity if use_fixed_draw else self_power.entity_id},
        entity_id=POWER_NAMING.generate_entity_id(hass, config, object_id=name, unique_id=power_id),
        unique_id=power_id,
        sensor_config=config,
        group_type=GroupType.CUSTOM,
    )
    if use_fixed_draw:
        power.self_usage_fallback = self_power

    energy_id = f"{power_id}_energy"
    energy_entity_id = ENERGY_NAMING.generate_entity_id(hass, config, object_id=name, unique_id=energy_id)
    energy_name = ENERGY_NAMING.generate_name(config, name=name)
    counter_id = sensor_config.get(CONF_APPLIANCE_ENERGY_SENSOR)
    counter = registry.async_get(counter_id) if counter_id else None
    energy: EnergySensor
    if (
        counter
        and not counter.disabled
        and self_energy
        and not use_fixed_draw
        and not (own_energy and own_energy.disabled)
        and find_appliance_power_sensors(hass, counter.device_id) == [meter_id]
    ):
        energy = PlugEnergySensor(
            name=energy_name,
            entity_id=energy_entity_id,
            unique_id=energy_id,
            sensor_config=config,
            counter=counter,
            self_energy=self_energy.entity_id,
            total_power=power.entity_id,
        )
    else:
        energy = VirtualEnergySensor(
            hass=hass,
            source_entity=power.entity_id,
            entity_id=energy_entity_id,
            name=energy_name,
            unique_id=energy_id,
            sensor_config=config,
            unit_prefix=UnitPrefix.KILO,
        )
    return [power, energy]


def remove_plug_totals(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove only this entry's two totals, including ones renamed by the user."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if is_plug_total(entry.entry_id, entity.unique_id):
            registry.async_remove(entity.entity_id)
