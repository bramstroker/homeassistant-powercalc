from homeassistant import data_entry_flow
from homeassistant.components.utility_meter.const import DAILY
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_NAME,
    CONF_UNIT_OF_MEASUREMENT,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations
import pytest
import voluptuous as vol

from custom_components.powercalc import SensorType
from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import (
    CONF_CREATE_UTILITY_METERS,
    CONF_DAILY_ENERGY_VALUE,
    CONF_DAILY_FIXED_ENERGY,
    CONF_GROUP,
    CONF_GROUP_MEMBER_SENSORS,
    CONF_GROUP_TYPE,
    CONF_HIDE_MEMBERS,
    CONF_ON_TIME,
    CONF_SENSOR_TYPE,
    CONF_UPDATE_FREQUENCY,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    CONF_VALUE,
    CONF_VALUE_TEMPLATE,
    DOMAIN,
    GroupType,
)
from custom_components.powercalc.flow_helper.flows.daily_energy import (
    SCHEMA_DAILY_ENERGY_OPTIONS,
    build_daily_energy_config,
)
from tests.common import create_mock_config_entry
from tests.config_flow.common import (
    handle_options_flow_update,
    initialize_options_flow,
    process_config_flow,
    select_menu_item,
)


def _daily_energy_value_choice(choice: str, value: object) -> dict[str, object]:
    return {CONF_DAILY_ENERGY_VALUE: {"active_choice": choice, choice: value}}


def test_daily_energy_options_ignore_unset_and_unrelated_fields() -> None:
    config = build_daily_energy_config(
        {CONF_VALUE: 0, CONF_ON_TIME: None, CONF_CREATE_UTILITY_METERS: True},
        SCHEMA_DAILY_ENERGY_OPTIONS,
    )
    assert config == {CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 0}}


async def test_daily_energy_mandatory_fields_not_supplied(hass: HomeAssistant) -> None:
    result = await select_menu_item(hass, Step.DAILY_ENERGY)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_NAME: "My daily energy sensor"},
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"]
    assert result["errors"] == {"base": "daily_energy_mandatory"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "My daily energy sensor", **_daily_energy_value_choice(CONF_VALUE, 0)}
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id


@pytest.mark.parametrize("choice, value", [(CONF_VALUE, 0.5), (CONF_VALUE, 0), (CONF_VALUE_TEMPLATE, "{{ 0.5 }}")])
async def test_create_daily_energy_entry(hass: HomeAssistant, choice: str, value: float | str) -> None:
    result = await select_menu_item(hass, Step.DAILY_ENERGY)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "My daily energy sensor",
            **_daily_energy_value_choice(choice, value),
            CONF_UNIT_OF_MEASUREMENT: UnitOfPower.WATT,
            CONF_CREATE_UTILITY_METERS: False,
        },
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert {**result["data"], **result["options"]} == {
        CONF_SENSOR_TYPE: SensorType.DAILY_ENERGY,
        CONF_NAME: "My daily energy sensor",
        CONF_DAILY_FIXED_ENERGY: {
            CONF_UPDATE_FREQUENCY: 1800,
            choice: value,
            CONF_UNIT_OF_MEASUREMENT: UnitOfPower.WATT,
        },
        CONF_CREATE_UTILITY_METERS: False,
    }

    assert hass.states.get("sensor.my_daily_energy_sensor_energy")


@pytest.mark.parametrize(
    "choice,value,updated_choice,updated_value",
    [
        (CONF_VALUE, 50, CONF_VALUE, 75),
        (CONF_VALUE, 0, CONF_VALUE, 0.5),
        (CONF_VALUE_TEMPLATE, "{{ 50 }}", CONF_VALUE_TEMPLATE, "{{ 75 }}"),
        (CONF_VALUE, 50, CONF_VALUE_TEMPLATE, "{{ 75 }}"),
        (CONF_VALUE_TEMPLATE, "{{ 50 }}", CONF_VALUE, 75),
    ],
)
async def test_daily_energy_options_flow(
    hass: HomeAssistant,
    choice: str,
    value: float | str,
    updated_choice: str,
    updated_value: float | str,
) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "My daily energy sensor",
            CONF_SENSOR_TYPE: SensorType.DAILY_ENERGY,
            CONF_DAILY_FIXED_ENERGY: {choice: value},
        },
    )

    result = await initialize_options_flow(hass, entry, Step.DAILY_ENERGY)
    schema_keys: list[vol.Optional] = list(result["data_schema"].schema)
    assert schema_keys[schema_keys.index(CONF_DAILY_ENERGY_VALUE)].description == {"suggested_value": value}
    choices = result["data_schema"].schema[CONF_DAILY_ENERGY_VALUE].serialize()["selector"]["choose"]["choices"]
    assert next(iter(choices)) == choice

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**_daily_energy_value_choice(updated_choice, updated_value), CONF_UNIT_OF_MEASUREMENT: UnitOfPower.WATT},
    )
    await hass.async_block_till_done()

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert CONF_DAILY_ENERGY_VALUE not in entry.data
    assert entry.data[CONF_DAILY_FIXED_ENERGY][CONF_UNIT_OF_MEASUREMENT] == UnitOfPower.WATT
    assert entry.data[CONF_DAILY_FIXED_ENERGY][updated_choice] == updated_value
    other_choice = CONF_VALUE_TEMPLATE if updated_choice == CONF_VALUE else CONF_VALUE
    assert other_choice not in entry.data[CONF_DAILY_FIXED_ENERGY]

    result = await initialize_options_flow(hass, entry, Step.DAILY_ENERGY)
    schema_keys = list(result["data_schema"].schema)
    assert schema_keys[schema_keys.index(CONF_DAILY_ENERGY_VALUE)].description == {"suggested_value": updated_value}
    choices = result["data_schema"].schema[CONF_DAILY_ENERGY_VALUE].serialize()["selector"]["choose"]["choices"]
    assert next(iter(choices)) == updated_choice

    # HA wraps the suggested value using the first choice when submitting an unchanged form.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            **_daily_energy_value_choice(next(iter(choices)), updated_value),
            CONF_UNIT_OF_MEASUREMENT: UnitOfPower.WATT,
        },
    )
    await hass.async_block_till_done()
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_DAILY_FIXED_ENERGY][updated_choice] == updated_value


@pytest.mark.parametrize("user_input", [{}, _daily_energy_value_choice(CONF_VALUE_TEMPLATE, "  ")])
async def test_daily_energy_options_require_value(hass: HomeAssistant, user_input: dict[str, object]) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Daily",
            CONF_SENSOR_TYPE: SensorType.DAILY_ENERGY,
            CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 50},
        },
    )
    form = await initialize_options_flow(hass, entry, Step.DAILY_ENERGY)
    result = await hass.config_entries.options.async_configure(form["flow_id"], user_input)
    await hass.async_block_till_done()
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "daily_energy_mandatory"}
    translations = await async_get_translations(hass, "en", "options", {DOMAIN})
    assert translations[f"component.{DOMAIN}.options.error.daily_energy_mandatory"]
    assert entry.data[CONF_DAILY_FIXED_ENERGY] == {CONF_VALUE: 50}
    assert entry.state is ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _daily_energy_value_choice(CONF_VALUE, 0)
    )
    await hass.async_block_till_done()
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_DAILY_FIXED_ENERGY][CONF_VALUE] == 0
    assert CONF_UPDATE_FREQUENCY not in entry.data
    assert entry.state is ConfigEntryState.LOADED


async def test_on_time_option(hass: HomeAssistant) -> None:
    result = await select_menu_item(hass, Step.DAILY_ENERGY)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "My daily energy sensor",
            **_daily_energy_value_choice(CONF_VALUE, 10),
            CONF_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR,
            CONF_ON_TIME: {
                "hours": 10,
                "minutes": 20,
                "seconds": 30,
            },
        },
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DAILY_FIXED_ENERGY][CONF_ON_TIME] == {
        "hours": 10,
        "minutes": 20,
        "seconds": 30,
    }


async def test_utility_meter_options(hass: HomeAssistant) -> None:
    result = await select_menu_item(hass, Step.DAILY_ENERGY)

    result = await process_config_flow(
        hass,
        result,
        {
            Step.DAILY_ENERGY: {
                CONF_NAME: "My daily energy sensor",
                **_daily_energy_value_choice(CONF_VALUE, 10),
                CONF_CREATE_UTILITY_METERS: True,
            },
            Step.UTILITY_METER_OPTIONS: {
                CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
                CONF_UTILITY_METER_TYPES: [DAILY],
            },
        },
    )

    config_entry: ConfigEntry = result["result"]
    assert config_entry.data[CONF_DAILY_FIXED_ENERGY][CONF_VALUE] == 10

    result = await handle_options_flow_update(
        hass,
        config_entry,
        Step.UTILITY_METER_OPTIONS,
        {
            CONF_UTILITY_METER_TARIFFS: ["peak"],
            CONF_UTILITY_METER_TYPES: [DAILY],
        },
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert config_entry.options[CONF_UTILITY_METER_TARIFFS] == ["peak"]
    assert config_entry.data[CONF_DAILY_FIXED_ENERGY][CONF_VALUE] == 10


async def test_add_to_group(hass: HomeAssistant) -> None:
    group_entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "My group",
            CONF_SENSOR_TYPE: SensorType.GROUP,
            CONF_GROUP_TYPE: GroupType.CUSTOM,
        },
    )

    result = await select_menu_item(hass, Step.DAILY_ENERGY)

    result = await process_config_flow(
        hass,
        result,
        {
            Step.DAILY_ENERGY: {
                CONF_NAME: "My daily energy sensor",
                **_daily_energy_value_choice(CONF_VALUE, 10),
            },
            Step.ASSIGN_GROUPS: {
                CONF_GROUP: [group_entry.entry_id],
            },
        },
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_GROUP] == [group_entry.entry_id]
    config_entry: ConfigEntry = result["result"]

    group_entry = hass.config_entries.async_get_entry(group_entry.entry_id)
    assert config_entry.entry_id in group_entry.data[CONF_GROUP_MEMBER_SENSORS]

    # Daily energy entries assigned to a group must also be accepted by its editor (#4791).
    for hide_members in (False, True):
        result = await handle_options_flow_update(
            hass,
            group_entry,
            Step.GROUP_CUSTOM,
            {
                CONF_GROUP_MEMBER_SENSORS: [config_entry.entry_id],
                CONF_HIDE_MEMBERS: hide_members,
            },
        )
        assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
        assert group_entry.data[CONF_GROUP_MEMBER_SENSORS] == [config_entry.entry_id]
        assert group_entry.options[CONF_HIDE_MEMBERS] is hide_members


async def test_can_set_basic_options(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.DAILY_ENERGY,
            CONF_NAME: "Test",
            CONF_CREATE_UTILITY_METERS: False,
            CONF_DAILY_FIXED_ENERGY: {CONF_VALUE: 50},
        },
    )

    await handle_options_flow_update(hass, entry, Step.BASIC_OPTIONS, {CONF_CREATE_UTILITY_METERS: True})
    assert entry.options[CONF_CREATE_UTILITY_METERS]

    # Make sure the value is not overwritten when using other option dialog
    await handle_options_flow_update(hass, entry, Step.DAILY_ENERGY, _daily_energy_value_choice(CONF_VALUE, 75))
    assert entry.options[CONF_CREATE_UTILITY_METERS]
