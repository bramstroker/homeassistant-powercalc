from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import partial
import logging

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_NAME,
    CONF_UNIQUE_ID,
    CURRENCY_DOLLAR,
    CURRENCY_EURO,
    EVENT_CORE_CONFIG_UPDATE,
    UnitOfEnergy,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback, split_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from custom_components.powercalc.common import SourceEntity, create_source_entity
from custom_components.powercalc.const import (
    ATTR_LAST_RESET,
    CONF_COST,
    CONF_COST_SENSOR_PRECISION,
    CONF_ENERGY_PRICE,
    CONF_ENERGY_PRICE_MULTIPLIER,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_ENERGY_PRICE_SURCHARGE,
    CONF_ENERGY_SENSOR_ID,
    CONF_FOLLOW_DEVICE_NAME,
    DATA_UNCONFIRMED_COST_SENSORS,
    DEFAULT_COST_SENSOR_PRECISION,
    DOMAIN,
    DOMAIN_CONFIG,
    ENERGY_COUNTER_RESET_THRESHOLD,
    ISSUE_COST_CURRENCY_UNCONFIRMED,
    SensorKind,
)
from custom_components.powercalc.device_binding import assign_device_to_entities
from custom_components.powercalc.device_naming import DeviceName, should_follow_device_name
from custom_components.powercalc.entity import BaseEntity
from custom_components.powercalc.sensor_naming import COST_NAMING
from custom_components.powercalc.unit import convert_to_decimal, parse_decimal

from .energy import EnergySensor, resolve_existing_energy_sensor
from .utility_meter import VirtualUtilityMeter

ATTR_CURRENCY_CODE = "currency_code"
ATTR_LAST_ENERGY = "last_energy"
ATTR_PRICE_CURRENCY_CONFLICT = "price_currency_conflict"
EURO_CURRENCY_CODE = "EUR"

# These symbols can denote multiple currencies. Use the configured currency to resolve them.
_LOCAL_CURRENCY_SYMBOLS = {
    CURRENCY_DOLLAR: {"AUD", "CAD", "HKD", "MXN", "NZD", "SGD", "USD"},
    "£": {"FKP", "GBP", "GIP", "SHP"},
    "kr": {"DKK", "ISK", "NOK", "SEK"},
}

_LOGGER = logging.getLogger(__name__)


def _parse_scaled(state: State | None, unit_to_factor: Callable[[str | None], Decimal]) -> Decimal | None:
    """Parse a numeric state into a Decimal, scaled by a factor derived from its unit.

    Both energy amounts (converted to kWh) and prices (converted to per kWh) are parsed this
    way; ``unit_to_factor`` maps the state's unit of measurement to the multiplier to apply.
    """
    value = parse_decimal(state)
    if value is None or not value.is_finite():
        return None
    assert state is not None  # a parsed value implies the state is present and numeric
    return value * unit_to_factor(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))


def _to_kwh_factor(unit: str | None) -> Decimal:
    """Return the multiplier to convert an energy value expressed in `unit` to kWh.

    Falls back to 1 (assume kWh) when the unit is missing or not a recognizable energy unit.
    """
    if not unit or unit == UnitOfEnergy.KILO_WATT_HOUR:
        return Decimal(1)
    if (factor := convert_to_decimal(1, unit, UnitOfEnergy.KILO_WATT_HOUR)) is not None:
        return factor
    _LOGGER.warning("Cannot convert energy unit '%s' to kWh, assuming kWh", unit)
    return Decimal(1)


def _price_per_kwh_factor(unit: str | None) -> Decimal:
    """Return the multiplier that converts a price value to a price per kWh.

    Price sensors express their unit as ``<currency>/<energy>`` (for example ``EUR/MWh``).
    The energy denominator determines how the raw value maps to a per-kWh price, e.g.
    ``EUR/MWh`` -> value * 0.001 and ``EUR/Wh`` -> value * 1000. Falls back to 1 (assume the
    value is already per kWh) when there is no denominator or it is not a recognizable unit.
    """
    if not unit or "/" not in unit:
        return Decimal(1)
    denominator = unit.rsplit("/", 1)[-1].strip()
    if not denominator or denominator == UnitOfEnergy.KILO_WATT_HOUR:
        return Decimal(1)
    if (factor := convert_to_decimal(1, UnitOfEnergy.KILO_WATT_HOUR, denominator)) is not None:
        return factor
    _LOGGER.warning("Cannot convert energy price unit '%s' to a per-kWh price, assuming per kWh", unit)
    return Decimal(1)


def _currency_from_price_unit(unit: str | None) -> str | None:
    """Derive the monetary unit from an energy price sensor's unit of measurement.

    Price sensors typically express their unit as ``<currency>/kWh`` (for example
    ``EUR/kWh`` or ``€/kWh``). The part before the slash is the currency the cost is
    denominated in. Returns None when no currency can be determined.
    """
    if not unit:
        return None
    currency = unit.split("/", 1)[0].strip()
    if currency == CURRENCY_EURO:
        return EURO_CURRENCY_CODE
    return currency or None


@dataclass(frozen=True, slots=True)
class PriceConfig:
    """The resolved energy price configuration for a single cost sensor."""

    fixed_price: Decimal | None = None
    price_entity_id: str | None = None
    surcharge: Decimal = Decimal(0)
    multiplier: Decimal = Decimal(1)

    @property
    def has_price_source(self) -> bool:
        """Return whether a price source (fixed price or price sensor) is configured."""
        return self.fixed_price is not None or bool(self.price_entity_id)

    def effective_price(self, price: Decimal) -> Decimal:
        """Apply the surcharge and multiplier to a raw price per kWh."""
        return (price + self.surcharge) * self.multiplier


def resolve_price_config(hass: HomeAssistant, sensor_config: ConfigType) -> PriceConfig:
    """Resolve the energy price for a sensor, preferring its own config over the global one.

    The price source is resolved as a whole: a sensor which defines a fixed price or a price
    sensor of its own fully replaces the globally configured price source, rather than mixing
    the two. The surcharge and multiplier are independent and fall back to the global value
    individually.
    """
    global_config: ConfigType = hass.data[DOMAIN].get(DOMAIN_CONFIG, {})

    if CONF_ENERGY_PRICE in sensor_config or CONF_ENERGY_PRICE_SENSOR in sensor_config:
        fixed_price = sensor_config.get(CONF_ENERGY_PRICE)
        price_entity_id = sensor_config.get(CONF_ENERGY_PRICE_SENSOR)
    else:
        fixed_price = global_config.get(CONF_ENERGY_PRICE)
        price_entity_id = global_config.get(CONF_ENERGY_PRICE_SENSOR)

    def resolve(key: str, default: float) -> Decimal:
        value = sensor_config.get(key, global_config.get(key))
        return Decimal(str(default if value is None else value))

    return PriceConfig(
        fixed_price=Decimal(str(fixed_price)) if fixed_price is not None else None,
        price_entity_id=price_entity_id,
        surcharge=resolve(CONF_ENERGY_PRICE_SURCHARGE, 0),
        multiplier=resolve(CONF_ENERGY_PRICE_MULTIPLIER, 1),
    )


def create_cost_sensor(
    hass: HomeAssistant,
    sensor_config: ConfigType,
    energy_sensor: EnergySensor | VirtualUtilityMeter,
    source_entity: SourceEntity | None = None,
    name: str | None = None,
    reset_on_source_reset: bool = False,
    unique_id: str | None = None,
) -> CostSensor | None:
    """Create a cost sensor tracking the cost of the given energy sensor.

    The energy sensor can be a regular energy sensor or a utility meter. The energy price is
    taken from the sensor configuration when it defines one, otherwise from the global
    configuration, either as a fixed price or a price sensor. When no price is configured,
    no cost sensor is created. A ``unique_id`` can be provided to override the id derived
    from the energy sensor (used for standalone cost sensor config entries).
    """
    price_config = resolve_price_config(hass, sensor_config)
    if not price_config.has_price_source:
        _LOGGER.warning(
            "Cost sensor creation is enabled but no energy price is configured. "
            "Define `energy_price` or `energy_price_sensor` on the sensor itself "
            "or in the global powercalc configuration",
        )
        return None

    cost_name = COST_NAMING.generate_name(sensor_config, source_entity, name=name)
    id_base = name
    if isinstance(energy_sensor, VirtualUtilityMeter):
        # The meter ID includes the cycle and tariff and can differ from its display name.
        _, id_base = split_entity_id(energy_sensor.entity_id)
    if unique_id is None and energy_sensor.unique_id is not None:
        unique_id = f"{energy_sensor.unique_id}_cost"
    entity_id = COST_NAMING.generate_entity_id(
        hass,
        sensor_config,
        source_entity,
        object_id=id_base,
        unique_id=unique_id,
    )

    _LOGGER.debug(
        "Creating cost sensor (entity_id=%s, source_entity=%s, %s)",
        entity_id,
        energy_sensor.entity_id,
        price_config,
    )

    cost_sensor = CostSensor(
        source_energy_entity=energy_sensor.entity_id,
        entity_id=entity_id,
        unique_id=unique_id,
        name=cost_name,
        sensor_config=sensor_config,
        price_config=price_config,
        reset_on_source_reset=reset_on_source_reset,
    )
    if isinstance(energy_sensor, VirtualUtilityMeter) and energy_sensor.device_name is not None:
        meter_name = energy_sensor.device_name
        cost_sensor.device_name = DeviceName(f"{meter_name.translation_key}_cost", meter_name.placeholders)
    return cost_sensor


def create_cost_sensor_for_energy_entity(
    hass: HomeAssistant, sensor_config: ConfigType, config_entry: ConfigEntry | None
) -> CostSensor | None:
    """Create a standalone cost sensor tracking an existing (non-powercalc) energy sensor.

    The tracked energy sensor is read from the ``cost`` block (YAML) or the flat
    ``energy_sensor_id`` key (GUI config entry).
    """
    cost_config = sensor_config.get(CONF_COST, {})
    energy_sensor_id = cost_config.get(CONF_ENERGY_SENSOR_ID) or sensor_config[CONF_ENERGY_SENSOR_ID]
    energy_sensor = resolve_existing_energy_sensor(hass, energy_sensor_id)
    # In YAML the name is optional, fall back to the name of the tracked energy sensor.
    name = sensor_config.get(CONF_NAME) or energy_sensor.name
    cost_sensor = create_cost_sensor(
        hass,
        sensor_config,
        energy_sensor,
        name=name,
        unique_id=sensor_config.get(CONF_UNIQUE_ID),
    )
    if cost_sensor and hass.data[DOMAIN][DOMAIN_CONFIG].get(CONF_FOLLOW_DEVICE_NAME):
        source = create_source_entity(energy_sensor_id, hass)
        if should_follow_device_name(hass, sensor_config, config_entry, source):
            assign_device_to_entities(hass, config_entry, [cost_sensor], source, sensor_config)
            cost_sensor.enable_device_naming()
    return cost_sensor


class CostSensor(BaseEntity, RestoreEntity, SensorEntity):
    """Cost sensor, accumulating the cost of the energy consumed at price-at-consumption."""

    sensor_kind = SensorKind.COST
    device_name: DeviceName | None = DeviceName("cost")
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class: SensorStateClass | None = SensorStateClass.TOTAL
    _attr_should_poll = False
    _attr_translation_key = "cost"
    _unrecorded_attributes = frozenset({ATTR_CURRENCY_CODE, ATTR_LAST_ENERGY, ATTR_PRICE_CURRENCY_CONFLICT})

    def __init__(
        self,
        source_energy_entity: str,
        entity_id: str,
        sensor_config: ConfigType,
        name: str | None = None,
        unique_id: str | None = None,
        price_config: PriceConfig | None = None,
        reset_on_source_reset: bool = False,
    ) -> None:
        self._source_energy_entity = source_energy_entity
        self._sensor_config = sensor_config
        self._reset_on_source_reset = reset_on_source_reset
        self._attr_name = name
        self._attr_unique_id = unique_id
        self._attr_native_unit_of_measurement = None
        self._price_config = price_config or PriceConfig()
        self._price_entity_id = self._price_config.price_entity_id
        self._rounding_digits = int(sensor_config.get(CONF_COST_SENSOR_PRECISION, DEFAULT_COST_SENSOR_PRECISION))
        self._attr_suggested_display_precision = self._rounding_digits
        # A provisional zero could start a series in the wrong currency in Recorder.
        self._total_cost: Decimal | None = None
        self._total_currency: str | None = None
        self._last_energy: Decimal | None = None
        self._current_price: Decimal | None = None
        self._conflicting_currency: str | None = None
        self._confirmation_issue_id: str | None = None
        # Only a resetting (per utility meter cycle) sensor uses last_reset; a lifetime cost
        # sensor accumulates monotonically and leaves it None.
        self._attr_last_reset: datetime | None = None
        self.entity_id = entity_id

    async def async_added_to_hass(self) -> None:
        """Restore state and start tracking the source energy and price sensors."""
        await super().async_added_to_hass()

        await self._async_restore_total()
        self._update_price(self._read_price_state())
        self._update_currency_issue()
        self.async_on_remove(partial(ir.async_delete_issue, self.hass, DOMAIN, self._currency_issue_id))
        self.async_on_remove(self._withdraw_currency_confirmation)
        self.async_on_remove(self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self._handle_config_change))

        if self._price_entity_id is not None:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass,
                    [self._price_entity_id],
                    self._handle_price_state_change,
                ),
            )

        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                [self._source_energy_entity],
                self._handle_energy_state_change,
            ),
        )

    async def _async_restore_total(self) -> None:
        state = await self.async_get_last_state()
        attributes = state.attributes if state is not None else {}
        self._last_energy = parse_decimal(attributes.get(ATTR_LAST_ENERGY))
        if self._reset_on_source_reset:
            self._attr_last_reset = dt_util.parse_datetime(attributes.get(ATTR_LAST_RESET) or "") or dt_util.utcnow()

        total = parse_decimal(state)
        if total is None:
            return
        unit = _currency_from_price_unit(attributes.get(ATTR_UNIT_OF_MEASUREMENT))
        saved_currency = attributes.get(ATTR_CURRENCY_CODE)
        conflict = attributes.get(ATTR_PRICE_CURRENCY_CONFLICT)
        uses_fallback_currency = unit == self.hass.config.currency
        has_no_meter_reading = ATTR_LAST_ENERGY not in attributes
        # Older versions could publish a zero in the HA currency before any meter reading.
        is_placeholder = saved_currency is None and uses_fallback_currency and has_no_meter_reading and conflict is None
        if total == 0 and (unit is None or is_placeholder):
            return
        self._total_cost = total
        self._attr_native_unit_of_measurement = unit
        if unit is None:
            # Keep the amount restorable without starting a unitless statistics series.
            self._attr_state_class = None
        else:
            # An ambiguous legacy symbol alone does not establish an ISO currency code.
            self._total_currency = saved_currency or unit
            self._conflicting_currency = conflict

    @callback
    def _handle_energy_state_change(self, event: Event[EventStateChangedData]) -> None:
        if self._track_energy(event.data["new_state"]):
            self.async_write_ha_state()

    @callback
    def _handle_price_state_change(self, event: Event[EventStateChangedData]) -> None:
        self._change_price(event.data["new_state"])

    @callback
    def _handle_config_change(self, event: Event) -> None:
        if "currency" in event.data:
            self._change_price(self._read_price_state())

    def _read_price_state(self) -> State | None:
        return self.hass.states.get(self._price_entity_id) if self._price_entity_id is not None else None

    def _change_price(self, price_state: State | None) -> None:
        """Settle any outstanding consumption at the previous price before switching."""
        settled = (
            self._current_price is not None
            and self._conflicting_currency is None
            and self._track_energy(self.hass.states.get(self._source_energy_entity))
        )
        if self._update_price(price_state) or settled:
            self.async_write_ha_state()

    def _update_price(self, price_state: State | None) -> bool:
        """Update the price and report whether to publish a change in currency or conflict state."""
        self._current_price = None
        if self._price_entity_id is None:
            price = self._price_config.fixed_price
        else:
            price = _parse_scaled(price_state, _price_per_kwh_factor)

        unit = price_state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if price_state is not None else None
        price_unit = _currency_from_price_unit(unit)
        if price is None and price_unit is None:
            return False
        configured_currency = self.hass.config.currency
        price_unit = price_unit or configured_currency
        currency = price_unit
        if configured_currency in _LOCAL_CURRENCY_SYMBOLS.get(price_unit, ()):
            currency = configured_currency
        total_currency = self._total_currency
        if total_currency is not None and currency != total_currency:
            return self._flag_currency_conflict(currency, total_currency)
        if price is None:
            return False

        self._current_price = self._price_config.effective_price(price)
        if total_currency is None:
            self._total_currency = currency
            self._attr_native_unit_of_measurement = price_unit
            self._attr_state_class = SensorStateClass.TOTAL
            self._total_cost = self._total_cost or Decimal(0)
            return True
        if self._conflicting_currency is not None:
            # The first available meter reading closes the unpriced interval.
            return self._track_energy(self.hass.states.get(self._source_energy_entity))
        return False

    def _flag_currency_conflict(self, currency: str, total_currency: str) -> bool:
        if self._conflicting_currency == currency:
            return False
        self._conflicting_currency = currency
        self._update_currency_issue()
        _LOGGER.warning(
            "%s: Cost calculation paused because price currency %s differs from total currency %s",
            self.entity_id,
            currency,
            total_currency,
        )
        return True

    @property
    def _currency_issue_id(self) -> str:
        return f"cost_currency_conflict_{self.entity_id}"

    @callback
    def _update_currency_issue(self) -> None:
        price_currency = self._conflicting_currency
        total_currency = self._total_currency
        # A confirmed total still awaits a meter reading when both currencies are equal.
        if price_currency is None or total_currency is None or price_currency == total_currency:
            self._withdraw_currency_confirmation()
            ir.async_delete_issue(self.hass, DOMAIN, self._currency_issue_id)
            return

        if price_currency in _LOCAL_CURRENCY_SYMBOLS.get(total_currency, ()):
            ir.async_delete_issue(self.hass, DOMAIN, self._currency_issue_id)
            self._request_currency_confirmation(total_currency, price_currency)
            return

        self._withdraw_currency_confirmation()
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._currency_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="cost_currency_conflict",
            translation_placeholders={
                "entity_id": self.entity_id,
                "total_currency": total_currency,
                "price_currency": price_currency,
            },
            learn_more_url="https://docs.powercalc.nl/sensor-types/cost-sensor/#how-the-cost-is-calculated",
        )

    def _request_currency_confirmation(self, symbol: str, currency: str) -> None:
        """Add this sensor to the repair shared by all totals with the same symbol and price currency."""
        issue_id = f"{ISSUE_COST_CURRENCY_UNCONFIRMED}_{symbol}_{currency}"
        if self._confirmation_issue_id == issue_id:
            return

        self._withdraw_currency_confirmation()
        self._confirmation_issue_id = issue_id
        affected_sensors = self.hass.data[DOMAIN][DATA_UNCONFIRMED_COST_SENSORS].setdefault(issue_id, set())
        affected_sensors.add(self)
        if len(affected_sensors) > 1:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            data={"symbol": symbol, "currency": currency},
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_COST_CURRENCY_UNCONFIRMED,
            translation_placeholders={"symbol": symbol, "currency": currency},
        )

    @callback
    def _withdraw_currency_confirmation(self) -> None:
        """Leave the shared repair, which disappears with its last affected sensor."""
        issue_id = self._confirmation_issue_id
        if issue_id is None:
            return

        self._confirmation_issue_id = None
        unconfirmed_sensors = self.hass.data[DOMAIN][DATA_UNCONFIRMED_COST_SENSORS]
        unconfirmed_sensors[issue_id].remove(self)
        if not unconfirmed_sensors[issue_id]:
            del unconfirmed_sensors[issue_id]
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @callback
    def confirm_currency(self) -> None:
        """Establish the price currency as the currency of the total and resume from a fresh meter reading."""
        self._total_currency = self._conflicting_currency
        self._update_price(self._read_price_state())
        self._update_currency_issue()
        self.async_write_ha_state()

    def equivalent_currency_units(self) -> dict[str | None, str]:
        """Return the Recorder units equivalent to the total's established currency."""
        unit = self.native_unit_of_measurement
        currency = self._total_currency
        if unit is None or currency is None:
            return {}
        if unit != currency:
            return {currency: unit}
        equivalents: dict[str | None, str] = {}
        if currency == EURO_CURRENCY_CODE:
            equivalents[CURRENCY_EURO] = unit

        for symbol, currencies in _LOCAL_CURRENCY_SYMBOLS.items():
            if currency in currencies:
                equivalents[symbol] = unit
        return equivalents

    def _track_energy(self, energy_state: State | None) -> bool:
        """Track the reading and return whether the cost or its state attributes changed."""
        new_energy = _parse_scaled(energy_state, _to_kwh_factor)
        if energy_state is None or new_energy is None:
            return False

        skipping_cost = self._conflicting_currency is not None
        if not self._apply_energy_reading(energy_state, new_energy, skipping_cost):
            return False
        if skipping_cost and self._current_price is not None:
            self._conflicting_currency = None
            self._update_currency_issue()
        return True

    def _apply_energy_reading(self, energy_state: State, new_energy: Decimal, skipping_cost: bool) -> bool:
        """Apply the meter reading and report whether it changes the cost state or ends a conflict."""
        if self._last_energy is None:
            self._last_energy = new_energy
            return True

        price = self._current_price
        if self._total_cost is None or (price is None and not skipping_cost):
            return False

        delta = new_energy - self._last_energy
        if self._should_reset_cost(energy_state, delta, skipping_cost):
            self._total_cost = Decimal(0)
            self._attr_last_reset = dt_util.utcnow()
        elif delta == 0:
            # An unchanged reading can still establish the baseline for recovery.
            return skipping_cost and price is not None
        elif self._last_energy > new_energy >= self._last_energy * ENERGY_COUNTER_RESET_THRESHOLD:
            # Ignore small downward corrections on lifetime meters.
            return False
        elif not skipping_cost and price is not None:
            self._total_cost += (new_energy if delta < 0 else delta) * price

        self._last_energy = new_energy
        return True

    def _should_reset_cost(self, energy_state: State, delta: Decimal, skipping_cost: bool) -> bool:
        if not self._reset_on_source_reset:
            return False
        if delta < 0:
            return True
        if not skipping_cost:
            return False

        # A new cycle can go unnoticed if the meter passes the old reading during a conflict.
        assert self._attr_last_reset is not None
        source_reset = dt_util.parse_datetime(energy_state.attributes.get(ATTR_LAST_RESET) or "")
        return source_reset is not None and dt_util.as_utc(source_reset) > dt_util.as_utc(self._attr_last_reset)

    @callback
    def async_reset(self) -> None:
        """Reset the cost sensor to zero from the current source energy reading."""
        self._require_known_currency()
        _LOGGER.debug("%s: Reset cost sensor", self.entity_id)
        self._total_cost = Decimal(0)
        self._attr_last_reset = dt_util.utcnow()
        self._set_current_energy_baseline()
        self.async_write_ha_state()

    async def async_calibrate(self, value: str) -> None:
        """Set the cost sensor to the given value from the current source energy reading."""
        self._require_known_currency()
        _LOGGER.debug("%s: Calibrate cost sensor to: %s", self.entity_id, value)
        self._total_cost = Decimal(value)
        self._set_current_energy_baseline()
        self.async_write_ha_state()

    def _require_known_currency(self) -> None:
        if self.native_unit_of_measurement is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cost_currency_pending",
                translation_placeholders={"entity_id": self.entity_id},
            )

    def _set_current_energy_baseline(self) -> None:
        current_energy = _parse_scaled(self.hass.states.get(self._source_energy_entity), _to_kwh_factor)
        if current_energy is not None:
            self._last_energy = current_energy

    @property
    def native_value(self) -> Decimal | None:  # ty: ignore[incompatible-property-override]
        """Return the accumulated cost."""
        if self._total_cost is None:
            return None
        return round(self._total_cost, self._rounding_digits)

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:  # ty: ignore[incompatible-property-override]
        """Return the state attributes of the cost sensor."""
        attributes = {}
        if self._total_currency is not None:
            attributes[ATTR_CURRENCY_CODE] = self._total_currency
        if self._last_energy is not None:
            attributes[ATTR_LAST_ENERGY] = str(self._last_energy)
        if self._conflicting_currency is not None:
            attributes[ATTR_PRICE_CURRENCY_CONFLICT] = self._conflicting_currency
        return attributes or None
