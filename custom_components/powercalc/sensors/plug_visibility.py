"""Manage the visibility of plug sensors when totals are toggled."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from custom_components.powercalc.const import (
    DOMAIN,
    DUMMY_ENTITY_ID,
    ENTRY_DATA_ENERGY_ENTITY,
    ENTRY_DATA_POWER_ENTITY,
    HIDDEN_BY_PLUG_TOTALS,
)
from custom_components.powercalc.sensor_naming import is_plug_total
from custom_components.powercalc.sensor_registry import get_sensor_registry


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
