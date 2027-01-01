from datetime import datetime, timedelta
from decimal import Decimal
import inspect
import logging
from typing import Any

from homeassistant.components.integration.sensor import (
    IntegrationSensor,
    IntegrationSensorExtraStoredData,
    _IntegrationTrigger,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, State, callback
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter

from custom_components.powercalc.common import SourceEntity
from custom_components.powercalc.const import (
    ATTR_SOURCE_DOMAIN,
    ATTR_SOURCE_ENTITY,
    CONF_DISABLE_EXTENDED_ATTRIBUTES,
    CONF_ENERGY_FILTER_OUTLIER_ENABLED,
    CONF_ENERGY_FILTER_OUTLIER_MAX,
    CONF_ENERGY_INTEGRATION_METHOD,
    CONF_ENERGY_SENSOR_CATEGORY,
    CONF_ENERGY_SENSOR_ID,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_ENERGY_SENSOR_UNIT_PREFIX,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_FORCE_ENERGY_SENSOR_CREATION,
    CONF_POWER_SENSOR_ID,
    DEFAULT_ENERGY_INTEGRATION_METHOD,
    DEFAULT_ENERGY_SENSOR_PRECISION,
    DEFAULT_ENERGY_UPDATE_INTERVAL,
    UNAVAILABLE_STATES,
    SensorKind,
    UnitPrefix,
)
from custom_components.powercalc.device_naming import DeviceName
from custom_components.powercalc.entity import BaseEntity
from custom_components.powercalc.errors import SensorConfigurationError
from custom_components.powercalc.filter.outlier import OutlierFilter
from custom_components.powercalc.sensor_naming import ENERGY_NAMING, STANDBY_ENERGY_NAMING
from custom_components.powercalc.unit import convert_to_decimal

from .power import PowerSensor, RealPowerSensor, VirtualPowerSensor

_LOGGER = logging.getLogger(__name__)


def _numeric_state_value(state: State | None) -> float | None:
    """Return the numeric value of a state, or None when it is not a usable number."""
    if state is None or state.state in UNAVAILABLE_STATES:
        return None
    try:
        return float(state.state)
    except TypeError, ValueError:
        return None


def _power_in_watts(state: State) -> State:
    """Normalize each sample independently, including the first one after a unit change."""
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit == UnitOfPower.WATT or unit not in PowerConverter.VALID_UNITS:
        return state
    watts = convert_to_decimal(state, unit, UnitOfPower.WATT)
    return _state_with_power(state, watts)


def _state_with_power(state: State, power: Decimal | float | None) -> State:
    """Replace the power reading while preserving timestamps and context for integration."""
    return State(
        state.entity_id,
        state.state if power is None or state.state in UNAVAILABLE_STATES else str(power),
        {**state.attributes, ATTR_UNIT_OF_MEASUREMENT: UnitOfPower.WATT},
        last_changed=state.last_changed,
        last_reported=state.last_reported,
        last_updated=state.last_updated,
        context=state.context,
    )


def create_energy_sensor(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    power_sensor: PowerSensor,
    source_entity: SourceEntity | None = None,
) -> EnergySensor:
    """Prefer an explicitly configured or related energy sensor before integrating power."""
    if CONF_ENERGY_SENSOR_ID in sensor_config:
        return resolve_existing_energy_sensor(hass, sensor_config[CONF_ENERGY_SENSOR_ID])

    if related_sensor := _get_related_energy_sensor(hass, sensor_config, power_sensor):
        return related_sensor

    return _create_virtual_energy_sensor(hass, sensor_config, power_sensor, source_entity)


def create_standby_energy_sensor(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    power_sensor: VirtualPowerSensor,
    source_entity: SourceEntity,
) -> VirtualStandbyEnergySensor:
    """Create an energy sensor which only integrates standby power."""
    name = STANDBY_ENERGY_NAMING.generate_name(sensor_config, source_entity)
    unique_id = f"{power_sensor.unique_id}_standby_energy" if power_sensor.unique_id is not None else None
    entity_id = STANDBY_ENERGY_NAMING.generate_entity_id(hass, sensor_config, source_entity, unique_id=unique_id)
    entity_category = sensor_config.get(CONF_ENERGY_SENSOR_CATEGORY)
    unit_prefix = get_unit_prefix(sensor_config)

    _LOGGER.debug(
        "Creating standby energy sensor (entity_id=%s, source_entity=%s, unit_prefix=%s)",
        entity_id,
        power_sensor.entity_id,
        unit_prefix,
    )

    return VirtualStandbyEnergySensor(
        hass=hass,
        source_entity=power_sensor.entity_id,
        unique_id=unique_id,
        entity_id=entity_id,
        entity_category=entity_category,
        name=name,
        unit_prefix=unit_prefix,
        powercalc_source_entity=source_entity.entity_id,
        powercalc_source_domain=source_entity.domain,
        sensor_config=sensor_config,
        power_sensor=power_sensor,
    )


def resolve_existing_energy_sensor(hass: HomeAssistant, energy_sensor_id: str) -> RealEnergySensor:
    """Look up an existing energy sensor in the entity registry, raising when not found."""
    entity_entry = er.async_get(hass).async_get(energy_sensor_id)
    if entity_entry is None:
        raise SensorConfigurationError(
            f"No energy sensor with id {energy_sensor_id} found in your HA instance. "
            "Double check the `energy_sensor_id` setting",
        )
    return RealEnergySensor.from_registry_entry(entity_entry)


def _get_related_energy_sensor(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    power_sensor: PowerSensor,
) -> RealEnergySensor | None:
    """Reuse a meter on the same device unless a new energy sensor was requested."""

    if CONF_POWER_SENSOR_ID not in sensor_config or not isinstance(power_sensor, RealPowerSensor):
        return None

    if sensor_config.get(CONF_FORCE_ENERGY_SENSOR_CREATION):
        _LOGGER.debug(
            "Forced energy sensor generation for the power sensor '%s'",
            power_sensor.entity_id,
        )
        return None

    real_energy_sensor = _find_related_real_energy_sensor(hass, power_sensor)
    if real_energy_sensor:
        _LOGGER.debug(
            "Found existing energy sensor '%s' for the power sensor '%s'",
            real_energy_sensor.entity_id,
            power_sensor.entity_id,
        )
        return real_energy_sensor

    _LOGGER.debug(
        "No existing energy sensor found for the power sensor '%s'",
        power_sensor.entity_id,
    )
    return None


def _create_virtual_energy_sensor(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    power_sensor: PowerSensor,
    source_entity: SourceEntity | None,
) -> VirtualEnergySensor:
    """Integrate power over time to calculate energy consumption."""
    name = ENERGY_NAMING.generate_name(sensor_config, source_entity)
    unique_id = f"{power_sensor.unique_id}_energy" if power_sensor.unique_id is not None else None
    entity_id = ENERGY_NAMING.generate_entity_id(hass, sensor_config, source_entity, unique_id=unique_id)
    entity_category = sensor_config.get(CONF_ENERGY_SENSOR_CATEGORY)
    unit_prefix = get_unit_prefix(sensor_config)

    _LOGGER.debug(
        "Creating energy sensor (entity_id=%s, source_entity=%s, unit_prefix=%s)",
        entity_id,
        power_sensor.entity_id,
        unit_prefix,
    )

    return VirtualEnergySensor(
        hass=hass,
        source_entity=power_sensor.entity_id,
        unique_id=unique_id,
        entity_id=entity_id,
        entity_category=entity_category,
        name=name,
        unit_prefix=unit_prefix,
        powercalc_source_entity=source_entity.entity_id if source_entity else None,
        powercalc_source_domain=source_entity.domain if source_entity else None,
        sensor_config=sensor_config,
    )


def get_unit_prefix(sensor_config: ConfigType) -> str | None:
    prefix = sensor_config.get(CONF_ENERGY_SENSOR_UNIT_PREFIX)
    return None if prefix == UnitPrefix.NONE else prefix


@callback
def _find_related_real_energy_sensor(
    hass: HomeAssistant,
    power_sensor: RealPowerSensor,
) -> RealEnergySensor | None:
    """See if a corresponding energy sensor exists in the HA installation for the power sensor."""
    if not power_sensor.device_id:
        return None

    ent_reg = er.async_get(hass)
    energy_sensors = [
        entry
        for entry in er.async_entries_for_device(
            ent_reg,
            device_id=power_sensor.device_id,
        )
        if entry.device_class == SensorDeviceClass.ENERGY or entry.unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    ]
    if not energy_sensors:
        return None

    return RealEnergySensor.from_registry_entry(energy_sensors[0])


# Home Assistant allows live properties to override its writable cached properties.
class EnergySensor(BaseEntity):
    """Class which all energy sensors should extend from."""

    sensor_kind = SensorKind.ENERGY


class VirtualEnergyExtraStoredData(IntegrationSensorExtraStoredData):
    """Preserve zero totals which HA's integration serializer treats as missing."""

    def as_dict(self) -> dict[str, Any]:
        data = super().as_dict()
        data["last_valid_state"] = str(self.last_valid_state) if self.last_valid_state is not None else None
        return data


class VirtualEnergySensor(IntegrationSensor, EnergySensor):
    """Integrate power in the configured energy unit."""

    device_name = DeviceName("energy")
    _attr_translation_key = "energy"

    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _unrecorded_attributes = frozenset({ATTR_SOURCE_DOMAIN, ATTR_SOURCE_ENTITY})

    @property
    def source_entity_id(self) -> str:
        return self._source_entity

    def __init__(
        self,
        hass: HomeAssistant,
        source_entity: str,
        entity_id: str,
        sensor_config: ConfigType,
        powercalc_source_entity: str | None = None,
        powercalc_source_domain: str | None = None,
        unique_id: str | None = None,
        entity_category: EntityCategory | None = None,
        name: str | None = None,
        unit_prefix: str | None = None,
    ) -> None:
        round_digits: int = int(sensor_config.get(CONF_ENERGY_SENSOR_PRECISION, DEFAULT_ENERGY_SENSOR_PRECISION))
        integration_method: str = sensor_config.get(CONF_ENERGY_INTEGRATION_METHOD, DEFAULT_ENERGY_INTEGRATION_METHOD)

        params = {
            "hass": hass,
            "source_entity": source_entity,
            "name": name,
            "round_digits": round_digits,
            "unit_prefix": unit_prefix,
            "unit_time": UnitOfTime.HOURS,
            "integration_method": integration_method,
            "unique_id": unique_id,
            "device_class": SensorDeviceClass.ENERGY,
            "max_sub_interval": timedelta(
                seconds=sensor_config.get(CONF_ENERGY_UPDATE_INTERVAL, DEFAULT_ENERGY_UPDATE_INTERVAL),
            ),
        }

        signature = inspect.signature(IntegrationSensor.__init__)

        params = {key: val for key, val in params.items() if key in signature.parameters}

        super().__init__(**params)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        self._powercalc_source_entity = powercalc_source_entity
        self._powercalc_source_domain = powercalc_source_domain
        self._sensor_config = sensor_config
        self.entity_id = entity_id
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_suggested_display_precision = round_digits
        if entity_category:
            self._attr_entity_category = EntityCategory(entity_category)
        self._filter_outliers = bool(sensor_config.get(CONF_ENERGY_FILTER_OUTLIER_ENABLED, False))
        self._outlier_filter = OutlierFilter(
            window_size=30,
            min_samples=5,
            max_z_score=3.5,
            max_expected_step=sensor_config.get(CONF_ENERGY_FILTER_OUTLIER_MAX, 1000),
        )
        self._last_accepted_value: float | None = None
        self._last_rejected_value: float | None = None

    def _derive_and_set_attributes_from_state(self, source_state: State) -> None:
        """Rescale restored energy when HA derives a different unit from the power source."""
        previous_unit = self.native_unit_of_measurement
        super()._derive_and_set_attributes_from_state(_power_in_watts(source_state))
        if previous_unit == self.native_unit_of_measurement or self._state is None:
            return
        factor = convert_to_decimal(1, previous_unit, self.native_unit_of_measurement)
        if factor is not None:
            self._state *= factor
            self._last_valid_state = self._state

    def _integrate_on_state_change(
        self,
        old_timestamp: datetime | None,
        new_timestamp: datetime | None,
        old_state: State | None,
        new_state: State | None,
    ) -> None:
        """Keep both ends of the interval in watts before filtering and integration."""
        # A right-hand sum would otherwise apply the new load to the entire offline interval.
        if old_state is not None and old_state.state in UNAVAILABLE_STATES:
            old_state = None
            old_timestamp = None
        if old_state is not None:
            old_state = _power_in_watts(old_state)
        if new_state is not None:
            new_state = _power_in_watts(new_state)
        if self._filter_outliers:
            # A rejected spike can also be the left endpoint of the next interval.
            old_state = self._replace_outlier_state(old_state)
            new_state = self._sanitize_new_state(new_state)

        super()._integrate_on_state_change(old_timestamp, new_timestamp, old_state, new_state)
        # Without a periodic timer HA does not reset this after the first event.
        self._last_integration_trigger = _IntegrationTrigger.StateEvent

    def _schedule_max_sub_interval_exceeded_if_state_is_numeric(self, source_state: State | None) -> None:
        """Prevent a rejected outlier from being integrated as the assumed constant value.

        When ``max_sub_interval`` is configured (always the case for powercalc energy sensors)
        the integration sensor keeps integrating the last known source state until a new state
        change arrives. Substitute the outlier with the last accepted value so this fallback
        does not leak the spike either.
        """
        if source_state is not None:
            source_state = _power_in_watts(source_state)
        if self._filter_outliers:
            source_state = self._replace_outlier_state(source_state)
        super()._schedule_max_sub_interval_exceeded_if_state_is_numeric(source_state)

    def _sanitize_new_state(self, state: State | None) -> State | None:
        """Feed a new state through the outlier filter, substituting rejected outliers."""
        value = _numeric_state_value(state)
        if value is None:
            return state

        if self._outlier_filter.accept(value):
            self._last_accepted_value = value
            self._last_rejected_value = None
            return state

        self._last_rejected_value = value
        _LOGGER.debug(
            "%s: Rejecting power value %s as outlier for energy integration",
            self.entity_id,
            state.state if state else value,
        )
        return self._replace_outlier_state(state)

    def _replace_outlier_state(self, state: State | None) -> State | None:
        """Replace a state holding the last rejected outlier value with the last accepted value."""
        if state is None or self._last_rejected_value is None or self._last_accepted_value is None:
            return state
        if _numeric_state_value(state) != self._last_rejected_value:
            return state
        return _state_with_power(state, self._last_accepted_value)

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Return the state attributes of the energy sensor."""
        if self._sensor_config.get(CONF_DISABLE_EXTENDED_ATTRIBUTES):
            return super().extra_state_attributes

        if self._powercalc_source_entity is None:
            return None

        attrs = {
            ATTR_SOURCE_ENTITY: self._powercalc_source_entity or "",
            ATTR_SOURCE_DOMAIN: self._powercalc_source_domain or "",
        }
        super_attrs = super().extra_state_attributes
        if super_attrs:
            attrs.update(super_attrs)
        return attrs

    @property
    def unrounded_value(self) -> Decimal | None:
        """Accumulated energy in the native unit, independent of display precision."""
        return self._state

    @property
    def native_value(self) -> Decimal | None:
        # Home Assistant treats zero digits as no rounding.
        if self._round_digits == 0 and self._state is not None:
            return round(self._state, 0)
        return super().native_value

    @property
    def extra_restore_state_data(self) -> VirtualEnergyExtraStoredData:
        # Resume integration from the full total, even when the published state is rounded.
        return VirtualEnergyExtraStoredData(
            self._state,
            self.native_unit_of_measurement,
            self._source_entity,
            self._last_valid_state,
        )

    @property
    def icon(self) -> None:  # ty: ignore[incompatible-property-override]
        """Let the frontend use icons.json even when IntegrationSensor sets a fallback icon."""
        return None

    def _start_interval(self, now: datetime) -> None:
        # Use the same time boundary as a periodic HA integration, even for an unchanged source.
        self._last_integration_time = now
        self._last_integration_trigger = _IntegrationTrigger.TimeElapsed

    @callback
    def flush_pending_interval(self) -> None:
        """Account for constant power up to the moment of a reload or baseline change."""
        if self.hass and (power := self.hass.states.get(self.source_entity_id)):
            now = dt_util.utcnow()
            self._integrate_on_state_change(power.last_reported, now, None, power)
            self._start_interval(now)

    @callback
    def async_reset(self) -> None:
        self._set_energy(Decimal(0))

    async def async_calibrate(self, value: str) -> None:
        self._set_energy(Decimal(value))

    def _set_energy(self, value: Decimal) -> None:
        _LOGGER.debug("%s: Set energy to %s", self.entity_id, value)
        self._start_interval(dt_util.utcnow())
        self._state = self._last_valid_state = value
        self.async_write_ha_state()


class VirtualStandbyEnergySensor(VirtualEnergySensor):
    """Energy sensor integrating only the standby portion of a virtual power sensor."""

    device_name = DeviceName("standby_energy")
    _attr_translation_key = "standby_energy"

    def __init__(
        self,
        hass: HomeAssistant,
        source_entity: str,
        entity_id: str,
        sensor_config: ConfigType,
        power_sensor: VirtualPowerSensor,
        powercalc_source_entity: str | None = None,
        powercalc_source_domain: str | None = None,
        unique_id: str | None = None,
        entity_category: EntityCategory | None = None,
        name: str | None = None,
        unit_prefix: str | None = None,
    ) -> None:
        self._power_sensor = power_sensor
        self._last_standby_power = power_sensor.current_standby_power
        super().__init__(
            hass=hass,
            source_entity=source_entity,
            entity_id=entity_id,
            sensor_config=sensor_config,
            powercalc_source_entity=powercalc_source_entity,
            powercalc_source_domain=powercalc_source_domain,
            unique_id=unique_id,
            entity_category=entity_category,
            name=name,
            unit_prefix=unit_prefix,
        )

    async def async_added_to_hass(self) -> None:
        """Initialize standby tracking before registering integration callbacks."""
        self._last_standby_power = self._power_sensor.current_standby_power
        await super().async_added_to_hass()

    def _integrate_on_state_change(
        self,
        old_timestamp: datetime | None,
        new_timestamp: datetime | None,
        old_state: State | None,
        new_state: State | None,
    ) -> None:
        """Replace total power states with their standby component before integrating."""
        current_standby_power = self._power_sensor.current_standby_power
        if old_state is not None:
            old_state = _state_with_power(old_state, self._last_standby_power)
        if new_state is not None:
            new_state = _state_with_power(new_state, current_standby_power)
        self._last_standby_power = current_standby_power
        super()._integrate_on_state_change(old_timestamp, new_timestamp, old_state, new_state)

    def _schedule_max_sub_interval_exceeded_if_state_is_numeric(self, source_state: State | None) -> None:
        """Schedule periodic integration using standby power rather than total power."""
        if source_state is not None:
            source_state = _state_with_power(source_state, self._power_sensor.current_standby_power)
        super()._schedule_max_sub_interval_exceeded_if_state_is_numeric(source_state)


class RealEnergySensor(EnergySensor):
    """Contains a reference to an existing energy sensor entity."""

    def __init__(
        self,
        entity_id: str,
        name: str | None = None,
        unique_id: str | None = None,
    ) -> None:
        self.entity_id = entity_id
        self._name = name
        self._unique_id = unique_id

    @classmethod
    def from_registry_entry(cls, entry: er.RegistryEntry) -> RealEnergySensor:
        """Create a reference to an existing energy sensor from its registry entry."""
        return cls(entry.entity_id, entry.name or entry.original_name, entry.unique_id)

    @property
    def name(self) -> str | None:  # ty: ignore[incompatible-property-override]
        """Return the name of the sensor."""
        return self._name

    @property
    def unique_id(self) -> str | None:  # ty: ignore[incompatible-property-override]
        """Return the unique_id of the sensor."""
        return self._unique_id
