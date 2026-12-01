from homeassistant.components.mqtt.const import CONF_STATE_CLOSING, CONF_STATE_OPENING
from homeassistant.components.utility_meter.const import DAILY
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_ENTITY_ID,
    STATE_OFF,
    STATE_ON,
    STATE_OPEN,
    STATE_PLAYING,
    STATE_STANDBY,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_registry import EntityRegistry
import pytest

from custom_components.powercalc import CONF_CREATE_ACTIVE_GROUP, CONF_CREATE_STANDBY_GROUP
from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    ATTR_MEMBERS,
    ATTR_SOURCE_GROUP,
    ATTR_STATE,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_SENSOR_FRIENDLY_NAMING,
    CONF_ENERGY_SENSOR_NAMING,
    CONF_FIXED,
    CONF_MANUFACTURER,
    CONF_MODE,
    CONF_MODEL,
    CONF_POWER,
    CONF_POWER_SENSOR_CATEGORY,
    CONF_SENSOR_TYPE,
    CONF_STANDBY_POWER,
    CONF_STANDBY_POWER_ON,
    CONF_STATES_POWER,
    CONF_UTILITY_METER_TYPES,
    DOMAIN,
    SERVICE_DEBUG_GROUP,
    SERVICE_GET_GROUP_ENTITIES,
    CalculationStrategy,
    SensorType,
)
from tests.common import (
    assert_entity_state,
    create_mock_config_entry,
    run_powercalc_setup,
    set_states,
)


async def test_standby_group(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        [
            {
                CONF_ENTITY_ID: "input_boolean.test1",
                CONF_STANDBY_POWER: 0.2,
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {CONF_POWER: 20},
            },
            {
                CONF_ENTITY_ID: "input_boolean.test2",
                CONF_STANDBY_POWER: 0.3,
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {CONF_POWER: 40},
            },
        ],
    )

    await set_states(hass, [("input_boolean.test1", STATE_ON), ("input_boolean.test2", STATE_ON)])
    assert_entity_state(hass, "sensor.all_standby_power", STATE_UNKNOWN)

    energy_state = hass.states.get("sensor.all_standby_energy")
    assert energy_state

    await set_states(hass, [("input_boolean.test1", STATE_OFF), ("input_boolean.test2", STATE_OFF)])
    assert_entity_state(hass, "sensor.all_standby_power", "0.50")

    await set_states(hass, [("input_boolean.test2", STATE_ON)])
    assert_entity_state(hass, "sensor.all_standby_power", "0.20")


async def test_standby_group_entity_category(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test1",
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
        {CONF_POWER_SENSOR_CATEGORY: EntityCategory.DIAGNOSTIC},
    )

    power_entry = entity_registry.async_get("sensor.all_standby_power")
    assert power_entry
    assert power_entry.entity_category == EntityCategory.DIAGNOSTIC


async def test_debug_standby_group_action(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        [
            {
                CONF_ENTITY_ID: "input_boolean.test1",
                CONF_STANDBY_POWER: 0.2,
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {CONF_POWER: 20},
            },
            {
                CONF_ENTITY_ID: "input_boolean.test2",
                CONF_STANDBY_POWER: 0.3,
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {CONF_POWER: 40},
            },
        ],
    )

    await set_states(hass, [("input_boolean.test1", STATE_OFF), ("input_boolean.test2", STATE_OFF)])

    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_DEBUG_GROUP,
        {ATTR_ENTITY_ID: "sensor.all_standby_power"},
        blocking=True,
        return_response=True,
    )

    assert response["sensor.all_standby_power"] == {
        ATTR_STATE: "0.50",
        ATTR_UNIT_OF_MEASUREMENT: UnitOfPower.WATT,
        ATTR_MEMBERS: {
            "sensor.test1_power": {
                ATTR_STATE: "0.20",
                ATTR_UNIT_OF_MEASUREMENT: UnitOfPower.WATT,
            },
            "sensor.test2_power": {
                ATTR_STATE: "0.30",
                ATTR_UNIT_OF_MEASUREMENT: UnitOfPower.WATT,
            },
        },
    }


async def test_standby_group_includes_devices_already_off_at_startup(hass: HomeAssistant) -> None:
    await set_states(hass, [("input_boolean.test", STATE_OFF)])

    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test",
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
    )

    assert_entity_state(hass, "sensor.test_power", "0.20")
    assert_entity_state(hass, "sensor.all_standby_power", "0.20")


async def test_standby_group_utility_meter(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test1",
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
        {
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: [DAILY],
        },
    )

    assert hass.states.get("sensor.all_standby_energy_daily")


async def test_self_usage_sensors_included(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        [
            {
                CONF_ENTITY_ID: "switch.test1",
                CONF_STANDBY_POWER: 0.2,
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {CONF_POWER: 20},
            },
            {
                CONF_ENTITY_ID: "switch.test2",
                CONF_MANUFACTURER: "test",
                CONF_MODEL: "smart_switch_with_pm_new",
            },
        ],
    )

    await set_states(hass, [("switch.test1", STATE_ON), ("switch.test2", STATE_ON)])
    assert_entity_state(hass, "sensor.all_standby_power", "0.70")

    await set_states(hass, [("switch.test1", STATE_OFF), ("switch.test2", STATE_OFF)])
    assert_entity_state(hass, "sensor.all_standby_power", "0.50")

    await set_states(hass, [("switch.test1", STATE_ON)])
    assert_entity_state(hass, "sensor.all_standby_power", "0.30")


async def test_cover_and_media_player_entities(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        [
            {
                CONF_ENTITY_ID: "cover.test1",
                CONF_STANDBY_POWER: 0.2,
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {
                    CONF_STATES_POWER: {
                        CONF_STATE_OPENING: 50,
                        CONF_STATE_CLOSING: 50,
                    },
                },
            },
            {
                CONF_ENTITY_ID: "media_player.test2",
                CONF_STANDBY_POWER: 0.3,
                CONF_MANUFACTURER: "test",
                CONF_MODEL: "media_player",  # standby_power: 1.65
            },
        ],
    )

    await set_states(hass, [("cover.test1", CONF_STATE_OPENING), ("media_player.test2", STATE_PLAYING, {"volume": 20})])
    assert_entity_state(hass, "sensor.all_standby_power", STATE_UNKNOWN)

    await set_states(hass, [("cover.test1", STATE_OPEN)])
    assert_entity_state(hass, "sensor.all_standby_power", "0.20")

    await set_states(hass, [("media_player.test2", STATE_STANDBY)])
    assert_entity_state(hass, "sensor.all_standby_power", "0.50")


async def test_disable_group_creation(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test1",
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
        {
            CONF_CREATE_STANDBY_GROUP: False,
        },
    )

    await set_states(hass, [("input_boolean.test1", STATE_OFF)])
    power_state = hass.states.get("sensor.all_standby_power")
    assert not power_state


@pytest.mark.parametrize("sensor_type", ["power", "energy"])
async def test_get_standby_group_entities_action(hass: HomeAssistant, sensor_type: str) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test",
            CONF_STANDBY_POWER: 0.2,
            CONF_FIXED: {CONF_POWER: 20},
        },
    )
    await set_states(hass, [("input_boolean.test", STATE_OFF)])
    entity_id = f"sensor.all_standby_{sensor_type}"

    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_GROUP_ENTITIES,
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
        return_response=True,
    )
    assert response[entity_id][ATTR_ENTITIES] == {"sensor.test_power"}

    # Turning the source on removes its standby contribution from the group.
    await set_states(hass, [("input_boolean.test", STATE_ON)])
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_GROUP_ENTITIES,
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
        return_response=True,
    )
    assert response[entity_id][ATTR_ENTITIES] == set()


async def test_debug_standby_energy_group_action(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test",
            CONF_STANDBY_POWER: 0.2,
            CONF_FIXED: {CONF_POWER: 20},
        },
    )
    await set_states(hass, [("input_boolean.test", STATE_OFF)])

    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_DEBUG_GROUP,
        {ATTR_ENTITY_ID: "sensor.all_standby_energy"},
        blocking=True,
        return_response=True,
    )
    assert response["sensor.all_standby_energy"][ATTR_SOURCE_GROUP] == {
        ATTR_ENTITY_ID: "sensor.all_standby_power",
        ATTR_STATE: "0.20",
        ATTR_UNIT_OF_MEASUREMENT: UnitOfPower.WATT,
        ATTR_MEMBERS: {
            "sensor.test_power": {ATTR_STATE: "0.20", ATTR_UNIT_OF_MEASUREMENT: UnitOfPower.WATT},
        },
    }


async def test_active_group_created_when_enabled(hass: HomeAssistant) -> None:
    """The active group is opt-in and sums the power of the devices that are switched on."""
    await run_powercalc_setup(
        hass,
        [
            {
                CONF_ENTITY_ID: "switch.test1",
                CONF_STANDBY_POWER: 0.2,
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {CONF_POWER: 20},
            },
            {
                CONF_ENTITY_ID: "switch.test2",
                CONF_MANUFACTURER: "test",
                CONF_MODEL: "smart_switch_with_pm_new",
            },
        ],
        {CONF_CREATE_ACTIVE_GROUP: True},
    )

    await set_states(hass, [("switch.test1", STATE_ON), ("switch.test2", STATE_ON)])
    # The 0.7 W controller draw of test2 is its whole consumption here, so the same value shows up in
    # both totals. They are not complementary: adding them would count that draw twice.
    assert_entity_state(hass, "sensor.all_self_usage_power", "20.70")
    assert_entity_state(hass, "sensor.all_standby_power", "0.70")

    await set_states(hass, [("switch.test1", STATE_OFF), ("switch.test2", STATE_OFF)])
    assert_entity_state(hass, "sensor.all_self_usage_power", STATE_UNKNOWN)
    assert_entity_state(hass, "sensor.all_standby_power", "0.50")


async def test_active_group_not_created_by_default(hass: HomeAssistant) -> None:
    """Without the option no active group is created and the standby total is unchanged."""
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "switch.test1",
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
    )

    assert hass.states.get("sensor.all_self_usage_power") is None

    await set_states(hass, [("switch.test1", STATE_ON)])
    assert_entity_state(hass, "sensor.all_standby_power", STATE_UNKNOWN)

    await set_states(hass, [("switch.test1", STATE_OFF)])
    assert_entity_state(hass, "sensor.all_standby_power", "0.20")


async def test_active_group_created_without_standby_group(hass: HomeAssistant) -> None:
    """Both switches are independent: active group on, standby group off."""
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "switch.test1",
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
        {
            CONF_CREATE_STANDBY_GROUP: False,
            CONF_CREATE_ACTIVE_GROUP: True,
        },
    )

    assert hass.states.get("sensor.all_standby_power") is None
    assert hass.states.get("sensor.all_standby_energy") is None
    assert hass.states.get("sensor.all_self_usage_power") is not None

    await set_states(hass, [("switch.test1", STATE_ON)])
    assert_entity_state(hass, "sensor.all_self_usage_power", "20.00")

    await set_states(hass, [("switch.test1", STATE_OFF)])
    assert_entity_state(hass, "sensor.all_self_usage_power", STATE_UNKNOWN)


async def test_active_group_drops_sensor_when_its_config_entry_is_unloaded(hass: HomeAssistant) -> None:
    """Unloading the only member must not leave its last power value behind in the active group."""
    await run_powercalc_setup(
        hass,
        None,
        {CONF_CREATE_ACTIVE_GROUP: True},
    )
    config_entry = await create_mock_config_entry(
        hass,
        {
            CONF_ENTITY_ID: "switch.test1",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
    )

    await set_states(hass, [("switch.test1", STATE_ON)])
    assert_entity_state(hass, "sensor.all_self_usage_power", "20.00")

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert_entity_state(hass, "sensor.all_self_usage_power", STATE_UNKNOWN)


async def test_active_group_drops_sensor_when_its_source_entity_becomes_unavailable(
    hass: HomeAssistant,
) -> None:
    """A source entity going unavailable must not leave its last power value behind in the active group."""
    await run_powercalc_setup(
        hass,
        None,
        {CONF_CREATE_ACTIVE_GROUP: True},
    )
    await create_mock_config_entry(
        hass,
        {
            CONF_ENTITY_ID: "switch.test1",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
    )

    await set_states(hass, [("switch.test1", STATE_ON)])
    assert_entity_state(hass, "sensor.all_self_usage_power", "20.00")

    await set_states(hass, [("switch.test1", STATE_UNAVAILABLE)])
    assert_entity_state(hass, "sensor.all_self_usage_power", STATE_UNKNOWN)


async def test_no_group_created_when_both_switches_disabled(hass: HomeAssistant) -> None:
    """With both switches off no group sensors are created at all."""
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "switch.test1",
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
        {
            CONF_CREATE_STANDBY_GROUP: False,
            CONF_CREATE_ACTIVE_GROUP: False,
        },
    )

    assert hass.states.get("sensor.all_standby_power") is None
    assert hass.states.get("sensor.all_self_usage_power") is None


async def test_standby_power_on_option(hass: HomeAssistant) -> None:
    """A manually configured sensor can declare the power it draws while it is switched on."""
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test1",
            CONF_STANDBY_POWER: 0.5,
            CONF_STANDBY_POWER_ON: 0.5,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 10},
        },
    )

    await set_states(hass, [("input_boolean.test1", STATE_ON)])
    assert_entity_state(hass, "sensor.test1_power", "10.50")
    assert_entity_state(hass, "sensor.all_standby_power", "0.50")

    await set_states(hass, [("input_boolean.test1", STATE_OFF)])
    assert_entity_state(hass, "sensor.test1_power", "0.50")
    assert_entity_state(hass, "sensor.all_standby_power", "0.50")


async def test_standby_energy_sensor_keeps_group_name(hass: HomeAssistant) -> None:
    """A global energy naming pattern must not rename the standby group energy sensor."""
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test1",
            CONF_STANDBY_POWER: 0.2,
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 20},
        },
        {
            CONF_ENERGY_SENSOR_NAMING: "{} my energy",
            CONF_ENERGY_SENSOR_FRIENDLY_NAMING: "{} my energy",
        },
    )

    assert hass.states.get("sensor.all_standby_energy")
    assert hass.states.get("sensor.all_standby_energy").attributes["friendly_name"] == "All standby energy"
