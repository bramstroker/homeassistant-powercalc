"""Opt-in reporting of possible profile gaps."""

from unittest.mock import patch

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryDisabler, DeviceEntryType
from homeassistant.helpers.entity_registry import RegistryEntryDisabler
import pytest

from custom_components.powercalc.analytics.analytics import ENDPOINT_ANALYTICS, Analytics
from custom_components.powercalc.analytics.missing_profiles import collect_missing_profiles
from custom_components.powercalc.const import CONF_DISABLE_LIBRARY_DOWNLOAD, CONF_ENABLE_ANALYTICS
from custom_components.powercalc.power_profile.error import ProfileDownloadError
from custom_components.powercalc.power_profile.library import ProfileLibrary
from tests.common import mock_device_with_entities, mock_devices, mock_entities_in_registry, run_powercalc_setup
from tests.ha_test import AiohttpClientMocker


async def test_report_counts_physical_devices(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    await run_powercalc_setup(hass, domain_config={CONF_ENABLE_ANALYTICS: True})
    mock_devices(
        hass,
        {
            "one": {"manufacturer": " Acme ", "model": "Dimmable light", "model_id": "LP-1", "name": "Private"},
            "two": {"manufacturer": "ACME", "model": "lp-1"},
            "known": {"manufacturer": "signify", "model": "My lamp", "model_id": "LCT010"},
            "wled": {"manufacturer": "WLED", "model": "FOSS"},
            "unknown": {"manufacturer": "ACME"},
            "service": {"manufacturer": "ACME", "model": "service", "entry_type": DeviceEntryType.SERVICE},
            "disabled": {"manufacturer": "ACME", "model": "disabled", "disabled_by": DeviceEntryDisabler.USER},
            "battery": {"manufacturer": "ACME", "model": "Remote"},
        },
    )
    mock_entities_in_registry(
        hass,
        {
            **{
                f"light.{key}": {"device_id": key}
                for key in ["one", "two", "known", "wled", "unknown", "service", "disabled", "battery"]
            },
            "switch.channel": {"device_id": "one"},
            "switch.orphan": None,
            "sensor.charge": {
                "device_id": "battery",
                "original_device_class": "battery",
                "entity_category": EntityCategory.DIAGNOSTIC,
            },
        },
    )
    aioclient_mock.post(ENDPOINT_ANALYTICS, json={}, status=204)
    await Analytics(hass).send_analytics()
    assert aioclient_mock.mock_calls[0][2]["counts"]["by_missing_model"] == {"acme:lp-1": 2}


async def test_linked_device_with_profile_suppresses_missing_model(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass)
    mock_devices(
        hass,
        {
            "one": {"manufacturer": "acme", "model": "lamp"},
            "two": {"manufacturer": "acme", "model": "lamp"},
            "three": {"manufacturer": "signify", "model": "LCT010"},
        },
    )
    mock_entities_in_registry(hass, {f"light.{key}": {"device_id": key} for key in ["one", "two", "three"]})
    links = {"one": {"one", "two"}, "two": {"one", "two", "three"}, "three": {"two", "three"}}
    with patch(
        "custom_components.powercalc.analytics.missing_profiles.get_related_device_ids",
        side_effect=lambda _, key: links[key],
    ):
        assert await collect_missing_profiles(hass) == {}


async def test_skip_ineligible_entities(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass)
    mock_devices(hass, {"one": {"manufacturer": "acme", "model": "strip"}})
    mock_entities_in_registry(
        hass,
        {
            "sensor.power": {"device_id": "one"},
            "switch.led": {"device_id": "one", "entity_category": EntityCategory.CONFIG},
            "switch.disabled": {"device_id": "one", "disabled_by": RegistryEntryDisabler.USER},
            "light.esp": {"device_id": "one", "platform": "esphome"},
            "light.segment": {"device_id": "one", "platform": "mqtt"},
            "media_player.remote": {"device_id": "one", "platform": "music_assistant"},
        },
    )
    assert await collect_missing_profiles(hass) == {}


@pytest.mark.parametrize(
    "model", ["Unknown", "a" * 65, "10.0.0.1", "ab-cd-ef-12-34-56", "abcdef123456", "test@example.com", "SN-XYZ"]
)
async def test_skip_identifiers(hass: HomeAssistant, model: str) -> None:
    await run_powercalc_setup(hass)
    mock_devices(hass, {"one": {"manufacturer": "acme", "model": model, "serial_number": "SN-XYZ"}})
    mock_entities_in_registry(hass, {"light.one": {"device_id": "one"}})
    assert await collect_missing_profiles(hass) == {}


async def test_cap_prioritizes_common_models(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass)
    devices = {str(i): {"manufacturer": "Acme", "model": f"model-{min(i, 50):02d}"} for i in range(52)}
    mock_devices(hass, devices)
    mock_entities_in_registry(hass, {f"light.test_{key}": {"device_id": key} for key in devices})
    counts = await collect_missing_profiles(hass)
    assert len(counts) == 50
    assert counts["acme:model-50"] == 2
    assert "acme:model-49" not in counts


async def test_skip_unavailable_library(hass: HomeAssistant) -> None:
    with patch.object(ProfileLibrary, "factory", side_effect=ProfileDownloadError):
        assert await collect_missing_profiles(hass) == {}


async def test_skip_disabled_downloads(hass: HomeAssistant) -> None:
    await run_powercalc_setup(hass, domain_config={CONF_ENABLE_ANALYTICS: True, CONF_DISABLE_LIBRARY_DOWNLOAD: True})
    mock_device_with_entities(hass, "light.one", "acme", "test")
    payload = await Analytics(hass)._prepare_payload()  # noqa: SLF001
    assert "by_missing_model" not in payload["counts"]
