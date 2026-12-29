from dataclasses import replace

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.common import SourceEntity
from custom_components.powercalc.const import CONF_CREATE_COST_SENSOR
from custom_components.powercalc.device_binding import get_device_entry
from custom_components.powercalc.device_naming import EntityNaming
from custom_components.powercalc.runtime_data import PowercalcConfigEntry
from custom_components.powercalc.sensor_registry import get_sensor_registry

from .cost import CostSensor, create_cost_sensor
from .energy import EnergySensor, RealEnergySensor
from .utility_meter import create_utility_meters


def create_energy_related_sensors(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    energy_sensor: EnergySensor,
    source_entity: SourceEntity | None = None,
    config_entry: PowercalcConfigEntry | None = None,
    utility_meter_config: ConfigType | None = None,
    cost_name: str | None = None,
    *,
    naming: EntityNaming,
    pending_utility_meter_ids: set[str] | None = None,
) -> list[Entity]:
    """Create optional utility meters and cost sensor for an energy sensor.

    When cost sensors are enabled, a cost sensor is created for the energy sensor and,
    when utility meters are enabled as well, one additional cost sensor per utility meter.
    """
    entities: list[Entity] = []
    meter_config = sensor_config if utility_meter_config is None else utility_meter_config
    device_entry = get_device_entry(hass, sensor_config, source_entity, config_entry)
    if isinstance(energy_sensor, RealEnergySensor):
        naming = replace(naming, meter_source=energy_sensor.name or energy_sensor.entity_id)
    utility_meters = create_utility_meters(
        hass,
        energy_sensor,
        meter_config,
        config_entry,
        device_entry=device_entry,
        naming=naming,
        pending_utility_meter_ids=pending_utility_meter_ids,
    )
    entities.extend(utility_meters)

    cost_sensor = create_cost_sensor_if_needed(hass, sensor_config, energy_sensor, source_entity, cost_name)
    if cost_sensor:
        # A standalone cost sensor may already be live when a new entry is added.
        # Keep the new cost's configured name without affecting the other sensors.
        if (
            naming.follow_device
            and device_entry
            and _has_active_device_cost(hass, device_entry.id, cost_sensor.entity_id)
        ):
            cost_sensor.naming = replace(naming, follow_device=False)
        else:
            cost_sensor.naming = naming
        entities.append(cost_sensor)
        # A cost sensor per utility meter, so each meter cycle (daily, monthly, ...) is priced individually.
        for utility_meter in utility_meters:
            meter_name = utility_meter.name if isinstance(utility_meter.name, str) else None
            # The utility meter resets each cycle, so the cost sensor must reset along with it.
            meter_cost_sensor = create_cost_sensor(
                hass,
                sensor_config,
                utility_meter,
                source_entity,
                meter_name,
                reset_on_source_reset=True,
            )
            if meter_cost_sensor:
                meter_cost_sensor.naming = naming
                entities.append(meter_cost_sensor)

    return entities


def _has_active_device_cost(hass: HomeAssistant, device_id: str, entity_id: str) -> bool:
    registry = get_sensor_registry(hass)
    for entry in er.async_entries_for_device(er.async_get(hass), device_id):
        if entry.entity_id == entity_id:
            continue
        sensor = registry.get_by_entity_id(entry.entity_id)
        if isinstance(sensor, CostSensor) and sensor.has_entity_name and sensor.translation_key == "cost":
            return True
    return False


def create_cost_sensor_if_needed(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    energy_sensor: EnergySensor,
    source_entity: SourceEntity | None = None,
    name: str | None = None,
) -> CostSensor | None:
    """Create a cost sensor when enabled and configured."""
    if not sensor_config.get(CONF_CREATE_COST_SENSOR):
        return None
    return create_cost_sensor(hass, sensor_config, energy_sensor, source_entity, name)
