from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import logging

from homeassistant.components.sensor import ATTR_LAST_RESET, SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_NAME,
    CONF_UNIQUE_ID,
    CURRENCY_EURO,
    EVENT_CORE_CONFIG_UPDATE,
    UnitOfEnergy,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.generated.currencies import ACTIVE_CURRENCIES, HISTORIC_CURRENCIES
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from custom_components.powercalc.common import SourceEntity
from custom_components.powercalc.const import (
    CONF_COST,
    CONF_COST_SENSOR_PRECISION,
    CONF_ENERGY_PRICE,
    CONF_ENERGY_PRICE_MULTIPLIER,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_ENERGY_PRICE_SURCHARGE,
    CONF_ENERGY_SENSOR_ID,
    DEFAULT_COST_SENSOR_PRECISION,
    DOMAIN,
    DOMAIN_CONFIG,
)
from custom_components.powercalc.device_naming import DeviceName
from custom_components.powercalc.unit import convert_to_decimal, parse_decimal

from .abstract import (
    BaseEntity,
    generate_cost_sensor_entity_id,
    generate_cost_sensor_name,
)
from .energy import EnergySensor, resolve_existing_energy_sensor
from .utility_meter import VirtualUtilityMeter

COST_ICON = "mdi:cash"
ATTR_LAST_ENERGY = "last_energy"
ATTR_PRICE_CURRENCY_CONFLICT = "price_currency_conflict"
ATTR_STORED_COST = "cost"
EURO_CURRENCY_CODE = "EUR"
CURRENCY_CODES = ACTIVE_CURRENCIES | HISTORIC_CURRENCIES

_LOGGER = logging.getLogger(__name__)


def _parse_scaled(state: State | None, unit_to_factor: Callable[[str | None], Decimal]) -> Decimal | None:
    """Parse a numeric state into a Decimal, scaled by a factor derived from its unit.

    Both energy amounts (converted to kWh) and prices (converted to per kWh) are parsed this
    way; ``unit_to_factor`` maps the state's unit of measurement to the multiplier to apply.
    """
    value = parse_decimal(state)
    if value is None:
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


def currency_from_price_unit(unit: str | None) -> str | None:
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
    if currency == "GBp":  # Pence sterling, one hundredth of a pound.
        return currency
    code = currency.upper()
    if code in CURRENCY_CODES:
        return code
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


@dataclass(frozen=True, slots=True)
class CostSensorExtraStoredData(ExtraStoredData):
    """Preserve cost data hidden from the published state during a currency conflict."""

    cost: Decimal
    last_energy: Decimal | None
    last_reset: datetime | None
    conflicting_currency: str

    def as_dict(self) -> dict[str, str | None]:
        return {
            ATTR_STORED_COST: str(self.cost),
            ATTR_LAST_ENERGY: str(self.last_energy) if self.last_energy is not None else None,
            ATTR_LAST_RESET: self.last_reset.isoformat() if self.last_reset is not None else None,
            ATTR_PRICE_CURRENCY_CONFLICT: self.conflicting_currency,
        }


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

    name_base = name if name is not None else sensor_config.get(CONF_NAME)
    cost_name = generate_cost_sensor_name(sensor_config, name_base, source_entity)
    if unique_id is None and energy_sensor.unique_id is not None:
        unique_id = f"{energy_sensor.unique_id}_cost"
    entity_id = generate_cost_sensor_entity_id(
        hass,
        sensor_config,
        source_entity,
        name=name_base,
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


def create_cost_sensor_for_energy_entity(hass: HomeAssistant, sensor_config: ConfigType) -> CostSensor | None:
    """Create a standalone cost sensor tracking an existing (non-powercalc) energy sensor.

    The tracked energy sensor is read from the ``cost`` block (YAML) or the flat
    ``energy_sensor_id`` key (GUI config entry).
    """
    cost_config = sensor_config.get(CONF_COST, {})
    energy_sensor_id = cost_config.get(CONF_ENERGY_SENSOR_ID) or sensor_config[CONF_ENERGY_SENSOR_ID]
    energy_sensor = resolve_existing_energy_sensor(hass, energy_sensor_id)
    # In YAML the name is optional, fall back to the name of the tracked energy sensor.
    name = sensor_config.get(CONF_NAME) or energy_sensor.name
    return create_cost_sensor(
        hass,
        sensor_config,
        energy_sensor,
        name=name,
        unique_id=sensor_config.get(CONF_UNIQUE_ID),
    )


class CostSensor(BaseEntity, RestoreEntity, SensorEntity):
    """Cost sensor, accumulating the cost of the energy consumed at price-at-consumption."""

    device_name = DeviceName("cost")
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_should_poll = False
    _attr_icon = COST_ICON
    _unrecorded_attributes = frozenset({ATTR_LAST_ENERGY})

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
        self._last_energy: Decimal | None = None
        self._current_price: Decimal | None = None
        self._conflicting_currency: str | None = None
        self._changing_currency = False
        # Only a resetting (per utility meter cycle) sensor uses last_reset; a lifetime cost
        # sensor accumulates monotonically and leaves it None.
        self._attr_last_reset: datetime | None = None
        self.entity_id = entity_id

    async def async_added_to_hass(self) -> None:
        """Restore state and start tracking the source energy and price sensors."""
        await super().async_added_to_hass()
        await self._async_restore_total()

        # Seed the current price and, for a price sensor, track its changes so consumption
        # is always settled at the price that was in effect when it was consumed.
        self._update_price(self._read_price_state())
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
        if (extra_data := await self.async_get_last_extra_data()) is not None:
            attributes = {**attributes, **extra_data.as_dict()}

        self._last_energy = parse_decimal(attributes.get(ATTR_LAST_ENERGY))
        if self._reset_on_source_reset:
            self._attr_last_reset = dt_util.parse_datetime(attributes.get(ATTR_LAST_RESET) or "") or dt_util.utcnow()

        restored_cost = parse_decimal(attributes.get(ATTR_STORED_COST, state))
        if restored_cost is None:
            return

        currency = currency_from_price_unit(attributes.get(ATTR_UNIT_OF_MEASUREMENT))
        if currency is None:
            # A zero without a stored unit does not establish a currency.
            if restored_cost == 0:
                return
            currency = self.hass.config.currency

        self._attr_native_unit_of_measurement = currency
        self._total_cost = restored_cost
        self._conflicting_currency = attributes.get(ATTR_PRICE_CURRENCY_CONFLICT)
        _LOGGER.debug("%s: Restored cost total: %s %s", self.entity_id, restored_cost, currency)

    @callback
    def _handle_energy_state_change(self, event: Event[EventStateChangedData]) -> None:
        """Accumulate cost based on the delta of the energy sensor and the current price."""
        if self._changing_currency:
            return
        new_energy = _parse_scaled(event.data["new_state"], _to_kwh_factor)
        if new_energy is None:
            return

        if self._conflicting_currency is not None:
            self._track_energy_during_conflict(new_energy)
            if self._current_price is not None:
                self._conflicting_currency = None
                self.async_write_ha_state()
            return

        # First reading only establishes a baseline to measure deltas from.
        if self._last_energy is None:
            self._last_energy = new_energy
            return

        self._accumulate(new_energy, self._current_price)

    @callback
    def _handle_price_state_change(self, event: Event[EventStateChangedData]) -> None:
        """Settle the energy consumed so far at the previous price, then adopt the new price."""
        # Recalculate the outstanding energy delta with the previously known price before switching.
        if self._changing_currency:
            return
        if self.available and self._last_energy is not None and self._current_price is not None:
            current_energy = self._read_current_energy()
            if current_energy is not None:
                self._accumulate(current_energy, self._current_price)

        if self._update_price(event.data["new_state"]):
            self.async_write_ha_state()

    @callback
    def _handle_config_change(self, event: Event) -> None:
        if not self._changing_currency and "currency" in event.data and self._update_price(self._read_price_state()):
            self.async_write_ha_state()

    def _read_price_state(self) -> State | None:
        return self.hass.states.get(self._price_entity_id) if self._price_entity_id else None

    def _update_price(self, price_state: State | None) -> bool:
        """Update the tariff and report whether the sensor state needs to be published."""
        currency, price = self._read_tariff(price_state)

        if self._total_cost is not None and currency is not None and currency != self.native_unit_of_measurement:
            return self._reject_price_currency(currency)

        if price is None:
            self._current_price = None
            return False

        self._current_price = self._price_config.effective_price(price)
        if self._conflicting_currency is not None:
            # Keep the previous meter reading until a new reading can reveal a cycle reset.
            if (current_energy := self._read_current_energy()) is None:
                return False
            self._track_energy_during_conflict(current_energy)
            self._conflicting_currency = None
            return True

        if self._total_cost is None:
            self._attr_native_unit_of_measurement = currency
            self._total_cost = Decimal(0)
            return True

        return False

    def _read_tariff(self, price_state: State | None) -> tuple[str | None, Decimal | None]:
        currency: str | None
        if self._price_entity_id is None:
            currency = self.hass.config.currency
            price = self._price_config.fixed_price
        else:
            currency = (
                currency_from_price_unit(price_state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)) if price_state else None
            )
            price = _parse_scaled(price_state, _price_per_kwh_factor)

        if currency is None and price is not None:
            currency = self.hass.config.currency

        return currency, price

    def validate_currency_change(self, currency: str) -> str:
        """Check the requested currency and return the currency of the existing series."""
        if self._changing_currency:
            raise HomeAssistantError(f"{self.entity_id}: Currency change already in progress")

        current_currency, price = self._read_tariff(self._read_price_state())
        energy = self._read_current_energy()
        old_currency = self.native_unit_of_measurement
        if (
            self._conflicting_currency != currency
            or current_currency != currency
            or old_currency is None
            or old_currency == currency
        ):
            raise HomeAssistantError(
                f"{self.entity_id}: The current tariff must conflict with the total and match {currency}"
            )
        if price is None or not price.is_finite() or energy is None or not energy.is_finite():
            raise HomeAssistantError(f"{self.entity_id}: A current tariff and energy reading are required")

        return old_currency

    async def async_change_currency(self, currency: str, balance: Decimal) -> str | None:
        """Archive the previous series and start a balance in the confirmed currency."""
        old_currency = self.validate_currency_change(currency)
        archive_id = None
        if "recorder" in self.hass.config.components:
            try:
                from custom_components.powercalc.service.cost_history import async_archive_cost_history
            except ImportError as err:
                raise HomeAssistantError(
                    "This Home Assistant Recorder version cannot archive Powercalc cost history"
                ) from err

            self._changing_currency = True
            try:
                archive_id = await async_archive_cost_history(self.hass, self.entity_id, old_currency)
            finally:
                self._changing_currency = False
                if archive_id is None:
                    self._update_price(self._read_price_state())
                    self.async_write_ha_state()
        self._attr_native_unit_of_measurement = currency
        self._total_cost = balance
        self._last_energy = self._read_current_energy()
        self._attr_last_reset = dt_util.utcnow() if self._reset_on_source_reset else None
        self._conflicting_currency = None
        self._update_price(self._read_price_state())
        self.async_write_ha_state()
        return archive_id

    def _reject_price_currency(self, currency: str) -> bool:
        self._current_price = None
        if self._conflicting_currency == currency:
            return False
        self._conflicting_currency = currency
        _LOGGER.warning(
            "%s: Cost calculation paused because the price currency %s differs from the total currency %s",
            self.entity_id,
            currency,
            self.native_unit_of_measurement,
        )
        return True

    def _track_energy_during_conflict(self, new_energy: Decimal) -> None:
        """Advance the meter reading and handle cycle resets without charging for the energy."""
        if self._reset_on_source_reset and self._attr_last_reset is not None:
            state = self.hass.states.get(self._source_energy_entity)
            source_reset = dt_util.parse_datetime(state.attributes.get(ATTR_LAST_RESET) or "") if state else None
            if source_reset is not None and source_reset > self._attr_last_reset:
                self._total_cost = Decimal(0)
                self._attr_last_reset = source_reset
                self._last_energy = new_energy
                return
        if self._last_energy is not None and new_energy < self._last_energy:
            if self._reset_on_source_reset:
                self._reset_total()
            elif new_energy >= self._last_energy * Decimal("0.9"):
                return
        self._last_energy = new_energy

    def _accumulate(self, new_energy: Decimal, price: Decimal | None) -> None:
        """Add the cost of the consumed energy at the given price and advance the baseline."""
        # Leave _last_energy untouched when no price is known, so the consumption is
        # priced once a price becomes available again.
        if price is None or self._last_energy is None or self._total_cost is None:
            return

        delta = new_energy - self._last_energy
        if delta == 0:
            return
        if delta < 0:
            if self._reset_on_source_reset:
                # The source (utility meter) reset for a new cycle, start the cost cycle over.
                self._reset_total()
                self._last_energy = new_energy
                self.async_write_ha_state()
                return
            # Match Home Assistant's total_increasing reset threshold. Keep the baseline
            # through small dips so recovery does not charge for the same energy again.
            if new_energy >= self._last_energy * Decimal("0.9"):
                return
            # The energy sensor got reset (e.g. restart or calibrate), treat the new value as the delta.
            delta = new_energy

        self._total_cost += delta * price
        self._last_energy = new_energy
        self.async_write_ha_state()

    @callback
    def async_reset(self) -> None:
        """Reset the cost sensor to zero from the current source energy reading."""
        self._require_known_currency()
        _LOGGER.debug("%s: Reset cost sensor", self.entity_id)
        self._reset_total()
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
        if self._conflicting_currency is not None:
            raise HomeAssistantError(f"{self.entity_id}: Confirm the currency change before setting a balance")
        if self._total_cost is None:
            raise HomeAssistantError(f"{self.entity_id}: Wait for the price sensor to determine the currency")

    def _reset_total(self) -> None:
        self._total_cost = Decimal(0)
        self._attr_last_reset = dt_util.utcnow()

    def _read_current_energy(self) -> Decimal | None:
        return _parse_scaled(self.hass.states.get(self._source_energy_entity), _to_kwh_factor)

    def _set_current_energy_baseline(self) -> None:
        if (current_energy := self._read_current_energy()) is not None:
            self._last_energy = current_energy

    @property
    def native_value(self) -> Decimal | None:  # ty: ignore[incompatible-property-override]
        """Return the accumulated cost."""
        if self._total_cost is None:
            return None
        return round(self._total_cost, self._rounding_digits)

    @property
    def available(self) -> bool:  # ty: ignore[incompatible-property-override]
        """Expose the total only while its currency is compatible with the price."""
        return self._conflicting_currency is None

    @property
    def extra_restore_state_data(self) -> CostSensorExtraStoredData | None:
        """Store the total and its baseline when Home Assistant publishes unavailable."""
        if self._conflicting_currency is None or self._total_cost is None:
            return None
        return CostSensorExtraStoredData(
            self._total_cost, self._last_energy, self._attr_last_reset, self._conflicting_currency
        )

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:  # ty: ignore[incompatible-property-override]
        """Return the state attributes of the cost sensor."""
        if self._last_energy is None:
            return None
        return {ATTR_LAST_ENERGY: str(self._last_energy)}
