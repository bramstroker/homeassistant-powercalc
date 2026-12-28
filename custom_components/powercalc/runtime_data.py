"""Runtime data for Powercalc config entries and the YAML platform."""

from dataclasses import dataclass, field

from homeassistant.components.select import SelectEntity
from homeassistant.components.utility_meter.const import DATA_UTILITY, MeterInformation
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, split_entity_id
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DATA_CONFIGURED_ENTITIES,
    DATA_DOMAIN_ENTITIES,
    DATA_ENTITIES,
    DATA_GROUP_ENTITIES,
    DATA_USED_UNIQUE_IDS,
    DATA_YAML_RUNTIME,
    DOMAIN,
)


@dataclass
class PowercalcRuntimeData:
    """Keep the original lookup keys even if a source or sensor is renamed."""

    sources: dict[str, set[Entity]] = field(default_factory=dict)
    sensors: dict[str, Entity] = field(default_factory=dict)
    groups: dict[str, Entity] = field(default_factory=dict)
    unique_ids: set[str] = field(default_factory=set)
    meters: dict[str, MeterInformation] = field(default_factory=dict)
    pending_selects: list[SelectEntity] = field(default_factory=list)
    add_selects: AddEntitiesCallback | None = None

    def clear_meters(self, hass: HomeAssistant) -> None:
        """Leave meters from other configurations and integrations intact."""
        for meter_id, info in self.meters.items():
            if hass.data[DATA_UTILITY].get(meter_id) is info:
                del hass.data[DATA_UTILITY][meter_id]
        self.meters.clear()
        self.pending_selects.clear()

    def unload(self, hass: HomeAssistant) -> None:
        """Remove only this entry's contributions to the shared group lookups."""
        self.clear_meters(hass)
        data = hass.data[DOMAIN]
        configured: dict[str, list[tuple[Entity, bool]]] = data[DATA_CONFIGURED_ENTITIES]
        by_domain: dict[str, list[Entity]] = data[DATA_DOMAIN_ENTITIES]
        for source_id, owned in self.sources.items():
            remaining = [item for item in configured.get(source_id, []) if item[0] not in owned]
            if remaining:
                configured[source_id] = remaining
            else:
                configured.pop(source_id, None)

            domain, _ = split_entity_id(source_id)
            others = [entity for entity in by_domain.get(domain, []) if entity not in owned]
            if others:
                by_domain[domain] = others
            else:
                by_domain.pop(domain, None)

        for key, registered in [(DATA_ENTITIES, self.sensors), (DATA_GROUP_ENTITIES, self.groups)]:
            for entity_id, entity in registered.items():
                if data[key].get(entity_id) is entity:
                    del data[key][entity_id]

        for unique_id in self.unique_ids:
            if data[DATA_USED_UNIQUE_IDS].get(unique_id) is self:
                del data[DATA_USED_UNIQUE_IDS][unique_id]


type PowercalcConfigEntry = ConfigEntry[PowercalcRuntimeData]


def get_runtime_data(hass: HomeAssistant, entry: PowercalcConfigEntry | None) -> PowercalcRuntimeData:
    """YAML sensors share a platform lifetime independent of the UI entries."""
    if entry:
        return entry.runtime_data
    runtime: PowercalcRuntimeData = hass.data[DOMAIN][DATA_YAML_RUNTIME]
    return runtime
