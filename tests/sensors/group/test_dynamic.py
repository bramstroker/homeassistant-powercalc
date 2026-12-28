from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, CONF_DOMAIN, CONF_ENTITIES, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.area_registry import AreaRegistry
from homeassistant.helpers.entity_registry import EntityRegistry, RegistryEntryHider

from custom_components.powercalc.const import (
    ATTR_ENTITIES,
    CONF_AREA,
    CONF_CREATE_GROUP,
    CONF_EXCLUDE_ENTITIES,
    CONF_GROUP_TYPE,
    CONF_HIDE_MEMBERS,
    CONF_INCLUDE,
    CONF_INCLUDE_NON_POWERCALC_SENSORS,
    CONF_WILDCARD,
    GroupType,
)
from tests.common import (
    assert_entity_state,
    async_advance_time,
    create_mock_group_entry,
    get_simple_fixed_config,
    run_powercalc_setup,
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
