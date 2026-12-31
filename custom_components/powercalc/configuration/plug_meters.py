"""Select and validate the appliance meters paired with a smart plug."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.components.sensor import (
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_ENTITY_ID
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from custom_components.powercalc.common import is_tasmota_daily_meter
from custom_components.powercalc.const import (
    ATTR_STATE_CLASS,
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    DOMAIN,
    DUMMY_ENTITY_ID,
)


def clear_plug_meters(config: ConfigType) -> None:
    config.pop(CONF_APPLIANCE_POWER_SENSOR, None)
    config.pop(CONF_APPLIANCE_ENERGY_SENSOR, None)


def clear_plug_meters_if_device_changed(hass: HomeAssistant, entry: ConfigEntry, config: ConfigType) -> None:
    """Keep the selected meters only while the source stays on the same plug."""
    if CONF_APPLIANCE_POWER_SENSOR not in config:
        return
    if all(config.get(key) == entry.data.get(key) for key in [CONF_ENTITY_ID, CONF_DEVICE]):
        return
    registry = er.async_get(hass)
    meter = registry.async_get(config[CONF_APPLIANCE_POWER_SENSOR])
    device_id = get_plug_device_id(hass, config)
    if not meter or not device_id or meter.device_id != device_id:
        clear_plug_meters(config)


def get_plug_device_id(hass: HomeAssistant, config: Mapping[str, Any]) -> str | None:
    """Resolve the plug independently of the selected meter, whose ID can be reused."""
    source = er.async_get(hass).async_get(config.get(CONF_ENTITY_ID, DUMMY_ENTITY_ID))
    return source.device_id if source else config.get(CONF_DEVICE)


@dataclass(slots=True)
class ApplianceMeters:
    power_sensors: list[str] = field(default_factory=list)
    energy_counters: list[er.RegistryEntry] = field(default_factory=list)


def find_appliance_meters(hass: HomeAssistant, device_id: str | None) -> ApplianceMeters:
    """Only pair counters with an unambiguous power channel on the same plug."""
    meters = ApplianceMeters()
    if not device_id:
        return meters
    for entity in er.async_entries_for_device(er.async_get(hass), device_id):
        if entity.domain != SENSOR_DOMAIN or entity.platform in {DOMAIN, "utility_meter"}:
            continue
        device_class = entity.device_class or entity.original_device_class
        if device_class == SensorDeviceClass.POWER:
            if not entity.unit_of_measurement or entity.unit_of_measurement in PowerConverter.VALID_UNITS:
                meters.power_sensors.append(entity.entity_id)
        elif device_class == SensorDeviceClass.ENERGY and is_energy_counter(entity, hass.states.get(entity.entity_id)):
            meters.energy_counters.append(entity)

    if len(meters.power_sensors) != 1:
        meters.energy_counters.clear()
    return meters


def is_energy_counter(entity: er.RegistryEntry, state: State | None) -> bool:
    """A decreasing total cannot be distinguished from a meter reset."""
    if entity.unit_of_measurement not in EnergyConverter.VALID_UNITS:
        return False
    if is_tasmota_daily_meter(entity):
        return False
    state_class = (entity.capabilities or {}).get(ATTR_STATE_CLASS)
    if state is not None:
        live_class = state.attributes.get(ATTR_STATE_CLASS)
        if live_class and live_class != SensorStateClass.TOTAL_INCREASING:
            return False
        state_class = state_class or live_class
    return state_class == SensorStateClass.TOTAL_INCREASING


def get_configured_energy_counter(
    hass: HomeAssistant, config: ConfigType, device_id: str | None
) -> er.RegistryEntry | None:
    """Validate the saved pair without selecting another counter during setup."""
    counter_id = config.get(CONF_APPLIANCE_ENERGY_SENSOR)
    if not counter_id:
        return None
    power_id = config[CONF_APPLIANCE_POWER_SENSOR]
    meters = find_appliance_meters(hass, device_id)
    if power_id not in meters.power_sensors:
        return None
    return next((counter for counter in meters.energy_counters if counter.entity_id == counter_id), None)


def watch_appliance_meters(
    hass: HomeAssistant, entry: ConfigEntry, config: ConfigType, schedule_reload: Callable[[], None]
) -> None:
    """Track changes to the saved pair, including newly registered power channels."""
    if CONF_APPLIANCE_ENERGY_SENSOR not in config:
        return
    registry = er.async_get(hass)
    device_id = get_plug_device_id(hass, config)
    configured = {config[CONF_APPLIANCE_POWER_SENSOR], config[CONF_APPLIANCE_ENERGY_SENSOR]}
    # Removal events only carry the entity ID. Remember all channels on the device.
    known_ids = configured.union(find_appliance_meters(hass, device_id).power_sensors)
    meter_fields = {
        "device_id",
        "disabled_by",
        "device_class",
        "original_device_class",
        "unit_of_measurement",
        "capabilities",
        "entity_id",
    }

    @callback
    def meter_changed(data: er.EventEntityRegistryUpdatedData) -> bool:
        entity_id = data["entity_id"]
        # The indexed listener persists renames of configured references.
        if data["action"] == "update" and (
            data.get("old_entity_id") in configured or not data["changes"].keys() & meter_fields
        ):
            return False
        if entity_id in known_ids:
            return True
        if data["action"] == "remove":
            return False
        entity = registry.async_get(entity_id)
        return bool(
            entity
            and entity.device_id == device_id
            and entity.platform != DOMAIN
            and (entity.device_class or entity.original_device_class) == SensorDeviceClass.POWER
        )

    @callback
    def reload_meters(_: Event[er.EventEntityRegistryUpdatedData]) -> None:
        schedule_reload()

    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, reload_meters, event_filter=meter_changed)
    )
