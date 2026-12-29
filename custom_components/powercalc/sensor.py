"""Platform for sensor integration."""

from dataclasses import dataclass, field, replace
import logging
from typing import cast
import uuid

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN, SensorEntity
from homeassistant.components.utility_meter.sensor import UtilityMeterSensor
from homeassistant.const import (
    CONF_ENTITIES,
    CONF_ENTITY_ID,
    CONF_NAME,
    CONF_UNIQUE_ID,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.entity_registry import (
    EventEntityRegistryUpdatedData,
    RegistryEntryDisabler,
)
from homeassistant.helpers.event import async_track_entity_registry_updated_event
from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from custom_components.powercalc.configuration.entry import get_entry_config

from .analytics.analytics import collect_analytics
from .common import (
    SourceEntity,
    create_source_entity,
    get_merged_sensor_configuration,
)
from .configuration.config_entry_conversion import convert_config_entry_to_sensor_config
from .configuration.discovery_info import convert_discovery_info_to_sensor_config
from .configuration.plug_meters import watch_appliance_meters
from .configuration.sensor_config import PLATFORM_SCHEMA as PLATFORM_SCHEMA
from .const import (
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_COST,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_GROUP,
    CONF_CREATE_STANDBY_ENERGY_SENSOR,
    CONF_DAILY_FIXED_ENERGY,
    CONF_ENERGY_SENSOR_ID,
    CONF_FORCE_ENERGY_SENSOR_CREATION,
    CONF_GROUP_TYPE,
    CONF_INCLUDE,
    CONF_INCLUDE_NON_POWERCALC_SENSORS,
    CONF_MODEL,
    CONF_SENSOR_TYPE,
    DATA_CONFIG_TYPES,
    DATA_ENTITY_TYPES,
    DATA_HAS_GROUP_INCLUDE,
    DATA_MEASURE_APP_COORDINATOR,
    DATA_SENSOR_TYPES,
    DATA_SOURCE_DOMAINS,
    DISCOVERY_TYPE,
    DOMAIN,
    DOMAIN_CONFIG,
    ENTRY_DATA_DEVICE_PREFIX,
    ENTRY_DATA_ENERGY_ENTITY,
    ENTRY_DATA_POWER_ENTITY,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    EntityType,
    GroupType,
    PowercalcDiscoveryType,
    SensorType,
)
from .device_binding import (
    assign_device_to_entities,
    resolve_source_device,
)
from .device_naming import EntityNaming, should_follow_device_name
from .entity import BaseEntity, set_entity_naming
from .errors import (
    PowercalcSetupError,
    SensorAlreadyConfiguredError,
    SensorConfigurationError,
)
from .group_include.filter import FilterOperator, create_composite_filter
from .group_include.include import find_entities
from .measure import MeasureAppCoordinator
from .runtime_data import PowercalcConfigEntry
from .sensor_naming import is_plug_total
from .sensor_registry import SensorRegistry, get_sensor_registry
from .sensors.cost import CostSensor, create_cost_sensor_for_energy_entity
from .sensors.daily_energy import (
    create_daily_fixed_energy_power_sensor,
    create_daily_fixed_energy_sensor,
)
from .sensors.energy import EnergySensor, create_energy_sensor, create_standby_energy_sensor
from .sensors.energy_related import create_energy_related_sensors
from .sensors.group.config_entry_utils import add_to_associated_groups
from .sensors.group.custom import GroupedSensor
from .sensors.group.factory import create_group_sensors
from .sensors.group.standby import SumPowerSensor
from .sensors.measure import MeasureSessionStatusSensor
from .sensors.plug_visibility import remove_plug_totals
from .sensors.power import PowerSensor, VirtualPowerSensor, create_power_sensor
from .sensors.smart_plug import create_plug_totals

_LOGGER = logging.getLogger(__name__)


# Powercalc sensors are calculated from state changes and never poll, so updates
# don't have to be serialized.
PARALLEL_UPDATES = 0


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Setup sensors from YAML config sensor entries."""

    if discovery_info and discovery_info.get(DISCOVERY_TYPE) == PowercalcDiscoveryType.MEASURE_APP:
        coordinator: MeasureAppCoordinator = hass.data[DOMAIN][DATA_MEASURE_APP_COORDINATOR]
        async_add_entities([MeasureSessionStatusSensor(coordinator)])
        return

    # Legacy sensor platform config is used. Raise an issue.
    if not discovery_info and config:
        async_create_issue(
            hass,
            DOMAIN,
            "powercalc_deprecated_yaml",
            breaks_in_ha_version=None,
            is_fixable=False,
            severity=IssueSeverity.WARNING,
            learn_more_url="https://docs.powercalc.nl/configuration/migration/new-yaml-structure/",
            translation_key="deprecated_platform_yaml",
            translation_placeholders={"platform": SENSOR_DOMAIN},
        )

    if discovery_info:
        config = convert_discovery_info_to_sensor_config(discovery_info)

    if config.get(CONF_GROUP_TYPE) == GroupType.SUBTRACT:
        config[CONF_SENSOR_TYPE] = SensorType.GROUP

    if CONF_CREATE_GROUP in config:
        config[CONF_NAME] = config[CONF_CREATE_GROUP]

    try:
        sensors = await _prepare_sensors(
            hass,
            config,
            discovery_type=discovery_info.get(DISCOVERY_TYPE) if discovery_info else None,
        )
    except SensorConfigurationError as err:
        _LOGGER.error(err)
        return
    async_add_entities(sensors)


async def async_prepare_entry_sensors(hass: HomeAssistant, entry: PowercalcConfigEntry) -> list[SensorEntity]:
    """Build sensors before forwarding so setup errors reach the config entry."""
    sensor_config = convert_config_entry_to_sensor_config(entry, hass)
    sensor_config.setdefault(CONF_UNIQUE_ID, entry.unique_id)
    sensors = await _prepare_sensors(hass, sensor_config, entry)

    if CONF_MODEL in sensor_config and CONF_APPLIANCE_POWER_SENSOR not in sensor_config:
        remove_plug_totals(hass, entry)
    _watch_sensor_inputs(hass, entry, sensor_config, sensors)
    return sensors


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PowercalcConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the sensors prepared during config entry setup."""
    if entry.unique_id == ENTRY_GLOBAL_CONFIG_UNIQUE_ID:
        return

    async_add_entities(entry.runtime_data.pending_sensors)
    entry.runtime_data.pending_sensors = []
    await add_to_associated_groups(hass, entry)


async def _prepare_sensors(
    hass: HomeAssistant,
    config: ConfigType,
    config_entry: PowercalcConfigEntry | None = None,
    discovery_type: PowercalcDiscoveryType | None = None,
) -> list[SensorEntity]:
    """Create and register the sensors for one config entry or YAML platform."""
    context = CreationContext(
        group=CONF_CREATE_GROUP in config,
        entity_config=config,
        is_yaml=config_entry is None,
        discovery_type=discovery_type,
    )
    entities = await create_sensors(hass, config, context, config_entry)
    assign_device_to_entities(hass, config_entry, entities.new, None, config)
    if config_entry:
        save_entity_metadata_on_config_entry(hass, config_entry, entities)

    entities_to_add = [entity for entity in entities.new if isinstance(entity, SensorEntity)]
    registry = get_sensor_registry(hass)
    for entity in entities_to_add:
        if isinstance(entity, BaseEntity):
            entity.configure_name(hass)
        if isinstance(entity, GroupedSensor | SumPowerSensor):
            continue
        registry.register_sensor(config_entry.entry_id if config_entry else None, entity)
        collect_analytics(hass, config_entry).inc(DATA_ENTITY_TYPES, _resolve_entity_type(entity))

    # See: https://github.com/bramstroker/homeassistant-powercalc/issues/1454
    # Remove entities which are disabled because of a disabled device from the list of entities to add
    # When we add nevertheless the entity_platform code will set device_id to None and abort entity addition.
    # `async_added_to_hass` will not be called, so BaseEntity cannot repair registry metadata.
    # This causes the powercalc entity to never be rebound and to stay disabled.
    entity_reg = er.async_get(hass)
    return [
        entity
        for entity in entities_to_add
        if not (
            (existing_entry := entity_reg.async_get(entity.entity_id))
            and existing_entry.disabled_by == RegistryEntryDisabler.DEVICE
        )
    ]


def _get_plug_inputs(entry: PowercalcConfigEntry, sensors: list[SensorEntity]) -> set[str]:
    """Watch plug inputs so the integrator, meters and cost sensors follow renames."""
    own_sensors = {entry.data.get(ENTRY_DATA_POWER_ENTITY), entry.data.get(ENTRY_DATA_ENERGY_ENTITY)}
    return {
        sensor.entity_id
        for sensor in sensors
        if sensor.entity_id in own_sensors
        or (is_plug_total(entry.entry_id, sensor.unique_id) and not isinstance(sensor, CostSensor))
    }


def _watch_sensor_inputs(
    hass: HomeAssistant,
    entry: PowercalcConfigEntry,
    sensor_config: ConfigType,
    sensors: list[SensorEntity],
) -> None:
    """Track renames and changes to generated plug sensors by entity ID."""
    references = {
        str(sensor_config[key]): key
        for key in [CONF_ENTITY_ID, CONF_APPLIANCE_POWER_SENSOR, CONF_APPLIANCE_ENERGY_SENSOR]
        if key in sensor_config
    }
    if not references:
        return

    plug_inputs = _get_plug_inputs(entry, sensors) if CONF_APPLIANCE_POWER_SENSOR in sensor_config else set()
    renamed: dict[str, str] = {}

    @callback
    def save_renames() -> None:
        # A device rename can update several references in the same event loop turn.
        hass.config_entries.async_update_entry(entry, data={**entry.data, **renamed})
        renamed.clear()

    @callback
    def reload_entry() -> None:
        hass.config_entries.async_schedule_reload(entry.entry_id)

    reload_debouncer = None
    if plug_inputs:
        reload_debouncer = Debouncer(hass, _LOGGER, cooldown=1, immediate=False, function=reload_entry)
        entry.async_on_unload(reload_debouncer.async_shutdown)
        watch_appliance_meters(hass, entry, sensor_config, reload_debouncer.async_schedule_call)

    @callback
    def input_changed(event: Event[EventEntityRegistryUpdatedData]) -> None:
        data = event.data
        if data["action"] != "update":
            return
        old_id = data.get("old_entity_id")
        if old_id and old_id in references:
            if not renamed:
                hass.loop.call_soon(save_renames)
            renamed[references[old_id]] = data["entity_id"]
            return

        # HA reloads the owning entry when an entity is re-enabled.
        disabled = "disabled_by" in data["changes"] and data["changes"]["disabled_by"] is None
        own_input_changed = (old_id or data["entity_id"]) in plug_inputs and (old_id or disabled)
        device_changed = data["entity_id"] in references and "device_id" in data["changes"]
        if reload_debouncer and (own_input_changed or device_changed):
            reload_debouncer.async_schedule_call()

    inputs = references.keys() | plug_inputs
    entry.async_on_unload(async_track_entity_registry_updated_event(hass, inputs, input_changed))


def _resolve_entity_type(entity: Entity) -> EntityType:
    if isinstance(entity, UtilityMeterSensor):
        return EntityType.UTILITY_METER
    if isinstance(entity, CostSensor):
        return EntityType.COST_SENSOR
    if isinstance(entity, EnergySensor):
        return EntityType.ENERGY_SENSOR
    if isinstance(entity, PowerSensor):
        return EntityType.POWER_SENSOR
    return EntityType.UNKNOWN  # pragma: no cover


@callback
def save_entity_metadata_on_config_entry(
    hass: HomeAssistant,
    config_entry: PowercalcConfigEntry,
    entities: EntitiesBucket,
) -> None:
    """Save the device prefix and the entity IDs needed for group membership."""
    _LOGGER.debug("Saving entity ids on config entry %s", config_entry.entry_id)
    if config_entry.data.get(CONF_SENSOR_TYPE) == SensorType.COST:
        # A standalone cost sensor entry has neither a power nor an energy sensor to track.
        return
    power_entities = [e.entity_id for e in entities.all() if isinstance(e, VirtualPowerSensor)]
    new_data = config_entry.data.copy()
    # UI entries store the full source name. Remember its device prefix so a
    # rename followed by a reload cannot turn the old name into a channel.
    if new_data.get(CONF_NAME) and ENTRY_DATA_DEVICE_PREFIX not in new_data:
        device = next((entity.device_entry for entity in entities.new if entity.device_entry), None)
        prefix = (device.name_by_user or device.name) if device else None
        if prefix and (new_data[CONF_NAME] == prefix or new_data[CONF_NAME].startswith(f"{prefix} ")):
            new_data[ENTRY_DATA_DEVICE_PREFIX] = prefix

    if power_entities:
        _LOGGER.debug("Setting power entity_id %s on config entry %s", power_entities[0], config_entry.entry_id)
        new_data.update({ENTRY_DATA_POWER_ENTITY: power_entities[0]})

    energy_entities = [
        e.entity_id
        for e in entities.all()
        if isinstance(e, EnergySensor) and not is_plug_total(config_entry.entry_id, e.unique_id)
    ]
    if energy_entities and get_entry_config(config_entry).get(CONF_CREATE_ENERGY_SENSOR, True):
        new_data.update({ENTRY_DATA_ENERGY_ENTITY: energy_entities[0]})
        _LOGGER.debug("Setting energy entity_id %s on config entry %s", energy_entities[0], config_entry.entry_id)
    elif ENTRY_DATA_ENERGY_ENTITY in new_data:
        _LOGGER.debug("Removing energy entity_id on config entry %s", config_entry.entry_id)
        new_data.pop(ENTRY_DATA_ENERGY_ENTITY)

    hass.config_entries.async_update_entry(
        config_entry,
        data=new_data,
    )


async def create_sensors(
    hass: HomeAssistant,
    config: ConfigType,
    context: CreationContext,
    config_entry: PowercalcConfigEntry | None = None,
) -> EntitiesBucket:
    """Main routine to create all sensors (power, energy, utility, group) for a given entity."""
    global_config = hass.data[DOMAIN][DOMAIN_CONFIG]

    if CONF_ENTITIES not in config and CONF_INCLUDE not in config:
        return await _create_sensors_for_single_config(hass, config, global_config, config_entry, context)

    sensor_configs: dict[str, ConfigType] = {}
    entities_to_add = EntitiesBucket()

    await setup_nested_or_group_sensors(hass, config, context, entities_to_add, sensor_configs)

    explicit_members = entities_to_add.all()
    await add_discovered_entities(hass, config, entities_to_add, sensor_configs)

    await _create_sensors_for_entities(
        hass,
        config,
        global_config,
        context,
        config_entry,
        sensor_configs,
        entities_to_add,
    )

    if not entities_to_add.has_entities():
        log_missing_entities_warning(config)
        if CONF_INCLUDE not in config:
            return entities_to_add

    await create_group_if_needed(hass, config, global_config, entities_to_add, explicit_members)

    return entities_to_add


async def _create_sensors_for_single_config(
    hass: HomeAssistant,
    config: ConfigType,
    global_config: ConfigType,
    config_entry: PowercalcConfigEntry | None,
    context: CreationContext,
) -> EntitiesBucket:
    """Create sensors for a single group, standalone cost sensor or source entity."""
    if CONF_COST in config:
        config[CONF_SENSOR_TYPE] = SensorType.COST

    sensor_type = SensorType(config.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER))
    merged_sensor_config = get_merged_sensor_configuration(global_config, config)

    if sensor_type not in [SensorType.GROUP, SensorType.COST]:
        return await _create_source_sensors(hass, merged_sensor_config, context, sensor_type, config_entry)

    collect_sensor_analytics(hass, sensor_type, context.discovery_type, config_entry)
    if sensor_type == SensorType.GROUP:
        return EntitiesBucket(new=await create_group_sensors(hass, merged_sensor_config, config_entry))

    cost_sensor = create_cost_sensor_for_energy_entity(hass, merged_sensor_config, config_entry)
    if config_entry and cost_sensor is None:
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key="cost_price_mandatory")
    return EntitiesBucket(new=[cost_sensor] if cost_sensor else [])


def collect_sensor_analytics(
    hass: HomeAssistant,
    sensor_type: SensorType,
    discovery_type: PowercalcDiscoveryType | None,
    config_entry: PowercalcConfigEntry | None = None,
) -> None:
    """Collect sensor analytics data."""
    analytics = collect_analytics(hass, config_entry)
    analytics.inc(DATA_SENSOR_TYPES, sensor_type)
    if discovery_type == PowercalcDiscoveryType.USER_YAML:
        analytics.inc(DATA_CONFIG_TYPES, "yaml")
    if config_entry:
        analytics.inc(DATA_CONFIG_TYPES, "gui")


async def setup_nested_or_group_sensors(
    hass: HomeAssistant,
    config: ConfigType,
    context: CreationContext,
    entities_to_add: EntitiesBucket,
    sensor_configs: ConfigType,
) -> None:
    """Set up sensors for nested or grouped entities."""
    for entity_config in config.get(CONF_ENTITIES, []):
        if CONF_ENTITIES in entity_config or context.group:
            await handle_nested_entity(hass, entity_config, context, entities_to_add)
        else:
            entity_id = entity_config.get(CONF_ENTITY_ID) or str(uuid.uuid4())
            sensor_configs[entity_id] = entity_config


async def handle_nested_entity(
    hass: HomeAssistant,
    entity_config: ConfigType,
    context: CreationContext,
    entities_to_add: EntitiesBucket,
) -> None:
    """Handle nested entities recursively."""
    try:
        child_entities = await create_sensors(
            hass,
            entity_config,
            context=replace(context, entity_config=entity_config),
        )
        entities_to_add.extend_items(child_entities)
    except SensorConfigurationError:
        _LOGGER.exception("Group state might be misbehaving because there was an error with an entity")


async def add_discovered_entities(
    hass: HomeAssistant,
    config: ConfigType,
    entities_to_add: EntitiesBucket,
    sensor_configs: ConfigType,
) -> None:
    """Add discovered entities based on include configuration."""
    if CONF_INCLUDE in config:
        collect_analytics(hass).set_flag(DATA_HAS_GROUP_INCLUDE)

        include_config: ConfigType = cast(ConfigType, config[CONF_INCLUDE])
        include_non_powercalc: bool = include_config.get(CONF_INCLUDE_NON_POWERCALC_SENSORS, True)
        entity_filter = create_composite_filter(include_config, hass, FilterOperator.AND)
        found_entities = await find_entities(hass, entity_filter, include_non_powercalc)
        entities_to_add.existing.extend(found_entities.resolved)
        get_sensor_registry(hass).index_included_sources(
            set(found_entities.discoverable),
            get_merged_sensor_configuration(hass.data[DOMAIN][DOMAIN_CONFIG], config, validate=False),
        )
        for entity_id in found_entities.discoverable:
            sensor_configs[entity_id] = {CONF_ENTITY_ID: entity_id}


async def _create_sensors_for_entities(
    hass: HomeAssistant,
    config: ConfigType,
    global_config: ConfigType,
    context: CreationContext,
    config_entry: PowercalcConfigEntry | None,
    sensor_configs: ConfigType,
    entities_to_add: EntitiesBucket,
) -> None:
    """Create sensors for each entity."""
    for sensor_config in sensor_configs.values():
        try:
            merged_sensor_config = get_merged_sensor_configuration(
                global_config,
                config,
                sensor_config,
            )
            entities_to_add.extend_items(
                await _create_source_sensors(
                    hass,
                    merged_sensor_config,
                    config_entry=config_entry,
                    sensor_type=merged_sensor_config.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER),
                    context=replace(context, entity_config=sensor_config),
                ),
            )
        except SensorConfigurationError as error:
            _LOGGER.error(error)


def log_missing_entities_warning(config: ConfigType) -> None:
    """Log a warning if no entities could be resolved."""
    log_message = "Could not resolve any entities"
    if CONF_CREATE_GROUP in config:
        log_message += f" in group '{config.get(CONF_CREATE_GROUP)}'"
    _LOGGER.warning(log_message)


async def create_group_if_needed(
    hass: HomeAssistant,
    config: ConfigType,
    global_config: ConfigType,
    entities_to_add: EntitiesBucket,
    explicit_members: list[Entity],
) -> None:
    """Create group sensors if required by the configuration."""
    if CONF_CREATE_GROUP not in config:
        return

    collect_sensor_analytics(hass, SensorType.GROUP, PowercalcDiscoveryType.USER_YAML)

    sensors = await create_group_sensors(
        hass,
        get_merged_sensor_configuration(global_config, config, validate=False),
        None,
        entities_to_add.all(),
    )
    if CONF_INCLUDE in config:
        for sensor in sensors:
            if isinstance(sensor, GroupedSensor):
                sensor.set_explicit_members(explicit_members)
    entities_to_add.new.extend(sensors)


def _add_power_sensors(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    source_entity: SourceEntity,
    power_sensor: PowerSensor,
    entities_to_add: list[Entity],
) -> EnergySensor | None:
    """Standby energy can be enabled even when the main energy sensor is disabled."""
    entities_to_add.append(power_sensor)
    energy_sensor = None
    if (
        sensor_config.get(CONF_CREATE_ENERGY_SENSOR)
        or sensor_config.get(CONF_FORCE_ENERGY_SENSOR_CREATION)
        or CONF_ENERGY_SENSOR_ID in sensor_config
    ):
        energy_sensor = create_energy_sensor(hass, sensor_config, power_sensor, source_entity)
        entities_to_add.append(energy_sensor)
        if isinstance(power_sensor, VirtualPowerSensor):
            power_sensor.set_energy_sensor_attribute(energy_sensor.entity_id)

    if sensor_config.get(CONF_CREATE_STANDBY_ENERGY_SENSOR) and isinstance(power_sensor, VirtualPowerSensor):
        entities_to_add.append(create_standby_energy_sensor(hass, sensor_config, power_sensor, source_entity))
    return energy_sensor


async def _create_source_sensors(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    context: CreationContext,
    sensor_type: SensorType,
    config_entry: PowercalcConfigEntry | None = None,
) -> EntitiesBucket:
    """Reuse a group member or create and register sensors for one source."""
    source_entity = create_source_entity(sensor_config[CONF_ENTITY_ID], hass)
    source_entity = resolve_source_device(hass, sensor_config, source_entity)
    registry = get_sensor_registry(hass)
    existing = _resolve_existing_entities(registry, source_entity, sensor_config, context)
    if existing is not None:
        return EntitiesBucket(existing=existing)

    collect_sensor_analytics(hass, sensor_type, context.discovery_type, config_entry)

    source_entities: list[Entity] = []
    power_sensor: PowerSensor | None = None
    energy_sensor: EnergySensor | None
    if CONF_DAILY_FIXED_ENERGY in sensor_config:
        energy_sensor = await _create_daily_fixed_energy_sensors(hass, sensor_config, source_entity, source_entities)
    else:
        try:
            power_sensor = await create_power_sensor(hass, sensor_config, source_entity, config_entry)
        except PowercalcSetupError as err:
            if config_entry:
                raise
            _LOGGER.error("%s: Skipping sensor setup: %s", source_entity.entity_id, err)
            return EntitiesBucket()
        energy_sensor = _add_power_sensors(hass, sensor_config, source_entity, power_sensor, source_entities)

    source_name = sensor_config.get(CONF_NAME) or source_entity.name or source_entity.object_id
    naming = EntityNaming(
        sensor_config, source_name, should_follow_device_name(hass, sensor_config, config_entry, source_entity)
    )
    set_entity_naming(source_entities, naming)

    totals = None
    if config_entry and CONF_APPLIANCE_POWER_SENSOR in sensor_config and isinstance(power_sensor, VirtualPowerSensor):
        totals = create_plug_totals(hass, config_entry, sensor_config, power_sensor, energy_sensor)
        energy_sensor = totals.energy
        naming = replace(naming, plug_total=True)
        set_entity_naming([totals.power, totals.energy], naming)

    related: list[Entity] = []
    if energy_sensor:
        related = create_energy_related_sensors(
            hass,
            sensor_config,
            energy_sensor,
            source_entity,
            config_entry,
            cost_name=energy_sensor.name if totals and isinstance(energy_sensor.name, str) else None,
            naming=naming,
            pending_utility_meter_ids=context.pending_utility_meter_ids,
        )

    entities = source_entities + related
    if totals:
        entities.extend([totals.power, totals.energy])

    # Automatic groups must skip both totals and the meters and costs derived from them.
    registry.register_source(
        config_entry.entry_id if config_entry else None,
        source_entity.entity_id,
        sensor_config.get(CONF_UNIQUE_ID) or source_entity.unique_id,
        source_entities if totals else entities,
    )

    assign_device_to_entities(hass, config_entry, entities, source_entity, sensor_config)
    collect_analytics(hass, config_entry).inc(DATA_SOURCE_DOMAINS, source_entity.domain)
    return EntitiesBucket(new=entities)


async def _create_daily_fixed_energy_sensors(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    source_entity: SourceEntity,
    entities_to_add: list[Entity],
) -> EnergySensor:
    energy_sensor = create_daily_fixed_energy_sensor(hass, sensor_config, source_entity)
    entities_to_add.append(energy_sensor)
    power_sensor = await create_daily_fixed_energy_power_sensor(hass, sensor_config, source_entity)
    if power_sensor:
        entities_to_add.append(power_sensor)
    return energy_sensor


def _resolve_existing_entities(
    registry: SensorRegistry,
    source_entity: SourceEntity,
    sensor_config: ConfigType,
    context: CreationContext,
) -> list[Entity] | None:
    """Return sensors for a bare group reference, reject conflicts or allow creation."""
    if source_entity.is_dummy:
        return None

    configured_id = sensor_config.get(CONF_UNIQUE_ID)
    duplicate_id = registry.has_unique_id(configured_id or source_entity.unique_id)
    gui_over_yaml = not context.is_yaml and registry.has_yaml_source(source_entity.entity_id)
    repeated_yaml_without_id = context.is_yaml and not configured_id and registry.has_source(source_entity.entity_id)
    if not (duplicate_id or gui_over_yaml or repeated_yaml_without_id):
        return None

    if context.group and context.entity_config.keys() == {CONF_ENTITY_ID}:
        return registry.get_by_source_entity(source_entity.entity_id)
    raise SensorAlreadyConfiguredError(source_entity.entity_id)


@dataclass
class EntitiesBucket:
    new: list[Entity] = field(default_factory=list)
    existing: list[Entity] = field(default_factory=list)

    def extend_items(self, bucket: EntitiesBucket) -> None:
        """Append current entity bucket with new one"""
        self.new.extend(bucket.new)
        self.existing.extend(bucket.existing)

    def all(self) -> list[Entity]:
        """Return all entities both new and existing"""
        return self.new + self.existing

    def has_entities(self) -> bool:
        """Check whether the entity bucket is not empty"""
        return bool(self.new) or bool(self.existing)


@dataclass
class CreationContext:
    group: bool = field(default=False)
    entity_config: ConfigType = field(default_factory=dict)
    is_yaml: bool = field(default=False)
    discovery_type: PowercalcDiscoveryType | None = field(default=None)
    # Nested sensors share these IDs until Home Assistant adds the batch of entities.
    pending_utility_meter_ids: set[str] = field(default_factory=set)
