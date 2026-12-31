from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN, SensorDeviceClass
from homeassistant.components.utility_meter.const import CONF_METER_TYPE, METER_TYPES
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_DEVICE,
    CONF_ENTITY_ID,
    CONF_NAME,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers import device_registry as dr, entity_registry as er, selector
from homeassistant.helpers.selector import NumberSelector, NumberSelectorMode
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.unit_conversion import EnergyConverter

from custom_components.powercalc.const import (
    CONF_APPLY_TO_ALL,
    CONF_COST_SENSOR_FRIENDLY_NAMING,
    CONF_COST_SENSOR_NAMING,
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_STANDBY_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_FILTER_OUTLIER_ENABLED,
    CONF_ENERGY_FILTER_OUTLIER_MAX,
    CONF_ENERGY_INTEGRATION_METHOD,
    CONF_ENERGY_PRICE,
    CONF_ENERGY_PRICE_MULTIPLIER,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_ENERGY_PRICE_SURCHARGE,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_ENERGY_SENSOR_UNIT_PREFIX,
    CONF_SENSOR_TYPE,
    CONF_SUB_PROFILE,
    CONF_UTILITY_METER_NET_CONSUMPTION,
    CONF_UTILITY_METER_OFFSET,
    CONF_UTILITY_METER_TARIFFS,
    CONF_UTILITY_METER_TYPES,
    DUMMY_ENTITY_ID,
    ENERGY_INTEGRATION_METHOD_LEFT,
    ENERGY_INTEGRATION_METHODS,
    SensorType,
    UnitPrefix,
)
from custom_components.powercalc.flow_helper.common import FormFieldError
from custom_components.powercalc.power_profile.power_profile import PowerProfile
from custom_components.powercalc.validation import vol

REAL_POWER_SOURCE = selector.EntitySelector(selector.EntitySelectorConfig(device_class=SensorDeviceClass.POWER))
SCHEMA_RECONFIGURE_NAME = vol.Schema({vol.Required(CONF_NAME): selector.TextSelector()})

SCHEMA_UTILITY_METER_TOGGLE = vol.Schema(
    {
        vol.Optional(CONF_CREATE_UTILITY_METERS, default=False): selector.BooleanSelector(),
    },
)

SCHEMA_ENERGY_SENSOR_TOGGLE = vol.Schema(
    {
        vol.Optional(CONF_CREATE_ENERGY_SENSOR, default=True): selector.BooleanSelector(),
    },
)

SCHEMA_STANDBY_ENERGY_SENSOR_TOGGLE = vol.Schema(
    {
        vol.Optional(CONF_CREATE_STANDBY_ENERGY_SENSOR, default=False): selector.BooleanSelector(),
    },
)

SCHEMA_COST_SENSOR_TOGGLE = vol.Schema(
    {
        vol.Optional(CONF_CREATE_COST_SENSOR, default=False): selector.BooleanSelector(),
    },
)

SECTION_COST_PRICING = "cost_pricing"
SECTION_COST_NAMING = "cost_naming"
COST_DOCS_URI = "https://docs.powercalc.nl/sensor-types/cost-sensor/"

# The pricing fields are used both for the global energy price and for the per sensor
# price override, so they are defined once and reused by both schemas.
SCHEMA_COST_PRICING = vol.Schema(
    {
        vol.Optional(CONF_ENERGY_PRICE): NumberSelector(
            selector.NumberSelectorConfig(mode=NumberSelectorMode.BOX, step="any"),
        ),
        # Unfiltered fallback. Prefer `build_cost_pricing_schema()` when a `hass` instance is
        # available, it narrows this picker down to the price sensors actually present.
        vol.Optional(CONF_ENERGY_PRICE_SENSOR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=SENSOR_DOMAIN),
        ),
        vol.Optional(CONF_ENERGY_PRICE_SURCHARGE): NumberSelector(
            selector.NumberSelectorConfig(mode=NumberSelectorMode.BOX, step="any"),
        ),
        vol.Optional(CONF_ENERGY_PRICE_MULTIPLIER): NumberSelector(
            selector.NumberSelectorConfig(mode=NumberSelectorMode.BOX, step="any"),
        ),
    },
)

SCHEMA_GLOBAL_COST_NAMING = vol.Schema(
    {
        vol.Optional(CONF_COST_SENSOR_NAMING): selector.TextSelector(),
        vol.Optional(CONF_COST_SENSOR_FRIENDLY_NAMING): selector.TextSelector(),
    },
)


def is_energy_price_unit(unit: str | None) -> bool:
    """Check whether a unit of measurement expresses a price per unit of energy.

    Price sensors use `<currency>/<energy unit>`, for example `€/kWh`, `EUR/kWh` or `ct/MWh`.
    The currency part is free form (currency codes, symbols and cents are all in the wild), so
    only the energy denominator is validated, mirroring what the cost sensor accepts at runtime.
    """
    if not unit or "/" not in unit:
        return False
    currency, _, denominator = unit.rpartition("/")
    return bool(currency.strip()) and denominator.strip() in EnergyConverter.VALID_UNITS


def _energy_price_units(hass: HomeAssistant, current_entity_id: str | None) -> list[str] | None:
    """Collect the price units to filter the energy price sensor picker on.

    Returns None when the picker must not be filtered at all. The Home Assistant frontend
    matches this filter on the exact unit string and hides entities without a unit, so filtering
    is only safe when we can be sure it does not hide a sensor the user needs: the units are
    taken from the sensors actually present rather than from a hardcoded list of currencies, and
    an already configured price sensor which would not survive the filter disables it entirely.
    """
    if current_entity_id:
        current_state = hass.states.get(current_entity_id)
        if not current_state or not is_energy_price_unit(current_state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)):
            return None

    units: set[str] = set()
    for state in hass.states.async_all(SENSOR_DOMAIN):
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit is not None and is_energy_price_unit(unit):
            units.add(unit)
    return sorted(units) or None


def build_cost_pricing_schema(hass: HomeAssistant, current_entity_id: str | None = None) -> vol.Schema:
    """Return the pricing schema with the energy price sensor picker limited to price sensors.

    `current_entity_id` is the price sensor already configured, if any, so an options flow never
    hides the current selection.
    """
    units = _energy_price_units(hass, current_entity_id)
    if units is None:
        return SCHEMA_COST_PRICING

    schema: vol.Schema = SCHEMA_COST_PRICING.extend(
        {
            vol.Optional(CONF_ENERGY_PRICE_SENSOR): selector.EntitySelector(
                selector.EntitySelectorConfig(filter={"domain": SENSOR_DOMAIN, "unit_of_measurement": units}),
            ),
        },
    )
    return schema


def build_global_cost_schema(hass: HomeAssistant, current_entity_id: str | None = None) -> vol.Schema:
    """Return the global cost schema, presented in the GUI as two sections (pricing and naming)."""
    return vol.Schema(
        {
            vol.Required(SECTION_COST_PRICING): section(build_cost_pricing_schema(hass, current_entity_id)),
            vol.Required(SECTION_COST_NAMING): section(SCHEMA_GLOBAL_COST_NAMING, {"collapsed": True}),
        },
    )


# Flat variant with all cost keys, used to merge/clear the (un)nested user input.
SCHEMA_GLOBAL_COST_FLAT = SCHEMA_COST_PRICING.extend(SCHEMA_GLOBAL_COST_NAMING.schema)

# Shown when the global create_cost_sensors toggle is flipped, to optionally propagate the
# change to all existing GUI sensors.
SCHEMA_COST_APPLY = vol.Schema(
    {
        vol.Optional(CONF_APPLY_TO_ALL, default=True): selector.BooleanSelector(),
    },
)

SCHEMA_ENERGY_OPTIONS = vol.Schema(
    {
        vol.Optional(
            CONF_ENERGY_INTEGRATION_METHOD,
            default=ENERGY_INTEGRATION_METHOD_LEFT,
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=ENERGY_INTEGRATION_METHODS,
                mode=selector.SelectSelectorMode.DROPDOWN,
            ),
        ),
        vol.Optional(CONF_ENERGY_SENSOR_PRECISION): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=6, mode=selector.NumberSelectorMode.BOX, step=1),
        ),
        vol.Optional(CONF_ENERGY_SENSOR_UNIT_PREFIX): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=UnitPrefix.KILO, label="k (kilo)"),
                    selector.SelectOptionDict(value=UnitPrefix.MEGA, label="M (mega)"),
                    selector.SelectOptionDict(value=UnitPrefix.GIGA, label="G (giga)"),
                    selector.SelectOptionDict(value=UnitPrefix.TERA, label="T (tera)"),
                ],
                mode=selector.SelectSelectorMode.DROPDOWN,
            ),
        ),
    },
)

SCHEMA_SENSOR_ENERGY_OPTIONS = SCHEMA_ENERGY_OPTIONS.extend(
    vol.Schema(
        {
            vol.Optional(CONF_ENERGY_FILTER_OUTLIER_ENABLED, default=False): selector.BooleanSelector(),
            vol.Optional(CONF_ENERGY_FILTER_OUTLIER_MAX): NumberSelector(
                selector.NumberSelectorConfig(mode=NumberSelectorMode.BOX, unit_of_measurement=UnitOfPower.WATT),
            ),
        },
    ).schema,
)


SCHEMA_UTILITY_METER_OPTIONS = vol.Schema(
    {
        vol.Required(CONF_UTILITY_METER_TYPES): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=METER_TYPES,
                translation_key=CONF_METER_TYPE,
                multiple=True,
            ),
        ),
        vol.Optional(CONF_UTILITY_METER_TARIFFS, default=[]): selector.SelectSelector(
            selector.SelectSelectorConfig(options=[], custom_value=True, multiple=True),
        ),
        vol.Optional(CONF_UTILITY_METER_NET_CONSUMPTION, default=False): selector.BooleanSelector(),
        vol.Required(CONF_UTILITY_METER_OFFSET, default=0): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0,
                max=28,
                mode=selector.NumberSelectorMode.BOX,
                unit_of_measurement="days",
            ),
        ),
    },
)


MANUAL_POWER_OPTION = "/manual_power"  # A directory name cannot contain a slash.


def build_dropdown_schema(field: vol.Required, options: list[selector.SelectOptionDict]) -> vol.Schema:
    """Build a form with a single required dropdown."""
    config = selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.DROPDOWN)
    return vol.Schema({field: selector.SelectSelector(config)})


async def build_sub_profile_schema(
    profile: PowerProfile,
    selected_sub_profile: str | None,
    manual_power_label: str | None = None,
) -> vol.Schema:
    sub_profiles = [
        selector.SelectOptionDict(value=directory, label=metadata.get("name", directory))
        for directory, metadata in await profile.get_sub_profiles()
    ]
    if manual_power_label:
        sub_profiles.append(selector.SelectOptionDict(value=MANUAL_POWER_OPTION, label=manual_power_label))
    return build_dropdown_schema(
        vol.Required(
            CONF_SUB_PROFILE,
            description={"suggested_value": selected_sub_profile},
            default=selected_sub_profile,
        ),
        sub_profiles,
    )


def get_source_selector(entry: ConfigEntry) -> selector.Selector[selector.EntitySelectorConfig] | None:
    """Offer the same source choices in Repairs and Reconfigure."""
    source = entry.data.get(CONF_ENTITY_ID)
    if not source or source == DUMMY_ENTITY_ID:
        return None
    sensor_type = entry.data.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER)
    if sensor_type == SensorType.REAL_POWER:
        return REAL_POWER_SOURCE
    # Device profiles can bind several channels to the same physical device.
    if sensor_type != SensorType.VIRTUAL_POWER or entry.data.get(CONF_DEVICE):
        return None
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=source.split(".", 1)[0]))


def is_valid_source_entity(
    hass: HomeAssistant, entry: ConfigEntry, entity_id: str, field: selector.Selector[selector.EntitySelectorConfig]
) -> bool:
    registered = er.async_get(hass).async_get(entity_id)
    state = hass.states.get(entity_id)
    if not registered and not state:
        return False
    if registered and (registered.config_entry_id == entry.entry_id or registered.disabled):
        return False
    expected = field.config.get("device_class")
    if not expected:
        return True
    actual = registered and (registered.device_class or registered.original_device_class)
    if not actual and state:
        actual = state.attributes.get(ATTR_DEVICE_CLASS)
    return actual in expected if isinstance(expected, list) else actual == expected


def validate_sources(hass: HomeAssistant, entry: ConfigEntry, schema: vol.Schema, values: ConfigType) -> None:
    for key, value in values.items():
        field = schema.schema[key]
        items = value if isinstance(value, list) else [value]
        if isinstance(field, selector.EntitySelector) and not all(
            is_valid_source_entity(hass, entry, item, field) for item in items
        ):
            raise FormFieldError(key, "invalid_source")
        if isinstance(field, selector.DeviceSelector) and not all(dr.async_get(hass).async_get(item) for item in items):
            raise FormFieldError(key, "invalid_source")
