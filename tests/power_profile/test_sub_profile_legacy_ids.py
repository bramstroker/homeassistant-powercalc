"""Renamed sub profiles: `legacy_ids` in a sub profile's model.json keep old selections working."""

from unittest.mock import AsyncMock, patch

from homeassistant.components.repairs import RepairsFlowManager
from homeassistant.const import CONF_ENTITY_ID, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest

from custom_components.powercalc import CONF_SENSOR_TYPE, DOMAIN, SensorType
from custom_components.powercalc.const import CONF_MANUFACTURER, CONF_MODEL
from custom_components.powercalc.errors import SubProfileNotFoundError
from custom_components.powercalc.power_profile.library import ModelInfo, ProfileLibrary
from tests.common import assert_entity_state, create_mock_config_entry, run_powercalc_setup, set_states

# The test profile `sub_profile_legacy` has two sub profiles, `+wlan` (ECO off) and `+wlan_+eco`
# (ECO on). Their legacy_ids list the names an older version of the profile used.
MODEL = "sub_profile_legacy"


async def test_select_sub_profile_follows_legacy_ids(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    profile = await library.get_profile(ModelInfo("test", f"{MODEL}/+wlan_+bt_+led"))

    assert profile.sub_profile == "+wlan"
    assert profile.name == "ECO off"
    assert profile.standby_power == 0.72


async def test_select_sub_profile_keeps_main_legacy_ids(hass: HomeAssistant) -> None:
    """A sub profile's legacy_ids name old sub profiles, so they must not replace the model's own."""
    library = await ProfileLibrary.factory(hass)
    profile = await library.get_profile(ModelInfo("test", f"{MODEL}/+wlan_+eco_+bt"))

    assert profile.sub_profile == "+wlan_+eco"
    assert "legacy_ids" not in profile.json_data


async def test_unknown_sub_profile_raises(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    with pytest.raises(SubProfileNotFoundError):
        await library.get_profile(ModelInfo("test", f"{MODEL}/+wlan_+ap"))


@pytest.mark.parametrize(
    "stored_sub_profile,expected_sub_profile,power_off,power_on",
    [
        pytest.param("+wlan_+bt_+led", "+wlan", "0.72", "0.98", id="led_variant"),
        pytest.param("+wlan_+eco_+bt", "+wlan_+eco", "0.24", "0.51", id="eco_variant"),
        pytest.param("+wlan_+eco", "+wlan_+eco", "0.24", "0.51", id="current_name"),
    ],
)
async def test_config_entry_is_rewritten_to_current_sub_profile(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
    stored_sub_profile: str,
    expected_sub_profile: str,
    power_off: str,
    power_on: str,
) -> None:
    await set_states(hass, [("switch.test", STATE_OFF)])
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.test",
            CONF_MANUFACTURER: "test",
            CONF_MODEL: f"{MODEL}/{stored_sub_profile}",
        },
    )

    assert entry.data[CONF_MODEL] == f"{MODEL}/{expected_sub_profile}"
    assert_entity_state(hass, "sensor.test_device_power", power_off)
    await set_states(hass, [("switch.test", STATE_ON)])
    assert_entity_state(hass, "sensor.test_device_power", power_on)
    assert not issue_registry.async_get_issue(DOMAIN, f"sub_profile_{entry.entry_id}")


async def test_unknown_sub_profile_keeps_sensor_and_offers_repair(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A stored sub profile no sub profile claims falls back to the main profile and raises the repair."""
    await set_states(hass, [("switch.test", STATE_OFF)])
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.test",
            CONF_MANUFACTURER: "test",
            CONF_MODEL: f"{MODEL}/+wlan_+ap",
        },
    )

    # Main profile values until the user chooses
    assert entry.data[CONF_MODEL] == f"{MODEL}/+wlan_+ap"
    assert_entity_state(hass, "sensor.test_device_power", "0.72")

    issue = issue_registry.async_get_issue(DOMAIN, f"sub_profile_{entry.entry_id}")
    assert issue

    assert await async_setup_component(hass, "repairs", {})
    flow_manager = RepairsFlowManager(hass)
    result = await flow_manager.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    assert result["type"] == "form"
    assert result["step_id"] == "sub_profile"

    result = await flow_manager.async_configure(result["flow_id"], user_input={"sub_profile": "+wlan_+eco"})
    assert result["type"] == "create_entry"
    assert entry.data[CONF_MODEL] == f"{MODEL}/+wlan_+eco"

    await hass.async_block_till_done()
    assert_entity_state(hass, "sensor.test_device_power", "0.24")
    assert not issue_registry.async_get_issue(DOMAIN, f"sub_profile_{entry.entry_id}")


async def test_sub_profile_error_without_stored_sub_profile_is_not_hidden(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without a stored sub profile there is nothing to fall back from, so the sensor is skipped as before."""
    with patch(
        "custom_components.powercalc.sensors.power.get_power_profile",
        AsyncMock(side_effect=SubProfileNotFoundError("Sub profile not found")),
    ):
        await run_powercalc_setup(
            hass,
            {CONF_ENTITY_ID: "switch.test", CONF_MANUFACTURER: "test", CONF_MODEL: MODEL},
        )

    assert not [
        entity_id for entity_id in hass.states.async_entity_ids("sensor") if entity_id.startswith("sensor.test")
    ]
    assert "Sub profile not found" in caplog.text


async def test_unknown_sub_profile_with_default_still_offers_repair(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A profile with a `sub_profile_select.default` falls back to that default, but the stored choice is still gone."""
    await set_states(hass, [("switch.test", STATE_OFF)])
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.test",
            CONF_MANUFACTURER: "test",
            CONF_MODEL: "sub_profile_default/removed",
        },
    )

    # The default sub profile `a` keeps the sensor working until the user chooses
    assert_entity_state(hass, "sensor.test_power", "0.50")
    assert issue_registry.async_get_issue(DOMAIN, f"sub_profile_{entry.entry_id}")


async def test_known_sub_profile_with_default_needs_no_repair(
    hass: HomeAssistant,
    issue_registry: ir.IssueRegistry,
) -> None:
    await set_states(hass, [("switch.test", STATE_OFF)])
    entry = await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.test",
            CONF_MANUFACTURER: "test",
            CONF_MODEL: "sub_profile_default/b",
        },
    )

    assert_entity_state(hass, "sensor.test_power", "0.80")
    assert not issue_registry.async_get_issue(DOMAIN, f"sub_profile_{entry.entry_id}")
