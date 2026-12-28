"""Repairs for missing Powercalc inputs."""

from unittest.mock import patch

from homeassistant.const import CONF_ENTITY_ID, EVENT_HOMEASSISTANT_STARTED, STATE_UNAVAILABLE
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.template import Template

from custom_components.powercalc.const import (
    CONF_COMPOSITE,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_FIXED,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_POWER_ENTITIES,
    CONF_POWER,
    CONF_SENSOR_TYPE,
    DATA_MISSING_ENTITY_REPAIRS,
    DOMAIN,
    DUMMY_ENTITY_ID,
    SERVICE_RELOAD,
    SensorType,
)
from custom_components.powercalc.entity_references import collect_entity_references
from tests.common import create_mock_config_entry, create_mock_group_entry, run_powercalc_setup


def missing_issues(registry: ir.IssueRegistry) -> list[ir.IssueEntry]:
    return [
        issue
        for (domain, _), issue in registry.issues.items()
        if domain == DOMAIN and issue.translation_key == "missing_entity"
    ]


def test_nested_references() -> None:
    config = {
        "entity_id": DUMMY_ENTITY_ID,
        "group_member_sensors": ["some_entry_id"],
        "_power_entity": "sensor.generated",
        "variables": {"entity_id": "sensor.user_variable"},
        "name": "sensor.not_a_reference",
        "entities": [{"power_sensor_id": "sensor.fridge"}, {"energy_sensor_id": "sensor.kwh"}],
        "composite": {
            "strategies": [
                {
                    "condition": {
                        "condition": "and",
                        "conditions": [
                            {"condition": "state", "entity_id": ["switch.pump", "switch.pump"], "state": "on"},
                            {"condition": "numeric_state", "entity_id": "sensor.temp", "above": "input_number.limit"},
                        ],
                    },
                    "multi_switch": {"entities": ["switch.pump", "switch.fan"]},
                }
            ]
        },
    }
    assert collect_entity_references(config) == {
        "sensor.fridge": ["entities[0].power_sensor_id"],
        "sensor.kwh": ["entities[1].energy_sensor_id"],
        "switch.pump": [
            "composite.strategies[0].condition.conditions[0].entity_id",
            "composite.strategies[0].multi_switch.entities",
        ],
        "sensor.temp": ["composite.strategies[0].condition.conditions[1].entity_id"],
        "input_number.limit": ["composite.strategies[0].condition.conditions[1].above"],
        "switch.fan": ["composite.strategies[0].multi_switch.entities"],
    }


async def test_template_references(hass: HomeAssistant) -> None:
    """Collect both branches, skipping computed IDs, comments and invalid templates."""
    config = {
        "fixed": {
            "power_template": "{{ states('sensor.power') if is_state('switch.a', 'on') else states.sensor.aux.state }}",
            "states_power": {"on": "{{ state_attr('sensor.power', 'max') }}"},
        },
        "standby_power": Template("{{ states('sensor.' ~ name) }} {# states('sensor.ignored') #}", hass),
        "value_template": "{{ states['sensor.counter'].state }}",
        "calculation_enabled_condition": "{{ has_value('sensor.ok') and is_state_attr('light.a', 'brightness', 1) }}",
        "daily_fixed_energy": {"value_template": "{{ broken syntax }}"},
        "current_entity": "[[entity_by_translation_key:current]]",
    }
    assert collect_entity_references(config) == {
        "sensor.power": ["fixed.power_template", "fixed.states_power.on"],
        "switch.a": ["fixed.power_template"],
        "sensor.aux": ["fixed.power_template"],
        "sensor.ok": ["calculation_enabled_condition"],
        "sensor.counter": ["value_template"],
        "light.a": ["calculation_enabled_condition"],
    }


async def test_check_after_startup(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    hass.state = CoreState.starting
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.fan",
            CONF_FIXED: {CONF_POWER: 20},
            CONF_ENERGY_PRICE_SENSOR: "sensor.tariff",
        },
        title="Fan",
    )
    assert not missing_issues(issue_registry)

    hass.states.async_set("sensor.tariff", STATE_UNAVAILABLE)
    hass.state = CoreState.running
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    [issue] = missing_issues(issue_registry)
    assert issue.severity == ir.IssueSeverity.WARNING
    assert not issue.is_fixable
    assert issue.data == {"config_entry_id": entry.entry_id}
    assert issue.translation_placeholders == {"name": "Fan", "entity_id": "switch.fan", "locations": "entity_id"}

    hass.states.async_set("switch.fan", "unknown")
    await hass.async_block_till_done()
    assert not missing_issues(issue_registry)
    hass.states.async_remove("switch.fan")
    await hass.async_block_till_done()
    [reopened] = missing_issues(issue_registry)
    assert reopened.issue_id == issue.issue_id


async def test_registry_changes(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry, entity_registry: er.EntityRegistry
) -> None:
    """Resolve registry-only entities and check both sides of a rename."""
    entity_registry.async_get_or_create("sensor", "test", "plug", suggested_object_id="plug")
    await create_mock_group_entry(hass, "Kitchen", {CONF_GROUP_POWER_ENTITIES: ["sensor.plug"]})
    assert not missing_issues(issue_registry)

    entity_registry.async_update_entity("sensor.plug", new_entity_id="sensor.renamed")
    await hass.async_block_till_done()
    [issue] = missing_issues(issue_registry)
    assert issue.translation_placeholders == {
        "name": "Kitchen",
        "entity_id": "sensor.plug",
        "locations": CONF_GROUP_POWER_ENTITIES,
    }
    entity_registry.async_update_entity("sensor.renamed", new_entity_id="sensor.plug")
    await hass.async_block_till_done()
    assert not missing_issues(issue_registry)
    entity_registry.async_remove("sensor.plug")
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue.issue_id)
    entity_registry.async_get_or_create("sensor", "test", "replacement", suggested_object_id="plug")
    await hass.async_block_till_done()
    assert not missing_issues(issue_registry)


async def test_source_rename_follows_current_reference(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry, entity_registry: er.EntityRegistry
) -> None:
    """A previous source must no longer update the entry after it has been reconfigured."""
    entity_registry.async_get_or_create("switch", "test", "fan", suggested_object_id="fan")
    entry = await create_mock_config_entry(
        hass,
        {CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER, CONF_ENTITY_ID: "switch.fan", CONF_FIXED: {CONF_POWER: 20}},
    )
    entity_registry.async_update_entity("switch.fan", new_entity_id="switch.kitchen_fan")
    await hass.async_block_till_done()
    assert entry.data[CONF_ENTITY_ID] == "switch.kitchen_fan"
    assert not missing_issues(issue_registry)

    entity_registry.async_get_or_create("switch", "test", "another_fan", suggested_object_id="fan")
    entity_registry.async_update_entity("switch.fan", new_entity_id="switch.bedroom_fan")
    await hass.async_block_till_done()
    assert entry.data[CONF_ENTITY_ID] == "switch.kitchen_fan"
    assert not missing_issues(issue_registry)


async def test_unload_after_tracking_entry_twice(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    """Repeated registration must leave no active references after unload."""
    hass.states.async_set("sensor.meter", "1")
    entry = await create_mock_group_entry(hass, "Kitchen", {CONF_GROUP_ENERGY_ENTITIES: ["sensor.meter"]})
    hass.data[DOMAIN][DATA_MISSING_ENTITY_REPAIRS].track_entry(entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_remove("sensor.meter")
    await hass.async_block_till_done()
    assert not missing_issues(issue_registry)


async def test_entry_changes_and_removal(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    config = {CONF_GROUP_ENERGY_ENTITIES: ["sensor.meter"]}
    first = await create_mock_group_entry(hass, "Kitchen", config)
    second = await create_mock_group_entry(hass, "House", config)
    issues = missing_issues(issue_registry)
    assert len(issues) == 2
    issue = next(item for item in issues if item.data == {"config_entry_id": first.entry_id})
    dismissed = issue_registry.async_ignore(DOMAIN, issue.issue_id, True)
    assert await hass.config_entries.async_reload(first.entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue.issue_id).dismissed_version == dismissed.dismissed_version

    hass.states.async_set("sensor.new_meter", "0")
    hass.config_entries.async_update_entry(first, data={**first.data, CONF_GROUP_ENERGY_ENTITIES: ["sensor.new_meter"]})
    await hass.async_block_till_done()
    [remaining] = missing_issues(issue_registry)
    assert remaining.data == {"config_entry_id": second.entry_id}

    await hass.config_entries.async_remove(second.entry_id)
    hass.states.async_set("sensor.meter", "1")
    await hass.async_block_till_done()
    hass.states.async_remove("sensor.meter")
    await hass.async_block_till_done()
    assert not missing_issues(issue_registry)


async def test_yaml_reload(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    hass.states.async_set("switch.appliance", "off")
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "switch.appliance",
            CONF_COMPOSITE: [
                {
                    "condition": {"condition": "state", "entity_id": "switch.boost", "state": "on"},
                    CONF_FIXED: {CONF_POWER: 100},
                },
                {CONF_FIXED: {CONF_POWER: "{{ states('sensor.watts') | float(0) }}"}},
            ],
        },
        {CONF_ENERGY_PRICE_SENSOR: "sensor.price"},
    )
    issues = missing_issues(issue_registry)
    assert len(issues) == 3
    assert {issue.translation_placeholders["entity_id"] for issue in issues} == {
        "switch.boost",
        "sensor.watts",
        "sensor.price",
    }
    assert all(issue.data is None for issue in issues)
    with patch("homeassistant.config.load_yaml_config_file", return_value={DOMAIN: {}}):
        await hass.services.async_call(DOMAIN, SERVICE_RELOAD, blocking=True)
    assert not missing_issues(issue_registry)
