"""Report missing Powercalc inputs in Home Assistant Repairs."""

from collections.abc import Mapping
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ENTITY_ID, CONF_NAME, MATCH_ALL
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir, selector
from homeassistant.helpers.event import async_track_state_added_domain, async_track_state_removed_domain
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.configuration.entry import get_entry_config

from .const import CONF_CREATE_GROUP, CONF_ENERGY_PRICE_SENSOR, CONF_POWER_SENSOR_ID, CONF_SENSORS, DOMAIN
from .entity_references import collect_entity_references
from .flow_helper.schema import get_source_selector
from .issues import async_create_config_entry_issue


def get_missing_entity_issue_prefix(owner: str) -> str:
    return f"missing_entity_{owner}_"


def is_missing_entity(hass: HomeAssistant, entity_id: str) -> bool:
    # Entities without a unique ID may exist only in the state machine.
    return not er.async_get(hass).async_is_registered(entity_id) and hass.states.get(entity_id) is None


def get_repair_source_selector(
    entry: ConfigEntry, entity_id: str, locations: list[str] | None = None
) -> selector.Selector[selector.EntitySelectorConfig] | None:
    """Only replace a source when no other field still depends on it."""
    if entry.data.get(CONF_ENTITY_ID) != entity_id:
        return None
    if locations is None:
        locations = collect_entity_references(get_entry_config(entry)).get(entity_id)
    if locations != [CONF_ENTITY_ID]:
        return None
    return get_source_selector(entry)


@dataclass
class Reference:
    issue_id: str
    name: str
    locations: list[str]
    entry: ConfigEntry | None


class MissingEntityRepairs:
    """Index references by entity ID so ordinary state updates need no work."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._references: dict[str, dict[str, Reference]] = {}
        self._yaml_cleanup: list[CALLBACK_TYPE] = []
        self._started = False
        async_at_started(hass, self._start)

    @callback
    def _start(self, hass: HomeAssistant) -> None:
        self._started = True
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed)
        async_track_state_added_domain(hass, MATCH_ALL, self._state_changed)
        async_track_state_removed_domain(hass, MATCH_ALL, self._state_changed)
        for entity_id in self._references:
            self._check(entity_id)

    @callback
    def _registry_changed(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if event.data["action"] == "update" and "old_entity_id" in event.data:
            self._check(event.data["old_entity_id"])
        self._check(event.data["entity_id"])

    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        self._check(event.data["entity_id"])

    def _check(self, entity_id: str) -> None:
        if entity_id not in self._references or self.hass.is_stopping:
            return

        for reference in self._references[entity_id].values():
            self._update_issue(entity_id, reference)

    def _update_issue(self, entity_id: str, reference: Reference) -> None:
        if not is_missing_entity(self.hass, entity_id):
            ir.async_delete_issue(self.hass, DOMAIN, reference.issue_id)
            return

        is_fixable = reference.entry is not None and (
            get_repair_source_selector(reference.entry, entity_id, reference.locations) is not None
        )
        placeholders = {"name": reference.name, "entity_id": entity_id}
        if not is_fixable:
            placeholders["locations"] = "`, `".join(reference.locations)

        async_create_config_entry_issue(
            self.hass,
            reference.entry,
            reference.issue_id,
            extra_data={CONF_ENTITY_ID: entity_id} if is_fixable else None,
            is_fixable=is_fixable,
            translation_key="missing_source" if is_fixable else "missing_entity",
            translation_placeholders=placeholders,
        )

    def track_entry(self, entry: ConfigEntry) -> None:
        issue_ids: set[str] = set()
        entry.async_on_unload(self._track(get_entry_config(entry), entry.entry_id, entry.title, issue_ids, entry))
        self.clear_stale_issues(entry.entry_id, issue_ids)

    def track_yaml(self, config: ConfigType) -> None:
        """Replace the previous YAML references on reload."""
        for unsubscribe in self._yaml_cleanup:
            unsubscribe()
        self._yaml_cleanup.clear()

        issue_ids: set[str] = set()
        if CONF_ENERGY_PRICE_SENSOR in config:
            price = {CONF_ENERGY_PRICE_SENSOR: config[CONF_ENERGY_PRICE_SENSOR]}
            self._yaml_cleanup.append(self._track(price, "yaml_global", "Powercalc YAML", issue_ids))
        for index, sensor in enumerate(config.get(CONF_SENSORS, [])):
            name = (
                sensor.get(CONF_CREATE_GROUP)
                or sensor.get(CONF_NAME)
                or sensor.get(CONF_ENTITY_ID)
                or sensor.get(CONF_POWER_SENSOR_ID)
            )
            title = f"{name} (YAML)" if name else f"powercalc.sensors[{index}]"
            self._yaml_cleanup.append(self._track(sensor, f"yaml_{index}", title, issue_ids))
        self.clear_stale_issues("yaml", issue_ids)

    def _track(
        self,
        config: Mapping[str, object],
        owner: str,
        name: str,
        issue_ids: set[str],
        entry: ConfigEntry | None = None,
    ) -> CALLBACK_TYPE:
        references = collect_entity_references(config)
        for entity_id, locations in references.items():
            issue_id = f"{get_missing_entity_issue_prefix(owner)}{entity_id}"
            issue_ids.add(issue_id)
            reference = Reference(issue_id, name, locations, entry)
            self._references.setdefault(entity_id, {})[owner] = reference
            if self._started:
                self._update_issue(entity_id, reference)

        @callback
        def unsubscribe() -> None:
            for entity_id in references:
                owners = self._references.get(entity_id)
                if not owners:
                    continue
                owners.pop(owner, None)
                if not owners:
                    del self._references[entity_id]

        return unsubscribe

    def clear_stale_issues(self, owner: str, keep: set[str]) -> None:
        """Keep unresolved warnings across reloads, including user dismissals."""
        prefix = get_missing_entity_issue_prefix(owner)
        for domain, issue_id in list(ir.async_get(self.hass).issues):
            if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in keep:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
