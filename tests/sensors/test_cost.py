import asyncio
from datetime import timedelta
import logging
import sys
from unittest.mock import patch

from freezegun import freeze_time
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import get_metadata, validate_statistics
from homeassistant.components.sensor import ATTR_LAST_RESET, ATTR_STATE_CLASS, SensorDeviceClass, SensorStateClass
from homeassistant.components.utility_meter.const import DAILY
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_ENTITY_ID,
    ATTR_FRIENDLY_NAME,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_ENTITIES,
    CONF_ENTITY_ID,
    CONF_NAME,
    CONF_UNIQUE_ID,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfEnergy,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.restore_state import async_get as async_get_restore_state
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from sqlalchemy.exc import OperationalError

from custom_components.powercalc.const import (
    CONF_COST,
    CONF_COST_SENSOR_FRIENDLY_NAMING,
    CONF_COST_SENSOR_NAMING,
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_COST_SENSORS,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_GROUP,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_PRICE,
    CONF_ENERGY_PRICE_MULTIPLIER,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_ENERGY_PRICE_SURCHARGE,
    CONF_ENERGY_SENSOR_ID,
    CONF_FIXED,
    CONF_GROUP_TRACKED_POWER_ENTITIES,
    CONF_GROUP_TYPE,
    CONF_IGNORE_UNAVAILABLE_STATE,
    CONF_MAIN_POWER_SENSOR,
    CONF_MODE,
    CONF_POWER,
    CONF_SUBTRACT_ENTITIES,
    CONF_UTILITY_METER_TYPES,
    DOMAIN,
    DOMAIN_CONFIG,
    SERVICE_CALIBRATE_COST,
    SERVICE_RESET_COST,
    CalculationStrategy,
    GroupType,
)
from custom_components.powercalc.device_naming import DeviceName
from custom_components.powercalc.sensors.cost import (
    ATTR_PRICE_CURRENCY_CONFLICT,
    ATTR_STORED_COST,
    CostSensor,
    PriceConfig,
    create_cost_sensor,
)
from custom_components.powercalc.sensors.group.tracked_untracked import TrackedPowerSensorFactory
from custom_components.powercalc.sensors.utility_meter import create_utility_meter
from custom_components.powercalc.service import cost_history
from tests.common import (
    assert_entity_state,
    get_simple_fixed_config,
    mock_entities_in_registry,
    mock_sensors_in_registry,
    run_powercalc_setup,
    set_states,
)
from tests.ha_test import (
    MockConfigEntry,
    async_wait_recording_done,
    do_adhoc_statistics,
    get_start_time,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
    statistics_during_period,
)

_KWH = {ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR}


@pytest.fixture(autouse=True)
def set_currency(hass: HomeAssistant) -> None:
    """Set the Home Assistant currency for all cost sensor tests."""
    hass.config.currency = "EUR"


def _assert_cost(hass: HomeAssistant, expected: float, entity_id: str = "sensor.test_cost") -> None:
    state = hass.states.get(entity_id)
    assert state
    assert float(state.state) == pytest.approx(expected)


def _cost_sensor_config(overrides: dict | None = None) -> dict:
    """The virtual power config every cost sensor test builds on."""
    return {
        CONF_NAME: "Test",
        CONF_ENTITY_ID: "sensor.dummy",
        CONF_MODE: CalculationStrategy.FIXED,
        CONF_FIXED: {CONF_POWER: 50},
        CONF_ENERGY_SENSOR_ID: "sensor.existing_energy",
        CONF_IGNORE_UNAVAILABLE_STATE: True,
        **(overrides or {}),
    }


async def _setup_cost_sensor(
    hass: HomeAssistant,
    sensor_config: dict,
    domain_config: dict,
) -> None:
    mock_sensors_in_registry(hass, energy_entities=["sensor.existing_energy"])
    await run_powercalc_setup(hass, _cost_sensor_config(sensor_config), domain_config)


async def test_cost_sensor_fixed_price(hass: HomeAssistant) -> None:
    """Cost accumulates as energy increases, using a fixed global price."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25},
    )

    assert_entity_state(
        hass,
        "sensor.test_cost",
        attributes={
            ATTR_DEVICE_CLASS: SensorDeviceClass.MONETARY,
            ATTR_STATE_CLASS: SensorStateClass.TOTAL,
            ATTR_UNIT_OF_MEASUREMENT: "EUR",
        },
    )

    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # baseline
    _assert_cost(hass, 0)

    await set_states(hass, [("sensor.existing_energy", "15", _KWH)])  # +5 kWh * 0.25
    _assert_cost(hass, 1.25)

    await set_states(hass, [("sensor.existing_energy", "20", _KWH)])  # +5 kWh * 0.25
    _assert_cost(hass, 2.5)


async def test_cost_sensor_fixed_price_with_surcharge(hass: HomeAssistant) -> None:
    """Cost uses the configured fixed price plus surcharge."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25, CONF_ENERGY_PRICE_SURCHARGE: 0.05},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])

    _assert_cost(hass, 3.0)


async def test_cost_sensor_fixed_price_with_surcharge_and_multiplier(hass: HomeAssistant) -> None:
    """Cost applies surcharge before the multiplier."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {
            CONF_ENERGY_PRICE: 0.25,
            CONF_ENERGY_PRICE_SURCHARGE: 0.05,
            CONF_ENERGY_PRICE_MULTIPLIER: 1.2,
        },
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])

    _assert_cost(hass, 3.6)


async def test_sensor_price_overrides_global_price(hass: HomeAssistant) -> None:
    """A fixed price on the sensor takes precedence over the global fixed price."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True, CONF_ENERGY_PRICE: 0.50},
        {CONF_ENERGY_PRICE: 0.25},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # +10 kWh * 0.50
    _assert_cost(hass, 5.0)


async def test_sensor_price_sensor_overrides_global_fixed_price(hass: HomeAssistant) -> None:
    """A price sensor on the sensor replaces the globally configured fixed price."""
    await set_states(hass, [("sensor.energy_price", "0.30")])
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True, CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"},
        {CONF_ENERGY_PRICE: 0.25},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # +10 kWh * 0.30
    _assert_cost(hass, 3.0)


async def test_sensor_fixed_price_overrides_global_price_sensor(hass: HomeAssistant) -> None:
    """A fixed price on the sensor replaces the globally configured price sensor."""
    await set_states(hass, [("sensor.energy_price", "0.30")])
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True, CONF_ENERGY_PRICE: 0.10},
        {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # +10 kWh * 0.10
    _assert_cost(hass, 1.0)

    # The global price sensor must no longer influence this sensor.
    await set_states(hass, [("sensor.energy_price", "5.00")])
    await set_states(hass, [("sensor.existing_energy", "20", _KWH)])  # +10 kWh * 0.10
    _assert_cost(hass, 2.0)


async def test_sensor_surcharge_and_multiplier_override_global(hass: HomeAssistant) -> None:
    """Surcharge and multiplier fall back to the global value individually."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True, CONF_ENERGY_PRICE_SURCHARGE: 0.15},
        {
            CONF_ENERGY_PRICE: 0.25,
            CONF_ENERGY_PRICE_SURCHARGE: 0.05,
            CONF_ENERGY_PRICE_MULTIPLIER: 1.2,
        },
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # 10 kWh * (0.25 + 0.15) * 1.2
    _assert_cost(hass, 4.8)


async def test_sensor_price_without_global_price(hass: HomeAssistant) -> None:
    """A cost sensor can be created from a sensor level price alone, without a global price."""
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True, CONF_ENERGY_PRICE: 0.25}, {})

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # +10 kWh * 0.25
    _assert_cost(hass, 2.5)


@pytest.mark.parametrize(
    "unit,baseline,reading,expected_cost",
    [
        (UnitOfEnergy.WATT_HOUR, "10000", "15000", 1.25),  # +5000 Wh = 5 kWh * 0.25
        (UnitOfEnergy.MEGA_WATT_HOUR, "0", "0.01", 2.5),  # +0.01 MWh = 10 kWh * 0.25
        (UnitOfEnergy.KILO_WATT_HOUR, "0", "10", 2.5),  # +10 kWh * 0.25
        (None, "0", "10", 2.5),  # no unit, assumed kWh
        ("W", "0", "10", 2.5),  # unrecognized unit, assumed kWh
    ],
)
async def test_cost_sensor_converts_energy_unit_to_kwh(
    hass: HomeAssistant,
    unit: str | None,
    baseline: str,
    reading: str,
    expected_cost: float,
) -> None:
    """Energy in any unit is converted to kWh (the price unit) before pricing."""
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE: 0.25})

    attributes = {ATTR_UNIT_OF_MEASUREMENT: unit} if unit is not None else None
    await set_states(hass, [("sensor.existing_energy", baseline, attributes)])
    await set_states(hass, [("sensor.existing_energy", reading, attributes)])
    _assert_cost(hass, expected_cost)


async def test_cost_sensor_price_at_consumption(hass: HomeAssistant) -> None:
    """A dynamic price sensor prices energy at the price valid when it was consumed."""
    await set_states(hass, [("sensor.energy_price", "0.20")])
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])  # baseline
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # +10 kWh * 0.20
    _assert_cost(hass, 2.0)

    await set_states(hass, [("sensor.energy_price", "0.40")])  # price change only
    _assert_cost(hass, 2.0)

    await set_states(hass, [("sensor.existing_energy", "20", _KWH)])  # +10 kWh * 0.40
    _assert_cost(hass, 6.0)


@pytest.mark.parametrize("price_ready", [True, False], ids=["price-first", "cost-first"])
@pytest.mark.parametrize(
    "ha_currency,price_unit,expected_unit",
    [
        ("EUR", "€/kWh", "EUR"),
        ("USD", "€/kWh", "EUR"),
        ("EUR", "EUR/kWh", "EUR"),
        ("USD", "eUr/kWh", "EUR"),
        ("GBP", "GBp/kWh", "GBp"),
        ("EUR", "USD/kWh", "USD"),
        ("GBP", None, "GBP"),
        ("GBP", "/kWh", "GBP"),
    ],
)
async def test_cost_sensor_unit_derived_from_price_sensor(
    hass: HomeAssistant,
    price_ready: bool,
    ha_currency: str,
    price_unit: str | None,
    expected_unit: str,
) -> None:
    """The price sensor determines the currency in either startup order."""
    hass.config.currency = ha_currency
    attributes = {ATTR_UNIT_OF_MEASUREMENT: price_unit} if price_unit is not None else None
    price_reading = [("sensor.energy_price", "0.20", attributes)]
    if price_ready:
        await set_states(hass, price_reading)
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"},
    )
    if not price_ready:
        await set_states(hass, [("sensor.energy_price", STATE_UNKNOWN, attributes)])
        assert_entity_state(hass, "sensor.test_cost", STATE_UNKNOWN, attributes={ATTR_UNIT_OF_MEASUREMENT: None})
        await set_states(hass, price_reading)

    assert_entity_state(hass, "sensor.test_cost", attributes={ATTR_UNIT_OF_MEASUREMENT: expected_unit})
    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])
    _assert_cost(hass, 2.0)


@pytest.mark.parametrize("legacy_unit", ["€", "eUr"])
async def test_cost_sensor_continues_euro_statistics(
    hass: HomeAssistant, recorder_mock: Recorder, legacy_unit: str
) -> None:
    """Keep the old euro series and its amounts when the cost sensor switches to EUR."""
    await hass.async_start()
    recorder_mock.engine.echo = False
    assert await async_setup_component(hass, "sensor", {})
    await async_wait_recording_done(hass)
    cost_id = "sensor.test_cost"
    legacy_attributes = {
        ATTR_DEVICE_CLASS: SensorDeviceClass.MONETARY,
        ATTR_STATE_CLASS: SensorStateClass.TOTAL,
        ATTR_UNIT_OF_MEASUREMENT: legacy_unit,
    }
    start = get_start_time(dt_util.utcnow()) + timedelta(minutes=5)
    with freeze_time(start) as freezer:
        await set_states(hass, [(cost_id, "5", legacy_attributes)])
        freezer.move_to(start + timedelta(minutes=1))
        await set_states(hass, [(cost_id, "7", legacy_attributes)])
        await async_wait_recording_done(hass)
        freezer.move_to(start + timedelta(minutes=5))
        do_adhoc_statistics(hass, start=start)
        await async_wait_recording_done(hass)

        hass.states.async_remove(cost_id)
        mock_restore_cache(hass, [State(cost_id, "7", {**legacy_attributes, "last_energy": "10"})])
        hass.config.currency = "USD"
        await _setup_cost_sensor(
            hass,
            {CONF_CREATE_COST_SENSOR: True},
            {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"},
        )
        assert_entity_state(hass, cost_id, attributes={ATTR_UNIT_OF_MEASUREMENT: "EUR"})
        _assert_cost(hass, 7.0)
        assert not await hass.async_add_executor_job(validate_statistics, hass)

        freezer.move_to(start + timedelta(minutes=5, seconds=30))
        await set_states(hass, [("sensor.existing_energy", "10", _KWH)])
        await set_states(hass, [("sensor.energy_price", "0.20", {ATTR_UNIT_OF_MEASUREMENT: "USD/kWh"})])
        assert_entity_state(hass, cost_id, STATE_UNAVAILABLE)
        await async_wait_recording_done(hass)

        freezer.move_to(start + timedelta(minutes=6))
        await set_states(hass, [("sensor.energy_price", "0.20", {ATTR_UNIT_OF_MEASUREMENT: "eur/kWh"})])
        await set_states(hass, [("sensor.existing_energy", "20", _KWH)])
        await async_wait_recording_done(hass)
        freezer.move_to(start + timedelta(minutes=10))
        do_adhoc_statistics(hass, start=start + timedelta(minutes=5))
        await async_wait_recording_done(hass)

    statistics = await hass.async_add_executor_job(
        lambda: statistics_during_period(hass, start, statistic_ids={cost_id}, period="5minute")
    )
    assert [row["state"] for row in statistics[cost_id]] == [7.0, 9.0]
    assert [row["sum"] for row in statistics[cost_id]] == [2.0, 4.0]


@pytest.mark.parametrize("price_ready", [True, False], ids=["price-first", "cost-first"])
async def test_restored_cost_sensor_rejects_mismatched_price_currency(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, price_ready: bool
) -> None:
    """Keep the currency of a restored total and resume once the tariff matches it."""
    cost_id = "sensor.test_cost"
    price_id = "sensor.energy_price"
    hass.config.currency = "USD"
    mock_restore_cache(hass, [State(cost_id, "125", {ATTR_UNIT_OF_MEASUREMENT: "EUR", "last_energy": "100"})])
    usd_unit = {ATTR_UNIT_OF_MEASUREMENT: "USD/kWh"}
    if price_ready:
        await set_states(hass, [(price_id, "0.20", usd_unit)])
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE_SENSOR: price_id})
    if not price_ready:
        await set_states(hass, [(price_id, "0.20", usd_unit)])

    await set_states(hass, [(price_id, "0.30", usd_unit), ("sensor.existing_energy", "110", _KWH)])
    assert_entity_state(hass, cost_id, STATE_UNAVAILABLE, attributes={ATTR_UNIT_OF_MEASUREMENT: "EUR"})
    assert caplog.text.count("the price currency USD differs from the total currency EUR") == 1

    # A unitless price uses the configured USD currency and remains incompatible.
    await set_states(hass, [(price_id, "0.30"), ("sensor.existing_energy", "120", _KWH)])
    assert_entity_state(hass, cost_id, STATE_UNAVAILABLE)
    await set_states(hass, [("sensor.existing_energy", "115", _KWH)])  # Ignore a stale reading during the conflict.
    await set_states(hass, [(price_id, "0.20", {ATTR_UNIT_OF_MEASUREMENT: "€/kWh"})])
    await set_states(hass, [("sensor.existing_energy", "130", _KWH)])
    _assert_cost(hass, 127)
    assert_entity_state(hass, cost_id, attributes={ATTR_UNIT_OF_MEASUREMENT: "EUR"})


async def test_cost_sensor_rejects_currency_change_after_startup(hass: HomeAssistant) -> None:
    """Reject differing tariffs after the first currency has been established."""
    price_id = "sensor.energy_price"
    await set_states(hass, [(price_id, "0.20", {ATTR_UNIT_OF_MEASUREMENT: "EUR/kWh"})])
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE_SENSOR: price_id})
    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])
    _assert_cost(hass, 2)

    await set_states(hass, [(price_id, "0.50", {ATTR_UNIT_OF_MEASUREMENT: "GBP/kWh"})])
    await set_states(hass, [("sensor.existing_energy", "20", _KWH)])
    assert_entity_state(hass, "sensor.test_cost", STATE_UNAVAILABLE, attributes={ATTR_UNIT_OF_MEASUREMENT: "EUR"})

    states = async_get_restore_state(hass).async_get_stored_states()
    stored = next(stored for stored in states if stored.state.entity_id == "sensor.test_cost")
    assert stored.extra_data is not None
    stored_data = stored.extra_data.as_dict()
    assert float(stored_data[ATTR_STORED_COST]) == 2
    assert stored_data["last_energy"] == "20"
    assert stored_data[ATTR_PRICE_CURRENCY_CONFLICT] == "GBP"


@pytest.mark.parametrize("legacy_state", [False, True], ids=["unavailable-state", "legacy-numeric-state"])
async def test_cost_sensor_restores_currency_conflict_with_unitless_price(
    hass: HomeAssistant, legacy_state: bool
) -> None:
    """Keep a price conflict across a restart until the source confirms a matching currency."""
    cost_id = "sensor.test_cost"
    price_id = "sensor.energy_price"
    hass.config.currency = "USD"
    conflict_data = {ATTR_PRICE_CURRENCY_CONFLICT: "USD", "last_energy": "100"}
    attributes = {ATTR_UNIT_OF_MEASUREMENT: "EUR"}
    if legacy_state:
        mock_restore_cache(hass, [State(cost_id, "125", {**attributes, **conflict_data})])
    else:
        mock_restore_cache_with_extra_data(
            hass, [(State(cost_id, STATE_UNAVAILABLE, attributes), {**conflict_data, ATTR_STORED_COST: "125"})]
        )
    await set_states(hass, [(price_id, "0.20")])
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE_SENSOR: price_id})
    await set_states(hass, [("sensor.existing_energy", "110", _KWH)])
    assert_entity_state(hass, cost_id, STATE_UNAVAILABLE, attributes=attributes)

    await set_states(hass, [(price_id, "0.20", {ATTR_UNIT_OF_MEASUREMENT: "EUR/kWh"})])
    _assert_cost(hass, 125)
    await set_states(hass, [("sensor.existing_energy", "120", _KWH)])
    _assert_cost(hass, 127)


async def test_unitless_price_uses_configured_currency_for_restored_total(hass: HomeAssistant) -> None:
    cost_id = "sensor.test_cost"
    price_id = "sensor.energy_price"
    mock_restore_cache(hass, [State(cost_id, "125", {ATTR_UNIT_OF_MEASUREMENT: "USD", "last_energy": "100"})])
    await set_states(hass, [(price_id, "0.20"), ("sensor.existing_energy", "110", _KWH)])
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE_SENSOR: price_id})
    assert_entity_state(hass, cost_id, STATE_UNAVAILABLE, attributes={ATTR_UNIT_OF_MEASUREMENT: "USD"})


@pytest.mark.parametrize("meter_ready", [True, False], ids=["meter-first", "price-first"])
@pytest.mark.parametrize("meter_value", [5, 105])
async def test_recovering_utility_meter_cost_recognizes_cycle_reset(
    hass: HomeAssistant, meter_ready: bool, meter_value: int
) -> None:
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE: 0.20})
    cost_id = "sensor.test_cycle_cost"
    meter_id = "sensor.test_cycle_energy"
    price_id = "sensor.energy_price"
    previous_reset = "2024-01-01T00:00:00+00:00"
    saved_data = {
        ATTR_STORED_COST: "125",
        "last_energy": "100",
        ATTR_LAST_RESET: previous_reset,
        ATTR_PRICE_CURRENCY_CONFLICT: "USD",
    }
    saved_state = State(cost_id, STATE_UNAVAILABLE, {ATTR_UNIT_OF_MEASUREMENT: "EUR"})
    mock_restore_cache_with_extra_data(hass, [(saved_state, saved_data)])
    await set_states(hass, [(price_id, "0.20", {ATTR_UNIT_OF_MEASUREMENT: "EUR/kWh"})])
    meter_attributes = _KWH if meter_value == 5 else {**_KWH, ATTR_LAST_RESET: "2024-01-02T00:00:00+00:00"}
    if meter_ready:
        await set_states(hass, [(meter_id, str(meter_value), meter_attributes)])

    platform = next(
        platform for platform in async_get_platforms(hass, DOMAIN) if "sensor.test_cost" in platform.entities
    )
    await platform.async_add_entities(
        [
            CostSensor(
                meter_id,
                cost_id,
                {},
                price_config=PriceConfig(price_entity_id=price_id),
                reset_on_source_reset=True,
            ),
        ],
    )
    if not meter_ready:
        assert_entity_state(hass, cost_id, STATE_UNAVAILABLE)
        await set_states(hass, [(meter_id, str(meter_value), meter_attributes)])

    _assert_cost(hass, 0, cost_id)
    state = hass.states.get(cost_id)
    assert state is not None
    assert state.attributes[ATTR_LAST_RESET] != previous_reset
    await set_states(hass, [(meter_id, str(meter_value + 5), _KWH)])
    _assert_cost(hass, 1, cost_id)


async def test_fixed_cost_sensor_keeps_restored_currency(hass: HomeAssistant) -> None:
    """A change to the configured currency must not relabel an existing fixed-price total."""
    cost_id = "sensor.test_cost"
    mock_restore_cache(hass, [State(cost_id, "125", {ATTR_UNIT_OF_MEASUREMENT: "USD", "last_energy": "100"})])
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE: 0.20})
    await set_states(hass, [("sensor.existing_energy", "110", _KWH)])
    assert_entity_state(hass, cost_id, STATE_UNAVAILABLE, attributes={ATTR_UNIT_OF_MEASUREMENT: "USD"})


@pytest.mark.parametrize("dynamic_price", [False, True], ids=["fixed-price", "price-sensor"])
async def test_confirm_new_currency_on_standalone_cost_sensor(hass: HomeAssistant, dynamic_price: bool) -> None:
    energy_id = "sensor.existing_energy"
    cost_id = "sensor.fridge_cost"
    mock_sensors_in_registry(hass, energy_entities=[energy_id])
    mock_restore_cache(hass, [State(cost_id, "125", {ATTR_UNIT_OF_MEASUREMENT: "USD", "last_energy": "100"})])
    tariff = {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"} if dynamic_price else {CONF_ENERGY_PRICE: 0.20}
    await set_states(hass, [("sensor.energy_price", "0.20", {ATTR_UNIT_OF_MEASUREMENT: "EUR/kWh"})])
    await run_powercalc_setup(
        hass,
        [{CONF_NAME: "Fridge", CONF_COST: {CONF_ENERGY_SENSOR_ID: energy_id}}],
        tariff,
    )
    assert_entity_state(hass, cost_id, STATE_UNAVAILABLE)
    data = {ATTR_ENTITY_ID: cost_id, "currency": "EUR"}
    with pytest.raises(HomeAssistantError, match="energy reading"):
        await hass.services.async_call(DOMAIN, "change_cost_currency", data, blocking=True)
    await set_states(hass, [(energy_id, "110", _KWH)])
    for overrides in [
        {"currency": "GBP"},
        {"currency": " "},
        {"value": "NaN"},
        {ATTR_ENTITY_ID: energy_id},
        {ATTR_ENTITY_ID: "none"},
    ]:
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "change_cost_currency", {**data, **overrides}, blocking=True)
    await hass.services.async_call(DOMAIN, "change_cost_currency", data, blocking=True)
    assert_entity_state(hass, cost_id, attributes={ATTR_UNIT_OF_MEASUREMENT: "EUR"})
    _assert_cost(hass, 0, cost_id)
    await set_states(hass, [(energy_id, "120", _KWH)])
    _assert_cost(hass, 2, cost_id)


@pytest.mark.parametrize(
    "price_unit,price_value",
    [
        ("EUR/kWh", "0.20"),  # already per kWh
        ("EUR/MWh", "200"),  # 200 EUR/MWh = 0.20 EUR/kWh
        ("EUR/Wh", "0.0002"),  # 0.0002 EUR/Wh = 0.20 EUR/kWh
        ("EUR/GWh", "200000"),  # 200000 EUR/GWh = 0.20 EUR/kWh
        ("EUR", "0.20"),  # no denominator, assumed per kWh
        (None, "0.20"),  # no unit, assumed per kWh
        ("EUR/foo", "0.20"),  # unrecognized denominator, assumed per kWh
    ],
)
async def test_cost_sensor_converts_price_unit_to_per_kwh(
    hass: HomeAssistant,
    price_unit: str | None,
    price_value: str,
) -> None:
    """A price reported per another energy unit (e.g. EUR/MWh) is converted to per kWh."""
    attributes = {ATTR_UNIT_OF_MEASUREMENT: price_unit} if price_unit is not None else None
    price_sensor_id = "sensor.energy_price"
    await set_states(hass, [(price_sensor_id, price_value, attributes)])
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE_SENSOR: price_sensor_id},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])  # baseline
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # +10 kWh * 0.20
    _assert_cost(hass, 2.0)


async def test_cost_sensor_price_sensor_with_surcharge(hass: HomeAssistant) -> None:
    """Cost uses the dynamic price sensor value plus surcharge."""
    await set_states(hass, [("sensor.energy_price", "0.20")])
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price", CONF_ENERGY_PRICE_SURCHARGE: 0.05},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])
    _assert_cost(hass, 2.5)

    await set_states(hass, [("sensor.energy_price", "0.40")])
    await set_states(hass, [("sensor.existing_energy", "20", _KWH)])
    _assert_cost(hass, 7.0)


async def test_cost_sensor_price_sensor_with_surcharge_and_multiplier(hass: HomeAssistant) -> None:
    """Cost applies surcharge and multiplier to dynamic price sensor values."""
    await set_states(hass, [("sensor.energy_price", "0.20")])
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {
            CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price",
            CONF_ENERGY_PRICE_SURCHARGE: 0.05,
            CONF_ENERGY_PRICE_MULTIPLIER: 1.2,
        },
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])
    _assert_cost(hass, 3.0)

    await set_states(hass, [("sensor.energy_price", "0.40")])
    await set_states(hass, [("sensor.existing_energy", "20", _KWH)])
    _assert_cost(hass, 8.4)


async def test_price_change_settles_pending_energy_at_previous_price(hass: HomeAssistant) -> None:
    """A price change settles the energy consumed so far at the previous price."""
    await set_states(hass, [("sensor.energy_price", "0.20")])
    mock_sensors_in_registry(hass, energy_entities=["sensor.existing_energy"])
    # Restore a baseline of 100 kWh and pre-set the energy sensor to 110 kWh so 10 kWh is
    # pending (not yet settled by an energy event) when the price changes.
    mock_restore_cache(hass, [State("sensor.test_cost", "0", {"last_energy": "100"})])
    await set_states(hass, [("sensor.existing_energy", "110", _KWH)])

    await run_powercalc_setup(
        hass,
        _cost_sensor_config({CONF_CREATE_COST_SENSOR: True}),
        {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"},
    )
    _assert_cost(hass, 0)

    # Changing the price settles the pending 10 kWh at the previous price (0.20), not the new one.
    await set_states(hass, [("sensor.energy_price", "0.40")])
    _assert_cost(hass, 2.0)

    # Further consumption uses the new price.
    await set_states(hass, [("sensor.existing_energy", "120", _KWH)])  # +10 kWh * 0.40
    _assert_cost(hass, 6.0)


async def test_price_change_ignored_when_energy_unavailable(hass: HomeAssistant) -> None:
    """A price change with an unavailable energy sensor does not settle anything."""
    await set_states(hass, [("sensor.energy_price", "0.20"), ("sensor.existing_energy", "unavailable")])
    mock_sensors_in_registry(hass, energy_entities=["sensor.existing_energy"])
    mock_restore_cache(hass, [State("sensor.test_cost", "0", {"last_energy": "100"})])

    await run_powercalc_setup(
        hass,
        _cost_sensor_config({CONF_CREATE_COST_SENSOR: True}),
        {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"},
    )

    await set_states(hass, [("sensor.energy_price", "0.40")])  # energy unavailable -> nothing to settle
    _assert_cost(hass, 0)


@pytest.mark.parametrize(
    "initial_price",
    [pytest.param("unavailable", id="unavailable"), pytest.param("invalid", id="non-numeric")],
)
async def test_unusable_price_sensor_defers_cost(hass: HomeAssistant, initial_price: str) -> None:
    """Consumption is priced once the price sensor reports a usable value."""
    await set_states(hass, [("sensor.energy_price", initial_price)])
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE_SENSOR: "sensor.energy_price"},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])  # baseline
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # no usable price -> deferred
    assert_entity_state(hass, "sensor.test_cost", STATE_UNKNOWN)

    await set_states(hass, [("sensor.energy_price", "0.30")])
    await set_states(hass, [("sensor.existing_energy", "12", _KWH)])  # +12 kWh * 0.30 (10 deferred + 2 new)
    _assert_cost(hass, 3.6)


async def test_per_sensor_toggle_overrides_global(hass: HomeAssistant) -> None:
    """Per-sensor create_cost_sensor overrides the global create_cost_sensors."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: False},
        {CONF_ENERGY_PRICE: 0.25, CONF_CREATE_COST_SENSORS: True},
    )
    assert hass.states.get("sensor.test_cost") is None


async def test_global_toggle_creates_cost_sensor(hass: HomeAssistant) -> None:
    """Enabling create_cost_sensors globally creates a cost sensor without a per-sensor flag."""
    await _setup_cost_sensor(
        hass,
        {},
        {CONF_ENERGY_PRICE: 0.25, CONF_CREATE_COST_SENSORS: True},
    )
    assert hass.states.get("sensor.test_cost") is not None


async def test_yaml_standalone_cost_sensor(hass: HomeAssistant) -> None:
    """A YAML config with a cost block creates a standalone cost sensor."""
    mock_sensors_in_registry(hass, energy_entities=["sensor.existing_energy"])
    await run_powercalc_setup(
        hass,
        {
            CONF_NAME: "Fridge",
            CONF_COST: {CONF_ENERGY_SENSOR_ID: "sensor.existing_energy"},
        },
        {CONF_ENERGY_PRICE: 0.25},
    )

    assert_entity_state(hass, "sensor.fridge_cost", attributes={ATTR_DEVICE_CLASS: SensorDeviceClass.MONETARY})

    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # baseline
    await set_states(hass, [("sensor.existing_energy", "20", _KWH)])  # +10 kWh * 0.25
    _assert_cost(hass, 2.5, "sensor.fridge_cost")


@pytest.mark.parametrize("lower_reading", ["527.23", "474.957"])
async def test_standalone_cost_sensor_ignores_small_energy_drop(hass: HomeAssistant, lower_reading: str) -> None:
    """A stale reading up to 10% below the baseline does not charge for energy twice."""
    energy_id = "sensor.existing_energy"
    price_id = "sensor.energy_price"
    cost_id = "sensor.fridge_cost"
    mock_sensors_in_registry(hass, energy_entities=[energy_id])
    mock_restore_cache(hass, [State(cost_id, "55.1666", {"last_energy": "527.73"})])
    await set_states(hass, [(price_id, "0.332621"), (energy_id, "527.73", _KWH)])
    await run_powercalc_setup(
        hass,
        {CONF_NAME: "Fridge", CONF_COST: {CONF_ENERGY_SENSOR_ID: energy_id}},
        {CONF_ENERGY_PRICE_SENSOR: price_id},
    )

    await set_states(hass, [(energy_id, lower_reading, _KWH)])
    _assert_cost(hass, 55.1666, cost_id)

    await set_states(hass, [(price_id, "0.40")])
    _assert_cost(hass, 55.1666, cost_id)

    await set_states(hass, [(energy_id, "527.73", _KWH)])
    _assert_cost(hass, 55.1666, cost_id)

    await set_states(hass, [(energy_id, "528.73", _KWH)])
    _assert_cost(hass, 55.5666, cost_id)


async def test_yaml_standalone_cost_sensor_name_derived_from_energy_sensor(hass: HomeAssistant) -> None:
    """When no name is given the cost sensor name is derived from the tracked energy sensor."""
    mock_entities_in_registry(
        hass,
        {
            "sensor.existing_energy": {"name": "Fridge energy"},
        },
    )
    await run_powercalc_setup(
        hass,
        {CONF_COST: {CONF_ENERGY_SENSOR_ID: "sensor.existing_energy"}},
        {CONF_ENERGY_PRICE: 0.25},
    )

    # The cost sensor name is derived from the energy sensor name "Fridge energy".
    assert hass.states.get("sensor.fridge_energy_cost") is not None


async def test_cost_sensor_naming_pattern(hass: HomeAssistant) -> None:
    """A global cost_sensor_naming pattern drives the cost sensor name and entity id."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25, CONF_COST_SENSOR_NAMING: "{} energy costs"},
    )

    assert hass.states.get("sensor.test_cost") is None
    assert_entity_state(hass, "sensor.test_energy_costs", attributes={ATTR_FRIENDLY_NAME: "Test energy costs"})


async def test_cost_sensor_friendly_naming_pattern(hass: HomeAssistant) -> None:
    """A global cost_sensor_friendly_naming pattern only changes the friendly name."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25, CONF_COST_SENSOR_FRIENDLY_NAMING: "Costs of {}"},
    )

    # Entity id keeps the default naming, only the friendly name follows the pattern.
    assert_entity_state(hass, "sensor.test_cost", attributes={ATTR_FRIENDLY_NAME: "Costs of Test"})


async def test_cost_sensor_created_per_utility_meter(hass: HomeAssistant) -> None:
    """A cost sensor is created for the energy sensor and for each utility meter."""
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test",
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 50},
            CONF_CREATE_COST_SENSOR: True,
            CONF_CREATE_UTILITY_METERS: True,
            CONF_UTILITY_METER_TYPES: [DAILY],
        },
        {CONF_ENERGY_PRICE: 0.25},
    )

    # Cost sensor for the energy sensor itself.
    assert hass.states.get("sensor.test_cost") is not None

    # Cost sensor for the daily utility meter.
    assert_entity_state(
        hass,
        "sensor.test_energy_daily_cost",
        attributes={
            ATTR_DEVICE_CLASS: SensorDeviceClass.MONETARY,
            ATTR_STATE_CLASS: SensorStateClass.TOTAL,
            ATTR_UNIT_OF_MEASUREMENT: "EUR",
        },
    )


@pytest.mark.parametrize("device_name", [None, DeviceName("utility_meter_cycle", {"period": DAILY})])
async def test_utility_meter_cost_sensor_with_optional_device_name(
    hass: HomeAssistant,
    device_name: DeviceName | None,
) -> None:
    hass.data[DOMAIN] = {}
    utility_meter = create_utility_meter(
        hass=hass,
        source_entity="sensor.test_energy",
        entity_id="sensor.test_energy_daily",
        name="Test daily",
        sensor_config={},
        meter_type=DAILY,
        unique_id="test_energy_daily",
    )
    utility_meter.device_name = device_name

    cost_sensor = create_cost_sensor(
        hass,
        {CONF_NAME: "Test daily", CONF_ENERGY_PRICE: 0.25},
        utility_meter,
    )

    assert cost_sensor is not None
    assert cost_sensor.unique_id == "test_energy_daily_cost"
    if device_name is None:
        assert cost_sensor.device_name == DeviceName("cost")
    else:
        assert cost_sensor.device_name == DeviceName("utility_meter_cycle_cost", {"period": DAILY})


async def test_no_utility_meter_cost_sensor_when_meters_disabled(hass: HomeAssistant) -> None:
    """No per-meter cost sensor is created when utility meters are disabled."""
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "input_boolean.test",
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 50},
            CONF_CREATE_COST_SENSOR: True,
        },
        {CONF_ENERGY_PRICE: 0.25},
    )

    assert hass.states.get("sensor.test_cost") is not None
    assert hass.states.get("sensor.test_energy_daily") is None
    assert hass.states.get("sensor.test_energy_daily_cost") is None


async def test_utility_meter_cost_sensor_accumulates(hass: HomeAssistant) -> None:
    """The per-meter cost sensor accumulates the cost of the energy the meter tracks."""
    mock_sensors_in_registry(hass, energy_entities=["sensor.existing_energy"])
    await run_powercalc_setup(
        hass,
        _cost_sensor_config(
            {
                CONF_CREATE_COST_SENSOR: True,
                CONF_CREATE_UTILITY_METERS: True,
                CONF_UTILITY_METER_TYPES: [DAILY],
            },
        ),
        {CONF_ENERGY_PRICE: 0.25},
    )

    meter_cost_id = "sensor.sensor_existing_energy_daily_cost"
    meter_id = "sensor.existing_energy_daily"
    for value in ("10", "20", "30", "40"):
        # energy -> utility meter -> cost sensor, so the change needs more than one pass
        # of the event loop to reach the cost sensor on HA <2026.7.
        await set_states(hass, [("sensor.existing_energy", value, _KWH)], block_count=2)

    # The meter tracked 30 kWh (10 -> 40); its cost sensor prices the utility-meter
    # cycle from zero: (30 kWh) * 0.25 = 7.5.
    assert hass.states.get(meter_id).state == "30.0000"
    _assert_cost(hass, 7.5, meter_cost_id)

    # When the utility meter resets for a new cycle, its cost sensor resets to zero too.
    hass.states.async_set(meter_id, "0", _KWH)
    await hass.async_block_till_done()
    _assert_cost(hass, 0.0, meter_cost_id)

    # A new cycle accumulates from zero again.
    hass.states.async_set(meter_id, "8", _KWH)
    await hass.async_block_till_done()
    _assert_cost(hass, 2.0, meter_cost_id)


async def test_utility_meter_cost_sensor_exposes_last_reset(hass: HomeAssistant) -> None:
    """A resetting per-meter cost sensor exposes last_reset, advancing it on each cycle reset."""
    mock_sensors_in_registry(hass, energy_entities=["sensor.existing_energy"])
    await run_powercalc_setup(
        hass,
        _cost_sensor_config(
            {
                CONF_CREATE_COST_SENSOR: True,
                CONF_CREATE_UTILITY_METERS: True,
                CONF_UTILITY_METER_TYPES: [DAILY],
            },
        ),
        {CONF_ENERGY_PRICE: 0.25},
    )

    meter_cost_id = "sensor.sensor_existing_energy_daily_cost"
    meter_id = "sensor.existing_energy_daily"

    # A freshly created resetting cost sensor initializes last_reset immediately.
    initial = dt_util.parse_datetime(hass.states.get(meter_cost_id).attributes[ATTR_LAST_RESET])
    assert initial is not None

    # Drive some consumption so the cost sensor has a baseline before the cycle reset.
    for value in ("10", "20"):
        await set_states(hass, [("sensor.existing_energy", value, _KWH)])

    hass.states.async_set(meter_id, "0", _KWH)  # meter reset -> new cycle
    await hass.async_block_till_done()

    after_reset = dt_util.parse_datetime(hass.states.get(meter_cost_id).attributes[ATTR_LAST_RESET])
    assert after_reset is not None
    assert after_reset >= initial


async def test_lifetime_cost_sensor_has_no_last_reset(hass: HomeAssistant) -> None:
    """A lifetime (non-resetting) cost sensor accumulates monotonically and sets no last_reset."""
    mock_restore_cache(hass, [State("sensor.test_cost", "1", {ATTR_LAST_RESET: "2024-01-01T00:00:00+00:00"})])
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE: 0.25})

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])

    cost_state = hass.states.get("sensor.test_cost")
    assert cost_state
    assert ATTR_LAST_RESET not in cost_state.attributes


async def test_utility_meter_cost_sensor_restores_last_reset(hass: HomeAssistant) -> None:
    """A restarted per-meter cost sensor restores its previous last_reset instead of resetting it."""
    restored_reset = "2024-01-01T00:00:00+00:00"
    mock_sensors_in_registry(hass, energy_entities=["sensor.existing_energy"])
    restored_attrs = {"last_energy": "10", ATTR_LAST_RESET: restored_reset}
    mock_restore_cache(
        hass,
        [State("sensor.sensor_existing_energy_daily_cost", "3.0", restored_attrs)],
    )
    await run_powercalc_setup(
        hass,
        _cost_sensor_config(
            {
                CONF_CREATE_COST_SENSOR: True,
                CONF_CREATE_UTILITY_METERS: True,
                CONF_UTILITY_METER_TYPES: [DAILY],
            },
        ),
        {CONF_ENERGY_PRICE: 0.25},
    )

    assert_entity_state(hass, "sensor.sensor_existing_energy_daily_cost", attributes={ATTR_LAST_RESET: restored_reset})


async def test_restore_state(hass: HomeAssistant) -> None:
    """The accumulated cost and last energy baseline are restored across restarts."""
    mock_restore_cache(
        hass,
        [
            State("sensor.test_cost", "5.0", {"last_energy": "100"}),
        ],
    )

    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25},
    )

    _assert_cost(hass, 5.0)

    # last_energy was restored as 100, so only the delta above 100 is priced.
    await set_states(hass, [("sensor.existing_energy", "110", _KWH)])  # +10 kWh * 0.25
    _assert_cost(hass, 7.5)


@pytest.mark.parametrize("reset_energy,cost_after_reset", [("0", 2.5), ("5", 3.75)])
async def test_cost_sensor_handles_energy_reset(
    hass: HomeAssistant, reset_energy: str, cost_after_reset: float
) -> None:
    """A meter reset starts a new energy baseline and charges any energy since the reset."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25},
    )

    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # baseline
    await set_states(hass, [("sensor.existing_energy", "20", _KWH)])  # +10 kWh * 0.25
    _assert_cost(hass, 2.5)

    await set_states(hass, [("sensor.existing_energy", reset_energy, _KWH)])
    _assert_cost(hass, cost_after_reset)

    await set_states(hass, [("sensor.existing_energy", "19", _KWH)])
    _assert_cost(hass, 7.25)


async def test_reset_cost_service(hass: HomeAssistant) -> None:
    """The cost reset service resets accumulated cost and starts from the current energy baseline."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])
    _assert_cost(hass, 2.5)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_RESET_COST,
        {ATTR_ENTITY_ID: "sensor.test_cost"},
        blocking=True,
    )

    _assert_cost(hass, 0)
    cost_state = hass.states.get("sensor.test_cost")
    assert cost_state
    assert cost_state.attributes["last_energy"] == "10"
    # Resetting to zero stamps last_reset so long-term statistics don't read a negative drop.
    assert cost_state.attributes.get(ATTR_LAST_RESET) is not None

    await set_states(hass, [("sensor.existing_energy", "12", _KWH)])
    _assert_cost(hass, 0.5)


async def test_calibrate_cost_service(hass: HomeAssistant) -> None:
    """The cost calibrate service sets accumulated cost and starts from the current energy baseline."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25},
    )

    await set_states(hass, [("sensor.existing_energy", "0", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])

    await hass.services.async_call(
        DOMAIN,
        SERVICE_CALIBRATE_COST,
        {ATTR_ENTITY_ID: "sensor.test_cost", "value": "7"},
        blocking=True,
    )

    _assert_cost(hass, 7)
    assert_entity_state(hass, "sensor.test_cost", attributes={"last_energy": "10"})

    await set_states(hass, [("sensor.existing_energy", "12", _KWH)])
    _assert_cost(hass, 7.5)


@pytest.mark.parametrize(
    "service,service_data,expected_cost", [(SERVICE_RESET_COST, {}, 0), (SERVICE_CALIBRATE_COST, {"value": "10"}, 10)]
)
async def test_cost_service_requires_known_currency(
    hass: HomeAssistant, service: str, service_data: dict[str, str], expected_cost: int
) -> None:
    """A service cannot publish a total in a provisional currency."""
    cost_id = "sensor.test_cost"
    price_id = "sensor.energy_price"
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE_SENSOR: price_id})
    data = {ATTR_ENTITY_ID: cost_id, **service_data}
    with pytest.raises(HomeAssistantError, match="Wait for the price sensor to determine the currency"):
        await hass.services.async_call(DOMAIN, service, data, blocking=True)
    assert_entity_state(hass, cost_id, STATE_UNKNOWN)

    await set_states(hass, [(price_id, "0.20", {ATTR_UNIT_OF_MEASUREMENT: "USD/kWh"})])
    await hass.services.async_call(DOMAIN, service, data, blocking=True)
    _assert_cost(hass, expected_cost)
    assert_entity_state(hass, cost_id, attributes={ATTR_UNIT_OF_MEASUREMENT: "USD"})


async def test_cost_sensor_ignores_invalid_energy_states(hass: HomeAssistant) -> None:
    """Unavailable, unknown and non-numeric energy states do not affect the cost."""
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25},
    )

    await set_states(hass, [("sensor.existing_energy", "10", _KWH)])  # baseline
    await set_states(hass, [("sensor.existing_energy", "unavailable", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "unknown", _KWH)])
    await set_states(hass, [("sensor.existing_energy", "not_a_number", _KWH)])
    _assert_cost(hass, 0)

    await set_states(hass, [("sensor.existing_energy", "15", _KWH)])  # +5 kWh * 0.25
    _assert_cost(hass, 1.25)


async def test_restore_invalid_state(hass: HomeAssistant) -> None:
    """An invalid restored state falls back to zero."""
    mock_restore_cache(
        hass,
        [
            State("sensor.test_cost", "invalid"),
        ],
    )

    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {CONF_ENERGY_PRICE: 0.25},
    )

    _assert_cost(hass, 0)


async def test_no_cost_sensor_without_price(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No cost sensor is created when no energy price is configured."""
    caplog.set_level(logging.WARNING)
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True},
        {},
    )
    assert hass.states.get("sensor.test_cost") is None
    assert "no energy price is configured" in caplog.text


async def test_cost_sensor_name_derived_from_source(hass: HomeAssistant) -> None:
    """When no name is configured the cost sensor name is derived from the source entity."""
    mock_sensors_in_registry(hass, energy_entities=["sensor.existing_energy"])
    await run_powercalc_setup(
        hass,
        {
            CONF_ENTITY_ID: "sensor.dummy",
            CONF_MODE: CalculationStrategy.FIXED,
            CONF_FIXED: {CONF_POWER: 50},
            CONF_ENERGY_SENSOR_ID: "sensor.existing_energy",
            CONF_CREATE_COST_SENSOR: True,
            CONF_IGNORE_UNAVAILABLE_STATE: True,
        },
        {CONF_ENERGY_PRICE: 0.25},
    )
    assert hass.states.get("sensor.dummy_cost") is not None


async def test_cost_sensor_reuses_existing_entity_id(hass: HomeAssistant) -> None:
    """An already registered cost sensor entity id is reused."""
    mock_entities_in_registry(
        hass,
        {
            "sensor.existing_energy": {"unique_id": "sensor.existing_energy", "device_class": SensorDeviceClass.ENERGY},
            "sensor.preexisting_cost": {"unique_id": "sensor.existing_energy_cost", "platform": DOMAIN},
        },
    )
    await run_powercalc_setup(
        hass,
        _cost_sensor_config({CONF_CREATE_COST_SENSOR: True}),
        {CONF_ENERGY_PRICE: 0.25},
    )
    assert hass.states.get("sensor.preexisting_cost") is not None


async def test_cost_sensor_for_custom_group(hass: HomeAssistant) -> None:
    """A cost sensor is created for a custom group energy sensor."""
    await set_states(hass, [("input_boolean.test1", STATE_ON), ("input_boolean.test2", STATE_ON)])
    await run_powercalc_setup(
        hass,
        {
            CONF_CREATE_GROUP: "TestGroup",
            CONF_CREATE_COST_SENSOR: True,
            CONF_ENTITIES: [
                get_simple_fixed_config("input_boolean.test1", 10),
                get_simple_fixed_config("input_boolean.test2", 50),
            ],
        },
        {CONF_ENERGY_PRICE: 0.25},
    )
    assert hass.states.get("sensor.testgroup_cost") is not None


async def test_cost_sensor_for_subtract_group(hass: HomeAssistant) -> None:
    """A cost sensor is created for a subtract group energy sensor."""
    await set_states(hass, [("sensor.a_power", 100), ("sensor.b_power", 20)])
    await run_powercalc_setup(
        hass,
        {
            CONF_CREATE_GROUP: "Test",
            CONF_GROUP_TYPE: GroupType.SUBTRACT,
            CONF_ENTITY_ID: "sensor.a_power",
            CONF_SUBTRACT_ENTITIES: ["sensor.b_power"],
            CONF_CREATE_COST_SENSOR: True,
        },
        {CONF_ENERGY_PRICE: 0.25},
    )
    assert hass.states.get("sensor.test_cost") is not None


async def test_cost_sensors_for_tracked_untracked_group(hass: HomeAssistant) -> None:
    """Cost sensors are created for both the tracked and untracked energy sensors."""
    hass.data[DOMAIN] = {DOMAIN_CONFIG: {CONF_ENERGY_PRICE: 0.25}}
    factory = TrackedPowerSensorFactory(
        hass,
        MockConfigEntry(),
        {
            CONF_UNIQUE_ID: "abc",
            CONF_GROUP_TYPE: GroupType.TRACKED_UNTRACKED,
            CONF_GROUP_TRACKED_POWER_ENTITIES: ["sensor.1_power", "sensor.2_power", "sensor.main_power"],
            CONF_MAIN_POWER_SENSOR: "sensor.main_power",
            CONF_CREATE_ENERGY_SENSOR: True,
            CONF_CREATE_COST_SENSOR: True,
        },
    )
    sensors = await factory.create_tracked_untracked_group_sensors()

    cost_sensors = [sensor for sensor in sensors if isinstance(sensor, CostSensor)]
    assert {sensor.entity_id for sensor in cost_sensors} == {"sensor.tracked_cost", "sensor.untracked_cost"}


async def test_confirm_currency_archives_statistics(hass: HomeAssistant, recorder_mock: Recorder) -> None:
    await hass.async_start()
    recorder_mock.engine.echo = False
    assert await async_setup_component(hass, "sensor", {})
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE: 0.25})
    cost_id = "sensor.test_cost"
    energy_id = "sensor.existing_energy"
    start = get_start_time(dt_util.utcnow()) + timedelta(minutes=5)
    with freeze_time(start) as freezer:
        await set_states(hass, [(energy_id, "0", _KWH)])
        await set_states(hass, [(energy_id, "4", _KWH)])
        freezer.move_to(start + timedelta(minutes=1))
        await set_states(hass, [(energy_id, "12", _KWH)])
        await async_wait_recording_done(hass)
        freezer.move_to(start + timedelta(minutes=5))
        do_adhoc_statistics(hass, start=start)
        await async_wait_recording_done(hass)
        await hass.config.async_update(currency="USD")
        await hass.async_block_till_done()
        assert_entity_state(hass, cost_id, STATE_UNAVAILABLE)
        await set_states(hass, [(energy_id, "20", _KWH)])
        response = await hass.services.async_call(
            DOMAIN,
            "change_cost_currency",
            {"currency": "usd", "value": "10"},
            target={ATTR_ENTITY_ID: cost_id},
            blocking=True,
            return_response=True,
        )
        archive = response["archives"][cost_id]
        assert_entity_state(hass, cost_id, attributes={ATTR_UNIT_OF_MEASUREMENT: "USD"})
        assert ATTR_LAST_RESET not in hass.states.get(cost_id).attributes
        _assert_cost(hass, 10)
        freezer.move_to(start + timedelta(minutes=6))
        await set_states(hass, [(energy_id, "24", _KWH)])
        await async_wait_recording_done(hass)
        freezer.move_to(start + timedelta(minutes=10))
        do_adhoc_statistics(hass, start=start + timedelta(minutes=5))
        await async_wait_recording_done(hass)
    metadata = await hass.async_add_executor_job(get_metadata, hass)
    assert archive.startswith("powercalc.test_cost_archive_eur_")
    assert archive not in await hass.async_add_executor_job(validate_statistics, hass)
    assert metadata[archive][1]["unit_of_measurement"] == "EUR"
    assert metadata[cost_id][1]["unit_of_measurement"] == "USD"
    rows = await hass.async_add_executor_job(
        lambda: statistics_during_period(hass, start, statistic_ids={cost_id, archive}, period="5minute")
    )
    assert rows[archive][-1]["state"] == 3
    assert rows[cost_id][-1]["state"] == 11
    history = await hass.async_add_executor_job(
        lambda: get_significant_states(hass, start, start + timedelta(minutes=10), [cost_id, archive])
    )
    for entity_id, currency in [(archive, "EUR"), (cost_id, "USD")]:
        units = {
            state.attributes[ATTR_UNIT_OF_MEASUREMENT]
            for state in history[entity_id]
            if state.state not in {STATE_UNAVAILABLE, STATE_UNKNOWN}
        }
        assert units == {currency}


async def test_device_and_daily_cost_keep_their_ids_and_reset_schedule(hass: HomeAssistant) -> None:
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True, CONF_CREATE_UTILITY_METERS: True, CONF_UTILITY_METER_TYPES: [DAILY]},
        {CONF_ENERGY_PRICE_SENSOR: "sensor.tariff"},
    )
    await set_states(hass, [("sensor.tariff", "0.25")])
    for reading in ("0", "10", "20"):
        await set_states(hass, [("sensor.existing_energy", reading, _KWH)], block_count=2)
    cost_ids = ["sensor.test_cost", "sensor.sensor_existing_energy_daily_cost"]
    await hass.config.async_update(currency="USD")
    await hass.async_block_till_done()
    for cost_id in cost_ids:
        assert_entity_state(hass, cost_id, STATE_UNAVAILABLE)
    await hass.services.async_call(
        DOMAIN, "change_cost_currency", {ATTR_ENTITY_ID: cost_ids, "currency": "USD", "value": "5"}, blocking=True
    )
    for cost_id in cost_ids:
        _assert_cost(hass, 5, cost_id)
        assert_entity_state(hass, cost_id, attributes={ATTR_UNIT_OF_MEASUREMENT: "USD"})
    await set_states(hass, [("sensor.existing_energy_daily", "0", _KWH)])
    _assert_cost(hass, 5, cost_ids[0])
    _assert_cost(hass, 0, cost_ids[1])


async def test_archiving_failure_leaves_cost_recoverable(
    hass: HomeAssistant, recorder_mock: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await hass.async_start()
    await _setup_cost_sensor(hass, {CONF_CREATE_COST_SENSOR: True}, {CONF_ENERGY_PRICE_SENSOR: "sensor.tariff"})
    price_id = "sensor.tariff"
    energy_id = "sensor.existing_energy"
    cost_id = "sensor.test_cost"
    await set_states(hass, [(price_id, "0.2", {ATTR_UNIT_OF_MEASUREMENT: "EUR/kWh"})])
    await set_states(hass, [(energy_id, "0", _KWH)])
    await set_states(hass, [(energy_id, "10", _KWH)])
    await set_states(hass, [(price_id, "0.3", {ATTR_UNIT_OF_MEASUREMENT: "USD/kWh"})])
    sensor = next(p.entities[cost_id] for p in async_get_platforms(hass, DOMAIN) if cost_id in p.entities)
    with pytest.raises(HomeAssistantError, match="Confirm the currency"):
        sensor.async_reset()
    with pytest.raises(HomeAssistantError, match="Confirm the currency"):
        await sensor.async_calibrate("100")

    data = {ATTR_ENTITY_ID: cost_id, "currency": "USD"}

    async def change() -> None:
        await hass.services.async_call(DOMAIN, "change_cost_currency", data, blocking=True)

    with (
        patch.dict(sys.modules, {cost_history.__name__: None}),
        pytest.raises(HomeAssistantError, match="Recorder version cannot archive"),
    ):
        await change()

    for failure, message in (
        (None, "History archive already exists"),
        (OperationalError("update", {}, Exception()), "Recorder could not archive"),
        (TypeError("signature changed"), "Recorder version cannot archive"),
        (AttributeError("method removed"), "Recorder version cannot archive"),
    ):
        with (
            patch.object(
                type(recorder_mock.states_meta_manager),
                "update_metadata",
                return_value=False,
                side_effect=failure,
            ),
            pytest.raises(HomeAssistantError, match=message),
        ):
            await change()
        assert_entity_state(hass, cost_id, STATE_UNAVAILABLE)
        assert sensor.extra_restore_state_data.cost == 2

    entered, finish = asyncio.Event(), asyncio.Event()
    archive = cost_history.async_archive_cost_history

    async def delayed(hass: HomeAssistant, entity_id: str, currency: str) -> str:
        entered.set()
        await finish.wait()
        return await archive(hass, entity_id, currency)

    monkeypatch.setattr(cost_history, "async_archive_cost_history", delayed)
    changing = asyncio.create_task(change())
    await entered.wait()
    with pytest.raises(HomeAssistantError, match="already in progress"):
        await change()
    # Process meter and price events without waiting for the outstanding service call.
    hass.states.async_set(energy_id, "15", _KWH)
    hass.states.async_set(price_id, "0.4", {ATTR_UNIT_OF_MEASUREMENT: "USD/kWh"})
    await asyncio.sleep(0)
    finish.set()
    await changing
    _assert_cost(hass, 0)
    await set_states(hass, [(energy_id, "20", _KWH)])
    _assert_cost(hass, 2)


async def test_partial_currency_change_reports_completed_targets(
    hass: HomeAssistant,
    recorder_mock: Recorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await hass.async_start()
    await _setup_cost_sensor(
        hass,
        {CONF_CREATE_COST_SENSOR: True, CONF_CREATE_UTILITY_METERS: True, CONF_UTILITY_METER_TYPES: [DAILY]},
        {CONF_ENERGY_PRICE: 0.25},
    )
    for reading in ("0", "10", "20"):
        await set_states(hass, [("sensor.existing_energy", reading, _KWH)], block_count=2)
    meter_cost_id = "sensor.sensor_existing_energy_daily_cost"
    cost_id = "sensor.test_cost"
    await hass.config.async_update(currency="USD")
    await hass.async_block_till_done()

    archive = cost_history.async_archive_cost_history

    async def fail_second(hass: HomeAssistant, entity_id: str, currency: str) -> str:
        if entity_id == meter_cost_id:
            raise RuntimeError("Recorder could not archive cost history")
        return await archive(hass, entity_id, currency)

    monkeypatch.setattr(cost_history, "async_archive_cost_history", fail_second)
    with pytest.raises(
        HomeAssistantError,
        match=rf"Currency changed for {cost_id}.*Could not change currency for {meter_cost_id}.*Recorder",
    ):
        await hass.services.async_call(
            DOMAIN,
            "change_cost_currency",
            {"currency": "USD"},
            target={ATTR_ENTITY_ID: [cost_id, meter_cost_id]},
            blocking=True,
        )
    assert_entity_state(hass, cost_id, attributes={ATTR_UNIT_OF_MEASUREMENT: "USD"})
    assert_entity_state(hass, meter_cost_id, STATE_UNAVAILABLE)
