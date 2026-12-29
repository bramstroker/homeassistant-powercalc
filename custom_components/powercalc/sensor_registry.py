"""Shared sensor lookups for Powercalc groups and duplicate detection."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from homeassistant.const import CONF_ENTITIES, CONF_ENTITY_ID
from homeassistant.core import HomeAssistant, split_entity_id
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.typing import ConfigType

from .common import get_merged_sensor_configuration
from .const import (
    CONF_COST,
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_GROUP,
    CONF_DAILY_FIXED_ENERGY,
    CONF_ENERGY_PRICE,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_ENERGY_SENSOR_ID,
    CONF_FORCE_ENERGY_SENSOR_CREATION,
    CONF_GROUP_TYPE,
    CONF_POWER_SENSOR_ID,
    CONF_SENSORS,
    DATA_SENSOR_REGISTRY,
    DOMAIN,
    GroupType,
    SensorType,
)


def creates_cost_sensor(config: ConfigType) -> bool:
    """Check whether the effective settings provide both an energy source and a price."""
    return bool(
        config.get(CONF_CREATE_COST_SENSOR)
        and (
            config.get(CONF_CREATE_ENERGY_SENSOR)
            or config.get(CONF_FORCE_ENERGY_SENSOR_CREATION)
            or CONF_DAILY_FIXED_ENERGY in config
            or CONF_ENERGY_SENSOR_ID in config
        )
        and (config.get(CONF_ENERGY_PRICE) is not None or config.get(CONF_ENERGY_PRICE_SENSOR))
    )


@dataclass(slots=True)
class _SourceSensors:
    source_id: str
    unique_id: str | None
    entities: list[Entity]


@dataclass(slots=True)
class _EntrySensors:
    sources: list[_SourceSensors] = field(default_factory=list)
    sensors: list[tuple[str, Entity]] = field(default_factory=list)


class SensorRegistry:
    """Index sensors across entries and YAML, retaining the original keys for unload."""

    def __init__(self) -> None:
        self.group_entity_ids: set[str] = set()
        self._hiding_groups: dict[str, set[str]] = {}
        self._by_source: dict[str, dict[Entity, bool]] = {}
        self._by_domain: dict[str, set[Entity]] = {}
        self._by_id: dict[str, Entity] = {}
        self._unique_ids: set[str] = set()
        self._by_entry: defaultdict[str, _EntrySensors] = defaultdict(_EntrySensors)
        self._yaml_sources: Counter[tuple[SensorType, str]] = Counter()

    def index_yaml_sources(self, hass: HomeAssistant, config: ConfigType) -> None:
        """Count definitions before setup, independently of the order of the groups."""
        self._yaml_sources.clear()
        references: set[str] = set()
        pending = list(config.get(CONF_SENSORS, []))
        while pending:
            sensor = pending.pop()
            for child in sensor.get(CONF_ENTITIES, []):
                if CONF_CREATE_GROUP in sensor and child.keys() == {CONF_ENTITY_ID}:
                    references.add(child[CONF_ENTITY_ID])
                else:
                    pending.append(child)
            if cost := sensor.get(CONF_COST):
                self._yaml_sources[SensorType.COST, cost[CONF_ENERGY_SENSOR_ID]] += 1
            elif (
                (entity_id := sensor.get(CONF_ENTITY_ID))
                and CONF_POWER_SENSOR_ID not in sensor
                and sensor.get(CONF_GROUP_TYPE) != GroupType.SUBTRACT
            ):
                self._index_virtual_source(entity_id, get_merged_sensor_configuration(config, sensor, validate=False))

        # A bare group member only creates a sensor when there is no existing definition.
        for entry in hass.config_entries.async_entries(DOMAIN):
            if source := entry.data.get(CONF_ENTITY_ID):
                references.discard(source)
        self.index_included_sources(references, get_merged_sensor_configuration(config, validate=False))

    def index_included_sources(self, entity_ids: set[str], config: ConfigType) -> None:
        """Index all new matches before naming the first channel of a shared device."""
        for entity_id in entity_ids:
            if not self._yaml_sources[SensorType.VIRTUAL_POWER, entity_id]:
                self._index_virtual_source(entity_id, config)

    def _index_virtual_source(self, entity_id: str, config: ConfigType) -> None:
        self._yaml_sources[SensorType.VIRTUAL_POWER, entity_id] += 1
        if creates_cost_sensor(config):
            self._yaml_sources[SensorType.COST, entity_id] += 1

    def count_yaml_sources(self, sensor_type: SensorType, entity_ids: set[str]) -> int:
        return sum(self._yaml_sources[sensor_type, entity_id] for entity_id in entity_ids)

    def register_source(
        self,
        entry_id: str | None,
        source_id: str,
        unique_id: str | None,
        entities: list[Entity],
    ) -> None:
        """Register a completed source, including references to existing physical meters."""
        domain, _ = split_entity_id(source_id)
        configured = self._by_source.setdefault(source_id, {})
        for entity in entities:
            configured[entity] = entry_id is None
        self._by_domain.setdefault(domain, set()).update(entities)
        if unique_id:
            self._unique_ids.add(unique_id)
        if entry_id is not None:
            self._by_entry[entry_id].sources.append(_SourceSensors(source_id, unique_id, entities))

    def register_sensor(self, entry_id: str | None, entity: Entity) -> None:
        """Index a generated sensor by its ID before Home Assistant adds the batch."""
        self._by_id[entity.entity_id] = entity
        if entry_id is not None:
            self._by_entry[entry_id].sensors.append((entity.entity_id, entity))

    def unregister(self, entry_id: str) -> None:
        """Remove just this entry's registrations, even when another entry shares its source."""
        owner = self._by_entry.pop(entry_id, None)
        if owner is None:
            return

        for source in owner.sources:
            configured = self._by_source[source.source_id]
            for entity in source.entities:
                del configured[entity]
            if not configured:
                del self._by_source[source.source_id]

            domain, _ = split_entity_id(source.source_id)
            self._by_domain[domain].difference_update(source.entities)
            if not self._by_domain[domain]:
                del self._by_domain[domain]
            if source.unique_id:
                self._unique_ids.discard(source.unique_id)

        for entity_id, sensor in owner.sensors:
            if self._by_id.get(entity_id) is sensor:
                del self._by_id[entity_id]

    def clear(self) -> None:
        """Reset all lookups together when the integration resets all platforms."""
        self.group_entity_ids.clear()
        self._hiding_groups.clear()
        self._by_source.clear()
        self._by_domain.clear()
        self._by_id.clear()
        self._unique_ids.clear()
        self._by_entry.clear()
        self._yaml_sources.clear()

    def set_group_member_hidden(self, group_id: str, member_id: str, hide: bool) -> None:
        """Track all groups that currently request a member to stay hidden."""
        if hide:
            self._hiding_groups.setdefault(member_id, set()).add(group_id)
        elif groups := self._hiding_groups.get(member_id):
            groups.discard(group_id)
            if not groups:
                del self._hiding_groups[member_id]

    def is_hidden_by_group(self, entity_id: str) -> bool:
        return entity_id in self._hiding_groups

    def has_source(self, source_id: str) -> bool:
        return source_id in self._by_source

    def get_by_source_entity(self, source_id: str) -> list[Entity]:
        return list(self._by_source.get(source_id, {}))

    def get_by_domain(self, domain: str) -> list[Entity]:
        return list(self._by_domain.get(domain, set()))

    def get_by_entity_id(self, entity_id: str) -> Entity | None:
        return self._by_id.get(entity_id)

    def has_yaml_source(self, source_id: str) -> bool:
        return any(self._by_source.get(source_id, {}).values())

    def has_unique_id(self, unique_id: str | None) -> bool:
        return unique_id in self._unique_ids


def get_sensor_registry(hass: HomeAssistant) -> SensorRegistry:
    """Use an empty registry for discovery before Powercalc is set up."""
    registry: SensorRegistry | None = hass.data.get(DOMAIN, {}).get(DATA_SENSOR_REGISTRY)
    return registry if registry is not None else SensorRegistry()
