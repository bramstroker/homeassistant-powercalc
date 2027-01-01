from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_DEVICE, CONF_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir, selector

from custom_components.powercalc.common import create_source_entity, get_main_device_entry
from custom_components.powercalc.configuration.entry import get_entry_config, is_duplicate_virtual_power
from custom_components.powercalc.configuration.plug_meters import clear_plug_meters_if_device_changed
from custom_components.powercalc.const import (
    CONF_MODEL,
    CONF_SUB_PROFILE,
    DATA_UNCONFIRMED_COST_SENSORS,
    DOMAIN,
    ISSUE_COMPOSITE_DEVICE_ID,
    ISSUE_COST_CURRENCY_UNCONFIRMED,
)
from custom_components.powercalc.device_binding import is_composite_device_id
from custom_components.powercalc.flow_helper.common import Step
from custom_components.powercalc.flow_helper.schema import build_sub_profile_schema, is_valid_source_entity
from custom_components.powercalc.missing_entities import (
    get_missing_entity_issue_prefix,
    get_repair_source_selector,
    is_missing_entity,
)
from custom_components.powercalc.power_profile.factory import get_power_profile
from custom_components.powercalc.sensors.cost import CostSensor
from custom_components.powercalc.validation import vol

if TYPE_CHECKING:
    from homeassistant.components.repairs import RepairsFlowResult


class MissingSourceRepairFlow(RepairsFlow):
    """Replace a missing input or change the visibility of its warning."""

    def __init__(self, entry_id: str, source: str) -> None:
        self._entry_id = entry_id
        self._source = source

    async def async_step_init(self, _: dict[str, Any] | None = None) -> RepairsFlowResult:
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        if issue is None or not issue.is_fixable:
            return self.async_abort(reason="no_longer_applicable")

        return self.async_show_menu(
            step_id=Step.INIT,
            menu_options=[Step.SELECT_SOURCE, "unignore" if issue.dismissed_version else "ignore"],
            description_placeholders=issue.translation_placeholders,
        )

    async def async_step_ignore(self, _: dict[str, Any] | None = None) -> RepairsFlowResult:
        return self._set_ignored(True)

    async def async_step_unignore(self, _: dict[str, Any] | None = None) -> RepairsFlowResult:
        return self._set_ignored(False)

    def _set_ignored(self, ignore: bool) -> RepairsFlowResult:
        # The source may have returned or the configuration changed while the menu was open.
        registry = ir.async_get(self.hass)
        issue = registry.async_get_issue(DOMAIN, self.issue_id)
        if issue is None or not issue.is_fixable:
            return self.async_abort(reason="no_longer_applicable")

        registry.async_ignore(DOMAIN, self.issue_id, ignore)
        # Completing a repair would delete the issue and its dismissal.
        return self.async_abort(reason="ignored" if ignore else "unignored")

    async def async_step_select_source(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        # The source may have returned or been reconfigured while the form was open.
        if (
            entry is None
            or not is_missing_entity(self.hass, self._source)
            or (source_selector := get_repair_source_selector(entry, self._source)) is None
        ):
            return self.async_abort(reason="no_longer_applicable")

        errors = {}
        if user_input is not None:
            replacement = user_input[CONF_ENTITY_ID]
            data = {**entry.data, CONF_ENTITY_ID: replacement}
            if is_valid_source_entity(
                self.hass, entry, replacement, source_selector
            ) and not is_duplicate_virtual_power(self.hass, data, entry):
                clear_plug_meters_if_device_changed(self.hass, entry, data)
                self.hass.config_entries.async_update_entry(entry, data=data)
                return self.async_create_entry(title="", data={})
            errors[CONF_ENTITY_ID] = "invalid_source"

        return self.async_show_form(
            step_id=Step.SELECT_SOURCE,
            data_schema=vol.Schema({vol.Required(CONF_ENTITY_ID): source_selector}),
            description_placeholders={"entity_id": self._source, "name": entry.title},
            errors=errors,
        )


class SubProfileRepairFlow(RepairsFlow):
    """Handler for sub profile correction."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        self._config_entry = config_entry
        self._hass = hass

    async def async_step_init(self, _: dict[str, str] | None = None) -> RepairsFlowResult:
        """Handle the first step of a fix flow."""

        return await self.async_step_sub_profile()

    async def async_step_sub_profile(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        # The stored model may still name a sub profile the library no longer has, so start from the main model.
        main_model = str(self._config_entry.data[CONF_MODEL]).split("/", 1)[0]
        if user_input is not None:
            new_data = self._config_entry.data.copy()
            new_data[CONF_MODEL] = f"{main_model}/{user_input[CONF_SUB_PROFILE]}"
            self._hass.config_entries.async_update_entry(self._config_entry, data=new_data)
            if self._config_entry.state in {ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY}:
                self._hass.config_entries.async_schedule_reload(self._config_entry.entry_id)
            return self.async_create_entry(title="", data={})

        source_entity = create_source_entity(self._config_entry.data[CONF_ENTITY_ID], self._hass)
        profile = await get_power_profile(
            self.hass,
            {**get_entry_config(self._config_entry), CONF_MODEL: main_model},
            source_entity,
        )
        assert profile
        sub_profile_schema = await build_sub_profile_schema(profile, None)

        remarks = profile.config_flow_sub_profile_remarks
        if remarks:
            remarks = "\n\n" + remarks

        return self.async_show_form(
            step_id=Step.SUB_PROFILE,
            data_schema=sub_profile_schema,
            description_placeholders={
                "entity_id": source_entity.entity_id,
                "remarks": remarks or "",
                "model": profile.model,
                "manufacturer": profile.manufacturer,
            },
        )


class CompositeDeviceIdRepairFlow(RepairsFlow):
    """Handle selection of a device after Home Assistant split a legacy device."""

    def __init__(self, entry_id: str, entry_title: str) -> None:
        """Initialize the repair flow."""
        self._entry_id = entry_id
        self._entry_title = entry_title

    async def async_step_init(self, _: dict[str, Any] | None = None) -> RepairsFlowResult:
        """Handle the first step of the repair flow."""
        return await self.async_step_select_device()

    async def async_step_select_device(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        """Select a concrete split device, or unlink the Powercalc entities."""
        errors: dict[str, str] = {}
        if user_input is not None:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry is None:
                return self.async_abort(reason="entry_removed")

            selected_device_id = user_input.get(CONF_DEVICE)
            if selected_device_id is not None:
                device_reg = dr.async_get(self.hass)
                if (
                    not isinstance(selected_device_id, str)
                    or get_main_device_entry(device_reg, selected_device_id) is None
                    or is_composite_device_id(self.hass, selected_device_id)
                ):
                    errors["base"] = "invalid_device"

            if not errors:
                new_data = dict(entry.data)
                if selected_device_id is None:
                    new_data.pop(CONF_DEVICE, None)
                else:
                    new_data[CONF_DEVICE] = selected_device_id

                self.hass.config_entries.async_update_entry(entry, data=new_data)
                ir.async_delete_issue(
                    self.hass,
                    DOMAIN,
                    f"{ISSUE_COMPOSITE_DEVICE_ID}_{self._entry_id}",
                )
                await self.hass.config_entries.async_reload(self._entry_id)
                return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id=Step.SELECT_DEVICE,
            data_schema=vol.Schema({vol.Optional(CONF_DEVICE): selector.DeviceSelector()}),
            errors=errors,
            description_placeholders={"name": self._entry_title},
        )


class CostCurrencyRepairFlow(RepairsFlow):
    """Confirm which currency an ambiguous symbol denotes for all affected cost sensors."""

    def __init__(self, issue_id: str, symbol: str, currency: str) -> None:
        self._issue_id = issue_id
        self._symbol = symbol
        self._currency = currency
        self._shown_entity_ids: list[str] = []

    async def async_step_init(self, _: dict[str, Any] | None = None) -> RepairsFlowResult:
        """Handle the first step of the repair flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        """Show the affected cost sensors and apply the currency once the user has seen all of them."""
        # Copy the sensors, as each one leaves the repair when it is confirmed.
        unconfirmed_sensors = self.hass.data[DOMAIN][DATA_UNCONFIRMED_COST_SENSORS]
        cost_sensors: list[CostSensor] = list(unconfirmed_sensors.get(self._issue_id, []))
        entity_ids = sorted(cost_sensor.entity_id for cost_sensor in cost_sensors)
        # Sensors can join or leave the repair while the form is open.
        if user_input is not None and (not entity_ids or entity_ids == self._shown_entity_ids):
            for cost_sensor in cost_sensors:
                cost_sensor.confirm_currency()
            return self.async_create_entry(title="", data={})

        self._shown_entity_ids = entity_ids
        return self.async_show_form(
            step_id=Step.CONFIRM,
            data_schema=vol.Schema({}),
            description_placeholders={
                "symbol": self._symbol,
                "currency": self._currency,
                "count": str(len(entity_ids)),
                "entities": "\n".join(f"- `{entity_id}`" for entity_id in entity_ids),
            },
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create flow."""
    if data and issue_id.startswith(ISSUE_COST_CURRENCY_UNCONFIRMED):
        return CostCurrencyRepairFlow(issue_id, str(data["symbol"]), str(data["currency"]))

    if not data or "config_entry_id" not in data:
        raise ValueError("Missing config entry ID for repair flow")

    config_entry_id = str(data["config_entry_id"])
    if issue_id.startswith(get_missing_entity_issue_prefix(config_entry_id)):
        source = data.get(CONF_ENTITY_ID)
        if not isinstance(source, str):
            raise ValueError("Missing source entity ID for repair flow")
        return MissingSourceRepairFlow(config_entry_id, source)

    config_entry = hass.config_entries.async_get_entry(config_entry_id)
    if issue_id == f"{ISSUE_COMPOSITE_DEVICE_ID}_{config_entry_id}":
        return CompositeDeviceIdRepairFlow(
            config_entry_id,
            config_entry.title if config_entry else "Unknown configuration",
        )

    if config_entry is None:
        raise ValueError(f"Unknown config entry: {config_entry_id}")
    return SubProfileRepairFlow(hass, config_entry)
