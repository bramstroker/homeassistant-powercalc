from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import (
    CONF_NAME,
    CONF_UNIQUE_ID,
    CONF_UNIT_OF_MEASUREMENT,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.helpers import selector
from homeassistant.helpers.schema_config_entry_flow import SchemaFlowError

from custom_components.powercalc.const import (
    CONF_CREATE_UTILITY_METERS,
    CONF_DAILY_ENERGY_VALUE,
    CONF_DAILY_FIXED_ENERGY,
    CONF_GROUP,
    CONF_ON_TIME,
    CONF_UPDATE_FREQUENCY,
    CONF_VALUE,
    CONF_VALUE_TEMPLATE,
    SensorType,
)
from custom_components.powercalc.flow_helper.common import (
    PowercalcFormStep,
    Step,
    fill_schema_defaults,
    unwrap_choose_selector,
    wrap_choose_selector,
)
from custom_components.powercalc.flow_helper.schema import SCHEMA_RECONFIGURE_NAME, SCHEMA_UTILITY_METER_TOGGLE
from custom_components.powercalc.flow_helper.strategy_form import find_present_choice, order_choices_for_default
from custom_components.powercalc.sensors.daily_energy import DEFAULT_DAILY_UPDATE_FREQUENCY
from custom_components.powercalc.validation import vol

if TYPE_CHECKING:
    from custom_components.powercalc.config_flow import PowercalcConfigFlow, PowercalcOptionsFlow

DAILY_ENERGY_VALUE_CHOICES: dict[str, list[str] | str] = {
    CONF_VALUE_TEMPLATE: CONF_VALUE_TEMPLATE,
    CONF_VALUE: CONF_VALUE,
}
DAILY_ENERGY_CHOICE_SELECTORS: dict[str, selector.ChooseSelectorChoiceConfig] = {
    CONF_VALUE: {"selector": {"number": {"mode": "box", "step": "any"}}},
    CONF_VALUE_TEMPLATE: {"selector": {"template": {}}},
}


def _daily_energy_selector(default_choice: str | None = None) -> selector.Selector[selector.ChooseSelectorConfig]:
    return selector.ChooseSelector(
        selector.ChooseSelectorConfig(
            choices=order_choices_for_default(DAILY_ENERGY_CHOICE_SELECTORS, default_choice),
            translation_key=CONF_DAILY_ENERGY_VALUE,
        ),
    )


SCHEMA_DAILY_ENERGY_OPTIONS = vol.Schema(
    {
        vol.Optional(CONF_DAILY_ENERGY_VALUE): _daily_energy_selector(),
        vol.Optional(
            CONF_UNIT_OF_MEASUREMENT,
            default=UnitOfEnergy.KILO_WATT_HOUR,
        ): vol.In(
            [UnitOfEnergy.KILO_WATT_HOUR, UnitOfPower.WATT],
        ),
        vol.Optional(CONF_ON_TIME): selector.DurationSelector(
            selector.DurationSelectorConfig(enable_day=False),
        ),
        vol.Optional(
            CONF_UPDATE_FREQUENCY,
            default=DEFAULT_DAILY_UPDATE_FREQUENCY,
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=10,
                unit_of_measurement=UnitOfTime.SECONDS,
                mode=selector.NumberSelectorMode.BOX,
            ),
        ),
    },
)
SCHEMA_DAILY_ENERGY = vol.Schema(
    {
        vol.Required(CONF_NAME): selector.TextSelector(),
        **SCHEMA_UTILITY_METER_TOGGLE.schema,
    },
).extend(SCHEMA_DAILY_ENERGY_OPTIONS.schema)


def build_daily_energy_options_schema(form_data: dict[str, Any]) -> vol.Schema:
    default_choice = find_present_choice(form_data, DAILY_ENERGY_VALUE_CHOICES)
    return SCHEMA_DAILY_ENERGY_OPTIONS.extend(
        {vol.Optional(CONF_DAILY_ENERGY_VALUE): _daily_energy_selector(default_choice)},
    )


def unwrap_daily_energy_value(user_input: dict[str, Any]) -> dict[str, Any]:
    def value_key(value: object) -> str:
        return CONF_VALUE_TEMPLATE if isinstance(value, str) else CONF_VALUE

    return unwrap_choose_selector(dict(user_input), CONF_DAILY_ENERGY_VALUE, value_key)


def build_daily_energy_config(user_input: dict[str, Any], schema: vol.Schema) -> dict[str, Any]:
    """Split normalized form input into sensor settings and daily energy settings."""
    config: dict[str, Any] = {CONF_DAILY_FIXED_ENERGY: {}}
    for key, value in user_input.items():
        if value is None or (key not in schema.schema and key not in DAILY_ENERGY_VALUE_CHOICES):
            continue
        if key in {CONF_CREATE_UTILITY_METERS, CONF_GROUP, CONF_NAME, CONF_UNIQUE_ID}:
            config[key] = value
        else:
            config[CONF_DAILY_FIXED_ENERGY][key] = value
    return config


def validate_daily_energy(user_input: dict[str, Any], schema: vol.Schema) -> dict[str, Any]:
    unwrapped = unwrap_daily_energy_value(user_input)
    if unwrapped.get(CONF_VALUE) is None and not unwrapped.get(CONF_VALUE_TEMPLATE, "").strip():
        raise SchemaFlowError("daily_energy_mandatory")
    return build_daily_energy_config(unwrapped, schema)


class DailyEnergyConfigFlow:
    def __init__(self, flow: PowercalcConfigFlow) -> None:
        self.flow: PowercalcConfigFlow = flow

    async def async_step_reconfigure(
        self, entry: ConfigEntry, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        daily = dict(entry.data[CONF_DAILY_FIXED_ENERGY])
        schema = SCHEMA_RECONFIGURE_NAME.extend(build_daily_energy_options_schema(daily).schema)

        def _validate(values: dict[str, Any]) -> dict[str, Any]:
            updated = validate_daily_energy(values, schema)
            # Preserve settings that are not exposed by the daily energy form.
            for key, value in daily.items():
                if key not in schema.schema and key not in DAILY_ENERGY_VALUE_CHOICES:
                    updated[CONF_DAILY_FIXED_ENERGY][key] = value
            return updated

        return await self.flow.async_handle_reconfigure_step(
            entry,
            PowercalcFormStep(
                step=Step.RECONFIGURE,
                schema=schema,
                form_data=wrap_choose_selector(
                    daily, CONF_DAILY_ENERGY_VALUE, DAILY_ENERGY_VALUE_CHOICES, raw_value=True
                ),
                validate_user_input=_validate,
            ),
            user_input,
        )

    async def async_step_daily_energy(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle the flow for daily energy sensor."""
        self.flow.selected_sensor_type = SensorType.DAILY_ENERGY

        def _validate(user_input: dict[str, Any]) -> dict[str, Any]:
            return validate_daily_energy(user_input, SCHEMA_DAILY_ENERGY)

        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.DAILY_ENERGY,
                schema=SCHEMA_DAILY_ENERGY,
                validate_user_input=_validate,
                next_step=Step.ASSIGN_GROUPS,
            ),
            user_input,
        )


class DailyEnergyOptionsFlow:
    def __init__(self, flow: PowercalcOptionsFlow) -> None:
        self.flow: PowercalcOptionsFlow = flow

    async def async_step_daily_energy(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the daily energy options flow."""
        form_data = wrap_choose_selector(
            dict(self.flow.sensor_config[CONF_DAILY_FIXED_ENERGY]),
            CONF_DAILY_ENERGY_VALUE,
            DAILY_ENERGY_VALUE_CHOICES,
            raw_value=True,
        )
        schema = build_daily_energy_options_schema(form_data)
        schema = fill_schema_defaults(schema, form_data)
        errors = {}
        if user_input is not None:
            try:
                self.flow.sensor_config.update(validate_daily_energy(user_input, schema))
            except SchemaFlowError as exc:
                errors["base"] = str(exc)
            else:
                return self.flow.persist_config_entry()
        return self.flow.async_show_form(step_id=Step.DAILY_ENERGY, data_schema=schema, errors=errors)
