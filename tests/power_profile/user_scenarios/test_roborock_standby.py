from pathlib import Path
from unittest.mock import Mock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.vacuum import VacuumActivity
from homeassistant.const import CONF_ENTITY_ID
from homeassistant.core import HomeAssistant
import pytest

from custom_components.powercalc.const import CONF_MANUFACTURER, CONF_MODEL
from tests.common import (
    assert_entity_state,
    async_advance_time,
    mock_devices,
    mock_entities_in_registry,
    run_powercalc_setup,
    set_states,
)


@pytest.mark.parametrize(
    "model,away,full",
    [
        ("S6V52-00", "0.10", "2.53"),
        ("Q100TSC", "0.55", "2.80"),
        ("QSP51-01/high_temperature", "0.30", "2.00"),
        ("QSP51-01/room_temperature", "0.30", "2.00"),
        ("S10R51-01/hot", "0.30", "3.50"),
        ("S10R51-01/warm", "0.30", "3.50"),
        ("S10R51-01/room_temperature", "0.30", "3.50"),
        ("RRE0VPC", "0.42", "3.20"),
    ],
)
async def test_robot_away_and_docked(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, tmp_path: Path, model: str, away: str, full: str
) -> None:
    """The charging curve can include trickle charging even at 100% battery."""
    # An unmerged profile can still have the same index hash as the cached version.
    hass.config.config_dir = str(tmp_path)
    mock_devices(hass, {"robot": {"manufacturer": "Roborock", "model": model.split("/")[0]}})
    entities = {
        "vacuum.robot": {},
        "sensor.robot_battery": {"device_class": "battery"},
        "sensor.robot_status": {"translation_key": "status"},
        "switch.emptying": {"translation_key": "dust_emptying"},
        "switch.washing": {"translation_key": "mop_washing"},
        "switch.drying": {"translation_key": "mop_drying"},
    }
    mock_entities_in_registry(
        hass,
        {
            entity_id: {"device_id": "robot", "platform": "roborock", **attributes}
            for entity_id, attributes in entities.items()
        },
    )
    await set_states(
        hass,
        [
            ("vacuum.robot", VacuumActivity.CLEANING),
            ("sensor.robot_status", "cleaning"),
            ("sensor.robot_battery", "50"),
            ("switch.emptying", "off"),
            ("switch.washing", "off"),
            ("switch.drying", "off"),
        ],
    )
    # The development manifest version predates these profiles' minimum versions.
    with patch(
        "custom_components.powercalc.power_profile.loader.remote.async_get_integration",
        return_value=Mock(version="1.27.1"),
    ):
        await run_powercalc_setup(
            hass, {CONF_ENTITY_ID: "vacuum.robot", CONF_MANUFACTURER: "roborock", CONF_MODEL: model}
        )
    assert_entity_state(hass, "sensor.robot_power", away)

    await set_states(hass, [("vacuum.robot", VacuumActivity.DOCKED), ("sensor.robot_status", "charging")])
    if model == "S6V52-00":
        assert_entity_state(hass, "sensor.robot_power", "19.45")
    freezer.tick(60)
    await set_states(hass, [("sensor.robot_battery", "100")])
    # The Saros charging rate uses a ten-minute lookback after the last increase.
    freezer.tick(601)
    await async_advance_time(hass, 0)
    assert_entity_state(hass, "sensor.robot_power", full)

    await set_states(hass, [("vacuum.robot", VacuumActivity.CLEANING), ("sensor.robot_status", "segment_cleaning")])
    assert_entity_state(hass, "sensor.robot_power", away)
