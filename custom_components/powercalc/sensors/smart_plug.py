"""Combine a smart plug's self-consumption with its appliance meter."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, override

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN, RestoreSensor, SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, CONF_NAME, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er, restore_state
from homeassistant.helpers.event import EventStateChangedData, async_track_state_change_event
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.configuration.plug_meters import (
    get_configured_energy_counter,
    get_plug_device_id,
    is_energy_counter,
)
from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_DISABLE_EXTENDED_ATTRIBUTES,
    CONF_ENERGY_FILTER_OUTLIER_ENABLED,
    CONF_ENERGY_FILTER_OUTLIER_MAX,
    CONF_ENERGY_INTEGRATION_METHOD,
    CONF_ENERGY_SENSOR_NAMING,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_ENERGY_SENSOR_UNIT_PREFIX,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_POWER_UPDATE_INTERVAL,
    CONF_POWER_SENSOR_NAMING,
    CONF_POWER_SENSOR_PRECISION,
    DEFAULT_ENERGY_SENSOR_PRECISION,
    DEFAULT_ENERGY_UNIT_PREFIX,
    DOMAIN,
    DUMMY_ENTITY_ID,
    ENTRY_DATA_ENERGY_ENTITY,
    ENTRY_DATA_POWER_ENTITY,
    HIDDEN_BY_PLUG_TOTALS,
    UNAVAILABLE_STATES,
    GroupType,
)
from custom_components.powercalc.runtime_data import PowercalcConfigEntry
from custom_components.powercalc.sensor_naming import (
    ENERGY_NAMING,
    POWER_NAMING,
    generate_plug_total_unique_id,
    is_plug_total,
)
from custom_components.powercalc.sensor_registry import get_sensor_registry
from custom_components.powercalc.sensors.energy import (
    EnergySensor,
    VirtualEnergyExtraStoredData,
    VirtualEnergySensor,
    get_unit_prefix,
)
from custom_components.powercalc.sensors.group.custom import GroupedPowerSensor
from custom_components.powercalc.sensors.power import VirtualPowerSensor
from custom_components.powercalc.unit import ENERGY_UNIT_PREFIX_MAPPING, convert_to_decimal, parse_decimal

_SELF_USAGE_KEY = "self"


@dataclass(slots=True)
class PlugTotals:
    power: PlugTotalPowerSensor
    energy: EnergySensor


def create_plug_totals(
    hass: HomeAssistant,
    entry: PowercalcConfigEntry,
    sensor_config: ConfigType,
    plug_power_sensor: VirtualPowerSensor,
    plug_energy_sensor: EnergySensor | None,
) -> PlugTotals:
    """Create both totals from the plug and appliance sensors."""
    config = _build_plug_total_config(entry, sensor_config)
    total_power = _create_total_power_sensor(hass, entry, config, plug_power_sensor)
    total_energy = _create_total_energy_sensor(hass, entry, config, total_power, plug_energy_sensor)
    return PlugTotals(total_power, total_energy)


def _build_plug_total_config(entry: ConfigEntry, sensor_config: ConfigType) -> ConfigType:
    """Inherit measurement settings without applying group visibility or naming options."""
    config: ConfigType = {
        CONF_NAME: sensor_config.get(CONF_NAME) or entry.title,
        CONF_APPLIANCE_POWER_SENSOR: sensor_config[CONF_APPLIANCE_POWER_SENSOR],
        CONF_POWER_SENSOR_NAMING: "{} Total power",
        CONF_ENERGY_SENSOR_NAMING: "{} Total energy",
        CONF_ENERGY_SENSOR_UNIT_PREFIX: sensor_config.get(CONF_ENERGY_SENSOR_UNIT_PREFIX, DEFAULT_ENERGY_UNIT_PREFIX),
        CONF_GROUP_POWER_UPDATE_INTERVAL: 0,
    }
    for key in [
        CONF_APPLIANCE_ENERGY_SENSOR,
        CONF_DISABLE_EXTENDED_ATTRIBUTES,
        CONF_POWER_SENSOR_PRECISION,
        CONF_ENERGY_SENSOR_PRECISION,
        CONF_ENERGY_FILTER_OUTLIER_ENABLED,
        CONF_ENERGY_FILTER_OUTLIER_MAX,
        CONF_ENERGY_INTEGRATION_METHOD,
        CONF_ENERGY_UPDATE_INTERVAL,
    ]:
        if key in sensor_config:
            config[key] = sensor_config[key]
    return config


def _create_total_power_sensor(
    hass: HomeAssistant,
    entry: ConfigEntry,
    config: ConfigType,
    plug_power_sensor: VirtualPowerSensor,
) -> PlugTotalPowerSensor:
    plug_power_entry = er.async_get(hass).async_get(plug_power_sensor.entity_id)
    use_self_usage_fallback = bool(plug_power_entry and plug_power_entry.disabled)
    source_id = plug_power_sensor.source_entity if use_self_usage_fallback else plug_power_sensor.entity_id
    power_unique_id = generate_plug_total_unique_id(entry.entry_id, SensorDeviceClass.POWER)
    total_power = PlugTotalPowerSensor(
        hass=hass,
        name=POWER_NAMING.generate_name(config),
        entities={config[CONF_APPLIANCE_POWER_SENSOR], source_id} - {DUMMY_ENTITY_ID},
        entity_id=POWER_NAMING.generate_entity_id(hass, config, unique_id=power_unique_id),
        unique_id=power_unique_id,
        sensor_config=config,
        group_type=GroupType.CUSTOM,
    )
    total_power.plug_device_id = get_plug_device_id(hass, entry.data)
    if use_self_usage_fallback:
        total_power.self_usage_fallback = plug_power_sensor
    return total_power


def _create_total_energy_sensor(
    hass: HomeAssistant,
    entry: PowercalcConfigEntry,
    config: ConfigType,
    total_power: PlugTotalPowerSensor,
    plug_energy_sensor: EnergySensor | None,
) -> EnergySensor:
    energy_unique_id = generate_plug_total_unique_id(entry.entry_id, SensorDeviceClass.ENERGY)
    energy_entity_id = ENERGY_NAMING.generate_entity_id(hass, config, unique_id=energy_unique_id)
    name = ENERGY_NAMING.generate_name(config)
    counter = None
    if plug_energy_sensor and not total_power.self_usage_fallback:
        registry = er.async_get(hass)
        plug_energy_entry = registry.async_get(plug_energy_sensor.entity_id)
        if not (plug_energy_entry and plug_energy_entry.disabled):
            counter = get_configured_energy_counter(hass, config, total_power.plug_device_id)
        if counter and not _needs_counter_reading(hass, energy_entity_id, counter):
            total = PlugTotalEnergySensor(
                entry_id=entry.entry_id,
                name=name,
                entity_id=energy_entity_id,
                unique_id=energy_unique_id,
                sensor_config=config,
                counter=counter,
                plug_energy_sensor=plug_energy_sensor,
                total_power_entity_id=total_power.entity_id,
            )
            # HA otherwise treats a configured prefix change as a unit migration
            # and pins the previous display unit. Leave explicit user units alone.
            existing = registry.async_get(energy_entity_id)
            if (
                existing
                and existing.config_entry_id == entry.entry_id
                and existing.unit_of_measurement != total.native_unit_of_measurement
                and ATTR_UNIT_OF_MEASUREMENT not in existing.options.get(SENSOR_DOMAIN, {})
            ):
                registry.async_update_entity(energy_entity_id, unit_of_measurement=total.native_unit_of_measurement)
            return total

    integrated = IntegratedPlugEnergySensor(
        hass=hass,
        source_entity=total_power.entity_id,
        entity_id=energy_entity_id,
        name=name,
        unique_id=energy_unique_id,
        sensor_config=config,
        unit_prefix=get_unit_prefix(config),
    )
    entry.runtime_data.flush_plug_energy = integrated.flush_pending_interval
    if counter:
        integrated.wait_for_counter(hass, entry, counter)
    return integrated


@callback
def hide_plug_self_consumption(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Hide the plug's own sensors once, after Home Assistant registers them."""
    registry = er.async_get(hass)
    sensors = get_sensor_registry(hass)
    self_entities = {entry.data.get(ENTRY_DATA_POWER_ENTITY), entry.data.get(ENTRY_DATA_ENERGY_ENTITY)}
    # Keep previously configured self-consumption meters and costs for when totals are turned off.
    power = registry.async_get(entry.data.get(ENTRY_DATA_POWER_ENTITY, DUMMY_ENTITY_ID))
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        derived = power and entity.unique_id.startswith(f"{power.unique_id}_energy_")
        if entity.disabled or (entity.entity_id not in self_entities and not derived):
            continue
        if entity.hidden and (
            entity.hidden_by == er.RegistryEntryHider.USER or not sensors.is_hidden_by_group(entity.entity_id)
        ):
            continue
        options = dict(entity.options.get(DOMAIN, {}))
        if HIDDEN_BY_PLUG_TOTALS in options:
            # Preserve the original decision, including a manual override.
            continue
        options[HIDDEN_BY_PLUG_TOTALS] = True
        registry.async_update_entity(entity.entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION)
        registry.async_update_entity_options(entity.entity_id, DOMAIN, options)


def remove_plug_totals(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the totals and restore only the sensors they hid."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if is_plug_total(entry.entry_id, entity.unique_id):
            registry.async_remove(entity.entity_id)
            continue
        options = dict(entity.options.get(DOMAIN, {}))
        if not options.get(HIDDEN_BY_PLUG_TOTALS):
            continue
        if entity.hidden_by == er.RegistryEntryHider.INTEGRATION:
            if not get_sensor_registry(hass).is_hidden_by_group(entity.entity_id):
                registry.async_update_entity(entity.entity_id, hidden_by=None)
            del options[HIDDEN_BY_PLUG_TOTALS]
        else:
            # Remember the user's override if totals are enabled again.
            options[HIDDEN_BY_PLUG_TOTALS] = False
        registry.async_update_entity_options(entity.entity_id, DOMAIN, options or None)


class PlugTotalPowerSensor(GroupedPowerSensor):
    """Require both the measured load and the plug's own draw."""

    _attr_force_update = False
    self_usage_fallback: VirtualPowerSensor | None = None
    plug_device_id: str | None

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
        meter = er.async_get(self.hass).async_get(self._sensor_config[CONF_APPLIANCE_POWER_SENSOR])
        if not self.plug_device_id or not meter or meter.device_id != self.plug_device_id:
            return STATE_UNAVAILABLE
        total = sum(self._member_states.values(), Decimal(0))
        if self.self_usage_fallback and self.self_usage_fallback.source_entity == DUMMY_ENTITY_ID:
            # Device-only plugs have no relay state to subscribe to.
            total += self.self_usage_fallback.calculate_fixed_self_usage()
        return total

    def _get_state_value_in_native_unit(self, state: State) -> Decimal:
        if self.self_usage_fallback and state.entity_id == self.self_usage_fallback.source_entity:
            return self.self_usage_fallback.calculate_fixed_self_usage(state)
        return super()._get_state_value_in_native_unit(state)


@dataclass
class PlugTotalEnergyExtraStoredData(VirtualEnergyExtraStoredData):
    """Preserve the total and the counter baselines across reloads and method changes."""

    readings: dict[str, str]
    pending_resets: dict[str, str]

    @override
    def as_dict(self) -> dict[str, Any]:
        return {**super().as_dict(), "readings": self.readings, "pending_resets": self.pending_resets}


def _get_energy_reading(value: State | Decimal | None, unit: str | None = None) -> Decimal | None:
    """Return a finite, non-negative meter reading in the requested unit."""
    if isinstance(value, State) and unit:
        reading = convert_to_decimal(value, value.attributes.get(ATTR_UNIT_OF_MEASUREMENT), unit)
    else:
        reading = parse_decimal(value)
    return reading if reading is not None and reading.is_finite() and reading >= 0 else None


def _needs_counter_reading(hass: HomeAssistant, energy_id: str, counter: er.RegistryEntry) -> bool:
    """A cached reading older than the integrated total can include energy already counted."""
    store = restore_state.async_get(hass)
    # Older HA versions index stored states by entity ID only.
    lookup = getattr(store, "async_get_stored_state", None)
    previous = lookup(energy_id) if lookup else getattr(store, "last_states", {}).get(energy_id)
    if not previous or not previous.extra_data or "readings" in previous.extra_data.as_dict():
        return False
    state = hass.states.get(counter.entity_id)
    if state is None or state.last_changed < previous.state.last_reported:
        return True
    return _get_energy_reading(state) is None


class IntegratedPlugEnergySensor(VirtualEnergySensor):
    """Continue integrating until the hardware counter supplies a fresh baseline."""

    _baseline: dict[str, str] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Give utility meters and cost sensors a baseline before the first interval.
        if self._state is None:
            self._state = self._last_valid_state = Decimal(0)

    def wait_for_counter(self, hass: HomeAssistant, entry: ConfigEntry, counter: er.RegistryEntry) -> None:
        @callback
        def counter_changed(event: Event[EventStateChangedData]) -> None:
            state = event.data["new_state"]
            old_state = event.data["old_state"]
            if not state or self._baseline is not None or (old_state and state.state == old_state.state):
                return
            reading = _get_energy_reading(state, self.native_unit_of_measurement)
            if reading is None:
                return
            # The reload restores the integrated total with this counter reading as its baseline.
            self._baseline = {counter.id: str(reading)}
            hass.config_entries.async_schedule_reload(entry.entry_id)

        self.async_on_remove(async_track_state_change_event(hass, counter.entity_id, counter_changed))

    @property
    def extra_restore_state_data(self) -> VirtualEnergyExtraStoredData:
        data = super().extra_restore_state_data
        if self._baseline is None:
            return data
        return PlugTotalEnergyExtraStoredData(
            data.native_value,
            data.native_unit_of_measurement,
            data.source_entity,
            data.last_valid_state,
            readings=self._baseline,
            pending_resets={},
        )


class PlugTotalEnergySensor(RestoreSensor, EnergySensor):
    """Count only changes since the last reading, including across entity renames."""

    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(
        self,
        entry_id: str,
        name: str,
        entity_id: str,
        unique_id: str,
        sensor_config: ConfigType,
        counter: er.RegistryEntry,
        plug_energy_sensor: EnergySensor,
        total_power_entity_id: str,
    ) -> None:
        self._entry_id = entry_id
        self._attr_name = name
        self.entity_id = entity_id
        self._attr_unique_id = unique_id
        self._attr_native_unit_of_measurement = ENERGY_UNIT_PREFIX_MAPPING[
            sensor_config[CONF_ENERGY_SENSOR_UNIT_PREFIX]
        ]
        self._precision = int(sensor_config.get(CONF_ENERGY_SENSOR_PRECISION, DEFAULT_ENERGY_SENSOR_PRECISION))
        self._attr_suggested_display_precision = self._precision
        self._total_power_entity_id = total_power_entity_id
        self._total = Decimal(0)
        self._counter_device_id = counter.device_id
        self._plug_energy_sensor = plug_energy_sensor
        self._reading_keys = {counter.entity_id: counter.id, plug_energy_sensor.entity_id: _SELF_USAGE_KEY}
        self._previous_readings: dict[str, Decimal] = {}
        self._pending_resets: dict[str, Decimal] = {}
        if not sensor_config.get(CONF_DISABLE_EXTENDED_ATTRIBUTES):
            self._attr_extra_state_attributes = {ATTR_ENTITIES: set(self._reading_keys)}

    @property
    def extra_restore_state_data(self) -> PlugTotalEnergyExtraStoredData:
        return PlugTotalEnergyExtraStoredData(
            native_value=self._total,
            native_unit_of_measurement=self._attr_native_unit_of_measurement,
            source_entity=self._total_power_entity_id,
            last_valid_state=self._total,
            readings={key: str(value) for key, value in self._previous_readings.items()},
            pending_resets={key: str(value) for key, value in self._pending_resets.items()},
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        previous = await self.async_get_last_extra_data()
        if previous:
            data = previous.as_dict()
            # The total, meter baselines and unconfirmed resets share the saved unit.
            factor = convert_to_decimal(1, data.get("native_unit_of_measurement"), self.native_unit_of_measurement)
            scale = factor or Decimal(1)
            self._total = (parse_decimal(data.get("last_valid_state")) or Decimal(0)) * scale
            # A reselected counter must start fresh because another meter covered the gap.
            readings = data.get("readings", {})
            pending_resets = data.get("pending_resets", {})
            for key in self._reading_keys.values():
                if key in readings:
                    self._previous_readings[key] = Decimal(readings[key]) * scale
                if key in pending_resets:
                    self._pending_resets[key] = Decimal(pending_resets[key]) * scale
        self._read_meters(initial=previous is None)
        self.async_on_remove(async_track_state_change_event(self.hass, list(self._reading_keys), self._on_state_change))

    def _read_meters(self, *, initial: bool = False) -> None:
        for entity_id, key in self._reading_keys.items():
            state = self.hass.states.get(entity_id)
            # A new virtual sensor is unknown until its first interval. An offline one may already have a reading.
            if key == _SELF_USAGE_KEY and state is not None and state.state == STATE_UNKNOWN:
                self._previous_readings.setdefault(key, Decimal(0))
            self._update_reading(state, initial=initial)
        self._attr_native_value = round(self._total, self._precision)

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        self._update_reading(event.data["new_state"])
        self._attr_native_value = round(self._total, self._precision)
        self.async_write_ha_state()

    def _update_reading(self, state: State | None, *, initial: bool = False) -> None:
        if state is None or state.state in UNAVAILABLE_STATES:
            return
        key = self._reading_keys[state.entity_id]
        if key == _SELF_USAGE_KEY and isinstance(self._plug_energy_sensor, VirtualEnergySensor):
            # A rounded state can look like a reset when the configured prefix changes.
            reading = _get_energy_reading(self._plug_energy_sensor.unrounded_value)
        else:
            reading = _get_energy_reading(state, self.native_unit_of_measurement)
        if reading is None:
            return
        if key != _SELF_USAGE_KEY:
            counter = er.async_get(self.hass).async_get(state.entity_id)
            if not counter or counter.device_id != self._counter_device_id:
                return
            if not is_energy_counter(counter, state):
                self.hass.config_entries.async_schedule_reload(self._entry_id)
                return
            if counter.id != key:
                # A replacement can reuse the entity ID, but has its own lifetime reading.
                self._previous_readings.pop(key, None)
                self._pending_resets.pop(key, None)
                key = counter.id
                self._reading_keys[state.entity_id] = key

        self._apply_reading(key, reading, initial=initial)

    def _apply_reading(self, key: str, reading: Decimal, *, initial: bool) -> None:
        previous = self._previous_readings.get(key)
        if previous is None:
            # Only include lifetime readings when the total is first created.
            previous = Decimal(0) if initial else reading

        pending = self._pending_resets.pop(key, None)
        if reading < previous:
            if key == _SELF_USAGE_KEY:
                # A calibration or reset of the plug's own sensor establishes a new baseline immediately.
                self._previous_readings[key] = reading
                return
            # Keep the last trusted reading across small dips, as for cost sensors.
            if reading >= previous * Decimal("0.9"):
                return
            # A single zero can be transient. Confirm a reset only once the lower counter advances.
            if pending is None or reading <= pending:
                self._pending_resets[key] = reading
                return
            previous = Decimal(0)

        self._total += reading - previous
        self._previous_readings[key] = reading

    async def async_reset(self) -> None:
        await self.async_calibrate("0")

    async def async_calibrate(self, value: str) -> None:
        if isinstance(self._plug_energy_sensor, VirtualEnergySensor):
            self._plug_energy_sensor.flush_pending_interval()
        # Keep trusted readings across a dip. Offline meters must start fresh when they return.
        for entity_id, key in self._reading_keys.items():
            if _get_energy_reading(self.hass.states.get(entity_id), self.native_unit_of_measurement) is None:
                self._previous_readings.pop(key, None)
                self._pending_resets.pop(key, None)
        self._read_meters()
        self._total = Decimal(value)
        self._attr_native_value = round(self._total, self._precision)
        self.async_write_ha_state()
