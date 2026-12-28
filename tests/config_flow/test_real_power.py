from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant import data_entry_flow
from homeassistant.components.utility_meter.const import DAILY, WEEKLY
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_DEVICE,
    CONF_ENTITY_ID,
    CONF_NAME,
    CONF_SENSOR_TYPE,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant

from custom_components.powercalc import (
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_INTEGRATION_METHOD,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    SensorType,
)
from custom_components.powercalc.config_flow import Step
from custom_components.powercalc.const import (
    CONF_ENERGY_FILTER_OUTLIER_ENABLED,
    CONF_ENERGY_FILTER_OUTLIER_MAX,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_ENERGY_SENSOR_UNIT_PREFIX,
    CONF_ENERGY_UPDATE_INTERVAL,
    DEFAULT_ENERGY_UPDATE_INTERVAL,
    ENERGY_INTEGRATION_METHOD_TRAPEZODIAL,
    UnitPrefix,
)
from tests.common import (
    assert_entity_state,
    create_mock_config_entry,
    mock_device,
    mock_entities_in_registry,
    run_powercalc_setup,
    set_states,
)
from tests.config_flow.common import (
    handle_options_flow_update,
    initialize_options_flow,
    select_menu_item,
)


async def test_real_power(hass: HomeAssistant) -> None:
    result = await select_menu_item(hass, Step.REAL_POWER)
    assert result["type"] == data_entry_flow.FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Washing machine",
            CONF_ENTITY_ID: "sensor.washing_machine_power",
            CONF_CREATE_UTILITY_METERS: True,
        },
    )

    # Submit energy options step
    assert result["step_id"] == Step.ENERGY_OPTIONS
    precision = next(key for key in result["data_schema"].schema if key == CONF_ENERGY_SENSOR_PRECISION)
    assert not precision.description
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    # Submit utility meter options step with default settings
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_UTILITY_METER_TYPES: [DAILY],
        },
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id

    assert CONF_ENERGY_SENSOR_PRECISION not in result["data"]
    assert hass.states.get("sensor.washing_machine_energy")
    assert hass.states.get("sensor.washing_machine_energy_daily")


async def test_energy_sensor_is_bound_to_power_device(hass: HomeAssistant) -> None:
    power_sensor_id = "sensor.my_power"
    device_id = "test"

    entity_registry = mock_entities_in_registry(
        hass,
        {
            power_sensor_id: {"platform": "sensor", "device_id": device_id},
        },
    )
    mock_device(hass, device_id, "foo", "bar")

    result = await select_menu_item(hass, Step.REAL_POWER)
    assert result["type"] == data_entry_flow.FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Test",
            CONF_ENTITY_ID: power_sensor_id,
            CONF_CREATE_UTILITY_METERS: False,
        },
    )

    # Submit energy options step
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY

    config_entry: ConfigEntry = result["result"]

    await hass.async_block_till_done()
    energy_sensor_entry = entity_registry.async_get("sensor.test_energy")
    assert energy_sensor_entry
    assert energy_sensor_entry.unique_id == f"{config_entry.unique_id}_energy"
    assert energy_sensor_entry.device_id == device_id


async def test_real_power_options(hass: HomeAssistant) -> None:
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Some name",
            CONF_ENTITY_ID: "sensor.my_real_power",
            CONF_SENSOR_TYPE: SensorType.REAL_POWER,
            CONF_CREATE_UTILITY_METERS: False,
        },
    )

    await handle_options_flow_update(hass, entry, Step.BASIC_OPTIONS, {CONF_CREATE_UTILITY_METERS: True})

    await handle_options_flow_update(hass, entry, Step.REAL_POWER, {CONF_ENTITY_ID: "sensor.my_new_real_power"})

    assert entry.data[CONF_ENTITY_ID] == "sensor.my_new_real_power"
    assert entry.options[CONF_CREATE_UTILITY_METERS]

    assert_entity_state(hass, "sensor.some_name_energy", attributes={"source": "sensor.my_new_real_power"})


async def test_energy_options_flow(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Clearing the override restores global precision without losing accumulated energy."""
    await run_powercalc_setup(
        hass,
        domain_config={CONF_ENERGY_SENSOR_PRECISION: 3, CONF_ENERGY_UPDATE_INTERVAL: DEFAULT_ENERGY_UPDATE_INTERVAL},
    )
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_NAME: "Some name",
            CONF_ENTITY_ID: "sensor.my_real_power",
            CONF_SENSOR_TYPE: SensorType.REAL_POWER,
            CONF_CREATE_UTILITY_METERS: False,
        },
    )

    energy_options = {
        CONF_ENERGY_INTEGRATION_METHOD: ENERGY_INTEGRATION_METHOD_TRAPEZODIAL,
        CONF_ENERGY_SENSOR_UNIT_PREFIX: UnitPrefix.KILO,
        CONF_ENERGY_FILTER_OUTLIER_ENABLED: True,
        CONF_ENERGY_FILTER_OUTLIER_MAX: 2000,
    }
    await handle_options_flow_update(
        hass,
        entry,
        Step.ENERGY_OPTIONS,
        {**energy_options, CONF_ENERGY_SENSOR_PRECISION: 2},
    )

    assert entry.options[CONF_ENERGY_INTEGRATION_METHOD] == ENERGY_INTEGRATION_METHOD_TRAPEZODIAL
    assert entry.options[CONF_ENERGY_SENSOR_UNIT_PREFIX] == UnitPrefix.KILO
    assert entry.options[CONF_ENERGY_FILTER_OUTLIER_ENABLED]
    assert entry.options[CONF_ENERGY_FILTER_OUTLIER_MAX] == 2000
    assert entry.options[CONF_ENERGY_SENSOR_PRECISION] == 2

    reading = ("sensor.my_real_power", "120", {ATTR_UNIT_OF_MEASUREMENT: UnitOfPower.WATT})
    await set_states(hass, [reading])
    freezer.tick(timedelta(minutes=7))
    await set_states(hass, [reading])
    assert_entity_state(hass, "sensor.some_name_energy", "0.01")

    result = await initialize_options_flow(hass, entry, Step.ENERGY_OPTIONS)
    precision = next(key for key in result["data_schema"].schema if key == CONF_ENERGY_SENSOR_PRECISION)
    assert precision.description == {"suggested_value": 2}
    await hass.config_entries.options.async_configure(result["flow_id"], energy_options)
    await hass.async_block_till_done()
    assert CONF_ENERGY_SENSOR_PRECISION not in entry.options
    assert_entity_state(hass, "sensor.some_name_energy", "0.014")


async def test_attach_to_custom_device(hass: HomeAssistant) -> None:
    """See https://github.com/bramstroker/homeassistant-powercalc/issues/2046"""

    power_sensor_id = "sensor.my_smart_plug"
    device_id = "media_player.my_tv"

    entity_registry = mock_entities_in_registry(
        hass,
        {
            power_sensor_id: {"platform": "sensor"},
        },
    )
    mock_device(
        hass,
        device_id,
        "foo",
        "bar",
        identifiers={("sensor", "identifier_test")},
        connections={("mac", "30:31:32:33:34:35")},
    )

    result = await select_menu_item(hass, Step.REAL_POWER)
    assert result["type"] == data_entry_flow.FlowResultType.FORM

    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Test",
            CONF_ENTITY_ID: "sensor.my_smart_plug",
            CONF_DEVICE: device_id,
        },
    )

    # Submit energy options step
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    await hass.async_block_till_done()

    energy_sensor_entry = entity_registry.async_get("sensor.test_energy")
    assert energy_sensor_entry.device_id == device_id


async def test_no_error_is_raised_when_device_not_exists(hass: HomeAssistant) -> None:
    result = await select_menu_item(hass, Step.REAL_POWER)
    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Test",
            CONF_ENTITY_ID: "sensor.my_smart_plug",
            CONF_DEVICE: "non_existing",
        },
    )

    # Submit energy options step
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    await hass.async_block_till_done()

    assert hass.states.get("sensor.test_energy")


async def test_create_utility_meter_tariff_sensors(hass: HomeAssistant) -> None:
    result = await select_menu_item(hass, Step.REAL_POWER)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Test",
            CONF_ENTITY_ID: "sensor.my_smart_plug",
            CONF_CREATE_UTILITY_METERS: True,
        },
    )

    # Submit energy options step
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == Step.UTILITY_METER_OPTIONS

    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
            CONF_UTILITY_METER_TYPES: [DAILY, WEEKLY],
        },
    )

    await hass.async_block_till_done()

    assert hass.states.get("sensor.test_energy")
    assert hass.states.get("select.test_energy_daily")
    assert hass.states.get("sensor.test_energy_daily_peak")
    assert hass.states.get("sensor.test_energy_daily_offpeak")
    assert hass.states.get("sensor.test_energy_weekly_peak")
    assert hass.states.get("sensor.test_energy_weekly_offpeak")
