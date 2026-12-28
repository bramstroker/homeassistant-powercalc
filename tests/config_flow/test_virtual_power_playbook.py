from homeassistant import data_entry_flow
from homeassistant.const import ATTR_ENTITY_ID, CONF_ENTITY_ID, STATE_IDLE, STATE_PLAYING
from homeassistant.core import HomeAssistant

from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import (
    CONF_AUTOSTART,
    CONF_MODE,
    CONF_PLAYBOOK,
    CONF_PLAYBOOKS,
    CONF_REPEAT,
    CONF_SENSOR_TYPE,
    CONF_STATE_TRIGGER,
    DOMAIN,
    SERVICE_GET_ACTIVE_PLAYBOOK,
    CalculationStrategy,
    SensorType,
)
from custom_components.powercalc.flow_helper.flows.virtual_power import wrap_strategy_form_data
from tests.common import create_mock_config_entry, run_powercalc_setup, set_states
from tests.config_flow.common import (
    assert_default_virtual_power_entry_data,
    goto_virtual_power_strategy_step,
    handle_options_flow_update,
    initialize_options_flow,
    set_virtual_power_configuration,
)


async def test_create_entry(hass: HomeAssistant) -> None:
    result = await goto_virtual_power_strategy_step(hass, CalculationStrategy.PLAYBOOK)
    assert result.get("preview") is None
    result = await set_virtual_power_configuration(
        hass,
        result,
        {
            CONF_PLAYBOOKS: [
                {"id": "playbook1", "path": "test.csv"},
                {"id": "playbook2", "path": "test2.csv"},
            ],
            CONF_REPEAT: True,
            CONF_AUTOSTART: "playbook1",
        },
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert_default_virtual_power_entry_data(
        CalculationStrategy.PLAYBOOK,
        {**result["data"], **result["options"]},
        {
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: [
                    {"id": "playbook1", "path": "test.csv"},
                    {"id": "playbook2", "path": "test2.csv"},
                ],
                CONF_REPEAT: True,
                CONF_AUTOSTART: "playbook1",
            },
        },
    )

    assert hass.states.get("sensor.test_power")
    assert hass.states.get("sensor.test_energy")


async def test_options_flow(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_ENTITY_ID: "light.test",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MODE: CalculationStrategy.PLAYBOOK,
            CONF_PLAYBOOK: {
                CONF_PLAYBOOKS: [
                    {"id": "playbook1", "path": "test.csv"},
                    {"id": "playbook2", "path": "test2.csv"},
                ],
                CONF_REPEAT: False,
                CONF_AUTOSTART: "playbook1",
            },
        },
        setup=False,
    )

    result = await initialize_options_flow(hass, entry, Step.PLAYBOOK)
    assert result.get("preview") is None

    await handle_options_flow_update(
        hass,
        entry,
        Step.PLAYBOOK,
        {
            CONF_PLAYBOOKS: [
                {"id": "playbook1", "path": "test.csv"},
                {"id": "playbook2", "path": "test2.csv"},
            ],
            CONF_REPEAT: True,
            CONF_AUTOSTART: "playbook2",
        },
    )

    assert entry.data[CONF_PLAYBOOK][CONF_REPEAT]
    assert entry.data[CONF_PLAYBOOK][CONF_AUTOSTART] == "playbook2"


async def test_playbooks_mandatory(hass: HomeAssistant) -> None:
    result = await goto_virtual_power_strategy_step(hass, CalculationStrategy.PLAYBOOK)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_REPEAT: True,
            CONF_AUTOSTART: "playbook1",
        },
    )

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "playbook_mandatory"}
    result = await set_virtual_power_configuration(
        hass, result, {CONF_PLAYBOOKS: [{"id": "playbook1", "path": "test.csv"}]}
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id


def test_wrap_strategy_form_data_converts_state_trigger_dict_to_list() -> None:
    """State trigger is stored as a state→playbook dict, but the form expects a list of dicts."""

    result = wrap_strategy_form_data(
        CalculationStrategy.PLAYBOOK,
        {
            CONF_PLAYBOOKS: [{"id": "playbook1", "path": "test.csv"}],
            CONF_STATE_TRIGGER: {STATE_IDLE: "playbook1", STATE_PLAYING: "playbook2"},
        },
    )

    assert result[CONF_STATE_TRIGGER] == [
        {"state": STATE_IDLE, "playbook_id": "playbook1"},
        {"state": STATE_PLAYING, "playbook_id": "playbook2"},
    ]


async def test_state_trigger(hass: HomeAssistant) -> None:
    result = await goto_virtual_power_strategy_step(
        hass,
        CalculationStrategy.PLAYBOOK,
        {CONF_ENTITY_ID: "media_player.test"},
    )
    await set_virtual_power_configuration(
        hass,
        result,
        {
            CONF_PLAYBOOKS: [
                {"id": "playbook1", "path": "test.csv"},
                {"id": "playbook2", "path": "test2.csv"},
            ],
            CONF_STATE_TRIGGER: [
                {"state": STATE_IDLE, "playbook_id": "playbook1"},
                {"state": STATE_PLAYING, "playbook_id": "playbook2"},
            ],
        },
    )

    await run_powercalc_setup(hass)

    await set_states(hass, [("media_player.test", STATE_IDLE)])
    result = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_ACTIVE_PLAYBOOK,
        {ATTR_ENTITY_ID: "sensor.test_power"},
        blocking=True,
        return_response=True,
    )

    data = next(iter(result.values()))
    assert data["id"] == "playbook1"
