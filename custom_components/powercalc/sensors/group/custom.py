from abc import abstractmethod
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
import logging
import time
from typing import Any, TypedDict, cast, override

from homeassistant.components.recorder.db_schema import StatisticsShortTerm
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_DOMAIN,
    CONF_ENTITY_ID,
    CONF_NAME,
    CONF_UNIQUE_ID,
    EVENT_HOMEASSISTANT_STOP,
    STATE_UNAVAILABLE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry, device_registry, entity_registry as er, start
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.json import JSONEncoder
from homeassistant.helpers.singleton import singleton
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.analytics.analytics import collect_analytics
from custom_components.powercalc.configuration.entry import get_entry_config
from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    ATTR_IS_GROUP,
    ATTR_MEMBERS,
    ATTR_STATE,
    CONF_ALL,
    CONF_AREA,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_GROUP,
    CONF_DISABLE_EXTENDED_ATTRIBUTES,
    CONF_ENERGY_SENSOR_CATEGORY,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_ENERGY_SENSOR_UNIT_PREFIX,
    CONF_EXCLUDE_ENTITIES,
    CONF_FLOOR,
    CONF_FORCE_CALCULATE_GROUP_ENERGY,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_ENERGY_START_AT_ZERO,
    CONF_GROUP_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_HISTORY_BACKFILLED,
    CONF_GROUP_HISTORY_IMPORT_ID,
    CONF_GROUP_MEMBER_DEVICES,
    CONF_GROUP_MEMBER_SENSORS,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_POWER_UPDATE_INTERVAL,
    CONF_GROUP_TYPE,
    CONF_HIDE_MEMBERS,
    CONF_IGNORE_UNAVAILABLE_STATE,
    CONF_INCLUDE,
    CONF_INCLUDE_NON_POWERCALC_SENSORS,
    CONF_POWER_SENSOR_CATEGORY,
    CONF_POWER_SENSOR_PRECISION,
    CONF_SENSOR_TYPE,
    CONF_SUB_GROUPS,
    CONF_UTILITY_METER_NET_CONSUMPTION,
    DATA_GROUP_SIZES,
    DEFAULT_ENERGY_SENSOR_PRECISION,
    DEFAULT_GROUP_ENERGY_UPDATE_INTERVAL,
    DEFAULT_GROUP_POWER_UPDATE_INTERVAL,
    DEFAULT_POWER_SENSOR_PRECISION,
    DOMAIN,
    ENTRY_DATA_ENERGY_ENTITY,
    ENTRY_DATA_POWER_ENTITY,
    HIDDEN_BY_PLUG_TOTALS,
    SERVICE_RESET_ENERGY,
    SIGNAL_SENSORS_REGISTERED,
    UNAVAILABLE_STATES,
    GroupType,
    SensorType,
    UnitPrefix,
)
from custom_components.powercalc.device_naming import DeviceName, should_follow_device_name
from custom_components.powercalc.entity import BaseEntity, enable_device_naming
from custom_components.powercalc.errors import SensorConfigurationError
from custom_components.powercalc.group_include.filter import (
    AreaFilter,
    CompositeFilter,
    DeviceFilter,
    EntityFilter,
    FilterOperator,
    FloorFilter,
    create_composite_filter,
)
from custom_components.powercalc.group_include.include import find_entities
from custom_components.powercalc.runtime_data import PowercalcConfigEntry
from custom_components.powercalc.sensor_naming import ENERGY_NAMING, POWER_NAMING, is_plug_total
from custom_components.powercalc.sensor_registry import get_sensor_registry
from custom_components.powercalc.sensors.energy import EnergySensor, VirtualEnergySensor, VirtualStandbyEnergySensor
from custom_components.powercalc.sensors.energy_related import create_energy_related_sensors
from custom_components.powercalc.sensors.group.history import HistoryImporter
from custom_components.powercalc.sensors.group.history_plan import PLAN_ENERGY_UNIT, HistoryData, HistoryKind
from custom_components.powercalc.sensors.group.history_recorder import HistoryConflictError
from custom_components.powercalc.sensors.power import PowerSensor
from custom_components.powercalc.unit import (
    ENERGY_UNIT_PREFIX_MAPPING,
    convert_to_decimal,
    parse_decimal,
)

_LOGGER = logging.getLogger(__name__)

# Predicate used to narrow a list of entities down to the group members.
EntityPredicate = Callable[[Entity], bool]
# Group ID -> member entity ID -> serialized State with an optional registry_id.
StoredStates = dict[str, dict[str, Any]]
STORAGE_KEY = "powercalc_group"
STORAGE_VERSION = 2
# How long between periodically saving the current states to disk
STATE_DUMP_INTERVAL = timedelta(minutes=10)
STATISTICS_INTERVAL = StatisticsShortTerm.duration.total_seconds()


def create_group_sensors_yaml(
    hass: HomeAssistant,
    sensor_config: dict[str, Any],
    entities: list[Entity],
    filters: list[EntityPredicate] | None = None,
) -> list[Entity]:
    """Create grouped power and energy sensors."""
    power_sensor_ids = filter_entity_list_by_class(entities, SensorDeviceClass.POWER, filters)

    create_energy_sensor: bool = sensor_config.get(CONF_CREATE_ENERGY_SENSOR, True)
    energy_sensor_ids: set[str] = set()
    if create_energy_sensor:
        energy_sensor_ids = filter_entity_list_by_class(
            entities,
            SensorDeviceClass.ENERGY,
            filters,
        )

    group_name = str(sensor_config.get(CONF_CREATE_GROUP))
    return create_group_sensors_custom(hass, group_name, sensor_config, power_sensor_ids, energy_sensor_ids)


async def create_group_sensors_gui(
    hass: HomeAssistant,
    entry: PowercalcConfigEntry,
    sensor_config: ConfigType,
) -> list[Entity]:
    """Create group sensors based on a config_entry."""
    group_name = str(entry.data.get(CONF_NAME))

    unique_id = sensor_config.get(CONF_UNIQUE_ID)
    if not unique_id:
        sensor_config[CONF_UNIQUE_ID] = entry.entry_id  # pragma: nocover

    power_sensor_ids = await resolve_entity_ids_recursively(hass, entry, SensorDeviceClass.POWER)

    energy_sensor_ids = await resolve_entity_ids_recursively(hass, entry, SensorDeviceClass.ENERGY)

    dynamic = any(_has_member_filter(config) for config in _iter_group_configs(hass, entry))
    sensors = create_group_sensors_custom(
        hass, group_name, sensor_config, power_sensor_ids, energy_sensor_ids, force_create=dynamic, config_entry=entry
    )
    for sensor in sensors:
        if isinstance(sensor, GroupedSensor):
            if dynamic:
                sensor.member_resolver = partial(resolve_entity_ids_recursively, hass, entry, sensor.member_class)
            if import_id := entry.data.get(CONF_GROUP_HISTORY_IMPORT_ID):
                sensor.set_history_importer(hass, entry, import_id)
    return sensors


def create_group_sensors_custom(
    hass: HomeAssistant,
    group_name: str,
    sensor_config: dict[str, Any],
    power_sensor_ids: set[str],
    energy_sensor_ids: set[str],
    force_create: bool = False,
    config_entry: PowercalcConfigEntry | None = None,
) -> list[Entity]:
    """Create grouped power and energy sensors."""

    group_sensors: list[Entity] = []
    if CONF_NAME not in sensor_config:
        sensor_config[CONF_NAME] = group_name

    group_type: GroupType = GroupType(sensor_config.get(CONF_GROUP_TYPE, GroupType.CUSTOM))
    follow_device_name = should_follow_device_name(hass, sensor_config, config_entry)

    power_sensor = None
    if power_sensor_ids or force_create or CONF_INCLUDE in sensor_config:
        power_sensor = create_grouped_power_sensor(
            hass,
            group_name,
            group_type,
            sensor_config,
            power_sensor_ids,
        )
        group_sensors.append(power_sensor)

    create_energy_sensor: bool = sensor_config.get(CONF_CREATE_ENERGY_SENSOR, True)
    if create_energy_sensor:
        energy_sensor = create_grouped_energy_sensor(
            hass,
            group_name,
            group_type,
            sensor_config,
            energy_sensor_ids,
            power_sensor,
        )

        group_sensors.append(energy_sensor)

        sensor_config[CONF_UTILITY_METER_NET_CONSUMPTION] = True
        group_sensors.extend(
            create_energy_related_sensors(
                hass, sensor_config, energy_sensor, config_entry=config_entry, follow_device_name=follow_device_name
            )
        )

    if follow_device_name:
        enable_device_naming(group_sensors)

    collect_analytics(hass, config_entry).add(DATA_GROUP_SIZES, len(power_sensor_ids) + len(energy_sensor_ids))

    return group_sensors


def filter_entity_list_by_class(
    all_entities: list[Entity],
    device_class: SensorDeviceClass,
    default_filters: list[EntityPredicate] | None = None,
) -> set[str]:
    """Filter entity list to only include entities of the given class."""
    class_name = PowerSensor if device_class == SensorDeviceClass.POWER else EnergySensor
    filter_list = default_filters.copy() if default_filters else []
    filter_list.append(lambda elm: not isinstance(elm, GroupedSensor))
    filter_list.append(lambda elm: isinstance(elm, class_name))
    filter_list.append(lambda elm: not isinstance(elm, VirtualStandbyEnergySensor))
    return {
        x.entity_id
        for x in filter(
            lambda x: all(f(x) for f in filter_list),
            all_entities,
        )
    }


def _build_entity_include_filter(hass: HomeAssistant, config: Mapping[str, Any]) -> EntityFilter:
    filters: list[EntityFilter] = []
    if CONF_AREA in config:
        filters.append(AreaFilter(hass, config[CONF_AREA]))
    if CONF_FLOOR in config:
        filters.append(FloorFilter(hass, config[CONF_FLOOR]))
    if CONF_GROUP_MEMBER_DEVICES in config:
        filters.append(DeviceFilter(set(config[CONF_GROUP_MEMBER_DEVICES])))
    return CompositeFilter(filters, FilterOperator.OR)


def _iter_group_configs(hass: HomeAssistant, group: ConfigEntry | Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Visit a saved group or preview and each of its subgroups once."""
    pending = [group]
    seen: set[str] = set()
    while pending:
        current = pending.pop()
        config: Mapping[str, Any]
        if isinstance(current, ConfigEntry):
            if current.entry_id in seen:
                continue
            seen.add(current.entry_id)
            config = get_entry_config(current)
        else:
            config = current
        yield config
        for entry_id in config.get(CONF_SUB_GROUPS) or []:
            if entry := hass.config_entries.async_get_entry(entry_id):
                pending.append(entry)
            else:
                _LOGGER.error("Subgroup config entry not found: %s", entry_id)


async def resolve_entity_ids_recursively(
    hass: HomeAssistant,
    group: ConfigEntry | Mapping[str, Any],
    device_class: SensorDeviceClass,
) -> set[str]:
    resolved_ids: set[str] = set()
    for config in _iter_group_configs(hass, group):
        _add_member_entry_ids(hass, config, device_class, resolved_ids)
        _add_specified_sensors(config, device_class, resolved_ids)
        await _add_include_based_sensors(hass, config, device_class, resolved_ids)
    return resolved_ids


def _add_member_entry_ids(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    device_class: SensorDeviceClass,
    resolved_ids: set[str],
) -> None:
    """Add power/energy sensors from the group member entries."""
    member_entry_ids = config.get(CONF_GROUP_MEMBER_SENSORS) or []
    for member_entry_id in member_entry_ids:
        member_entry = hass.config_entries.async_get_entry(member_entry_id)
        if member_entry is None:
            continue

        key = _resolve_key_based_on_device_class(member_entry, device_class)
        if key and key in member_entry.data:
            resolved_ids.add(str(member_entry.data.get(key)))


def _resolve_key_based_on_device_class(member_entry: ConfigEntry, device_class: SensorDeviceClass) -> str | None:
    """Resolve the correct key for power/energy sensor based on device class."""
    if member_entry.data.get(CONF_SENSOR_TYPE) == SensorType.REAL_POWER:
        return CONF_ENTITY_ID if device_class == SensorDeviceClass.POWER else ENTRY_DATA_ENERGY_ENTITY
    return ENTRY_DATA_POWER_ENTITY if device_class == SensorDeviceClass.POWER else ENTRY_DATA_ENERGY_ENTITY


def _add_specified_sensors(config: Mapping[str, Any], device_class: SensorDeviceClass, resolved_ids: set[str]) -> None:
    """Add additional power/energy sensors specified by the user."""
    conf_key = CONF_GROUP_POWER_ENTITIES if device_class == SensorDeviceClass.POWER else CONF_GROUP_ENERGY_ENTITIES
    resolved_ids.update(config.get(conf_key) or [])


def _has_member_filter(config: Mapping[str, Any]) -> bool:
    return any(config.get(key) for key in (CONF_AREA, CONF_FLOOR, CONF_GROUP_MEMBER_DEVICES))


async def _add_include_based_sensors(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    device_class: SensorDeviceClass,
    resolved_ids: set[str],
) -> None:
    """Add entities from the defined areas, devices and floors."""
    if not _has_member_filter(config):
        return

    entity_filter = _build_entity_include_filter(hass, config)
    result = await find_entities(
        hass, entity_filter, bool(config.get(CONF_INCLUDE_NON_POWERCALC_SENSORS)), discover=False
    )
    resolved_ids.update(filter_entity_list_by_class(result.resolved, device_class))


@callback
def create_grouped_power_sensor(
    hass: HomeAssistant,
    group_name: str,
    group_type: GroupType,
    sensor_config: ConfigType,
    power_sensor_ids: set[str],
) -> GroupedPowerSensor:
    name = POWER_NAMING.generate_name(sensor_config, name=group_name)
    unique_id = sensor_config.get(CONF_UNIQUE_ID) or generate_unique_id(sensor_config)
    entity_id = POWER_NAMING.generate_entity_id(hass, sensor_config, object_id=group_name, unique_id=unique_id)

    _LOGGER.debug("Creating grouped power sensor: %s (entity_id=%s, unique_id=%s)", name, entity_id, unique_id)

    return GroupedPowerSensor(
        hass=hass,
        name=name,
        entities=power_sensor_ids,
        unique_id=unique_id,
        sensor_config=sensor_config,
        group_type=group_type,
        entity_id=entity_id,
    )


@callback
def create_grouped_energy_sensor(
    hass: HomeAssistant,
    group_name: str,
    group_type: GroupType,
    sensor_config: ConfigType,
    energy_sensor_ids: set[str],
    power_sensor: GroupedPowerSensor | None,
) -> EnergySensor:
    name = ENERGY_NAMING.generate_name(sensor_config, name=group_name)
    unique_id = sensor_config.get(CONF_UNIQUE_ID) or generate_unique_id(sensor_config)
    energy_unique_id = f"{unique_id}_energy"
    entity_id = ENERGY_NAMING.generate_entity_id(hass, sensor_config, object_id=group_name, unique_id=energy_unique_id)

    _LOGGER.debug("Creating grouped energy sensor: %s (entity_id=%s)", name, entity_id)

    should_create_riemann = bool(sensor_config.get(CONF_FORCE_CALCULATE_GROUP_ENERGY, False))
    if not energy_sensor_ids and power_sensor and (power_sensor.entities or group_type == GroupType.DOMAIN):
        should_create_riemann = True
    if group_type == GroupType.DOMAIN and sensor_config.get(CONF_DOMAIN) == "all":
        should_create_riemann = False
    if power_sensor and should_create_riemann:
        return VirtualEnergySensor(
            hass=hass,
            source_entity=power_sensor.entity_id,
            entity_id=entity_id,
            name=name,
            unique_id=energy_unique_id,
            sensor_config=sensor_config,
            entity_category=sensor_config.get(CONF_ENERGY_SENSOR_CATEGORY),
            unit_prefix=sensor_config.get(CONF_ENERGY_SENSOR_UNIT_PREFIX, UnitPrefix.NONE),
        )

    return GroupedEnergySensor(
        hass=hass,
        name=name,
        entities=energy_sensor_ids,
        unique_id=energy_unique_id,
        sensor_config=sensor_config,
        group_type=group_type,
        entity_id=entity_id,
    )


def generate_unique_id(sensor_config: dict[str, Any]) -> str:
    return str(sensor_config[CONF_NAME])


class GroupedSensor(BaseEntity, SensorEntity):
    """Base class for grouped sensors."""

    _attr_should_poll = False
    _unrecorded_attributes = frozenset({ATTR_ENTITIES, ATTR_IS_GROUP})
    _is_energy_sensor = False
    _attr_force_update = True

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        entities: set[str],
        entity_id: str,
        sensor_config: dict[str, Any],
        group_type: GroupType,
        unique_id: str | None = None,
    ) -> None:
        self.entity_id = entity_id

        self._attr_name = name
        # Remove own entity from entities, when it happens to be there. To prevent recursion
        entities.discard(entity_id)
        self._entities = entities
        self._sensor_config = sensor_config
        if self._is_energy_sensor:
            self._rounding_digits = int(
                sensor_config.get(CONF_ENERGY_SENSOR_PRECISION, DEFAULT_ENERGY_SENSOR_PRECISION),
            )
            self._update_interval: int = int(
                sensor_config.get(CONF_GROUP_ENERGY_UPDATE_INTERVAL, DEFAULT_GROUP_ENERGY_UPDATE_INTERVAL),
            )
        else:
            self._rounding_digits = int(sensor_config.get(CONF_POWER_SENSOR_PRECISION, DEFAULT_POWER_SENSOR_PRECISION))
            self._update_interval = int(
                sensor_config.get(CONF_GROUP_POWER_UPDATE_INTERVAL, DEFAULT_GROUP_POWER_UPDATE_INTERVAL),
            )
        self._attr_suggested_display_precision = self._rounding_digits
        category_key = CONF_ENERGY_SENSOR_CATEGORY if self._is_energy_sensor else CONF_POWER_SENSOR_CATEGORY
        entity_category = sensor_config.get(category_key)
        if entity_category:
            self._attr_entity_category = EntityCategory(entity_category)
        if unique_id:
            self._attr_unique_id = unique_id
        self._native_value_exact = Decimal(0)
        self._member_states: dict[str, Decimal] = {}
        self._ignore_unavailable_state = bool(self._sensor_config.get(CONF_IGNORE_UNAVAILABLE_STATE))
        self.member_class = SensorDeviceClass.ENERGY if self._is_energy_sensor else SensorDeviceClass.POWER
        self._group_type = group_type
        self._start_time: float = time.time()
        self._last_update_time: float = 0
        self._update_interval_exceeded_callback: CALLBACK_TYPE | None = None
        self._history_importer: HistoryImporter | None = None
        self.member_resolver: Callable[[], Awaitable[set[str]]] | None = None
        self._unsubscribe_members: CALLBACK_TYPE | None = None

    def set_explicit_members(self, members: list[Entity]) -> None:
        """Keep explicitly configured YAML sensors when the include filter changes."""
        explicit = filter_entity_list_by_class(members, self.member_class)

        async def resolve_yaml_members() -> set[str]:
            include = self._sensor_config[CONF_INCLUDE]
            entity_filter = create_composite_filter(include, self.hass, FilterOperator.AND)
            result = await find_entities(
                self.hass, entity_filter, include.get(CONF_INCLUDE_NON_POWERCALC_SENSORS, True), discover=False
            )
            return explicit | filter_entity_list_by_class(result.resolved, self.member_class)

        self.member_resolver = resolve_yaml_members

    def set_history_importer(self, hass: HomeAssistant, entry: ConfigEntry, import_id: str) -> None:
        kind = HistoryKind.ENERGY if self._is_energy_sensor else HistoryKind.POWER
        self._history_importer = HistoryImporter(hass, entry, import_id, kind)

    async def async_added_to_hass(self) -> None:
        """Register state listeners."""
        await super().async_added_to_hass()

        groups = get_sensor_registry(self.hass).group_entity_ids
        groups.add(self.entity_id)
        self.async_on_remove(partial(groups.discard, self.entity_id))
        if self._update_interval > 0:
            self.async_on_remove(self._cancel_update_interval_exceeded_callback)

        self.async_on_remove(start.async_at_start(self.hass, self.on_start))

        if CONF_HIDE_MEMBERS in self._sensor_config:
            self._async_hide_members(bool(self._sensor_config.get(CONF_HIDE_MEMBERS)))

    async def async_will_remove_from_hass(self) -> None:
        """
        This will trigger when entity is about to be removed from HA
        Unhide the entities, when they where hidden before.
        """
        if self._unsubscribe_members:
            self._unsubscribe_members()
            self._unsubscribe_members = None
        if self._history_importer:
            await self._history_importer.async_stop()
            # on_start may still be running; without an importer it cannot start one after removal.
            self._history_importer = None
        if self._sensor_config.get(CONF_HIDE_MEMBERS) is True:
            self._async_hide_members(False)

    @callback
    def _async_hide_members(self, hide: bool, members: set[str] | None = None) -> None:
        """Hide/unhide group members."""
        registry = er.async_get(self.hass)
        sensors = get_sensor_registry(self.hass)
        for entity_id in self._entities if members is None else members:
            sensors.set_group_member_hidden(self.entity_id, entity_id, hide)
            registry_entry = registry.async_get(entity_id)
            if not registry_entry:
                continue

            if registry_entry.hidden_by == er.RegistryEntryHider.USER:
                continue
            options = registry_entry.options.get(DOMAIN)
            # While totals own visibility, preserve any manual change the user made.
            if options and options.get(HIDDEN_BY_PLUG_TOTALS):
                continue
            if not hide and sensors.is_hidden_by_group(entity_id):
                continue

            hidden_by = er.RegistryEntryHider.INTEGRATION if hide else None
            registry.async_update_entity(entity_id, hidden_by=hidden_by)

    @callback
    def on_state_change(self, event: Event[EventStateChangedData]) -> None:
        """Triggered when one of the group entities changes state."""
        new_state = event.data.get("new_state")
        if not new_state:  # pragma: no cover
            return
        _LOGGER.debug("Group sensor %s. State change for %s: %s", self.entity_id, new_state.entity_id, new_state)
        calculated_new_state = self.calculate_new_state(new_state)
        self.set_new_state(calculated_new_state)

    async def _domain_members(self) -> set[str]:
        domain = self._sensor_config[CONF_DOMAIN]
        if domain == CONF_ALL:
            entity_ids = {
                entity.entity_id
                for entity in er.async_get(self.hass).entities.values()
                if not entity.disabled
                and (entity.device_class or entity.original_device_class) == self.device_class
                and not (entity.platform == DOMAIN and self._is_group_entity(entity))
            }
        else:
            entity_ids = filter_entity_list_by_class(
                get_sensor_registry(self.hass).get_by_domain(domain),
                self.member_class,
            )
        return entity_ids.difference(self._sensor_config.get(CONF_EXCLUDE_ENTITIES) or [])

    def _is_group_entity(self, entity: er.RegistryEntry) -> bool:
        if entity.config_entry_id is None:
            return get_sensor_registry(self.hass).get_by_entity_id(entity.entity_id) is None
        entry = self.hass.config_entries.async_get_entry(entity.config_entry_id)
        return is_plug_total(entity.config_entry_id, entity.unique_id) or bool(
            entry and entry.data.get(CONF_SENSOR_TYPE) == SensorType.GROUP
        )

    async def init_domain_group(self) -> None:
        if self._group_type == GroupType.DOMAIN:
            self.member_resolver = self._domain_members
            self._entities = await self._domain_members()

    def _watch_membership(self) -> None:
        """Batch registry changes so a device and all its sensors are resolved together."""
        if self.member_resolver is None:
            return
        refresh = Debouncer(self.hass, _LOGGER, cooldown=1, immediate=False, function=self._refresh_members)
        self.async_on_remove(refresh.async_shutdown)
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_SENSORS_REGISTERED, refresh.async_schedule_call)
        )

        @callback
        def registry_changed[T: Mapping[str, Any]](event: Event[T]) -> None:
            changes = event.data.get("changes")
            if (
                changes
                and not event.data.get("old_entity_id")
                and not set(changes).intersection(
                    {
                        "area_id",
                        "floor_id",
                        "device_id",
                        "labels",
                        "disabled_by",
                        "entity_id",
                        "device_class",
                        "original_device_class",
                        "entity_category",
                    }
                )
            ):
                return
            refresh.async_schedule_call()

        listen = self.hass.bus.async_listen
        self.async_on_remove(listen(er.EVENT_ENTITY_REGISTRY_UPDATED, registry_changed))
        self.async_on_remove(listen(device_registry.EVENT_DEVICE_REGISTRY_UPDATED, registry_changed))
        self.async_on_remove(listen(area_registry.EVENT_AREA_REGISTRY_UPDATED, registry_changed))
        # Catch sensors registered between resolving the initial members and HA startup.
        refresh.async_schedule_call()

    async def _refresh_members(self) -> None:
        try:
            assert self.member_resolver is not None
            members = await self.member_resolver()
        except SensorConfigurationError as err:
            _LOGGER.warning("Cannot refresh members of %s: %s", self.entity_id, err)
            return
        members.discard(self.entity_id)
        if members == self._entities:
            return
        if self._sensor_config.get(CONF_HIDE_MEMBERS):
            self._async_hide_members(False, self._entities - members)
            self._async_hide_members(True, members - self._entities)
        self._entities = members
        self._member_states.clear()
        await self._track_members()

    async def on_start(self, _: HomeAssistant, /) -> None:
        """Initialize group sensor when HA is starting."""
        await self._async_start_tracking_members()
        self._start_history_import()

    @callback
    def _start_history_import(self) -> None:
        if self._history_importer and self.native_unit_of_measurement:
            self._history_importer.start(self.entity_id, self.native_unit_of_measurement)

    async def _async_start_tracking_members(self) -> None:
        await self.init_domain_group()
        self._watch_membership()
        await self._track_members()

    async def _track_members(self) -> None:
        if self._unsubscribe_members:
            self._unsubscribe_members()
            self._unsubscribe_members = None
        if not self._sensor_config.get(CONF_DISABLE_EXTENDED_ATTRIBUTES, False):
            self._attr_extra_state_attributes = {ATTR_ENTITIES: self._entities, ATTR_IS_GROUP: True}
        if not self._entities:
            _LOGGER.warning("No entities for group sensor %s, setting to unavailable", self.entity_id)
            self._attr_available = False
            self.async_write_ha_state()
            return

        self._unsubscribe_members = async_track_state_change_event(self.hass, self._entities, self.on_state_change)

        await self.initial_update()

    async def initial_update(self) -> None:
        """Initial update for the group sensor state."""
        all_states = [self.hass.states.get(entity_id) for entity_id in self._entities]
        states: list[State] = list(filter(None, all_states))
        available_states = [state for state in states if state and state.state not in UNAVAILABLE_STATES]
        if not available_states and not self._ignore_unavailable_state:
            new_state: Decimal | str = STATE_UNAVAILABLE
        else:
            new_state = self.calculate_initial_state(available_states, states)
        self.set_new_state(new_state)

    @callback
    def set_new_state(self, state: Decimal | str) -> None:
        """Set the new state and update the entity."""
        if state == STATE_UNAVAILABLE or not isinstance(state, Decimal):
            self._attr_available = self._ignore_unavailable_state
            self.async_write_ha_state()
            return

        self._attr_available = True
        self._set_native_value(state, write_state=False)

        # Throttled future update pending, return early
        if self._update_interval_exceeded_callback:
            return

        current_time = time.time()
        if self._should_throttle(current_time):

            @callback
            def _update_interval_callback(now: datetime) -> None:
                self._update_interval_exceeded_callback = None
                self._last_update_time = time.time()
                self.async_write_ha_state()

            self._update_interval_exceeded_callback = async_call_later(
                self.hass,
                self._get_update_delay(current_time),
                _update_interval_callback,
            )
            return

        self._cancel_update_interval_exceeded_callback()
        self._last_update_time = current_time
        self.async_write_ha_state()

    def _get_update_delay(self, current_time: float) -> float:
        if not self._is_energy_sensor or self._update_interval > STATISTICS_INTERVAL:
            return self._update_interval

        # Publish one second before Recorder closes each five-minute period.
        # Changes after that cutoff belong to the next scheduled update.
        seconds_until_flush = STATISTICS_INTERVAL - (current_time + 1) % STATISTICS_INTERVAL
        return min(self._update_interval, seconds_until_flush)

    def _should_throttle(self, current_time: float) -> bool:
        if self._update_interval == 0:
            return False

        # Don't throttle initial updates within first 5 seconds after startup
        if current_time - self._start_time < 5:
            return False

        if self._last_update_time == 0:
            return False  # pragma: no cover

        # Apply a minimum throttle of 100ms to prevent flooding during rapid changes
        if current_time - self._last_update_time < 0.1:
            return True

        return current_time - self._last_update_time < self._update_interval

    def _cancel_update_interval_exceeded_callback(self) -> None:
        if self._update_interval_exceeded_callback:  # pragma: no cover
            self._update_interval_exceeded_callback()
            self._update_interval_exceeded_callback = None

    def _get_state_value_in_native_unit(self, state: State) -> Decimal:
        """Convert value of member entity state to match the unit of measurement of the group sensor."""
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit and self._attr_native_unit_of_measurement != unit:
            value = convert_to_decimal(state.state, unit, self._attr_native_unit_of_measurement)
        else:
            value = parse_decimal(state.state)
        if value is None:
            _LOGGER.warning(
                "Error converting state value %s to Decimal for %s",
                state.state,
                state.entity_id,
            )
            return Decimal(0)
        return value

    def _set_native_value(self, value: Decimal, write_state: bool = True) -> None:
        self._native_value_exact = value
        self._attr_native_value = round(value, self._rounding_digits)
        if write_state:
            self.async_write_ha_state()

    @property
    def entities(self) -> set[str]:
        return self._entities

    def get_group_entities(self) -> dict[str, set[str]]:
        return {ATTR_ENTITIES: self._entities}

    def debug_group(self) -> dict[str, Any]:
        members: dict[str, dict[str, str | None]] = {}
        for entity_id in sorted(self._entities):
            members[entity_id] = self._get_member_debug_info(entity_id)

        return {
            ATTR_STATE: str(self.state),
            ATTR_UNIT_OF_MEASUREMENT: self.native_unit_of_measurement,
            ATTR_MEMBERS: members,
        }

    def _get_member_debug_info(self, entity_id: str) -> dict[str, str | None]:
        state = self.hass.states.get(entity_id)
        if state is None:
            return {
                ATTR_STATE: None,
                ATTR_UNIT_OF_MEASUREMENT: None,
            }

        if state.state in UNAVAILABLE_STATES:
            return {
                ATTR_STATE: str(state.state),
                ATTR_UNIT_OF_MEASUREMENT: state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
            }

        converted_value = round(self._get_state_value_in_native_unit(state), self._rounding_digits)
        return {
            ATTR_STATE: str(converted_value),
            ATTR_UNIT_OF_MEASUREMENT: self.native_unit_of_measurement,
        }

    @abstractmethod
    def calculate_initial_state(
        self,
        member_available_states: list[State],
        member_states: list[State],
    ) -> Decimal | str:
        """Implementation for the initial state calculation"""

    @abstractmethod
    def calculate_new_state(
        self,
        state: State,
    ) -> Decimal | str:
        """Implementation for the state calculation whenever a member entity changes state"""


class GroupedPowerSensor(GroupedSensor, PowerSensor):
    """Grouped power sensor. Sums all values of underlying individual power sensors."""

    device_name = DeviceName("power")
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _is_energy_sensor = False

    def calculate_initial_state(
        self,
        member_available_states: list[State],
        member_states: list[State],
    ) -> Decimal | str:
        self._member_states = {
            state.entity_id: self._get_state_value_in_native_unit(state) for state in member_available_states
        }
        return self.get_summed_state()

    def calculate_new_state(self, state: State) -> Decimal | str:
        if state.state in UNAVAILABLE_STATES:
            if state.entity_id in self._member_states:
                del self._member_states[state.entity_id]
        else:
            self._member_states[state.entity_id] = self._get_state_value_in_native_unit(state)
        return self.get_summed_state()

    def get_summed_state(self) -> Decimal | str:
        if not self._member_states:
            return Decimal(0) if self._ignore_unavailable_state else STATE_UNAVAILABLE

        return Decimal(sum(self._member_states.values()))


class GroupEnergyStart(TypedDict):
    """Initial live energy readings saved with the restored group state."""

    import_id: str
    value: str
    readings: dict[str, str]


@dataclass
class GroupEnergyExtraStoredData(SensorExtraStoredData):
    history_start: GroupEnergyStart

    @override
    def as_dict(self) -> dict[str, Any]:
        return {**super().as_dict(), "history_start": self.history_start}


class GroupedEnergySensor(GroupedSensor, RestoreSensor, EnergySensor):
    """Grouped energy sensor. Sums all values of underlying individual energy sensors."""

    device_name = DeviceName("energy")
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _is_energy_sensor = True

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        entities: set[str],
        entity_id: str,
        sensor_config: dict[str, Any],
        group_type: GroupType,
        unique_id: str | None = None,
    ) -> None:
        super().__init__(
            hass,
            name,
            entities,
            entity_id,
            sensor_config,
            group_type,
            unique_id,
        )

        self._attr_native_unit_of_measurement = ENERGY_UNIT_PREFIX_MAPPING.get(
            sensor_config.get(CONF_ENERGY_SENSOR_UNIT_PREFIX, UnitPrefix.NONE),
            UnitOfEnergy.WATT_HOUR,
        )
        self._start_at_zero = bool(sensor_config.get(CONF_GROUP_ENERGY_START_AT_ZERO, True))
        self._prev_state_store: PreviousStateStore = PreviousStateStore(hass)
        self._history_start: GroupEnergyStart | None = None

    async def async_added_to_hass(self) -> None:
        """Register state listeners."""

        self._prev_state_store = await PreviousStateStore.async_get_instance(self.hass)

        await self.restore_last_state()
        await super().async_added_to_hass()

    async def _track_members(self) -> None:
        # A returning meter would add its lifetime reading twice without its previous value.
        if self._start_at_zero or self.member_resolver is None:
            self._prev_state_store.cleanup_entity_states(
                self.entity_id, self._entities, keep_unregistered=self.member_resolver is not None
            )
        await super()._track_members()

    @callback
    def _start_history_import(self) -> None:
        if self._history_importer is None or not self.native_unit_of_measurement:
            return
        if self._sensor_config.get(CONF_GROUP_HISTORY_BACKFILLED):
            super()._start_history_import()
            return
        if self._history_start is None:
            self._history_start = self._get_history_start()
        self._history_importer.start(
            self.entity_id, self.native_unit_of_measurement, get_live_sum_offset=self._get_live_sum_offset
        )

    def _get_history_start(self) -> GroupEnergyStart:
        """Snapshot the start of live tracking so retries and restarts use the same readings."""
        starting_value = convert_to_decimal(self._native_value_exact, self.native_unit_of_measurement, PLAN_ENERGY_UNIT)
        assert starting_value is not None
        starting_readings: dict[str, str] = {}
        for entity_id in self._entities:
            state = self._prev_state_store.get_entity_state(self.entity_id, entity_id)
            if state is not None:
                reading = convert_to_decimal(
                    state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), PLAN_ENERGY_UNIT
                )
                if reading is not None and reading.is_finite():
                    starting_readings[entity_id] = str(reading)
        return {
            "import_id": str(self._sensor_config[CONF_GROUP_HISTORY_IMPORT_ID]),
            "value": str(starting_value),
            "readings": starting_readings,
        }

    def _get_live_sum_offset(self, data: HistoryData) -> Decimal:
        assert self._history_start is not None
        starting_readings = self._history_start["readings"]
        total = Decimal(data["points"][max(data["points"])])
        historical_readings = data["readings"].keys() & self._entities
        historical_sources = self._entities.intersection(data.get("energy_sources", historical_readings))
        missing = historical_sources - starting_readings.keys()
        if missing:
            members = ", ".join(sorted(missing))
            if not self._sensor_config.get(CONF_GROUP_ENERGY_START_AT_ZERO, True):
                raise HistoryConflictError(f"{self.entity_id} has no starting reading for {members}")
            _LOGGER.warning("Some readings were missing when %s started: %s", self.entity_id, members)
        for entity_id in historical_readings & starting_readings.keys():
            total += max(Decimal(0), Decimal(starting_readings[entity_id]) - Decimal(data["readings"][entity_id]))
        return total - Decimal(self._history_start["value"])

    @property
    @override
    def extra_restore_state_data(self) -> SensorExtraStoredData:
        restored = super().extra_restore_state_data
        if self._history_start is None:
            return restored
        return GroupEnergyExtraStoredData(
            restored.native_value, restored.native_unit_of_measurement, self._history_start
        )

    async def async_reset(self) -> None:
        """Reset the group sensor and underlying member sensor when supported."""
        _LOGGER.debug("%s: Reset grouped energy sensor", self.entity_id)
        self._set_native_value(Decimal(0))

        for entity_id in self._entities:
            _LOGGER.debug("Resetting %s", entity_id)
            await self.hass.services.async_call(
                DOMAIN,
                SERVICE_RESET_ENERGY,
                {ATTR_ENTITY_ID: entity_id},
                blocking=True,
            )
            if self._prev_state_store:
                self._prev_state_store.set_entity_state(
                    self.entity_id,
                    entity_id,
                    State(entity_id, "0.00"),
                )

    async def async_calibrate(self, value: str) -> None:
        _LOGGER.debug("%s: Calibrate group energy sensor to: %s", self.entity_id, value)
        self._set_native_value(Decimal(value))

    def calculate_initial_state(
        self,
        member_available_states: list[State],
        member_states: list[State],
    ) -> Decimal:
        """Calculate the new group energy sensor state.

        For each member, calculate the delta between the previous known state and the current.
        """
        group_sum = self._native_value_exact
        _LOGGER.debug("%s: Recalculate, current value: %s", self.entity_id, group_sum)
        for state in member_available_states:
            group_sum += self.calculate_delta(state)

        _LOGGER.debug(
            "%s: New value: %s",
            self.entity_id,
            round(group_sum, self._rounding_digits),
        )
        return group_sum

    def calculate_new_state(self, state: State) -> Decimal | str:
        group_sum = self._native_value_exact
        if state.state in UNAVAILABLE_STATES:
            if group_sum == 0:
                return STATE_UNAVAILABLE
            _LOGGER.debug(
                "skipping state for %s, sensor unavailable or unknown",
                state.entity_id,
            )
            return group_sum

        _LOGGER.debug("%s: Recalculate, current value: %s", self.entity_id, group_sum)

        group_sum += self.calculate_delta(state)
        _LOGGER.debug(
            "%s: New value: %s",
            self.entity_id,
            round(group_sum, self._rounding_digits),
        )
        return group_sum

    def calculate_delta(self, state: State) -> Decimal:
        """Calculate the delta between the current and previous state."""
        prev_state = self._prev_state_store.get_entity_state(
            self.entity_id,
            state.entity_id,
        )

        cur_value = self._get_state_value_in_native_unit(state)
        prev_value = self._get_state_value_in_native_unit(prev_state) if prev_state is not None else Decimal(0)

        # Always store current state as the new "previous" state
        self._prev_state_store.set_entity_state(
            self.entity_id,
            state.entity_id,
            state,
        )

        delta = Decimal(0) if prev_state is None and self._start_at_zero else cur_value - prev_value

        if _LOGGER.isEnabledFor(logging.DEBUG):  # pragma: no cover
            _LOGGER.debug(
                "delta for entity %s: %s, prev=%s, cur=%s",
                state.entity_id,
                round(delta, self._rounding_digits),
                round(prev_value, self._rounding_digits),
                round(cur_value, self._rounding_digits),
            )

        if delta < 0:
            _LOGGER.warning(
                "skipping state for %s, probably erroneous value or sensor was reset",
                state.entity_id,
            )
            return Decimal(0)

        return delta

    async def restore_last_state(self) -> None:
        """Restore the last known state of the group sensor."""
        last_state = await self.async_get_last_state()
        last_sensor_state = await self.async_get_last_sensor_data()
        is_new_group_import = self._history_importer and not self._sensor_config.get(CONF_GROUP_HISTORY_BACKFILLED)
        if is_new_group_import and (extra := await self.async_get_last_extra_data()) is not None:
            history_start = cast(GroupEnergyStart | None, extra.as_dict().get("history_start"))
            if history_start and history_start["import_id"] == self._sensor_config[CONF_GROUP_HISTORY_IMPORT_ID]:
                self._history_start = history_start

        # Native sensor data retains the total even when the displayed state
        # was unknown or unavailable when the entity was removed.
        restored = parse_decimal(last_sensor_state.native_value) if last_sensor_state else None
        if restored is None and last_state:
            if last_state.state in UNAVAILABLE_STATES:
                return
            restored = parse_decimal(last_state.state)

        if restored is None:
            if not is_new_group_import:
                _LOGGER.warning("%s: Could not restore last state", self.entity_id)
            return

        self._set_native_value(restored)
        _LOGGER.debug(
            "%s: Restoring state: %s",
            self.entity_id,
            self._attr_native_value,
        )


@dataclass(frozen=True, slots=True)
class MemberReading:
    state: State
    registry_id: str | None


class PreviousStateStore:
    @staticmethod
    @singleton("powercalc_group_storage")
    async def async_get_instance(hass: HomeAssistant) -> PreviousStateStore:
        """Get the singleton instance of this data helper."""
        instance = PreviousStateStore(hass)

        try:
            _LOGGER.debug("Load previous energy sensor states from store")
            stored_states = await instance.store.async_load() or {}
            for group, entities in stored_states.items():
                readings: dict[str, MemberReading] = {}
                for entity_id, json_state in entities.items():
                    if state := State.from_dict(json_state):
                        readings[entity_id] = MemberReading(state, json_state.get("registry_id"))
                instance.states[group] = readings
        except HomeAssistantError:  # pragma: no cover
            _LOGGER.exception("Error loading previous energy sensor states")

        instance.async_setup_dump()
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, instance._registry_changed)

        return instance

    def __init__(self, hass: HomeAssistant) -> None:
        self.store: Store[StoredStates] = PreviousStateStoreStore(
            hass,
            STORAGE_VERSION,
            STORAGE_KEY,
            encoder=JSONEncoder,
        )
        self.states: dict[str, dict[str, MemberReading]] = {}
        self.hass = hass

    def get_entity_state(self, group: str, entity_id: str) -> State | None:
        reading = self.states.get(group, {}).get(entity_id)
        if reading is None:
            return None
        # A reconnected meter can reclaim its registry ID. A replacement only reuses its name.
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry and reading.registry_id and entry.id != reading.registry_id:
            return None
        return reading.state

    def set_entity_state(self, group: str, entity_id: str, state: State) -> None:
        """Set the state for an energy sensor."""
        readings = self.states.setdefault(group, {})
        entry = er.async_get(self.hass).async_get(entity_id)
        registry_id = entry.id if entry else None
        if entry is None and entity_id in readings:
            # A final state update can arrive after the meter leaves the registry.
            registry_id = readings[entity_id].registry_id
        readings[entity_id] = MemberReading(state, registry_id)

    @callback
    def _registry_changed(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        """Follow renames and discard readings only when the group itself is deleted."""
        data = event.data
        entity_id = data["entity_id"]
        if data["action"] == "remove":
            changed = self.states.pop(entity_id, None) is not None
        elif data["action"] == "update" and (old_id := data.get("old_entity_id")):
            changed = old_id in self.states
            if changed:
                self.states[entity_id] = self.states.pop(old_id)
            for readings in self.states.values():
                if old_id in readings:
                    readings[entity_id] = readings.pop(old_id)
                    changed = True
        else:
            return
        if changed:
            self.hass.async_create_task(self.persist_states())

    def cleanup_entity_states(self, group: str, current_entities: set[str], *, keep_unregistered: bool) -> None:
        """Keep temporarily missing meters when refreshing a dynamic filter."""
        group_states = self.states.get(group)
        if group_states is None:
            return

        registry = er.async_get(self.hass)
        for entity_id in group_states.keys() - current_entities:
            if keep_unregistered and group_states[entity_id].registry_id and not registry.async_get(entity_id):
                continue
            _LOGGER.debug("Removing entity %s from group %s in PreviousStateStore", entity_id, group)
            group_states.pop(entity_id, None)

    async def persist_states(self) -> None:
        """Save a snapshot of the current states to storage.

        While Home Assistant is stopping, Store only serializes the data at the final write,
        so the live dict would pick up member updates that arrive after the stop event.
        """
        snapshot: StoredStates = {}
        for group, readings in self.states.items():
            snapshot[group] = {
                entity_id: {**reading.state.as_dict(), "registry_id": reading.registry_id}
                for entity_id, reading in readings.items()
            }
        try:
            await self.store.async_save(snapshot)
        except HomeAssistantError:  # pragma: no cover
            _LOGGER.exception("Error saving current states")

    @callback
    def async_setup_dump(self) -> None:
        """Set up the listeners for persistence."""

        async def _async_dump_states(*_: object) -> None:
            await self.persist_states()

        # Dump states periodically
        cancel_interval = async_track_time_interval(
            self.hass,
            _async_dump_states,
            STATE_DUMP_INTERVAL,
            cancel_on_shutdown=True,
        )

        async def _async_dump_states_at_stop(*_: object) -> None:
            cancel_interval()
            await self.persist_states()

        # Dump states when stopping hass
        self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP,
            _async_dump_states_at_stop,
        )


class PreviousStateStoreStore(Store[StoredStates]):
    """Store area registry data."""

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict[str, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Migrate to the new version."""
        if old_major_version == 1:
            return {}
        return old_data  # pragma: no cover
