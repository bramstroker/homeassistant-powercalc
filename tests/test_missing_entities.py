"""Repairs for missing Powercalc inputs."""

from unittest.mock import patch

from homeassistant.components.repairs import RepairsFlowManager, RepairsFlowResult
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_ENTITY_ID,
    CONF_NAME,
    EVENT_HOMEASSISTANT_STARTED,
    STATE_UNAVAILABLE,
)
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
import pytest

from custom_components.powercalc.const import (
    CONF_COMPOSITE,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_FIXED,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_POWER_ENTITIES,
    CONF_POWER,
    CONF_SENSOR_TYPE,
    CONF_STANDBY_POWER,
    DATA_MISSING_ENTITY_REPAIRS,
    DOMAIN,
    DUMMY_ENTITY_ID,
    SERVICE_RELOAD,
    SensorType,
)
from custom_components.powercalc.entity_references import collect_entity_references
from custom_components.powercalc.validation import vol
from tests.common import create_mock_config_entry, create_mock_group_entry, run_powercalc_setup


def missing_issues(registry: ir.IssueRegistry) -> list[ir.IssueEntry]:
    return [
        issue
        for (domain, _), issue in registry.issues.items()
        if domain == DOMAIN and issue.translation_key in {"missing_entity", "missing_source"}
    ]


async def _start_source_repair(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> tuple[RepairsFlowManager, RepairsFlowResult]:
    [issue] = missing_issues(issue_registry)
    assert await async_setup_component(hass, "repairs", {})
    manager = RepairsFlowManager(hass)
    menu = await manager.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    form = await manager.async_configure(menu["flow_id"], {"next_step_id": "select_source"})
    assert form["step_id"] == "select_source"
    return manager, form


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
    assert issue.is_fixable
    assert issue.data == {"config_entry_id": entry.entry_id, CONF_ENTITY_ID: "switch.fan"}
    assert issue.translation_key == "missing_source"
    assert issue.translation_placeholders == {"name": "Fan", "entity_id": "switch.fan"}

    issue_registry.async_ignore(DOMAIN, issue.issue_id, True)
    hass.states.async_set("switch.fan", "unknown")
    await hass.async_block_till_done()
    assert not missing_issues(issue_registry)
    hass.states.async_remove("switch.fan")
    await hass.async_block_till_done()
    [reopened] = missing_issues(issue_registry)
    assert reopened.issue_id == issue.issue_id
    assert reopened.dismissed_version is None


async def test_ignore_missing_source(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    """Keep the dismissal on reload and allow the user to undo it from Repairs."""
    entry = await create_mock_config_entry(
        hass, {CONF_ENTITY_ID: "switch.fan", CONF_FIXED: {CONF_POWER: 20}}, title="Fan"
    )
    original_data = dict(entry.data)
    [issue] = missing_issues(issue_registry)
    await create_mock_config_entry(hass, {CONF_ENTITY_ID: "switch.lamp", CONF_FIXED: {CONF_POWER: 10}})
    assert await async_setup_component(hass, "repairs", {})
    manager = RepairsFlowManager(hass)
    menu = await manager.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    assert menu["menu_options"] == ["select_source", "ignore"]
    assert menu["description_placeholders"] == {"name": "Fan", "entity_id": "switch.fan"}

    result = await manager.async_configure(menu["flow_id"], {"next_step_id": "ignore"})
    assert result["reason"] == "ignored"
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.data == original_data
    issues = missing_issues(issue_registry)
    assert len(issues) == 2
    assert [item.issue_id for item in issues if item.dismissed_version] == [issue.issue_id]

    menu = await manager.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    assert menu["menu_options"] == ["select_source", "unignore"]
    result = await manager.async_configure(menu["flow_id"], {"next_step_id": "unignore"})
    assert result["reason"] == "unignored"
    assert issue_registry.async_get_issue(DOMAIN, issue.issue_id).dismissed_version is None
    assert entry.data == original_data


@pytest.mark.parametrize("user_input", [None, {"next_step_id": "ignore"}])
async def test_missing_source_returns_while_menu_open(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry, user_input: dict[str, str] | None
) -> None:
    await create_mock_config_entry(hass, {CONF_ENTITY_ID: "switch.fan", CONF_FIXED: {CONF_POWER: 20}})
    [issue] = missing_issues(issue_registry)
    assert await async_setup_component(hass, "repairs", {})
    manager = RepairsFlowManager(hass)
    menu = await manager.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    hass.states.async_set("switch.fan", "off")
    await hass.async_block_till_done()
    result = await manager.async_configure(menu["flow_id"], user_input)
    assert result["reason"] == "no_longer_applicable"
    assert not missing_issues(issue_registry)


async def test_repair_missing_source(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry, entity_registry: er.EntityRegistry
) -> None:
    """Relink a removed source while keeping the registry entries and energy history."""
    hass.states.async_set("switch.fan", "off")
    entry = await create_mock_config_entry(
        hass,
        {CONF_NAME: "Fan", CONF_ENTITY_ID: "switch.fan", CONF_FIXED: {CONF_POWER: 20}},
    )
    power = entity_registry.async_get("sensor.fan_power")
    energy = entity_registry.async_get("sensor.fan_energy")
    assert power
    assert energy
    hass.states.async_remove("switch.fan")
    await hass.async_block_till_done()
    manager, form = await _start_source_repair(hass, issue_registry)
    assert form["description_placeholders"] == {"name": "Fan", "entity_id": "switch.fan"}
    with pytest.raises(vol.Invalid):
        form["data_schema"]({CONF_ENTITY_ID: "light.fan"})

    hass.states.async_set("switch.occupied", "off")
    await create_mock_config_entry(
        hass,
        {CONF_NAME: "Fan", CONF_ENTITY_ID: "switch.occupied", CONF_FIXED: {CONF_POWER: 10}},
    )
    for invalid in ["switch.missing", "switch.occupied"]:
        form = await manager.async_configure(form["flow_id"], {CONF_ENTITY_ID: invalid})
        assert form["errors"] == {CONF_ENTITY_ID: "invalid_source"}
        assert entry.data[CONF_ENTITY_ID] == "switch.fan"

    hass.states.async_set("switch.new_fan", "on")
    result = await manager.async_configure(form["flow_id"], {CONF_ENTITY_ID: "switch.new_fan"})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert not missing_issues(issue_registry)
    assert entry.data[CONF_ENTITY_ID] == "switch.new_fan"
    assert entity_registry.async_get(power.entity_id).id == power.id
    assert entity_registry.async_get(energy.entity_id).id == energy.id
    assert float(hass.states.get(power.entity_id).state) == 20


async def test_repair_real_power_source(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry, entity_registry: er.EntityRegistry
) -> None:
    entry = await create_mock_config_entry(
        hass, {CONF_SENSOR_TYPE: SensorType.REAL_POWER, CONF_ENTITY_ID: "sensor.old", CONF_NAME: "Plug"}
    )
    energy = entity_registry.async_get("sensor.plug_energy")
    assert energy
    manager, form = await _start_source_repair(hass, issue_registry)
    hass.states.async_set("sensor.temperature", "18", {ATTR_DEVICE_CLASS: "temperature"})
    form = await manager.async_configure(form["flow_id"], {CONF_ENTITY_ID: "sensor.temperature"})
    assert form["errors"] == {CONF_ENTITY_ID: "invalid_source"}
    hass.states.async_set("sensor.watts", "15", {ATTR_DEVICE_CLASS: "power", ATTR_UNIT_OF_MEASUREMENT: "W"})
    result = await manager.async_configure(form["flow_id"], {CONF_ENTITY_ID: "sensor.watts"})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.data[CONF_ENTITY_ID] == "sensor.watts"
    assert entity_registry.async_get(energy.entity_id).id == energy.id
    assert not missing_issues(issue_registry)


async def test_source_also_used_in_template(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    """A source change alone would leave the template broken."""
    await create_mock_config_entry(
        hass,
        {
            CONF_ENTITY_ID: "switch.old",
            CONF_FIXED: {CONF_POWER: "{{ 20 if is_state('switch.old', 'on') else 0 }}"},
        },
    )
    [issue] = missing_issues(issue_registry)
    assert not issue.is_fixable


@pytest.mark.parametrize("change", ["restored", "reconfigured", "template", "removed"])
async def test_stale_source_repair(hass: HomeAssistant, issue_registry: ir.IssueRegistry, change: str) -> None:
    entry = await create_mock_config_entry(hass, {CONF_ENTITY_ID: "switch.old", CONF_FIXED: {CONF_POWER: 20}})
    manager, form = await _start_source_repair(hass, issue_registry)
    if change == "restored":
        hass.states.async_set("switch.old", "on")
    elif change == "reconfigured":
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_ENTITY_ID: "switch.other"})
    elif change == "template":
        options = {**entry.options, CONF_STANDBY_POWER: "{{ 0.5 if is_state('switch.old', 'off') else 0 }}"}
        hass.config_entries.async_update_entry(entry, options=options)
    else:
        await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("switch.new", "on")
    result = await manager.async_configure(form["flow_id"], {CONF_ENTITY_ID: "switch.new"})
    assert result["reason"] == "no_longer_applicable"
    assert entry.data[CONF_ENTITY_ID] != "switch.new"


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
    assert not issue.is_fixable
    assert issue.translation_key == "missing_entity"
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
    assert all(not issue.is_fixable for issue in issues)
    with patch("homeassistant.config.load_yaml_config_file", return_value={DOMAIN: {}}):
        await hass.services.async_call(DOMAIN, SERVICE_RELOAD, blocking=True)
    assert not missing_issues(issue_registry)
