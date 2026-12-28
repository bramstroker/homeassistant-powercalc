"""Test the actions available to Home Assistant automations."""

from homeassistant.const import ATTR_DOMAIN, ATTR_SERVICE, EVENT_SERVICE_REGISTERED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.helpers.translation import async_get_translations

from custom_components.powercalc.const import (
    CONF_CREATE_STANDBY_GROUP,
    DOMAIN,
    SERVICE_ACTIVATE_PLAYBOOK,
    SERVICE_CALIBRATE_COST,
    SERVICE_CALIBRATE_ENERGY,
    SERVICE_CALIBRATE_UTILITY_METER,
    SERVICE_CHANGE_GUI_CONFIGURATION,
    SERVICE_DEBUG_GROUP,
    SERVICE_GET_ACTIVE_PLAYBOOK,
    SERVICE_GET_GROUP_ENTITIES,
    SERVICE_INCREASE_DAILY_ENERGY,
    SERVICE_RELOAD,
    SERVICE_RESET_COST,
    SERVICE_RESET_ENERGY,
    SERVICE_STOP_PLAYBOOK,
    SERVICE_SWITCH_SUB_PROFILE,
    SERVICE_UPDATE_LIBRARY,
)
from custom_components.powercalc.services import async_setup_services
from tests.common import create_mock_config_entry, get_simple_fixed_config, run_powercalc_setup


async def test_actions_registered_once_without_sensors(hass: HomeAssistant) -> None:
    """Actions must be available before the first sensor and after the last one unloads."""
    registered: list[str] = []

    @callback
    def track_registration(event: Event) -> None:
        if event.data[ATTR_DOMAIN] == DOMAIN:
            registered.append(event.data[ATTR_SERVICE])

    hass.bus.async_listen(EVENT_SERVICE_REGISTERED, track_registration)
    await run_powercalc_setup(hass, domain_config={CONF_CREATE_STANDBY_GROUP: False})
    expected = {
        SERVICE_ACTIVATE_PLAYBOOK,
        SERVICE_CALIBRATE_COST,
        SERVICE_CALIBRATE_ENERGY,
        SERVICE_CALIBRATE_UTILITY_METER,
        SERVICE_CHANGE_GUI_CONFIGURATION,
        SERVICE_DEBUG_GROUP,
        SERVICE_GET_ACTIVE_PLAYBOOK,
        SERVICE_GET_GROUP_ENTITIES,
        SERVICE_INCREASE_DAILY_ENERGY,
        SERVICE_RELOAD,
        SERVICE_RESET_COST,
        SERVICE_RESET_ENERGY,
        SERVICE_STOP_PLAYBOOK,
        SERVICE_SWITCH_SUB_PROFILE,
        SERVICE_UPDATE_LIBRARY,
    }
    assert hass.services.async_services()[DOMAIN].keys() == expected

    entry = await create_mock_config_entry(hass, get_simple_fixed_config("switch.desk"))
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert sorted(registered) == sorted(expected)
    assert hass.services.async_services()[DOMAIN].keys() == expected


async def test_get_active_playbook_action_description(hass: HomeAssistant) -> None:
    async_setup_services(hass)
    descriptions = (await async_get_all_descriptions(hass))[DOMAIN]
    playbook = descriptions[SERVICE_GET_ACTIVE_PLAYBOOK]
    assert playbook["target"] == descriptions[SERVICE_ACTIVATE_PLAYBOOK]["target"]
    assert playbook["response"] == {"optional": False}


async def test_action_and_field_translations(hass: HomeAssistant) -> None:
    async_setup_services(hass)
    descriptions = (await async_get_all_descriptions(hass))[DOMAIN]
    translations = await async_get_translations(hass, "en", "services", {DOMAIN})

    for action, description in descriptions.items():
        key = f"component.{DOMAIN}.services.{action}"
        assert translations[f"{key}.name"]
        assert translations[f"{key}.description"]
        for field in description["fields"]:
            assert translations[f"{key}.fields.{field}.name"]
            assert translations[f"{key}.fields.{field}.description"]
