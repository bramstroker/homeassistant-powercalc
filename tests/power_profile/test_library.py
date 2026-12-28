import logging
import os.path
from pathlib import Path
from unittest.mock import AsyncMock, patch

from homeassistant.const import CONF_ENTITY_ID, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_registry import RegistryEntryDisabler
import pytest

from custom_components.powercalc import CONF_DISABLE_LIBRARY_DOWNLOAD
from custom_components.powercalc.common import SourceEntity, create_source_entity
from custom_components.powercalc.power_profile.error import LibraryError, LibraryLoadingError
from custom_components.powercalc.power_profile.library import ModelInfo, ProfileLibrary
from custom_components.powercalc.power_profile.loader.composite import CompositeLoader
from custom_components.powercalc.power_profile.loader.local import LocalLoader
from custom_components.powercalc.power_profile.loader.remote import RemoteLoader
from tests.common import (
    assert_entity_state,
    build_device_entry,
    get_test_profile_dir,
    mock_device_with_entities,
    mock_devices,
    mock_entities_in_registry,
    run_powercalc_setup,
    set_states,
)


async def test_manufacturer_listing(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    manufacturers = await library.get_manufacturer_listing()
    assert ("signify", "Signify") in manufacturers
    assert ("ikea", "IKEA") in manufacturers
    assert ("bladiebla", "foo") not in manufacturers


@pytest.mark.parametrize(
    "manufacturer,expected_models",
    [
        (
            "signify",
            [
                ("LCT010", "Hue White and Color Ambiance A19 E26 (Gen 3)"),
                ("LCA007", "Hue White and Color Ambiance A19 E26 1100lm"),
            ],
        ),
        ("Signify Netherlands B.V.", [("LCT010", "Hue White and Color Ambiance A19 E26 (Gen 3)")]),
    ],
)
async def test_model_listing(hass: HomeAssistant, manufacturer: str, expected_models: list[tuple[str, str]]) -> None:
    library = await ProfileLibrary.factory(hass)
    await library.get_model_listing(manufacturer)
    models = await library.get_model_listing(manufacturer)  # Trigger twice to test cache
    for model in expected_models:
        assert model in models


async def test_model_listing_sorted(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    models = await library.get_model_listing("signify")

    expected = [
        "915005561201",
        "9290030514",
        "LCA007",
        "LCT010",
        "LWA017",
    ]
    model_ids = [model[0] for model in models]
    indices = [model_ids.index(x) for x in expected]
    assert indices == sorted(indices)


@pytest.mark.parametrize(
    "model_info,expected_models",
    [
        (ModelInfo("signify", "LCT010"), ["LCT010"]),
        (ModelInfo("lidl", "HG06106A/HG06104A"), ["HG06104A", "HG06106A"]),
        (ModelInfo("Philips", "LTA009"), ["LTA009"]),
    ],
)
async def test_find_models(hass: HomeAssistant, model_info: ModelInfo, expected_models: set[str]) -> None:
    library = await ProfileLibrary.factory(hass)
    models = sorted(await library.find_models(model_info))
    assert [model.model for model in models] == expected_models


async def test_factory_prefers_cached_library(hass: HomeAssistant) -> None:
    """Startup must load the library from local storage, never blocking on the download API."""
    with patch(
        "custom_components.powercalc.power_profile.library.ProfileLibrary.initialize",
    ) as mock_initialize:
        await ProfileLibrary.factory(hass)

    mock_initialize.assert_called_once_with(prefer_cached=True)


async def test_find_model_migration(hass: HomeAssistant) -> None:
    mock_loader = LocalLoader(hass, "")
    mock_loader.find_manufacturers = AsyncMock(return_value={"eglo"})
    mock_loader.find_model_migration = AsyncMock(return_value="900053")

    library = ProfileLibrary(hass, loader=mock_loader)
    await library.initialize()

    migrated_model = await library.find_model_migration(ModelInfo("EGLO Leuchten", "33955"))
    assert migrated_model == ModelInfo("eglo", "900053")


async def test_get_sub_profile_listing(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    profile = await library.get_profile(ModelInfo("yeelight", "YLDL01YL"))
    sub_profiles = [profile[0] for profile in await profile.get_sub_profiles()]
    assert sub_profiles == [
        "ambilight",
        "downlight",
    ]


async def test_get_subprofile_listing_empty_list(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    profile = await library.get_profile(ModelInfo("signify", "LCT010"))
    sub_profiles = await profile.get_sub_profiles()
    assert sub_profiles == []


async def test_non_existing_manufacturer_returns_empty_model_list(
    hass: HomeAssistant,
) -> None:
    library = await ProfileLibrary.factory(hass)
    assert not await library.get_model_listing("foo")


@pytest.mark.parametrize(
    "model_info,expected_manufacturer,expected_model",
    [
        (ModelInfo("signify", "LCT010"), "signify", "LCT010"),
        (ModelInfo("signify", "LCA001"), "signify", "LCA001"),
        (ModelInfo("signify", "Hue go (LLC020)"), "signify", "LLC020"),
        (ModelInfo("signify", "Hue go", "LLC020"), "signify", "LLC020"),
        (ModelInfo("ikea", "TRADFRI bulb E14 WS opal 400lm"), "ikea", "LED1536G5"),
        (ModelInfo("signify", "Hue Play", "440400982841"), "signify", "LCT024"),
        (ModelInfo("wiz", "929003500001"), "wiz", "929003500001"),
        (ModelInfo("tuya", "TS011F"), "tuya", "TS011F"),
    ],
)
async def test_get_profile(
    hass: HomeAssistant,
    model_info: ModelInfo,
    expected_manufacturer: str,
    expected_model: str,
) -> None:
    library = await ProfileLibrary.factory(hass)
    profile = await library.get_profile(model_info)
    assert profile
    assert profile.manufacturer == expected_manufacturer
    assert profile.model == expected_model
    storage_path = RemoteLoader(hass).get_storage_path(expected_manufacturer, expected_model)
    assert Path(profile.get_model_directory()).is_relative_to(storage_path)


async def test_get_non_existing_profile_raises_exception(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    model_info = ModelInfo("foo", "bar")
    with pytest.raises(LibraryError):
        await library.get_profile(model_info)


async def test_hidden_directories_are_skipped_from_model_listing(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR)
    library = await ProfileLibrary.factory(hass)
    models = await library.get_model_listing("hidden-directories")
    assert len(models) == 1
    assert len(caplog.records) == 0


async def test_exception_is_raised_when_no_model_json_present(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    model_info = ModelInfo("foo", "bar")
    source_entity = create_source_entity("light.test", hass)
    profile_dir = get_test_profile_dir("no_model_json")
    with pytest.raises(LibraryLoadingError):
        await library.create_power_profile(model_info, source_entity, profile_dir)


async def test_create_power_profile_raises_library_error(hass: HomeAssistant) -> None:
    """When no loader is able to load the model, a LibraryError should be raised."""
    mock_loader = LocalLoader(hass, "")
    mock_loader.load_model = AsyncMock(return_value=None)
    mock_loader.find_manufacturers = AsyncMock(return_value="signify")
    mock_loader.find_model = AsyncMock(return_value=ModelInfo("signify", "LCT010"))
    library = ProfileLibrary(hass, loader=mock_loader)
    await library.initialize()
    model_info = ModelInfo("signify", "LCT010")
    with pytest.raises(LibraryError):
        await library.create_power_profile(model_info)


async def test_create_power_raise_library_error_when_model_not_found(hass: HomeAssistant) -> None:
    """When model is not found in library a LibraryError should be raised"""
    mock_loader = LocalLoader(hass, "")
    mock_loader.load_model = AsyncMock(return_value=None)
    mock_loader.find_manufacturers = AsyncMock(return_value="signify")
    mock_loader.find_model = AsyncMock(return_value=[])
    library = ProfileLibrary(hass, loader=mock_loader)
    await library.initialize()
    model_info = ModelInfo("signify", "LCT010")
    source_entity = create_source_entity("light.test", hass)
    with pytest.raises(LibraryError):
        await library.create_power_profile(model_info, source_entity)


async def test_create_power_raise_library_error_when_manufacturer_not_found(hass: HomeAssistant) -> None:
    """When model is not found in library a LibraryError should be raised"""
    mock_loader = LocalLoader(hass, "")
    mock_loader.load_model = AsyncMock(return_value=None)
    mock_loader.find_manufacturers = AsyncMock(return_value=None)
    library = ProfileLibrary(hass, loader=mock_loader)
    await library.initialize()
    model_info = ModelInfo("signify", "LCT010")
    source_entity = create_source_entity("light.test", hass)
    with pytest.raises(LibraryError):
        await library.create_power_profile(model_info, source_entity)


@pytest.mark.parametrize(
    "placeholder,expected_message",
    [
        (
            "entity_by_device_class:temperature",
            "Could not find related entity for device class temperature of entity switch.test",
        ),
        (
            "entity_by_translation_key:ups_power_nominal",
            "Could not find related entity for translation key ups_power_nominal of entity switch.test",
        ),
    ],
)
def test_compute_replacement_variables_raises_clear_error_when_related_entity_missing(
    hass: HomeAssistant,
    placeholder: str,
    expected_message: str,
) -> None:
    library = ProfileLibrary(hass, loader=LocalLoader(hass, ""))
    source_entity = SourceEntity(
        "test",
        "switch.test",
        "switch",
        device_entry=build_device_entry(config_entry_id="test", id="device_1"),
    )

    with pytest.raises(LibraryError, match=expected_message):
        library.compute_replacement_variables({placeholder}, {}, source_entity)


@pytest.mark.parametrize(
    "lookup",
    ["entity_by_device_class:battery", "entity_by_translation_key:battery", "entity_by_unique_id_suffix:_battery"],
)
@pytest.mark.parametrize("entity_status", ["enabled", "disabled", "missing"])
def test_optional_related_entity_replacements(hass: HomeAssistant, lookup: str, entity_status: str) -> None:
    mock_devices(hass, {"robot": {}})
    entities = {"vacuum.robot": {"device_id": "robot", "platform": "test"}}
    if entity_status != "missing":
        entities["sensor.robot_battery"] = {
            "device_id": "robot",
            "platform": "test",
            "unique_id": "robot_battery",
            "device_class": "battery",
            "translation_key": "battery",
            "disabled_by": RegistryEntryDisabler.USER if entity_status == "disabled" else None,
        }
    mock_entities_in_registry(hass, entities)
    source = create_source_entity("vacuum.robot", hass)
    library = ProfileLibrary(hass, loader=LocalLoader(hass, ""))
    placeholder = f"optional:{lookup}"

    replacements = library.compute_replacement_variables({placeholder}, {}, source)

    assert replacements[placeholder] == ("sensor.robot_battery" if entity_status == "enabled" else "")
    if entity_status != "enabled":
        with pytest.raises(LibraryError, match="Could not find related entity"):
            library.compute_replacement_variables({placeholder, lookup}, {}, source)


async def test_download_feature_can_be_disabled(hass: HomeAssistant) -> None:
    await run_powercalc_setup(
        hass,
        {},
        {
            CONF_DISABLE_LIBRARY_DOWNLOAD: True,
        },
    )

    library = await ProfileLibrary.factory(hass)
    composite_loader: CompositeLoader = library.get_loader()
    has_remote_loader = any(isinstance(loader, RemoteLoader) for loader in composite_loader.loaders)
    assert not has_remote_loader


async def test_linked_profile_loading(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)
    profile = await library.get_profile(ModelInfo("signify", "LCA007"))
    assert profile.linked_profile == "signify/LCA006"

    storage_path = RemoteLoader(hass).get_storage_path("signify", "LCA006")
    assert Path(profile.get_model_directory()).is_relative_to(storage_path)

    assert await hass.async_add_executor_job(
        os.path.exists,
        os.path.join(profile.get_model_directory(), "color_temp.csv.gz"),
    )


async def test_linked_profile_loading_failed(hass: HomeAssistant) -> None:
    library = await ProfileLibrary.factory(hass)

    remote_loader_class = "custom_components.powercalc.power_profile.loader.remote.RemoteLoader"
    with patch(f"{remote_loader_class}.load_model") as mock_load_model:

        def async_load_model_patch(manufacturer: str, __: str) -> tuple[dict, str] | None:
            if manufacturer == "foo":
                return None

            return {
                "manufacturer": "signify",
                "model": "LCA001",
                "linked_profile": "foo/bar",
            }, ""

        mock_load_model.side_effect = async_load_model_patch

        model_info = ModelInfo("signify", "LCA001")
        with pytest.raises(LibraryError):
            await library.get_profile(model_info)


async def test_autodiscover_model_with_default_sub_profile(
    hass: HomeAssistant,
    compatible_powercalc_version: None,
) -> None:
    """Test autodiscover model with default sub profile."""
    mock_device_with_entities(
        hass,
        "switch.test",
        "shelly",
        "Shelly Plus 1PM",
    )

    await set_states(hass, [("switch.test", STATE_ON)])
    await run_powercalc_setup(hass, {CONF_ENTITY_ID: "switch.test"})

    assert_entity_state(hass, "sensor.test_device_power", "1.00")


async def test_linked_profile_fixed(
    hass: HomeAssistant,
) -> None:
    """
    See https://github.com/bramstroker/homeassistant-powercalc/pull/3406
    """
    mock_device_with_entities(
        hass,
        "switch.test",
        "test",
        "linked_profile_fixed",
        platform="shelly",
    )

    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "switch.test",
        },
    )

    await set_states(hass, [("switch.test", STATE_ON)])
    assert_entity_state(hass, "sensor.test_device_power", "1.01")
