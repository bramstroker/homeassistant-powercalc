from abc import abstractmethod
from asyncio import CancelledError, Task, timeout
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from decimal import Decimal
import logging
import time
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.sensor import (
    DOMAIN as SENSOR_DOMAIN,
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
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
from homeassistant.helpers import entity_registry as er, start
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
    async_track_utc_time_change,
)
from homeassistant.helpers.json import JSONEncoder
from homeassistant.helpers.singleton import singleton
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from custom_components.powercalc.analytics.analytics import collect_analytics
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
    CONF_GROUP_HISTORY_IMPORT_ID,
    CONF_GROUP_MEMBER_DEVICES,
    CONF_GROUP_MEMBER_SENSORS,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_POWER_UPDATE_INTERVAL,
    CONF_GROUP_TYPE,
    CONF_HIDE_MEMBERS,
    CONF_IGNORE_UNAVAILABLE_STATE,
    CONF_INCLUDE_NON_POWERCALC_SENSORS,
    CONF_POWER_SENSOR_CATEGORY,
    CONF_POWER_SENSOR_PRECISION,
    CONF_SENSOR_TYPE,
    CONF_SUB_GROUPS,
    CONF_UTILITY_METER_NET_CONSUMPTION,
    DATA_DOMAIN_ENTITIES,
    DATA_GROUP_SIZES,
    DEFAULT_ENERGY_SENSOR_PRECISION,
    DEFAULT_GROUP_ENERGY_UPDATE_INTERVAL,
    DEFAULT_GROUP_POWER_UPDATE_INTERVAL,
    DEFAULT_POWER_SENSOR_PRECISION,
    DOMAIN,
    ENTRY_DATA_ENERGY_ENTITY,
    ENTRY_DATA_POWER_ENTITY,
    SERVICE_RESET_ENERGY,
    UNAVAILABLE_STATES,
    GroupType,
    SensorType,
    UnitPrefix,
)
from custom_components.powercalc.group_include.filter import (
    AreaFilter,
    CompositeFilter,
    DeviceFilter,
    EntityFilter,
    FilterOperator,
    FloorFilter,
)
from custom_components.powercalc.group_include.include import find_entities
from custom_components.powercalc.helpers import async_cache
from custom_components.powercalc.sensors.abstract import (
    BaseEntity,
    generate_energy_sensor_entity_id,
    generate_energy_sensor_name,
    generate_power_sensor_entity_id,
    generate_power_sensor_name,
)
from custom_components.powercalc.sensors.energy import EnergySensor, VirtualEnergySensor, VirtualStandbyEnergySensor
from custom_components.powercalc.sensors.energy_related import create_energy_related_sensors
from custom_components.powercalc.sensors.group.history import (
    BEFORE_FIRST_READING,
    HistoryData,
    LiveHistory,
    MeterReading,
    async_export_statistics,
    async_read_missed_states,
    async_save_history,
    history_statistic_id,
    history_store,
    recorder_is_loaded,
)
from custom_components.powercalc.sensors.power import PowerSensor
from custom_components.powercalc.unit import (
    ENERGY_UNIT_PREFIX_MAPPING,
    convert_to_decimal,
    parse_decimal,
)

ENTITY_ID_FORMAT = SENSOR_DOMAIN + ".{}"

_LOGGER = logging.getLogger(__name__)

# Predicate used to narrow a list of entities down to the group members.
EntityPredicate = Callable[[Entity], bool]
# Shape persisted by PreviousStateStoreStore: group id -> entity id -> serialized State.
StoredStates = dict[str, dict[str, Any]]
STORAGE_KEY = "powercalc_group"
STORAGE_VERSION = 2
# How long between periodically saving the current states to disk
STATE_DUMP_INTERVAL = timedelta(minutes=10)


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
    entry: ConfigEntry,
    sensor_config: ConfigType,
) -> list[Entity]:
    """Create group sensors based on a config_entry."""
    group_name = str(entry.data.get(CONF_NAME))

    unique_id = sensor_config.get(CONF_UNIQUE_ID)
    if not unique_id:
        sensor_config[CONF_UNIQUE_ID] = entry.entry_id  # pragma: nocover

    power_sensor_ids = await resolve_entity_ids_recursively(hass, entry, SensorDeviceClass.POWER)

    energy_sensor_ids = await resolve_entity_ids_recursively(hass, entry, SensorDeviceClass.ENERGY)

    return create_group_sensors_custom(hass, group_name, sensor_config, power_sensor_ids, energy_sensor_ids)


def create_group_sensors_custom(
    hass: HomeAssistant,
    group_name: str,
    sensor_config: dict[str, Any],
    power_sensor_ids: set[str],
    energy_sensor_ids: set[str],
    force_create: bool = False,
) -> list[Entity]:
    """Create grouped power and energy sensors."""

    group_sensors: list[Entity] = []
    if CONF_NAME not in sensor_config:
        sensor_config[CONF_NAME] = group_name

    group_type: GroupType = GroupType(sensor_config.get(CONF_GROUP_TYPE, GroupType.CUSTOM))

    power_sensor = None
    if power_sensor_ids or force_create:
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
        group_sensors.extend(create_energy_related_sensors(hass, sensor_config, energy_sensor))

    collect_analytics(hass, None).add(DATA_GROUP_SIZES, len(power_sensor_ids) + len(energy_sensor_ids))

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


@async_cache
async def build_entity_include_filter(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> EntityFilter:
    """Build and cache the entity filter based on the entry data."""
    return _build_entity_include_filter(hass, entry.data)


def _build_entity_include_filter(hass: HomeAssistant, config: Mapping[str, Any]) -> EntityFilter:
    filters: list[EntityFilter] = []
    if CONF_AREA in config:
        filters.append(AreaFilter(hass, config[CONF_AREA]))
    if CONF_FLOOR in config:
        filters.append(FloorFilter(hass, config[CONF_FLOOR]))
    if CONF_GROUP_MEMBER_DEVICES in config:
        filters.append(DeviceFilter(set(config[CONF_GROUP_MEMBER_DEVICES])))
    return CompositeFilter(filters, FilterOperator.OR)


async def resolve_entity_ids_recursively(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_class: SensorDeviceClass,
    resolved_ids: set[str] | None = None,
    seen_entry_ids: set[str] | None = None,
) -> set[str]:
    """Get all the entity IDs for the current group and all the subgroups.

    Groups can reference each other as a subgroup, either in a cycle or as two groups sharing
    the same subgroup. `seen_entry_ids` makes sure every group is only visited once, so a cycle
    does not recurse until the stack runs out.
    """
    if resolved_ids is None:
        resolved_ids = set()
    if seen_entry_ids is None:
        seen_entry_ids = set()

    if entry.entry_id in seen_entry_ids:
        _LOGGER.debug("Group config entry %s already resolved, skipping", entry.entry_id)
        return resolved_ids
    seen_entry_ids.add(entry.entry_id)

    await resolve_group_members(hass, entry.data, device_class, resolved_ids, seen_entry_ids, entry)
    return resolved_ids


async def resolve_group_members(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    device_class: SensorDeviceClass,
    resolved_ids: set[str] | None = None,
    seen_entry_ids: set[str] | None = None,
    entry: ConfigEntry | None = None,
) -> set[str]:
    """Resolve the same group members for setup and for a pre-creation preview."""
    if resolved_ids is None:
        resolved_ids = set()
    if seen_entry_ids is None:
        seen_entry_ids = set()

    _add_member_entry_ids(hass, config, device_class, resolved_ids)
    _add_specified_sensors(config, device_class, resolved_ids)
    await _add_include_based_sensors(hass, config, device_class, resolved_ids, entry)
    await _add_subgroup_entities(hass, config, device_class, resolved_ids, seen_entry_ids)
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


async def _add_include_based_sensors(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    device_class: SensorDeviceClass,
    resolved_ids: set[str],
    entry: ConfigEntry | None,
) -> None:
    """Add entities from the defined areas, devices and floors."""
    if all(key not in config for key in (CONF_AREA, CONF_FLOOR, CONF_GROUP_MEMBER_DEVICES)):
        return

    entity_filter = (
        await build_entity_include_filter(hass, entry) if entry else _build_entity_include_filter(hass, config)
    )
    result = await find_entities(hass, entity_filter, bool(config.get(CONF_INCLUDE_NON_POWERCALC_SENSORS)))
    resolved_ids.update(filter_entity_list_by_class(result.resolved, device_class))


async def _add_subgroup_entities(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    device_class: SensorDeviceClass,
    resolved_ids: set[str],
    seen_entry_ids: set[str],
) -> None:
    """Recursively add entities from subgroups."""
    for subgroup_entry_id in config.get(CONF_SUB_GROUPS) or []:
        subgroup_entry = hass.config_entries.async_get_entry(subgroup_entry_id)
        if subgroup_entry is None:
            _LOGGER.error("Subgroup config entry not found: %s", subgroup_entry_id)
            continue

        await resolve_entity_ids_recursively(hass, subgroup_entry, device_class, resolved_ids, seen_entry_ids)


@callback
def create_grouped_power_sensor(
    hass: HomeAssistant,
    group_name: str,
    group_type: GroupType,
    sensor_config: ConfigType,
    power_sensor_ids: set[str],
) -> GroupedPowerSensor:
    name = generate_power_sensor_name(sensor_config, group_name)
    unique_id = sensor_config.get(CONF_UNIQUE_ID)
    if not unique_id:
        unique_id = generate_unique_id(sensor_config)
    entity_id = generate_power_sensor_entity_id(
        hass,
        sensor_config,
        name=group_name,
        unique_id=unique_id,
    )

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
    name = generate_energy_sensor_name(sensor_config, group_name)
    unique_id = sensor_config.get(CONF_UNIQUE_ID)
    if not unique_id:
        unique_id = generate_unique_id(sensor_config)
    energy_unique_id = f"{unique_id}_energy"
    entity_id = generate_energy_sensor_entity_id(
        hass,
        sensor_config,
        name=group_name,
        unique_id=energy_unique_id,
    )

    _LOGGER.debug("Creating grouped energy sensor: %s (entity_id=%s)", name, entity_id)

    should_create_riemann = bool(sensor_config.get(CONF_FORCE_CALCULATE_GROUP_ENERGY, False))
    if not should_create_riemann and not energy_sensor_ids:
        should_create_riemann = True
    if group_type == GroupType.DOMAIN and sensor_config.get(CONF_DOMAIN) == "all":
        should_create_riemann = False
    if power_sensor and should_create_riemann and not sensor_config.get(CONF_GROUP_HISTORY_IMPORT_ID):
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

    sensor_class = (
        HistoricalGroupedEnergySensor if sensor_config.get(CONF_GROUP_HISTORY_IMPORT_ID) else GroupedEnergySensor
    )
    return sensor_class(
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
        self._group_type = group_type
        self._start_time: float = time.time()
        self._last_update_time: float = 0
        self._update_interval_exceeded_callback: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        """Register state listeners."""
        await super().async_added_to_hass()

        if self._update_interval > 0:
            self.async_on_remove(self._cancel_update_interval_exceeded_callback)

        self.async_on_remove(start.async_at_start(self.hass, self.on_start))

        if CONF_HIDE_MEMBERS in self._sensor_config:
            self._async_hide_members(bool(self._sensor_config.get(CONF_HIDE_MEMBERS)))

        if not self._sensor_config.get(CONF_DISABLE_EXTENDED_ATTRIBUTES, False):
            self._attr_extra_state_attributes = {
                ATTR_ENTITIES: self._entities,
                ATTR_IS_GROUP: True,
            }

    async def async_will_remove_from_hass(self) -> None:
        """
        This will trigger when entity is about to be removed from HA
        Unhide the entities, when they where hidden before.
        """
        if self._sensor_config.get(CONF_HIDE_MEMBERS) is True:
            self._async_hide_members(False)

    @callback
    def _async_hide_members(self, hide: bool) -> None:
        """Hide/unhide group members."""
        registry = er.async_get(self.hass)
        for entity_id in self._entities:
            registry_entry = registry.async_get(entity_id)
            if not registry_entry:
                continue

            # We don't want to touch devices which are forced hidden by the user
            if registry_entry.hidden_by == er.RegistryEntryHider.USER:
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

    async def init_domain_group(self) -> None:
        if self._group_type != GroupType.DOMAIN:
            return
        domain = self._sensor_config.get(CONF_DOMAIN)
        if domain == CONF_ALL:
            entity_registry = er.async_get(self.hass)
            entities = {
                entity.entity_id
                for entity in entity_registry.entities.values()
                if entity.device_class == self.device_class
            }
        else:
            entities = self.hass.data[DOMAIN].get(DATA_DOMAIN_ENTITIES).get(domain, [])
            entities = filter_entity_list_by_class(
                entities,
                SensorDeviceClass.ENERGY if self._is_energy_sensor else SensorDeviceClass.POWER,
            )
        excluded_entities = self._sensor_config.get(CONF_EXCLUDE_ENTITIES) or []
        self._entities = {entity for entity in entities if entity not in excluded_entities}

    async def on_start(self, _: HomeAssistant) -> None:
        """Initialize group sensor when HA is starting."""
        await self.init_domain_group()

        if not self._entities:
            _LOGGER.warning("No entities for group sensor %s, setting to unavailable", self.entity_id)
            self._attr_available = False
            self.async_write_ha_state()
            return

        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                self._entities,
                self.on_state_change,
            ),
        )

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
            self._publish_group_state()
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
                self._publish_group_state()

            self._update_interval_exceeded_callback = async_call_later(
                self.hass,
                self._update_interval,
                _update_interval_callback,
            )
            return

        self._cancel_update_interval_exceeded_callback()
        self._last_update_time = current_time
        self._publish_group_state()

    @callback
    def _publish_group_state(self) -> None:
        self.async_write_ha_state()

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


class GroupedEnergySensor(GroupedSensor, RestoreSensor, EnergySensor):
    """Grouped energy sensor. Sums all values of underlying individual energy sensors."""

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
        self._prev_state_store: PreviousStateStore = PreviousStateStore(hass)

    async def async_added_to_hass(self) -> None:
        """Register state listeners."""

        self._prev_state_store = await PreviousStateStore.async_get_instance(self.hass)
        # Clean up any entities that are no longer part of the group
        self._prev_state_store.cleanup_entity_states(self.entity_id, self._entities)

        await self.restore_last_state()

        await super().async_added_to_hass()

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

        start_at_zero = self._sensor_config.get(CONF_GROUP_ENERGY_START_AT_ZERO, True)
        delta = Decimal(0) if prev_state is None and start_at_zero else cur_value - prev_value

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

        # Native sensor data retains the total even when the displayed state
        # was unknown or unavailable when the entity was removed.
        restored = parse_decimal(last_sensor_state.native_value) if last_sensor_state else None
        if restored is None and last_state:
            if last_state.state in UNAVAILABLE_STATES:
                return
            restored = parse_decimal(last_state.state)

        if restored is None:
            _LOGGER.warning("%s: Could not restore last state", self.entity_id)
            return

        self._set_native_value(restored)
        _LOGGER.debug(
            "%s: Restoring state: %s",
            self.entity_id,
            self._attr_native_value,
        )


# Live checkpoints only need to be a consistent restart point: Recorder replays newer readings.
CHECKPOINT_SAVE_DELAY = 60
ACTIVATION_RETRY_DELAYS = [30, 60, 120, 300, 600]


class HistoricalGroupedEnergySensor(GroupedEnergySensor):
    """Continue the live group total and export closed hours to an external statistic."""

    _attr_available = False

    async def async_added_to_hass(self) -> None:
        import_id = str(self._sensor_config[CONF_GROUP_HISTORY_IMPORT_ID])
        self._statistic_id = history_statistic_id(import_id)
        self._history_store = history_store(self.hass, import_id)
        self._history_data: HistoryData | None = None
        self._live_history: LiveHistory | None = None
        self._activation_task: Task[None] | None = None
        self._activation_attempts = 0
        self._cancel_activation_retry: CALLBACK_TYPE | None = None
        self._export_task: Task[None] | None = None
        self._checkpoint_scheduled = False
        self._removing = False
        self._history_loaded = False
        self._catching_up: list[State] | None = None
        self._prev_state_store = await PreviousStateStore.async_get_instance(self.hass)
        await GroupedSensor.async_added_to_hass(self)
        self._attr_extra_state_attributes = {
            **(self._attr_extra_state_attributes or {}),
            "energy_statistic_id": self._statistic_id,
        }

    async def async_will_remove_from_hass(self) -> None:
        self._removing = True
        if self._cancel_activation_retry:
            self._cancel_activation_retry()
            self._cancel_activation_retry = None
        for task in (self._activation_task, self._export_task):
            if task and not task.done():
                task.cancel()
                with suppress(CancelledError):
                    await task
        # While stopping, Home Assistant flushes the delayed checkpoint in its final write.
        if self._history_loaded and not self.hass.is_stopping:
            try:
                await async_save_history(self._history_store, self._build_checkpoint())
            except HomeAssistantError as err:
                _LOGGER.error("Could not save the energy checkpoint for %s: %s", self.entity_id, err)
        await super().async_will_remove_from_hass()

    async def on_start(self, _: HomeAssistant) -> None:
        self._start_activation()

    @callback
    def _start_activation(self) -> None:
        self._activation_task = self.hass.async_create_background_task(
            self._async_activate_history(),
            f"Initialize energy history for {self.entity_id}",
        )

    async def _async_activate_history(self) -> None:
        try:
            await self._async_load_history()
        except HomeAssistantError as err:
            _LOGGER.warning("Could not resume energy history for %s: %s", self.entity_id, err)
            return
        try:
            await self._async_catch_up()
        except (HomeAssistantError, TimeoutError) as err:
            self._schedule_activation_retry(err)
            return
        self._activation_attempts = 0
        self._history_loaded = True
        self.async_on_remove(
            async_track_utc_time_change(self.hass, self._request_export, minute=range(0, 60, 5), second=10)
        )

    @callback
    def _schedule_activation_retry(self, err: Exception) -> None:
        """Retry the Recorder replay, which can time out while Recorder is busy after startup."""
        delay = ACTIVATION_RETRY_DELAYS[min(self._activation_attempts, len(ACTIVATION_RETRY_DELAYS) - 1)]
        self._activation_attempts += 1
        _LOGGER.warning(
            "Could not replay energy history for %s, retrying in %s seconds: %s",
            self.entity_id,
            delay,
            str(err) or type(err).__name__,
        )

        @callback
        def _retry(_: datetime) -> None:
            self._cancel_activation_retry = None
            self._start_activation()

        self._cancel_activation_retry = async_call_later(self.hass, delay, _retry)

    async def _async_load_history(self) -> None:
        data = await self._history_store.async_load()
        if data is None or not recorder_is_loaded(self.hass):
            raise HomeAssistantError("The energy history checkpoint or Recorder is unavailable")
        self._history_data = data
        self._attr_native_unit_of_measurement = data["unit"]
        self._live_history = LiveHistory(
            unit=data["unit"],
            total=Decimal(data["total"]),
            readings={
                entity_id: MeterReading.load(value)
                for entity_id, value in data["readings"].items()
                if entity_id in self.entities
            },
            hour=datetime.fromisoformat(data["hour"]),
            pending={start: Decimal(total) for start, total in data["pending"].items()},
            display_offset=Decimal(data["display_offset"]),
        )

    async def _async_catch_up(self) -> None:
        assert self._live_history is not None
        live = self._live_history
        self._catching_up = []
        unsubscribe = async_track_state_change_event(self.hass, self.entities, self.on_state_change)
        try:
            missed = await self._async_replay_retained_states()
        except HomeAssistantError, TimeoutError, CancelledError:
            unsubscribe()
            self._catching_up = None
            raise
        self.async_on_remove(unsubscribe)

        for state in sorted([*missed, *self._catching_up], key=lambda state: state.last_updated):
            live.apply_state(state)
        self._catching_up = None
        self._native_value_exact = live.total + live.display_offset
        await self.initial_update()
        self._request_export(dt_util.utcnow())

    async def _async_replay_retained_states(self) -> list[State]:
        assert self._live_history is not None
        assert self._history_data is not None
        live = self._live_history
        stop = dt_util.utcnow()
        retained_since = stop - timedelta(days=get_instance(self.hass).keep_days)
        replay_members = self.entities & (set(live.readings) | set(self._history_data["members"]))
        if not replay_members:
            return []

        if live.hour < retained_since:
            _LOGGER.warning("Some meter states for %s are older than Recorder retention", self.entity_id)
            live.hour = retained_since.replace(minute=0, second=0, microsecond=0)
            live.readings.clear()
        start = max(live.hour - BEFORE_FIRST_READING, retained_since)
        async with timeout(60):
            return await async_read_missed_states(self.hass, replay_members, start, stop)

    @callback
    def _request_export(self, now: datetime) -> None:
        assert self._live_history is not None
        live = self._live_history
        open_hour = live.hour
        live.close_hours(now)
        if live.hour != open_hour:
            self._schedule_checkpoint()
        export_running = self._export_task is not None and not self._export_task.done()
        if not live.pending or self._removing or export_running:
            return
        _LOGGER.debug("%s: Exporting %s hourly statistics through %s", self.entity_id, len(live.pending), live.hour)
        pending = {start: str(total) for start, total in live.pending.items()}
        self._export_task = self.hass.async_create_background_task(
            self._async_export_hours(pending), f"Export energy statistics for {self.entity_id}"
        )

    @callback
    def on_state_change(self, event: Event[EventStateChangedData]) -> None:
        if self._catching_up is not None:
            if state := event.data["new_state"]:
                self._catching_up.append(state)
            return
        super().on_state_change(event)

    def calculate_delta(self, state: State) -> Decimal:
        assert self._live_history is not None
        before = self._live_history.total
        self._live_history.apply_state(state)
        self._schedule_checkpoint()
        return self._live_history.total - before

    def _set_native_value(self, value: Decimal, write_state: bool = True) -> None:
        if write_state and self._live_history is not None:
            # Calibration affects the live display, not the consumption statistics.
            self._live_history.display_offset = value - self._live_history.total
            self._schedule_checkpoint()
        super()._set_native_value(value, write_state=False)
        if write_state:
            self._publish_group_state()

    @callback
    def _publish_group_state(self) -> None:
        if self._live_history is not None:
            status = "pending" if self._live_history.pending else "ready"
            self._attr_extra_state_attributes = {**(self._attr_extra_state_attributes or {}), "history_status": status}
        self.async_write_ha_state()

    @callback
    def _schedule_checkpoint(self) -> None:
        """Save the checkpoint at most once per delay, however often the members update."""
        if self._live_history is None or self._removing or self._checkpoint_scheduled:
            return
        self._checkpoint_scheduled = True
        self._history_store.async_delay_save(self._build_scheduled_checkpoint, CHECKPOINT_SAVE_DELAY)

    @callback
    def _build_scheduled_checkpoint(self) -> HistoryData:
        self._checkpoint_scheduled = False
        return self._build_checkpoint()

    @callback
    def _build_checkpoint(self) -> HistoryData:
        assert self._history_data is not None
        assert self._live_history is not None
        live = self._live_history
        return {
            **self._history_data,
            "hour": live.hour.isoformat(),
            "total": str(live.total),
            "display_offset": str(live.display_offset),
            "readings": {entity_id: reading.as_dict() for entity_id, reading in live.readings.items()},
            "pending": {start: str(total) for start, total in live.pending.items()},
        }

    async def _async_export_hours(self, pending: dict[str, str]) -> None:
        assert self._live_history is not None
        try:
            await async_export_statistics(
                self.hass, self._statistic_id, f"{self.name} (PowerCalc)", self._live_history.unit, pending
            )
        except (HomeAssistantError, TimeoutError) as err:
            _LOGGER.warning("Energy statistics for %s will be retried: %s", self.entity_id, err)
            return
        for hour in pending:
            self._live_history.pending.pop(hour, None)
        self._schedule_checkpoint()
        if not self._removing:
            self._publish_group_state()


class PreviousStateStore:
    @staticmethod
    @singleton("powercalc_group_storage")
    async def async_get_instance(hass: HomeAssistant) -> PreviousStateStore:
        """Get the singleton instance of this data helper."""
        instance = PreviousStateStore(hass)
        instance.states = {}

        try:
            _LOGGER.debug("Load previous energy sensor states from store")
            stored_states = await instance.store.async_load() or {}
            for group, entities in stored_states.items():
                instance.states[group] = {
                    entity_id: State.from_dict(json_state) for (entity_id, json_state) in entities.items()
                }
        except HomeAssistantError:  # pragma: no cover
            _LOGGER.exception("Error loading previous energy sensor states")

        instance.async_setup_dump()

        return instance

    def __init__(self, hass: HomeAssistant) -> None:
        self.store: Store[StoredStates] = PreviousStateStoreStore(
            hass,
            STORAGE_VERSION,
            STORAGE_KEY,
            encoder=JSONEncoder,
        )
        self.states: dict[str, dict[str, State | None]] = {}
        self.hass = hass

    def get_entity_state(self, group: str, entity_id: str) -> State | None:
        group_states = self.states.get(group)
        if group_states is None:
            return None
        return group_states.get(entity_id)

    def set_entity_state(self, group: str, entity_id: str, state: State) -> None:
        """Set the state for an energy sensor."""
        self.states.setdefault(group, {})[entity_id] = state

    def cleanup_entity_states(self, group: str, current_entities: set[str]) -> None:
        """Remove entity states that are no longer part of the group."""
        group_states = self.states.get(group)
        if group_states is None:
            return

        # Find entities that are in the store but not in the current set
        entities_to_remove = set(group_states.keys()) - current_entities

        # Remove those entities from the store
        for entity_id in entities_to_remove:
            _LOGGER.debug("Removing entity %s from group %s in PreviousStateStore", entity_id, group)
            group_states.pop(entity_id, None)

    async def persist_states(self) -> None:
        """Save the current states to storage."""
        try:
            await self.store.async_save(self.states)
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
