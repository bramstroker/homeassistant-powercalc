from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_ENABLED, CONF_ID, CONF_PATH, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry, issue_registry as ir
import homeassistant.helpers.helper_integration as helper_integration
from homeassistant.helpers.issue_registry import async_create_issue
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.configuration.entry import get_entry_config, split_entry_config
from custom_components.powercalc.const import (
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CUSTOM_MODEL_DIRECTORY,
    CONF_DISCOVERY,
    CONF_DISCOVERY_EXCLUDE_DEVICE_TYPES_DEPRECATED,
    CONF_DISCOVERY_EXCLUDE_SELF_USAGE_DEPRECATED,
    CONF_ENABLE_AUTODISCOVERY_DEPRECATED,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_EXCLUDE_DEVICE_TYPES,
    CONF_EXCLUDE_SELF_USAGE,
    CONF_FIXED,
    CONF_FORCE_UPDATE_FREQUENCY_DEPRECATED,
    CONF_GROUP_ENERGY_UPDATE_INTERVAL,
    CONF_GROUP_UPDATE_INTERVAL_DEPRECATED,
    CONF_MANUFACTURER,
    CONF_MODEL,
    CONF_PLAYBOOK,
    CONF_PLAYBOOKS,
    CONF_POWER,
    CONF_POWER_SENSOR_CATEGORY,
    CONF_POWER_TEMPLATE,
    CONF_SENSOR_TYPE,
    CONF_STATE,
    CONF_STATE_TRIGGER,
    CONF_STATES_POWER,
    CONF_STATES_TRIGGER,
    DOMAIN,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
)
from custom_components.powercalc.power_profile.error import LibraryError
from custom_components.powercalc.power_profile.library import ModelInfo, ProfileLibrary


async def async_migrate_config_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    version = config_entry.version
    data = get_entry_config(config_entry)

    if version <= 1:
        _migrate_power_template(data)

    if version <= 2 and data.get(CONF_SENSOR_TYPE) and CONF_CREATE_ENERGY_SENSOR not in data:
        data[CONF_CREATE_ENERGY_SENSOR] = True

    if version <= 3:
        _migrate_playbook_trigger(data)

    if version <= 4 and config_entry.unique_id == ENTRY_GLOBAL_CONFIG_UNIQUE_ID:
        _migrate_global_discovery_config(data)

    if version <= 5:
        _migrate_playbooks(data)

    if version <= 6:
        _migrate_states_power(data)

    if version <= 7:
        _migrate_invalid_power_sensor_category(data)

    if version <= 8:
        _remove_config_entry_from_devices(hass, config_entry)

    settings = split_entry_config(data, config_entry)
    hass.config_entries.async_update_entry(config_entry, data=settings.data, options=settings.options, version=10)


def _remove_config_entry_from_devices(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """
    Remove powercalc config entry from devices.
    See: https://developers.home-assistant.io/blog/2025/07/18/updated-pattern-for-helpers-linking-to-devices/
    """
    remove_helper_devices = getattr(helper_integration, "async_remove_helper_devices", None)
    if remove_helper_devices is not None:
        configured_device_id = config_entry.data.get(CONF_DEVICE, None)
        remove_helper_devices(
            hass,
            helper_config_entry_id=config_entry.entry_id,
            source_device_id=configured_device_id,
            remove_all_devices=True,
        )
        return

    remove_legacy_link = getattr(helper_integration, "async_remove_helper_config_entry_from_source_device", None)
    if remove_legacy_link is not None:
        device_reg = device_registry.async_get(hass)
        for device_entry in device_registry.async_entries_for_config_entry(device_reg, config_entry.entry_id):
            remove_legacy_link(
                hass,
                helper_config_entry_id=config_entry.entry_id,
                source_device_id=device_entry.id,
            )


def _migrate_power_template(data: ConfigType) -> None:
    conf_fixed = data.get(CONF_FIXED, {})
    if CONF_POWER in conf_fixed and CONF_POWER_TEMPLATE in conf_fixed:
        conf_fixed.pop(CONF_POWER, None)


def _migrate_playbook_trigger(data: ConfigType) -> None:
    conf_playbook = data.get(CONF_PLAYBOOK, {})
    if CONF_STATES_TRIGGER in conf_playbook:
        data[CONF_PLAYBOOK][CONF_STATE_TRIGGER] = conf_playbook.pop(CONF_STATES_TRIGGER)


def _migrate_global_discovery_config(data: ConfigType) -> None:
    deprecated_keys = [
        CONF_ENABLE_AUTODISCOVERY_DEPRECATED,
        CONF_DISCOVERY_EXCLUDE_DEVICE_TYPES_DEPRECATED,
        CONF_DISCOVERY_EXCLUDE_SELF_USAGE_DEPRECATED,
    ]
    # Nothing to convert when there are no legacy keys and the new format is already present;
    # avoid clobbering an existing discovery config.
    if not any(key in data for key in deprecated_keys) and CONF_DISCOVERY in data:
        return

    data[CONF_DISCOVERY] = {
        CONF_ENABLED: data.get(CONF_ENABLE_AUTODISCOVERY_DEPRECATED, True),
        CONF_EXCLUDE_DEVICE_TYPES: data.get(CONF_DISCOVERY_EXCLUDE_DEVICE_TYPES_DEPRECATED, []),
        CONF_EXCLUDE_SELF_USAGE: data.get(CONF_DISCOVERY_EXCLUDE_SELF_USAGE_DEPRECATED, False),
    }
    for key in deprecated_keys:
        data.pop(key, None)


def _migrate_playbooks(data: ConfigType) -> None:
    conf_playbook = data.get(CONF_PLAYBOOK, {})
    if CONF_PLAYBOOKS in conf_playbook:
        data[CONF_PLAYBOOK][CONF_PLAYBOOKS] = [
            {CONF_ID: key, CONF_PATH: val} for key, val in conf_playbook.pop(CONF_PLAYBOOKS).items()
        ]


def _migrate_states_power(data: ConfigType) -> None:
    conf_fixed = data.get(CONF_FIXED, {})
    if CONF_STATES_POWER in conf_fixed and isinstance(conf_fixed[CONF_STATES_POWER], dict):
        data[CONF_FIXED][CONF_STATES_POWER] = [
            {CONF_STATE: key, CONF_POWER: val} for key, val in conf_fixed[CONF_STATES_POWER].items()
        ]


def _migrate_invalid_power_sensor_category(data: ConfigType) -> None:
    if data.get(CONF_POWER_SENSOR_CATEGORY) == EntityCategory.CONFIG:
        data.pop(CONF_POWER_SENSOR_CATEGORY)


async def async_fix_legacy_profile_config_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Always normalize legacy profile references on setup, based on library metadata.

    Renamed models are found through the model's `legacy_ids`, renamed sub profiles through the
    `legacy_ids` of the sub profile that replaced them.
    """
    manufacturer = config_entry.data.get(CONF_MANUFACTURER)
    model = config_entry.data.get(CONF_MODEL)
    if not manufacturer or not model:
        return

    model_id = str(model)
    sub_profile = ""
    if "/" in model_id:
        model_id, sub_profile = model_id.split("/", 1)

    library = await ProfileLibrary.factory(hass)
    resolved_manufacturer = str(manufacturer)
    resolved_model = model_id
    migrated_profile = await library.find_model_migration(ModelInfo(str(manufacturer), model_id))
    if migrated_profile is not None:
        resolved_manufacturer = migrated_profile.manufacturer
        resolved_model = migrated_profile.model

    resolved_sub_profile = sub_profile
    if sub_profile and not config_entry.data.get(CONF_CUSTOM_MODEL_DIRECTORY):
        resolved_sub_profile = await _resolve_sub_profile(library, resolved_manufacturer, resolved_model, sub_profile)

    updated_model = f"{resolved_model}/{resolved_sub_profile}" if resolved_sub_profile else resolved_model
    if updated_model == model and resolved_manufacturer.lower() == str(manufacturer).lower():
        return

    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            CONF_MANUFACTURER: resolved_manufacturer,
            CONF_MODEL: updated_model,
        },
    )


async def _resolve_sub_profile(library: ProfileLibrary, manufacturer: str, model: str, sub_profile: str) -> str:
    """Return the current name of a sub profile, or the stored name when the library has no match for it."""
    try:
        profile = await library.get_profile(ModelInfo(manufacturer, model), process_variables=False)
    except LibraryError:
        return sub_profile

    return await profile.find_sub_profile(sub_profile) or sub_profile


def handle_legacy_discovery_config(hass: HomeAssistant, global_config: ConfigType, yaml_config: ConfigType) -> None:
    """Handle legacy discovery config. Might be removed in future Powercalc version"""
    discovery_options = global_config.setdefault(CONF_DISCOVERY, {})
    deprecated_map = {
        CONF_EXCLUDE_DEVICE_TYPES: CONF_DISCOVERY_EXCLUDE_DEVICE_TYPES_DEPRECATED,
        CONF_EXCLUDE_SELF_USAGE: CONF_DISCOVERY_EXCLUDE_SELF_USAGE_DEPRECATED,
        CONF_ENABLED: CONF_ENABLE_AUTODISCOVERY_DEPRECATED,
    }

    legacy_discovery_config = False
    for new_key, old_key in deprecated_map.items():
        if old_key not in yaml_config:
            continue

        discovery_options[new_key] = yaml_config[old_key]  # pragma: nocover

        global_config.pop(old_key, None)
        legacy_discovery_config = True

    if not legacy_discovery_config:
        return

    async_create_issue(
        hass=hass,
        domain=DOMAIN,
        issue_id="legacy_discovery_config",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="legacy_config",
        translation_placeholders={
            "type": "discovery",
        },
        learn_more_url="https://docs.powercalc.nl/configuration/migration/discovery-config",
        breaks_in_ha_version="2026.06",
    )


def handle_legacy_update_interval_config(
    hass: HomeAssistant,
    global_config: ConfigType,
    yaml_config: ConfigType,
) -> None:
    """Handle legacy group update interval config. Might be removed in future Powercalc version"""

    has_legacy_config = False
    if CONF_GROUP_UPDATE_INTERVAL_DEPRECATED in yaml_config:
        global_config[CONF_GROUP_ENERGY_UPDATE_INTERVAL] = yaml_config[CONF_GROUP_UPDATE_INTERVAL_DEPRECATED]
        global_config.pop(CONF_GROUP_UPDATE_INTERVAL_DEPRECATED, None)
        has_legacy_config = True

    if CONF_FORCE_UPDATE_FREQUENCY_DEPRECATED in yaml_config:
        legacy_config = yaml_config[CONF_FORCE_UPDATE_FREQUENCY_DEPRECATED]
        if isinstance(legacy_config, timedelta):
            legacy_config = legacy_config.seconds
        global_config[CONF_ENERGY_UPDATE_INTERVAL] = legacy_config
        global_config.pop(CONF_FORCE_UPDATE_FREQUENCY_DEPRECATED, None)
        has_legacy_config = True

    if not has_legacy_config:
        return

    async_create_issue(
        hass=hass,
        domain=DOMAIN,
        issue_id="legacy_update_interval_config",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="legacy_config",
        translation_placeholders={
            "type": "group_update_interval",
        },
        learn_more_url="https://docs.powercalc.nl/configuration/migration/update-interval-config",
        breaks_in_ha_version="2026.06",
    )
