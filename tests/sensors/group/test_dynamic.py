from unittest.mock import patch

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, CONF_DOMAIN, CONF_ENTITIES, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.area_registry import AreaRegistry
from homeassistant.helpers.entity_registry import EntityRegistry, RegistryEntryDisabler, RegistryEntryHider
import pytest

from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    CONF_AREA,
    CONF_CREATE_GROUP,
    CONF_EXCLUDE_ENTITIES,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_ENERGY_START_AT_ZERO,
    CONF_GROUP_TYPE,
    CONF_HIDE_MEMBERS,
    CONF_INCLUDE,
    CONF_INCLUDE_NON_POWERCALC_SENSORS,
    CONF_SUB_GROUPS,
    CONF_WILDCARD,
    GroupType,
)
from custom_components.powercalc.power_profile.error import ProfileUnavailableError
from tests.common import (
    assert_entity_state,
    async_advance_time,
    create_mock_config_entry,
    create_mock_group_entry,
    get_simple_fixed_config,
    mock_entities_in_registry,
    run_powercalc_setup,
    set_states,
)


async def refresh(hass: HomeAssistant) -> None:
    await hass.async_block_till_done()
    await async_advance_time(hass, 2)


async def test_area_members_follow_registry_changes(
    hass: HomeAssistant, area_registry: AreaRegistry, entity_registry: EntityRegistry
) -> None:
    area = area_registry.async_get_or_create("Office")
    entry = await create_mock_group_entry(
        hass, "Office", {CONF_AREA: area.id, CONF_INCLUDE_NON_POWERCALC_SENSORS: True, CONF_HIDE_MEMBERS: True}
    )
    assert_entity_state(hass, "sensor.office_power", STATE_UNAVAILABLE)
    for device_class, value, unit in [(SensorDeviceClass.POWER, "12", "W"), (SensorDeviceClass.ENERGY, "45", "kWh")]:
        member = entity_registry.async_get_or_create(
            "sensor",
            "test",
            device_class,
            suggested_object_id=f"desk_{device_class}",
            original_device_class=device_class,
        )
        entity_registry.async_update_entity(member.entity_id, area_id=area.id)
        hass.states.async_set(member.entity_id, value, {ATTR_UNIT_OF_MEASUREMENT: unit})
    await refresh(hass)
    assert_entity_state(hass, "sensor.office_power", "12.00", {ATTR_ENTITIES: {"sensor.desk_power"}})
    assert entity_registry.async_get("sensor.desk_power").hidden_by == RegistryEntryHider.INTEGRATION
    assert_entity_state(hass, "sensor.office_energy", "0.0000")
    hass.states.async_set("sensor.desk_energy", "46", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    await hass.async_block_till_done()
    assert_entity_state(hass, "sensor.office_energy", "1.0000")
    entity_registry.async_update_entity("sensor.desk_power", area_id=None)
    await refresh(hass)
    assert_entity_state(hass, "sensor.office_power", STATE_UNAVAILABLE)
    assert entity_registry.async_get("sensor.desk_power").hidden_by is None
    hass.states.async_set("sensor.desk_power", "23")
    await hass.async_block_till_done()
    assert_entity_state(hass, "sensor.office_power", STATE_UNAVAILABLE)
    entity_registry.async_update_entity("sensor.desk_energy", area_id=None)
    await refresh(hass)
    assert_entity_state(hass, "sensor.office_energy", STATE_UNAVAILABLE)
    hass.states.async_set("sensor.desk_energy", "54", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    entity_registry.async_update_entity("sensor.desk_energy", area_id=area.id)
    await refresh(hass)
    assert_entity_state(hass, "sensor.office_energy", "1.0000")
    hass.states.async_set("sensor.desk_energy", "55", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    await hass.async_block_till_done()
    assert_entity_state(hass, "sensor.office_energy", "2.0000")
    area_registry.async_delete(area.id)
    await refresh(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await refresh(hass)


async def test_yaml_filter_keeps_explicit_members(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    hass.states.async_set("switch.desk", "on")
    await run_powercalc_setup(
        hass,
        {
            CONF_CREATE_GROUP: "Room",
            CONF_ENTITIES: [get_simple_fixed_config("switch.desk", 5)],
            CONF_INCLUDE: {CONF_WILDCARD: "sensor.extra*"},
        },
    )
    assert_entity_state(hass, "sensor.room_power", "5.00")
    member = entity_registry.async_get_or_create(
        "sensor", "test", "extra", suggested_object_id="extra", original_device_class=SensorDeviceClass.POWER
    )
    hass.states.async_set(member.entity_id, "10", {ATTR_UNIT_OF_MEASUREMENT: "W"})
    await refresh(hass)
    assert_entity_state(hass, "sensor.room_power", "15.00")
    entity_registry.async_remove(member.entity_id)
    await refresh(hass)
    assert_entity_state(hass, "sensor.room_power", "5.00")


async def test_new_domain_members_respect_exclusions(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    await create_mock_group_entry(
        hass,
        "Total",
        {CONF_GROUP_TYPE: GroupType.DOMAIN, CONF_DOMAIN: "all", CONF_EXCLUDE_ENTITIES: ["sensor.skipped"]},
    )
    entity_registry.async_get_or_create(
        "sensor", "powercalc", "powercalc_standby_group", original_device_class=SensorDeviceClass.POWER
    )
    for name in ["skipped", "included"]:
        entity_registry.async_get_or_create(
            "sensor", "test", name, suggested_object_id=name, original_device_class=SensorDeviceClass.POWER
        )
        hass.states.async_set(f"sensor.{name}", "10")
    await refresh(hass)
    assert_entity_state(hass, "sensor.total_power", "10.00", {ATTR_ENTITIES: {"sensor.included"}})


@pytest.mark.parametrize("retry", [False, True])
async def test_groups_recover_after_member_setup(hass: HomeAssistant, area_registry: AreaRegistry, retry: bool) -> None:
    mock_entities_in_registry(hass, {"light.desk": {}, "light.floor": {}})
    hass.states.async_set("light.desk", "on")
    hass.states.async_set("light.floor", "on")
    await run_powercalc_setup(
        hass,
        [
            get_simple_fixed_config("light.floor", 10),
            {CONF_CREATE_GROUP: "Room", CONF_INCLUDE: {CONF_WILDCARD: "light.*"}},
        ],
    )
    entry = await create_mock_config_entry(hass, get_simple_fixed_config("light.desk", 10))
    await create_mock_group_entry(hass, "Lights", {CONF_GROUP_TYPE: GroupType.DOMAIN, CONF_DOMAIN: "light"})
    await refresh(hass)
    groups = ["sensor.room_power", "sensor.lights_power"]
    for group in groups:
        assert_entity_state(hass, group, "20.00")

    # Let the membership refresh run while the source is missing from Powercalc's registry.
    if retry:
        with patch("custom_components.powercalc.async_prepare_entry_sensors", side_effect=ProfileUnavailableError):
            assert not await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
    else:
        assert await hass.config_entries.async_unload(entry.entry_id)
    area_registry.async_get_or_create("Office")
    await refresh(hass)
    for group in groups:
        assert_entity_state(hass, group, "10.00")

    if retry:
        await async_advance_time(hass, 30)
    else:
        assert await hass.config_entries.async_setup(entry.entry_id)
    await refresh(hass)
    assert entry.state is ConfigEntryState.LOADED
    for group in groups:
        assert_entity_state(hass, group, "20.00")

    await set_states(hass, [("light.desk", "off")], block_count=2)
    for group in groups:
        assert_entity_state(hass, group, "10.00")


@pytest.mark.parametrize("reload_group", [False, True])
async def test_returning_energy_member_does_not_add_lifetime_reading_twice(
    hass: HomeAssistant, entity_registry: EntityRegistry, reload_group: bool
) -> None:
    for name, value in [("desk", "300"), ("floor", "700")]:
        member = entity_registry.async_get_or_create(
            "sensor", "test", name, suggested_object_id=name, original_device_class=SensorDeviceClass.ENERGY
        )
        hass.states.async_set(member.entity_id, value, {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    group = await create_mock_group_entry(
        hass, "Total", {CONF_GROUP_TYPE: GroupType.DOMAIN, CONF_DOMAIN: "all", CONF_GROUP_ENERGY_START_AT_ZERO: False}
    )
    await refresh(hass)
    assert_entity_state(hass, "sensor.total_energy", "1000.0000")
    entity_registry.async_update_entity("sensor.floor", disabled_by=RegistryEntryDisabler.USER)
    await refresh(hass)
    assert_entity_state(hass, "sensor.total_energy", "1000.0000", {ATTR_ENTITIES: {"sensor.desk"}})
    if reload_group:
        assert await hass.config_entries.async_reload(group.entry_id)
        await refresh(hass)
    entity_registry.async_update_entity("sensor.floor", disabled_by=None)
    await refresh(hass)
    assert_entity_state(hass, "sensor.total_energy", "1000.0000")
    hass.states.async_set("sensor.floor", "701", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    await hass.async_block_till_done()
    assert_entity_state(hass, "sensor.total_energy", "1001.0000")


async def test_energy_only_subgroups_do_not_create_power_sensor(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.desk_energy", "12", {ATTR_UNIT_OF_MEASUREMENT: "kWh"})
    room = await create_mock_group_entry(
        hass, "Room", {CONF_GROUP_ENERGY_ENTITIES: ["sensor.desk_energy"], CONF_SUB_GROUPS: []}
    )
    await create_mock_group_entry(hass, "House", {CONF_SUB_GROUPS: [room.entry_id]})
    for name in ["room", "house"]:
        assert_entity_state(hass, f"sensor.{name}_energy", "0.0000", {ATTR_ENTITIES: {"sensor.desk_energy"}})
        assert hass.states.get(f"sensor.{name}_power") is None


async def test_parent_follows_empty_dynamic_subgroup(
    hass: HomeAssistant, area_registry: AreaRegistry, entity_registry: EntityRegistry
) -> None:
    area = area_registry.async_get_or_create("Office")
    office = await create_mock_group_entry(
        hass, "Office", {CONF_AREA: area.id, CONF_INCLUDE_NON_POWERCALC_SENSORS: True}
    )
    await create_mock_group_entry(hass, "House", {CONF_SUB_GROUPS: [office.entry_id]})
    assert_entity_state(hass, "sensor.house_power", STATE_UNAVAILABLE)
    member = entity_registry.async_get_or_create(
        "sensor", "test", "desk", suggested_object_id="desk", original_device_class=SensorDeviceClass.POWER
    )
    entity_registry.async_update_entity(member.entity_id, area_id=area.id)
    hass.states.async_set(member.entity_id, "12", {ATTR_UNIT_OF_MEASUREMENT: "W"})
    await refresh(hass)
    assert_entity_state(hass, "sensor.house_power", "12.00")


async def test_renamed_and_replaced_energy_meter(hass: HomeAssistant, entity_registry: EntityRegistry) -> None:
    attrs = {ATTR_UNIT_OF_MEASUREMENT: "kWh"}
    entity_registry.async_get_or_create(
        "sensor", "test", "desk", suggested_object_id="desk", original_device_class=SensorDeviceClass.ENERGY
    )
    hass.states.async_set("sensor.desk", "10", attrs)
    await create_mock_group_entry(
        hass, "Total", {CONF_GROUP_TYPE: GroupType.DOMAIN, CONF_DOMAIN: "all", CONF_GROUP_ENERGY_START_AT_ZERO: False}
    )
    await refresh(hass)
    assert_entity_state(hass, "sensor.total_energy", "10.0000")
    entity_registry.async_update_entity("sensor.desk", new_entity_id="sensor.office")
    hass.states.async_set("sensor.office", "11", attrs)
    await refresh(hass)
    assert_entity_state(hass, "sensor.total_energy", "11.0000")
    hass.states.async_remove("sensor.office")
    entity_registry.async_remove("sensor.office")
    await refresh(hass)
    replacement = entity_registry.async_get_or_create(
        "sensor", "test", "replacement", suggested_object_id="office", original_device_class=SensorDeviceClass.ENERGY
    )
    assert replacement.entity_id == "sensor.office"
    hass.states.async_set(replacement.entity_id, "20", attrs)
    await refresh(hass)
    assert_entity_state(hass, "sensor.total_energy", "31.0000")


@pytest.mark.parametrize(
    "start_at_zero, unique_id, expected",
    [
        (False, "floor", "1001.0000"),
        (True, "floor", "1.0000"),
        (False, "replacement", "1701.0000"),
        (True, "replacement", "0.0000"),
    ],
)
async def test_meter_identity_after_reconnection(
    hass: HomeAssistant, entity_registry: EntityRegistry, start_at_zero: bool, unique_id: str, expected: str
) -> None:
    attrs = {ATTR_UNIT_OF_MEASUREMENT: "kWh"}
    for name, value in [("desk", "300"), ("floor", "700")]:
        member = entity_registry.async_get_or_create(
            "sensor", "test", name, suggested_object_id=name, original_device_class=SensorDeviceClass.ENERGY
        )
        hass.states.async_set(member.entity_id, value, attrs)
    settings = {CONF_GROUP_ENERGY_START_AT_ZERO: start_at_zero}
    await create_mock_group_entry(
        hass, "Room", {**settings, CONF_GROUP_ENERGY_ENTITIES: ["sensor.desk", "sensor.floor"]}
    )
    await create_mock_group_entry(hass, "Total", {**settings, CONF_GROUP_TYPE: GroupType.DOMAIN, CONF_DOMAIN: "all"})
    groups = ["sensor.room_energy", "sensor.total_energy"]
    await refresh(hass)
    for group in groups:
        assert_entity_state(hass, group, "0.0000" if start_at_zero else "1000.0000")

    hass.states.async_remove("sensor.floor")
    entity_registry.async_remove("sensor.floor")
    await refresh(hass)
    meter = entity_registry.async_get_or_create(
        "sensor", "test", unique_id, suggested_object_id="floor", original_device_class=SensorDeviceClass.ENERGY
    )
    assert meter.entity_id == "sensor.floor"
    hass.states.async_set(meter.entity_id, "701", attrs)
    await refresh(hass)
    for group in groups:
        assert_entity_state(hass, group, expected)
