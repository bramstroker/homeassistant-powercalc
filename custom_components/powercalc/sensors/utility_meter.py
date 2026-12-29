from decimal import Decimal
import inspect
import logging
from typing import cast

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.utility_meter import DEFAULT_OFFSET
from homeassistant.components.utility_meter.const import (
    DATA_TARIFF_SENSORS,
    DATA_UTILITY,
    MeterInformation,
)
from homeassistant.components.utility_meter.select import TariffSelect
from homeassistant.components.utility_meter.sensor import UtilityMeterSensor
from homeassistant.const import ATTR_RESTORED, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, State
from homeassistant.helpers.entity import async_generate_entity_id
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.typing import ConfigType, StateType
from homeassistant.util import slugify

from custom_components.powercalc.analytics.analytics import collect_analytics
from custom_components.powercalc.common import AnyDeviceEntry
from custom_components.powercalc.const import (
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_IGNORE_UNAVAILABLE_STATE,
    CONF_UTILITY_METER_NET_CONSUMPTION,
    CONF_UTILITY_METER_OFFSET,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    DATA_ENTITY_TYPES,
    DEFAULT_ENERGY_SENSOR_PRECISION,
    DOMAIN,
    EntityType,
)
from custom_components.powercalc.device_naming import DeviceName
from custom_components.powercalc.entity import BaseEntity
from custom_components.powercalc.runtime_data import PowercalcConfigEntry, get_runtime_data
from custom_components.powercalc.sensor_naming import get_entity_id_by_unique_id
from custom_components.powercalc.unit import convert_to_decimal

from .energy import EnergySensor, RealEnergySensor

_LOGGER = logging.getLogger(__name__)

GENERAL_TARIFF = "general"


def create_utility_meters(
    hass: HomeAssistant,
    energy_sensor: EnergySensor,
    sensor_config: ConfigType,
    config_entry: PowercalcConfigEntry | None = None,
    follow_device_name: bool = False,
    device_entry: AnyDeviceEntry | None = None,
    *,
    pending_utility_meter_ids: set[str] | None = None,
) -> list[VirtualUtilityMeter]:
    """Create the utility meters."""
    if not sensor_config.get(CONF_CREATE_UTILITY_METERS):
        return []

    if DATA_UTILITY not in hass.data:  # pragma: no cover
        hass.data[DATA_UTILITY] = {}

    tariffs = list(sensor_config.get(CONF_UTILITY_METER_TARIFFS, []))
    meter_types = list(sensor_config.get(CONF_UTILITY_METER_TYPES, []))
    # Tariff-only configurations use suffixed IDs, so they do not claim the general meter's ID.
    pending_general_meter_ids = pending_utility_meter_ids if not tariffs or GENERAL_TARIFF in tariffs else None

    utility_meters = []
    for meter_type in meter_types:
        unique_id = f"{energy_sensor.unique_id}_{meter_type}" if energy_sensor.unique_id else None
        if not should_create_utility_meter(hass, unique_id, energy_sensor, pending_general_meter_ids):
            continue
        utility_meters.extend(
            create_meters_for_type(
                hass,
                energy_sensor,
                sensor_config,
                config_entry,
                unique_id,
                meter_type,
                tariffs,
                device_entry=device_entry,
                follow_device_name=follow_device_name,
            ),
        )
        if isinstance(energy_sensor, RealEnergySensor) and unique_id and pending_general_meter_ids is not None:
            pending_general_meter_ids.add(unique_id)

    return utility_meters


def should_create_utility_meter(
    hass: HomeAssistant,
    unique_id: str | None,
    energy_sensor: EnergySensor,
    pending_utility_meter_ids: set[str] | None,
) -> bool:
    """
    Check if a utility meter should be created.
    Prevent duplicate creation of utility meter. See #1322
    """

    if not isinstance(energy_sensor, RealEnergySensor) or not unique_id:
        return True

    if pending_utility_meter_ids is not None and unique_id in pending_utility_meter_ids:
        return False

    entity_registry = er.async_get(hass)
    existing_entity_id = entity_registry.async_get_entity_id(
        domain=SENSOR_DOMAIN,
        platform=DOMAIN,
        unique_id=unique_id,
    )
    existing_state = hass.states.get(existing_entity_id) if existing_entity_id else None
    # Home Assistant leaves a placeholder when unloading a registered entity.
    return existing_state is None or ATTR_RESTORED in existing_state.attributes


def create_meters_for_type(
    hass: HomeAssistant,
    energy_sensor: EnergySensor,
    sensor_config: ConfigType,
    config_entry: PowercalcConfigEntry | None,
    unique_id: str | None,
    meter_type: str,
    tariffs: list[str],
    follow_device_name: bool = False,
    device_entry: AnyDeviceEntry | None = None,
) -> list[VirtualUtilityMeter]:
    """Create meters for a specific meter type."""
    name = f"{energy_sensor.name} {meter_type}"
    entity_id = f"{energy_sensor.entity_id}_{slugify(meter_type)}"

    tariff_sensors: list[UtilityMeterSensor] = []
    utility_meters = []

    # Create generic utility meter
    if not tariffs or GENERAL_TARIFF in tariffs:
        utility_meter = create_utility_meter(
            hass,
            energy_sensor.entity_id,
            entity_id,
            name,
            sensor_config,
            meter_type,
            unique_id,
        )
        tariff_sensors.append(utility_meter)
        utility_meters.append(utility_meter)

    # Create tariff-specific utility meters
    if tariffs:
        new_tariff_sensors = create_tariff_meters(
            hass,
            energy_sensor,
            entity_id,
            name,
            sensor_config,
            config_entry,
            meter_type,
            unique_id,
            tariffs,
            device_entry=device_entry,
            follow_device_name=follow_device_name,
        )
        tariff_sensors.extend(new_tariff_sensors)
        utility_meters.extend(new_tariff_sensors)

    info: MeterInformation = {DATA_TARIFF_SENSORS: tariff_sensors}
    hass.data[DATA_UTILITY][entity_id] = info
    get_runtime_data(hass, config_entry).meters[entity_id] = info
    return utility_meters


def create_tariff_meters(
    hass: HomeAssistant,
    energy_sensor: EnergySensor,
    entity_id: str,
    name: str,
    sensor_config: ConfigType,
    config_entry: PowercalcConfigEntry | None,
    meter_type: str,
    unique_id: str | None,
    tariffs: list[str],
    follow_device_name: bool = False,
    device_entry: AnyDeviceEntry | None = None,
) -> list[VirtualUtilityMeter]:
    """Create utility meters for specific tariffs."""
    filtered_tariffs = [t for t in tariffs if t != GENERAL_TARIFF]
    tariff_select = create_tariff_select(
        config_entry,
        filtered_tariffs,
        hass,
        name,
        unique_id,
        device_entry=device_entry,
        follow_device_name=follow_device_name,
        meter_type=meter_type,
    )

    tariff_sensors: list[VirtualUtilityMeter] = []
    for tariff in filtered_tariffs:
        utility_meter = create_utility_meter(
            hass,
            energy_sensor.entity_id,
            entity_id,
            name,
            sensor_config,
            meter_type,
            unique_id,
            tariff,
            tariff_select.entity_id,
        )
        tariff_sensors.append(utility_meter)

    return tariff_sensors


def create_tariff_select(
    config_entry: PowercalcConfigEntry | None,
    tariffs: list[str],
    hass: HomeAssistant,
    name: str,
    unique_id: str | None,
    follow_device_name: bool = False,
    meter_type: str = "",
    device_entry: AnyDeviceEntry | None = None,
) -> TariffSelect:
    """Create tariff selection entity."""
    _LOGGER.debug("Creating utility_meter tariff select: %s", name)

    select_unique_id = None
    if unique_id:
        select_unique_id = f"{unique_id}_select"

    tariff_select = VirtualTariffSelect(
        name,
        tariffs,
        unique_id=select_unique_id,
    )
    existing_entity_id = None
    if select_unique_id:
        existing_entity_id = er.async_get(hass).async_get_entity_id("select", DOMAIN, select_unique_id)
    tariff_select.entity_id = existing_entity_id or async_generate_entity_id("select.{}", name, hass=hass)
    # Platform entities (YAML selects) cannot attach a device directly.
    if config_entry:
        tariff_select.device_entry = device_entry
    setattr(tariff_select, "_powercalc_device_entry", device_entry)  # noqa: B010
    if follow_device_name:
        tariff_select.device_name = DeviceName("utility_meter_cycle", {"period": meter_type})
        tariff_select.enable_device_naming()

    collect_analytics(hass, config_entry).inc(DATA_ENTITY_TYPES, EntityType.TARIFF_SELECT)
    runtime = get_runtime_data(hass, config_entry)
    if runtime.add_selects is None:
        runtime.pending_selects.append(tariff_select)
    else:
        runtime.add_selects([tariff_select])

    return tariff_select


def create_utility_meter(
    hass: HomeAssistant,
    source_entity: str,
    entity_id: str,
    name: str,
    sensor_config: ConfigType,
    meter_type: str,
    unique_id: str | None = None,
    tariff: str | None = None,
    tariff_entity: str | None = None,
) -> VirtualUtilityMeter:
    """Create a utility meter entity, one per tariff."""
    parent_meter = entity_id
    if tariff:
        name = f"{name} {tariff}"
        entity_id = f"{entity_id}_{slugify(tariff)}"
        if unique_id:
            unique_id = f"{unique_id}_{tariff}"

    # Cost sensors need the registered meter ID before Home Assistant adds the meter.
    entity_id = get_entity_id_by_unique_id(hass, unique_id) or entity_id
    _LOGGER.debug("Creating utility_meter sensor: %s (entity_id=%s)", name, entity_id)

    params = {
        "hass": hass,
        "source_entity": source_entity,
        "name": name,
        "meter_type": meter_type,
        "meter_offset": sensor_config.get(CONF_UTILITY_METER_OFFSET, DEFAULT_OFFSET),
        "net_consumption": bool(sensor_config.get(CONF_UTILITY_METER_NET_CONSUMPTION, False)),
        "tariff": tariff,
        "tariff_entity": tariff_entity,
        "parent_meter": parent_meter,
        "delta_values": False,
        "cron_pattern": None,
        "periodically_resetting": False,
        "sensor_always_available": sensor_config.get(CONF_IGNORE_UNAVAILABLE_STATE) or False,
        "unique_id": unique_id,
    }

    signature = inspect.signature(UtilityMeterSensor.__init__)

    params = {key: value for key, value in params.items() if key in signature.parameters}

    utility_meter = VirtualUtilityMeter(**params)  # type: ignore[no-untyped-call]
    utility_meter.rounding_digits = int(
        sensor_config.get(CONF_ENERGY_SENSOR_PRECISION, DEFAULT_ENERGY_SENSOR_PRECISION),
    )
    utility_meter._sensor_config = sensor_config  # noqa: SLF001
    utility_meter.entity_id = entity_id
    utility_meter.device_name = DeviceName("utility_meter_cycle", {"period": meter_type})
    if tariff:
        utility_meter.device_name = DeviceName("utility_meter_tariff", {"period": meter_type, "tariff": tariff})

    return utility_meter


# Home Assistant allows live properties to override its writable cached properties.
class VirtualTariffSelect(BaseEntity, TariffSelect):
    """Tariff selector supporting opt-in device naming."""


class VirtualUtilityMeter(BaseEntity, UtilityMeterSensor):
    device_name: DeviceName | None = DeviceName("utility_meter_cycle")
    rounding_digits: int = DEFAULT_ENERGY_SENSOR_PRECISION
    _sensor_config: ConfigType
    _cancel_scheduled_reset: CALLBACK_TYPE | None = None

    async def _program_reset(self) -> None:
        """Keep one removal callback for the meter instead of one per elapsed reset."""
        # Powercalc always supplies a meter cycle to UtilityMeterSensor.
        assert self.scheduler is not None

        if self._cancel_scheduled_reset is None:
            self.async_on_remove(self._cancel_reset)
        else:
            self._cancel_scheduled_reset()

        self._next_reset = next(self.scheduler)
        self._cancel_scheduled_reset = async_track_point_in_time(self.hass, self._async_reset_meter, self._next_reset)
        self.async_write_ha_state()

    def _cancel_reset(self) -> None:
        if self._cancel_scheduled_reset is not None:
            self._cancel_scheduled_reset()
            self._cancel_scheduled_reset = None

    @property
    def unique_id(self) -> str | None:  # ty: ignore[incompatible-property-override]
        """Return the unique id."""
        return self._attr_unique_id

    def calculate_adjustment(self, old_state: State | None, new_state: State) -> Decimal | None:
        """Keep the saved meter values and the source reading in the same energy unit."""
        unit = new_state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        previous_unit = self.native_unit_of_measurement
        if previous_unit and unit != previous_unit:
            factor = convert_to_decimal(1, previous_unit, unit)
            if factor is not None:
                self._attr_native_value = Decimal(str(self._attr_native_value)) * factor
                self._last_period *= factor
                if self._last_valid_state is not None:
                    self._last_valid_state *= factor
                elif old_state:
                    # A tariff change clears HA's baseline, leaving only the previous source state.
                    self._last_valid_state = convert_to_decimal(
                        old_state, old_state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), unit
                    )
        return super().calculate_adjustment(old_state, new_state)

    @property
    def suggested_display_precision(self) -> int | None:  # ty: ignore[incompatible-property-override]
        """Return the suggested number of decimal digits for display."""
        return self.rounding_digits

    @property
    def native_value(self) -> StateType | Decimal:  # ty: ignore[incompatible-property-override]
        """Return the state of the sensor."""
        value = cast(Decimal | int | None, self._attr_native_value)
        if self.rounding_digits and value is not None:
            return round(Decimal(value), self.rounding_digits)

        return value
