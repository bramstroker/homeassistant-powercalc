"""Forms for changing the definition of an existing Powercalc sensor."""

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_CLASS, CONF_DEVICE, CONF_ENTITY_ID, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er, selector
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.const import (
    CONF_DAILY_ENERGY_VALUE,
    CONF_DAILY_FIXED_ENERGY,
    CONF_ENERGY_SENSOR_ID,
    CONF_GROUP_TYPE,
    CONF_MAIN_POWER_SENSOR,
    CONF_SENSOR_TYPE,
    CONF_SUB_GROUPS,
    CONF_SUBTRACT_ENTITIES,
    CONF_VALUE,
    CONF_VALUE_TEMPLATE,
    DUMMY_ENTITY_ID,
    GroupType,
    SensorType,
)
from custom_components.powercalc.flow_helper.common import wrap_choose_selector
from custom_components.powercalc.flow_helper.flows.daily_energy import (
    DAILY_ENERGY_VALUE_CHOICES,
    build_daily_energy_config,
    build_daily_energy_options_schema,
    unwrap_daily_energy_value,
)
from custom_components.powercalc.flow_helper.flows.group import (
    SCHEMA_GROUP_DOMAIN_OPTIONS,
    SCHEMA_GROUP_SUBTRACT_OPTIONS,
    SCHEMA_GROUP_TRACKED_UNTRACKED,
    build_group_members_schema,
)
from custom_components.powercalc.flow_helper.flows.real_power import SCHEMA_REAL_POWER_OPTIONS
from custom_components.powercalc.validation import vol


def build_reconfigure_schema(hass: HomeAssistant, entry: ConfigEntry) -> vol.Schema:
    """Expose the source fields for this entry without resetting its preferences."""
    data = entry.data
    sensor_type = data.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER)
    schema = vol.Schema({vol.Required(CONF_NAME): selector.TextSelector()})
    if sensor_type == SensorType.REAL_POWER:
        return schema.extend(SCHEMA_REAL_POWER_OPTIONS.schema)
    if sensor_type == SensorType.COST:
        return schema.extend(
            {
                vol.Required(CONF_ENERGY_SENSOR_ID): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class=SensorDeviceClass.ENERGY)
                )
            }
        )
    if sensor_type == SensorType.DAILY_ENERGY:
        return schema.extend(build_daily_energy_options_schema(data[CONF_DAILY_FIXED_ENERGY]).schema)
    if sensor_type == SensorType.GROUP:
        group_type = data.get(CONF_GROUP_TYPE, GroupType.CUSTOM)
        if group_type == GroupType.SUBTRACT:
            return schema.extend(SCHEMA_GROUP_SUBTRACT_OPTIONS.schema)
        if group_type == GroupType.DOMAIN:
            return schema.extend(SCHEMA_GROUP_DOMAIN_OPTIONS.schema)
        if group_type == GroupType.TRACKED_UNTRACKED:
            return vol.Schema(
                {vol.Optional(CONF_MAIN_POWER_SENSOR): SCHEMA_GROUP_TRACKED_UNTRACKED.schema[CONF_MAIN_POWER_SENSOR]}
            )
        return schema.extend(build_group_members_schema(hass, entry).schema)

    # Device-scoped profiles can reference several channels. Do not detach a
    # single channel from the device or switch to an incompatible source domain.
    source = data.get(CONF_ENTITY_ID)
    if source and source != DUMMY_ENTITY_ID and not data.get(CONF_DEVICE):
        return schema.extend(
            {
                vol.Required(CONF_ENTITY_ID): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=source.split(".", 1)[0])
                )
            }
        )
    return schema


def reconfigure_defaults(entry: ConfigEntry) -> ConfigType:
    defaults = dict(entry.data)
    defaults[CONF_NAME] = defaults.get(CONF_NAME) or entry.title
    if daily := defaults.get(CONF_DAILY_FIXED_ENERGY):
        defaults.update(
            wrap_choose_selector(dict(daily), CONF_DAILY_ENERGY_VALUE, DAILY_ENERGY_VALUE_CHOICES, raw_value=True)
        )
    return defaults


def _valid_entity(
    hass: HomeAssistant, entry: ConfigEntry, entity_id: str, field: selector.Selector[selector.EntitySelectorConfig]
) -> bool:
    registered = er.async_get(hass).async_get(entity_id)
    state = hass.states.get(entity_id)
    if not registered and not state:
        return False
    if registered and (registered.config_entry_id == entry.entry_id or registered.disabled):
        return False
    expected = field.config.get("device_class")
    if not expected:
        return True
    actual = registered and (registered.device_class or registered.original_device_class)
    if not actual and state:
        actual = state.attributes.get(ATTR_DEVICE_CLASS)
    return actual in expected if isinstance(expected, list) else actual == expected


def _valid_subgroups(hass: HomeAssistant, entry: ConfigEntry, groups: list[str]) -> bool:
    pending = groups.copy()
    visited = set()
    while pending:
        group_id = pending.pop()
        if group_id in visited:
            continue
        visited.add(group_id)
        group = hass.config_entries.async_get_entry(group_id)
        if not group or group is entry or group.data.get(CONF_SENSOR_TYPE) != SensorType.GROUP:
            return False
        pending.extend(group.data.get(CONF_SUB_GROUPS) or [])
    return True


def validate_reconfiguration(
    hass: HomeAssistant, entry: ConfigEntry, schema: vol.Schema, values: ConfigType
) -> dict[str, str]:
    if CONF_NAME in values and not values[CONF_NAME].strip():
        return {CONF_NAME: "invalid_name"}
    if entry.data.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER) == SensorType.DAILY_ENERGY:
        daily = unwrap_daily_energy_value(values)
        if CONF_VALUE not in daily and CONF_VALUE_TEMPLATE not in daily:
            return {"base": "daily_energy_mandatory"}
    if entry.data.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER) == SensorType.GROUP:
        group_type = entry.data.get(CONF_GROUP_TYPE, GroupType.CUSTOM)
        if group_type == GroupType.CUSTOM and not any(value for key, value in values.items() if key != CONF_NAME):
            return {"base": "group_mandatory"}
        if not _valid_subgroups(hass, entry, values.get(CONF_SUB_GROUPS, [])):
            return {CONF_SUB_GROUPS: "invalid_source"}
        if values.get(CONF_ENTITY_ID) in values.get(CONF_SUBTRACT_ENTITIES, []):
            return {CONF_SUBTRACT_ENTITIES: "invalid_source"}

    return _validate_sources(hass, entry, schema, values)


def _validate_sources(
    hass: HomeAssistant, entry: ConfigEntry, schema: vol.Schema, values: ConfigType
) -> dict[str, str]:
    for key, value in values.items():
        field = schema.schema[key]
        items = value if isinstance(value, list) else [value]
        if isinstance(field, selector.EntitySelector) and not all(
            _valid_entity(hass, entry, item, field) for item in items
        ):
            return {key: "invalid_source"}
        if isinstance(field, selector.DeviceSelector) and not all(dr.async_get(hass).async_get(item) for item in items):
            return {key: "invalid_source"}
    return {}


def reconfigure_data(entry: ConfigEntry, schema: vol.Schema, values: ConfigType) -> ConfigType:
    """Replace only the displayed fields, including explicitly cleared selections."""
    data = dict(entry.data)
    if CONF_NAME in values:
        values = {**values, CONF_NAME: values[CONF_NAME].strip()}
    if data.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER) == SensorType.DAILY_ENERGY:
        daily = unwrap_daily_energy_value(values)
        updated = build_daily_energy_config(daily, schema)
        # Keep any settings that are not exposed by the daily energy form.
        hidden = {
            key: value
            for key, value in data[CONF_DAILY_FIXED_ENERGY].items()
            if key not in schema.schema and key not in DAILY_ENERGY_VALUE_CHOICES
        }
        updated[CONF_DAILY_FIXED_ENERGY].update(hidden)
        data.update(updated)
        return data
    for key in schema.schema:
        data.pop(key.schema, None)
    data.update(values)
    return data
