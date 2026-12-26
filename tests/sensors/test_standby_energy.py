from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_ENTITIES,
    STATE_OFF,
    STATE_ON,
    UnitOfEnergy,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import ConfigType
import pytest

from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    ATTR_SOURCE_ENTITY,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_GROUP,
    CONF_CREATE_STANDBY_ENERGY_SENSOR,
    CONF_ENERGY_UPDATE_INTERVAL,
    CONF_STANDBY_ENERGY_SENSOR_NAMING,
)
from tests.common import assert_entity_state, get_simple_fixed_config, run_powercalc_setup, set_states
from tests.ha_test import async_fire_time_changed


@pytest.fixture
async def standby_config(hass: HomeAssistant) -> ConfigType:
    await set_states(hass, [("input_boolean.test", STATE_OFF)])
    return {
        **get_simple_fixed_config("input_boolean.test", power=50, standby_power=0.5),
        CONF_CREATE_STANDBY_ENERGY_SENSOR: True,
    }


async def test_standby_energy_sensor_tracks_only_standby_consumption(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    standby_config: ConfigType,
) -> None:
    await run_powercalc_setup(
        hass,
        {
            **standby_config,
            CONF_CREATE_ENERGY_SENSOR: False,
        },
    )

    standby_energy = hass.states.get("sensor.test_standby_energy")
    assert standby_energy
    assert standby_energy.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENERGY
    assert standby_energy.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfEnergy.KILO_WATT_HOUR
    assert standby_energy.attributes["source"] == "sensor.test_power"
    assert standby_energy.attributes[ATTR_SOURCE_ENTITY] == "input_boolean.test"
    assert not hass.states.get("sensor.test_energy")

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [("input_boolean.test", STATE_ON)], block_count=2)
    assert_entity_state(hass, "sensor.test_standby_energy", "0.0005")

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [("input_boolean.test", STATE_OFF)], block_count=2)
    assert_entity_state(hass, "sensor.test_standby_energy", "0.0005")

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [("input_boolean.test", STATE_ON)], block_count=2)
    assert_entity_state(hass, "sensor.test_standby_energy", "0.0010")


async def test_standby_energy_sensor_updates_at_interval_without_source_state_change(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    standby_config: ConfigType,
) -> None:
    await run_powercalc_setup(
        hass,
        {
            **standby_config,
            CONF_CREATE_ENERGY_SENSOR: False,
        },
        {CONF_ENERGY_UPDATE_INTERVAL: 20},
    )

    freezer.tick(timedelta(hours=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert_entity_state(hass, "sensor.test_standby_energy", "0.0005")


async def test_standby_energy_sensor_custom_naming(hass: HomeAssistant, standby_config: ConfigType) -> None:
    await run_powercalc_setup(
        hass,
        {
            **standby_config,
            CONF_STANDBY_ENERGY_SENSOR_NAMING: "{} idle consumption",
        },
    )

    assert hass.states.get("sensor.test_idle_consumption")


async def test_standby_energy_sensor_is_excluded_from_energy_group(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    standby_config: ConfigType,
) -> None:
    await run_powercalc_setup(
        hass,
        {
            CONF_CREATE_GROUP: "Test group",
            CONF_ENTITIES: [standby_config],
        },
    )

    freezer.tick(timedelta(hours=1))
    await set_states(hass, [("input_boolean.test", STATE_ON)], block_count=3)

    group_energy = hass.states.get("sensor.test_group_energy")
    assert group_energy
    assert group_energy.attributes[ATTR_ENTITIES] == {"sensor.test_energy"}
