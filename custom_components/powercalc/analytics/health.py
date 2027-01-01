"""Aggregate Powercalc health without recording individual states or identifiers."""

from collections import Counter
from enum import StrEnum

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry, issue_registry
from homeassistant.helpers.entity_platform import async_get_platforms

from custom_components.powercalc.const import (
    CONF_ENABLE_ANALYTICS,
    DATA_PROFILE_DOWNLOADS,
    DOMAIN,
    DOMAIN_CONFIG,
    DUMMY_ENTITY_ID,
)


class ProfileDownloadResult(StrEnum):
    SUCCESS = "success"
    FALLBACK = "fallback"
    FAILED = "failed"


def record_profile_download(hass: HomeAssistant, result: ProfileDownloadResult) -> None:
    data = hass.data.get(DOMAIN, {})
    if data.get(DOMAIN_CONFIG, {}).get(CONF_ENABLE_ANALYTICS):
        data.setdefault(DATA_PROFILE_DOWNLOADS, Counter())[result] += 1


def _state_category(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    if state is None:
        if entity_registry.async_get(hass).async_is_registered(entity_id):
            return STATE_UNAVAILABLE
        return "missing"
    if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return state.state
    return "available"


def _count_repairs(hass: HomeAssistant) -> Counter[str]:
    registry = issue_registry.async_get(hass)
    # Older Home Assistant releases do not link issues to disabled config entries.
    is_hidden = getattr(registry, "async_is_hidden", None)
    return Counter(
        issue.translation_key or "unknown"
        for issue in registry.issues.values()
        if issue.domain == DOMAIN
        and issue.active
        and issue.dismissed_version is None
        and not (is_hidden and is_hidden(issue))
    )


def collect_health_counts(hass: HomeAssistant, entries: list[ConfigEntry]) -> dict[str, Counter[str]]:
    """Snapshot loaded sensors, their primary sources and outstanding setup problems."""
    # Sensor modules import analytics during setup. Order subclasses before their base types.
    from custom_components.powercalc.sensors.cost import CostSensor
    from custom_components.powercalc.sensors.daily_energy import DailyEnergySensor
    from custom_components.powercalc.sensors.energy import EnergySensor
    from custom_components.powercalc.sensors.group.custom import GroupedEnergySensor, GroupedPowerSensor
    from custom_components.powercalc.sensors.group.standby import SumPowerSensor
    from custom_components.powercalc.sensors.power import VirtualPowerSensor
    from custom_components.powercalc.sensors.utility_meter import VirtualUtilityMeter

    sensor_types = (
        (VirtualPowerSensor, "virtual_power"),
        (GroupedPowerSensor, "group_power"),
        (SumPowerSensor, "group_power"),
        (GroupedEnergySensor, "group_energy"),
        (DailyEnergySensor, "daily_energy"),
        (EnergySensor, "energy"),
        (VirtualUtilityMeter, "utility_meter"),
        (CostSensor, "cost"),
    )
    type_states: Counter[str] = Counter()
    source_pairs: Counter[str] = Counter()

    sensors: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    for platform in async_get_platforms(hass, DOMAIN):
        for entity in platform.entities.values():
            if not isinstance(entity, SensorEntity):
                continue
            sensor_state = _state_category(hass, entity.entity_id)
            sensors[sensor_state] += 1
            sensor_type = next((name for cls, name in sensor_types if isinstance(entity, cls)), "other")
            type_states[f"{sensor_type}:{sensor_state}"] += 1
            if isinstance(entity, VirtualPowerSensor) and entity.source_entity != DUMMY_ENTITY_ID:
                source_state = _state_category(hass, entity.source_entity)
                sources[source_state] += 1
                source_pairs[f"{sensor_state}:{source_state}"] += 1

    return {
        "by_sensor_state": sensors,
        "by_source_state": sources,
        "by_sensor_type_state": type_states,
        "by_sensor_source_state": source_pairs,
        "by_config_entry_state": Counter(
            entry.state.value for entry in entries if entry.source != SOURCE_IGNORE and entry.disabled_by is None
        ),
        "by_repair_type": _count_repairs(hass),
        "by_profile_download": hass.data[DOMAIN].get(DATA_PROFILE_DOWNLOADS, Counter()).copy(),
    }
