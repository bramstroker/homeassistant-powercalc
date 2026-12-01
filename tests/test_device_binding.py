import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY, SOURCE_USER
from homeassistant.const import CONF_DEVICE, CONF_ENTITY_ID, CONF_NAME, CONF_SENSOR_TYPE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryDisabler, DeviceRegistry
import homeassistant.helpers.entity_registry as er
import pytest

from custom_components.powercalc import device_binding
from custom_components.powercalc.common import SourceEntity, create_source_entity, get_main_device_entry
from custom_components.powercalc.const import (
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_SENSOR_ID,
    CONF_FIXED,
    CONF_MANUFACTURER,
    CONF_MODEL,
    CONF_POWER,
    CONF_POWER_SENSOR_ID,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    DUMMY_ENTITY_ID,
    SensorType,
)
from custom_components.powercalc.device_binding import (
    get_config_entry_ids,
    get_first_device_for_config_entry,
    get_non_composite_devices,
    get_profile_related_devices,
    get_related_device_ids,
    is_composite_device_id,
    resolve_device_discovery_source,
    resolve_source_device,
)
from tests.common import (
    create_mock_config_entry,
    mock_device,
    mock_device_with_entities,
    mock_devices,
    mock_entities_in_registry,
    requires_child_devices,
    run_powercalc_setup,
)
from tests.ha_test import (
    MockConfigEntry,
    mock_device_registry,
)


def test_regular_device_is_not_composite(
    hass: HomeAssistant,
) -> None:
    """A regular device ID is not treated as a legacy composite device."""
    device_entry = mock_device(hass, "regular-device", manufacturer=None, model=None)

    assert not is_composite_device_id(hass, device_entry.id)


def test_device_is_not_composite_when_detection_is_unavailable(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device is not composite on HA versions without the detection API."""
    device_entry = mock_device(hass, "regular-device", manufacturer=None, model=None)
    monkeypatch.setattr(device_binding, "_HAS_CHILD_DEVICES", False)
    monkeypatch.setattr(DeviceRegistry, "async_is_composite_device_id", None, raising=False)

    assert not is_composite_device_id(hass, device_entry.id)


def test_get_non_composite_devices_enumerates_registered_devices(hass: HomeAssistant) -> None:
    device_entry = mock_device(hass, "regular-device", manufacturer=None, model=None)

    assert get_non_composite_devices(hass) == [device_entry]


def test_get_related_device_ids_for_unknown_device(hass: HomeAssistant) -> None:
    mock_device_registry(hass)

    assert get_related_device_ids(hass, "missing-device") == {"missing-device"}


def _fake_device(
    device_id: str,
    *,
    parent_device_id: str | None = None,
    via_device_id: str | None = None,
    identifiers: set[tuple[str, str]] | None = None,
    config_entry_id: str = "entry",
) -> SimpleNamespace:
    """Build a device registry fake that stays valid on every supported Home Assistant core."""
    return SimpleNamespace(
        id=device_id,
        parent_device_id=parent_device_id,
        via_device_id=via_device_id,
        identifiers=identifiers or set(),
        config_entry_id=config_entry_id,
        config_entries={config_entry_id},
        primary_config_entry=config_entry_id,
    )


def test_get_child_device_ids_follows_parent_device_id(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A structural child is linked with parent_device_id, at any depth."""
    parent = _fake_device("parent")
    child = _fake_device("child", parent_device_id="parent")
    grandchild = _fake_device("grandchild", parent_device_id="child")
    unrelated = _fake_device("unrelated")
    monkeypatch.setattr(
        device_binding,
        "get_non_composite_devices",
        lambda _hass: [parent, child, grandchild, unrelated],
    )

    assert device_binding.get_child_device_ids(hass, "parent") == {"child", "grandchild"}


def test_get_child_device_ids_follows_shelly_channels(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cores without parent_device_id link Shelly channels through via_device_id."""
    parent = _fake_device("parent", identifiers={("shelly", "48F6EECD97B4")})
    channel = _fake_device(
        "channel",
        via_device_id="parent",
        identifiers={("shelly", "48F6EECD97B4-switch:0")},
    )
    monkeypatch.setattr(device_binding, "get_non_composite_devices", lambda _hass: [parent, channel])

    assert device_binding.get_child_device_ids(hass, "parent") == {"channel"}


def test_get_child_device_ids_walks_each_child_once(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A child linked through both parent_device_id and via_device_id is only walked once."""
    parent = _fake_device("parent", identifiers={("shelly", "48F6EECD97B4")})
    child = _fake_device(
        "child",
        parent_device_id="parent",
        via_device_id="parent",
        identifiers={("shelly", "48F6EECD97B4-switch:0")},
    )
    monkeypatch.setattr(device_binding, "get_non_composite_devices", lambda _hass: [parent, child])

    assert device_binding.get_child_device_ids(hass, "parent") == {"child"}


def test_get_child_device_ids_requires_same_config_entry(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Shelly channel identifier alone is not enough; the child must belong to the parent's entry."""
    parent = _fake_device("parent", identifiers={("shelly", "48F6EECD97B4")}, config_entry_id="entry-a")
    channel = _fake_device(
        "channel",
        via_device_id="parent",
        identifiers={("shelly", "48F6EECD97B4-switch:0")},
        config_entry_id="entry-b",
    )
    monkeypatch.setattr(device_binding, "get_non_composite_devices", lambda _hass: [parent, channel])

    assert device_binding.get_child_device_ids(hass, "parent") == set()


def test_get_child_device_ids_ignores_devices_behind_a_hub(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """via_device_id also links separate devices behind a hub, which must not count as children."""
    hub = _fake_device("hub", identifiers={("zwave_js", "hub")})
    node = _fake_device("node", via_device_id="hub", identifiers={("zwave_js", "node5")})
    monkeypatch.setattr(device_binding, "get_non_composite_devices", lambda _hass: [hub, node])

    assert device_binding.get_child_device_ids(hass, "hub") == set()


@pytest.mark.parametrize(
    "source,source_device_id,valid_config_entry,expected_device_id",
    [
        (SOURCE_INTEGRATION_DISCOVERY, "source", True, "source"),
        (SOURCE_INTEGRATION_DISCOVERY, None, True, "scanner"),
        (SOURCE_INTEGRATION_DISCOVERY, "missing", True, "scanner"),
        (SOURCE_INTEGRATION_DISCOVERY, "source", False, "scanner"),
        (SOURCE_USER, "source", True, "scanner"),
    ],
)
def test_bluetooth_discovery_requires_explicit_source_ownership(
    hass: HomeAssistant,
    source: str,
    source_device_id: str | None,
    valid_config_entry: bool,
    expected_device_id: str,
) -> None:
    source_entry = MockConfigEntry(domain="esphome")
    source_entry.add_to_hass(hass)
    bluetooth_entry = MockConfigEntry(
        domain="bluetooth",
        source=source,
        data={
            "source_device_id": source_device_id,
            "source_config_entry_id": source_entry.entry_id if valid_config_entry else "wrong-entry",
        },
    )
    bluetooth_entry.add_to_hass(hass)
    devices = mock_devices(
        hass,
        {
            "source": {"config_entry_id": source_entry.entry_id},
            "scanner": {"config_entry_id": bluetooth_entry.entry_id, "via_device_id": "source"},
        },
    )

    assert resolve_device_discovery_source(hass, devices["scanner"]) == devices[expected_device_id]


@pytest.mark.parametrize("missing_parent", [False, True])
@requires_child_devices
def test_bluetooth_scanner_source_can_be_a_structural_child(
    hass: HomeAssistant,
    device_registry: DeviceRegistry,
    missing_parent: bool,
) -> None:
    source_entry = MockConfigEntry(domain="esphome")
    source_entry.add_to_hass(hass)
    parent = device_registry.async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={("esphome", "parent")},
    )
    child = device_registry.async_get_or_create_child(
        config_entry_id=source_entry.entry_id,
        parent_device_id=parent.id,
        identifiers={("esphome", "scanner")},
    )
    bluetooth_entry = MockConfigEntry(
        domain="bluetooth",
        source=SOURCE_INTEGRATION_DISCOVERY,
        data={"source_device_id": child.id, "source_config_entry_id": source_entry.entry_id},
    )
    bluetooth_entry.add_to_hass(hass)
    scanner = device_registry.async_get_or_create(
        config_entry_id=bluetooth_entry.entry_id,
        connections={("bluetooth", "aa:bb:cc:dd:ee:ff")},
    )
    if missing_parent:
        # Simulate a stale source reference while its parent is no longer in the registry.
        device_registry.async_remove_device(parent.id)

    expected_device = scanner if missing_parent else parent
    assert resolve_device_discovery_source(hass, scanner) == expected_device


@requires_child_devices
def test_child_entry_resolves_to_its_parent_device(hass: HomeAssistant, device_registry: DeviceRegistry) -> None:
    """A structural child entry resolves to its parent device, without any identifier convention.

    Child entries such as a Shelly channel relay are representations of their parent device, so
    the flow that starts from one has to find the physical device through the structural link.
    """
    entry = MockConfigEntry(domain="shelly")
    entry.add_to_hass(hass)
    parent = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("shelly", "48F6EECD97B4")},
    )
    child = device_registry.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        parent_device_id=parent.id,
        identifiers={("shelly", "relay0")},
    )

    assert resolve_device_discovery_source(hass, child) == parent


@pytest.mark.parametrize(
    "same_config_entry,parent_exists,identifier_domain",
    [
        (True, True, "shelly"),
        (False, True, "shelly"),
        (True, False, "shelly"),
        (True, True, "other"),
    ],
)
def test_shelly_discovery_requires_its_channel_identifier_convention(
    hass: HomeAssistant,
    same_config_entry: bool,
    parent_exists: bool,
    identifier_domain: str,
) -> None:
    entry = MockConfigEntry(domain="shelly")
    entry.add_to_hass(hass)
    other_entry = MockConfigEntry(domain="shelly")
    other_entry.add_to_hass(hass)
    metadata = {
        "parent": {"config_entry_id": entry.entry_id, "identifiers": {(identifier_domain, "serial")}},
        "channel": {
            "config_entry_id": entry.entry_id if same_config_entry else other_entry.entry_id,
            "identifiers": {(identifier_domain, "serial-switch:0")},
            "via_device_id": "parent",
        },
    }
    if not parent_exists:
        del metadata["parent"]
    devices = mock_devices(hass, metadata)

    is_channel = same_config_entry and parent_exists and identifier_domain == "shelly"
    expected_device = devices["parent"] if is_channel else devices["channel"]
    assert resolve_device_discovery_source(hass, devices["channel"]) == expected_device


def test_scanner_discovery_does_not_loop_on_cyclic_source_metadata(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain="bluetooth", source=SOURCE_INTEGRATION_DISCOVERY)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={"source_device_id": "scanner", "source_config_entry_id": entry.entry_id},
    )
    scanner = mock_device(hass, "scanner", config_entry_id=entry.entry_id)

    assert resolve_device_discovery_source(hass, scanner) == scanner


def test_get_profile_related_devices_for_unknown_device(hass: HomeAssistant) -> None:
    assert get_profile_related_devices(hass, "missing-device") == []


def test_profile_related_devices_skips_missing_parent(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = SimpleNamespace(id="child", parent_device_id="missing-parent", identifiers=set())
    registry = MagicMock()
    registry.async_get.side_effect = lambda device_id: child if device_id == "child" else None
    monkeypatch.setattr(device_binding.device_registry, "async_get", lambda _: registry)
    monkeypatch.setattr(device_binding, "_HAS_CHILD_DEVICES", False)

    assert get_profile_related_devices(hass, "child") == []


def test_roborock_dock_lookup_without_child_device_api(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    devices = mock_devices(
        hass,
        {
            "robot": {"identifiers": {("roborock", "robot")}},
            "dock": {"identifiers": {("roborock", "robot_dock")}},
        },
    )
    monkeypatch.setattr(device_binding, "_HAS_CHILD_DEVICES", False)

    assert get_profile_related_devices(hass, "robot") == [devices["dock"]]


@requires_child_devices
def test_profile_related_devices_deduplicate_roborock_child_dock(
    hass: HomeAssistant,
    device_registry: DeviceRegistry,
) -> None:
    config_entry = MockConfigEntry(domain="roborock")
    config_entry.add_to_hass(hass)
    robot = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("roborock", "robot")},
    )
    dock = device_registry.async_get_or_create_child(
        config_entry_id=config_entry.entry_id,
        parent_device_id=robot.id,
        identifiers={("roborock", "robot_dock")},
    )
    other_child = device_registry.async_get_or_create_child(
        config_entry_id=config_entry.entry_id,
        parent_device_id=robot.id,
        identifiers={("roborock", "other_child")},
    )

    assert get_profile_related_devices(hass, robot.id) == [dock, other_child]
    assert get_profile_related_devices(hass, dock.id) == [robot]


def test_get_first_device_for_config_entry(hass: HomeAssistant) -> None:
    device_entry = mock_device(hass, "regular-device", manufacturer=None, model=None)

    config_entry_id = next(iter(get_config_entry_ids(device_entry)))

    assert get_first_device_for_config_entry(hass, config_entry_id) == device_entry


@requires_child_devices
def test_get_main_device_entry_excludes_child_devices(
    hass: HomeAssistant,
    device_registry: DeviceRegistry,
) -> None:
    """Child devices are not returned to code which requires a full device entry."""
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    parent = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "parent")},
        name="Parent",
    )
    child = device_registry.async_get_or_create_child(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "child")},
        name="Child",
        parent_device_id=parent.id,
    )

    assert get_main_device_entry(device_registry, parent.id) == parent
    assert get_main_device_entry(device_registry, child.id) is None


@requires_child_devices
async def test_entities_are_bound_to_child_source_device(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    device_registry: DeviceRegistry,
) -> None:
    """Child association is retained without reading main-device-only fields."""
    source_config_entry = MockConfigEntry(domain="test")
    source_config_entry.add_to_hass(hass)
    parent = device_registry.async_get_or_create(
        config_entry_id=source_config_entry.entry_id,
        identifiers={("test", "parent")},
        name="Parent",
    )
    child = device_registry.async_get_or_create_child(
        config_entry_id=source_config_entry.entry_id,
        identifiers={("test", "child")},
        name="Child",
        parent_device_id=parent.id,
    )
    entity_registry.async_get_or_create(
        "switch",
        "test",
        "child-source",
        suggested_object_id="child_source",
        device_id=child.id,
    )

    source_entity = create_source_entity("switch.child_source", hass)
    assert source_entity.device_entry == child
    assert get_related_device_ids(hass, child.id) == {child.id}

    configured_source = resolve_source_device(
        hass,
        {CONF_DEVICE: child.id},
        SourceEntity(object_id="configured", entity_id=DUMMY_ENTITY_ID, domain="sensor"),
    )
    assert configured_source.device_entry == child

    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.child_source",
            CONF_FIXED: {CONF_POWER: 50},
        },
    )

    power_entity_entry = entity_registry.async_get("sensor.child_source_power")
    assert power_entity_entry
    assert power_entity_entry.device_id == child.id


def test_resolve_source_device_keeps_source_entity_when_device_is_missing(hass: HomeAssistant) -> None:
    mock_device_registry(hass)
    source_entity = SourceEntity(object_id="powercalc_dummy", entity_id=DUMMY_ENTITY_ID, domain="sensor")

    result = resolve_source_device(hass, {CONF_DEVICE: "missing-device-id"}, source_entity)

    assert result == source_entity


async def test_entities_are_bound_to_source_device(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    device_registry: DeviceRegistry,
) -> None:
    """
    Test that all powercalc created sensors are attached to same device as the source entity
    """

    # Create a device
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    device_entry = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        connections={("dummy", "abcdef")},
        manufacturer="Google Inc.",
        model="Google Home Mini",
    )

    # Create a source entity which is bound to the device
    unique_id = "34445329342797234"
    entity_registry.async_get_or_create(
        "switch",
        "switch",
        unique_id,
        suggested_object_id="google_home",
        device_id=device_entry.id,
    )

    # Create powercalc sensors
    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.google_home",
            CONF_CREATE_ENERGY_SENSOR: True,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_FIXED: {CONF_POWER: 50},
        },
    )

    # Assert that all the entities are bound to correct device
    power_entity_entry = entity_registry.async_get("sensor.google_home_power")
    assert power_entity_entry
    assert power_entity_entry.device_id == device_entry.id

    energy_entity_entry = entity_registry.async_get("sensor.google_home_energy")
    assert energy_entity_entry
    assert energy_entity_entry.device_id == device_entry.id

    utility_entity_entry = entity_registry.async_get("sensor.google_home_energy_daily")
    assert utility_entity_entry
    assert utility_entity_entry.device_id == device_entry.id


@pytest.mark.parametrize("existing_energy_sensor", [False, True])
async def test_entities_are_bound_to_source_device_when_using_power_sensor_id(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    existing_energy_sensor: bool,
) -> None:
    """
    When using the power_sensor_id option the energy sensors and utility meters must be bound to the same device.
    Also make sure no errors are logged
    """

    caplog.set_level(logging.ERROR)

    device_id = "device.test"
    switch_id = "switch.shelly"
    power_sensor_id = "sensor.shelly_power"

    mock_device(hass, device_id, "shelly", "Plug S")

    entity_reg = mock_entities_in_registry(
        hass,
        {
            switch_id: {"platform": "switch", "device_id": device_id},
            power_sensor_id: {"platform": "sensor", "device_id": device_id},
            "sensor.shelly_energy": {
                "platform": "sensor",
                "device_id": device_id,
                "original_name": "Shelly energy",
            },
        },
    )

    sensor_config = {CONF_ENTITY_ID: switch_id, CONF_POWER_SENSOR_ID: power_sensor_id}
    if existing_energy_sensor:
        sensor_config[CONF_ENERGY_SENSOR_ID] = "sensor.shelly_energy"
    else:
        entity_reg.async_remove("sensor.shelly_energy")

    await run_powercalc_setup(
        hass,
        sensor_config,
        {
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: ["daily"],
            CONF_UTILITY_METER_TARIFFS: ["peak", "offpeak"],
        },
    )

    energy_entity_entry = entity_reg.async_get("sensor.shelly_energy")
    assert energy_entity_entry
    assert energy_entity_entry.device_id == device_id

    for entity_id in [
        "sensor.shelly_energy_daily_peak",
        "sensor.shelly_energy_daily_offpeak",
        "select.shelly_energy_daily",
    ]:
        assert entity_reg.async_get(entity_id).device_id == device_id

    assert len(caplog.records) == 0


async def test_yaml_sensor_is_bound_to_source_device(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    """YAML entities are bound with a registry update, which must not trigger the HA device attach warning."""
    caplog.set_level(logging.WARNING)

    entity_registry = mock_device_with_entities(hass, "light.test")
    await run_powercalc_setup(hass, {CONF_ENTITY_ID: "light.test"})

    power_sensor = entity_registry.async_get("sensor.test_power")
    assert power_sensor
    assert power_sensor.device_id == "model-device"

    assert "attempts to attach a device to an entity without a config entry" not in caplog.text


async def test_entities_are_bound_to_disabled_source_device(
    hass: HomeAssistant,
) -> None:
    device_id = "device.test"
    power_sensor_id = "sensor.test_power"
    light_id = "light.test"

    mock_device(hass, device_id, "signify", "LCA001", disabled_by=DeviceEntryDisabler.USER)

    entity_reg = mock_entities_in_registry(
        hass,
        {
            light_id: {"disabled_by": er.RegistryEntryDisabler.DEVICE, "platform": "light", "device_id": device_id},
            power_sensor_id: {
                "disabled_by": er.RegistryEntryDisabler.DEVICE,
                "platform": "powercalc",
                "device_id": device_id,
            },
        },
    )

    await run_powercalc_setup(
        hass,
        {CONF_ENTITY_ID: light_id},
    )

    energy_entity_entry = entity_reg.async_get(power_sensor_id)
    assert energy_entity_entry
    assert energy_entity_entry.device_id == device_id


async def test_entities_are_bound_to_configured_device_without_source_entity(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
) -> None:
    """A device based profile has no source entity, so the sensors bind to the configured device."""
    device_id = "abc"
    mock_device(hass, device_id, "test", "test")

    await create_mock_config_entry(
        hass,
        {
            CONF_ENTITY_ID: DUMMY_ENTITY_ID,
            CONF_NAME: "Test",
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_MANUFACTURER: "test",
            CONF_MODEL: "discovery_type_device",
            CONF_DEVICE: device_id,
        },
    )
    await run_powercalc_setup(hass)

    power_entity_entry = entity_registry.async_get("sensor.test_power")
    assert power_entity_entry
    assert power_entity_entry.device_id == device_id


async def test_configured_device_takes_precedence_over_source_device(
    hass: HomeAssistant,
) -> None:
    devices = mock_devices(
        hass,
        {
            "source-device": {"manufacturer": "source", "model": "Source Device"},
            "configured-device": {"manufacturer": "configured", "model": "Configured Device"},
        },
    )
    source_device = devices["source-device"]
    configured_device = devices["configured-device"]

    entity_registry = mock_entities_in_registry(
        hass,
        {
            "switch.configured_precedence": {
                "unique_id": "configured-precedence-source",
                "device_id": source_device.id,
            },
        },
    )

    await create_mock_config_entry(
        hass,
        {
            CONF_SENSOR_TYPE: SensorType.VIRTUAL_POWER,
            CONF_ENTITY_ID: "switch.configured_precedence",
            CONF_DEVICE: configured_device.id,
            CONF_CREATE_ENERGY_SENSOR: True,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_FIXED: {CONF_POWER: 50},
        },
    )

    for entity_id in (
        "sensor.configured_precedence_power",
        "sensor.configured_precedence_energy",
        "sensor.configured_precedence_energy_daily",
    ):
        entity_entry = entity_registry.async_get(entity_id)
        assert entity_entry
        assert entity_entry.device_id == configured_device.id
