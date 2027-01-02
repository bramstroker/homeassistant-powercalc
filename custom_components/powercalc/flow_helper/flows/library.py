from collections.abc import Iterator
from functools import partial
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN, SensorDeviceClass
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_DEVICE
from homeassistant.helpers import selector, translation
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.schema_config_entry_flow import SchemaFlowError

from custom_components.powercalc.configuration.plug_meters import (
    ApplianceMeters,
    clear_plug_meters,
    find_appliance_meters,
)
from custom_components.powercalc.const import (
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_AVAILABILITY_ENTITY,
    CONF_FIXED,
    CONF_LINEAR,
    CONF_MANUFACTURER,
    CONF_MODE,
    CONF_MODEL,
    CONF_POWER,
    CONF_SELF_USAGE_INCLUDED,
    CONF_SUB_PROFILE,
    CONF_VARIABLES,
    DOMAIN,
    LIBRARY_URL,
    CalculationStrategy,
)
from custom_components.powercalc.device_binding import get_devices_for_config_entry, get_related_devices
from custom_components.powercalc.discovery import (
    get_power_profile_by_source_device,
    get_power_profile_by_source_entity,
)
from custom_components.powercalc.flow_helper.common import FlowType, PowercalcFormStep, Step
from custom_components.powercalc.flow_helper.dynamic_field_builder import build_dynamic_field_schema
from custom_components.powercalc.flow_helper.schema import (
    MANUAL_POWER_OPTION,
    build_dropdown_schema,
    build_sub_profile_schema,
)
from custom_components.powercalc.helpers import (
    collect_placeholders,
    iter_related_entity_placeholders,
    resolve_related_entity_placeholder,
)
from custom_components.powercalc.power_profile.error import LibraryError
from custom_components.powercalc.power_profile.library import ModelInfo, ProfileLibrary
from custom_components.powercalc.power_profile.library_url import profile_url
from custom_components.powercalc.power_profile.power_profile import (
    DEVICE_TYPE_DOMAIN,
    DOMAIN_DEVICE_TYPE_MAPPING,
    DeviceType,
    DiscoveryBy,
    PowerProfile,
)
from custom_components.powercalc.validation import vol

if TYPE_CHECKING:
    from custom_components.powercalc.config_flow import PowercalcCommonFlow, PowercalcConfigFlow, PowercalcOptionsFlow

CONF_INCLUDE_APPLIANCE_POWER = "include_appliance_power"
CALCULATE_FROM_POWER = "calculate_from_power"
CONF_CONFIRM_AUTODISCOVERED_MODEL = "confirm_autodisovered_model"
_LOGGER = logging.getLogger(__name__)

SCHEMA_POWER_AUTODISCOVERED = vol.Schema(
    {vol.Optional(CONF_CONFIRM_AUTODISCOVERED_MODEL, default=True): bool},
)

SCHEMA_POWER_SMART_SWITCH = vol.Schema(
    {
        vol.Optional(CONF_POWER): vol.Coerce(float),
        vol.Optional(CONF_SELF_USAGE_INCLUDED): selector.BooleanSelector(),
    },
)


class LibraryFlow:
    def __init__(self, flow: PowercalcCommonFlow) -> None:
        self.flow = flow

    async def async_step_manufacturer(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Ask the user to select the manufacturer."""
        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.MANUFACTURER,
                schema=self._build_manufacturer_schema,
                next_step=Step.MODEL,
            ),
            user_input,
        )

    async def _build_manufacturer_schema(self) -> vol.Schema:
        library = await ProfileLibrary.factory(self.flow.hass)
        discovery_by = self._get_library_discovery_by()
        device_types = self._get_library_device_types(discovery_by)
        manufacturers = await library.get_manufacturer_listing(device_types, discovery_by)
        return build_dropdown_schema(
            vol.Required(CONF_MANUFACTURER, default=self.flow.sensor_config.get(CONF_MANUFACTURER)),
            [selector.SelectOptionDict(value=manufacturer, label=name) for manufacturer, name in manufacturers],
        )

    async def async_step_model(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Suggest the base model because the saved model may include a subprofile suffix."""
        profile = self.flow.selected_profile
        model = profile.model if profile else self.flow.sensor_config.get(CONF_MODEL)
        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.MODEL,
                schema=self._build_model_schema,
                next_step=Step.POST_LIBRARY,
                validate_user_input=self._validate_model,
                form_kwarg={"description_placeholders": {"supported_models_link": LIBRARY_URL}},
                form_data={CONF_MODEL: model},
            ),
            user_input,
        )

    async def _build_model_schema(self) -> vol.Schema:
        library = await ProfileLibrary.factory(self.flow.hass)
        discovery_by = self._get_library_discovery_by()
        models = await library.get_model_listing(
            str(self.flow.sensor_config.get(CONF_MANUFACTURER)),
            self._get_library_device_types(discovery_by),
            discovery_by,
        )
        options = []
        for model_id, name in models:
            label = f"{model_id} ({name})" if name and name != model_id else model_id
            options.append(selector.SelectOptionDict(value=model_id, label=label))
        return build_dropdown_schema(vol.Required(CONF_MODEL), options)

    async def _validate_model(self, user_input: dict[str, Any]) -> dict[str, Any]:
        """Resolve profile variables for validation only after all required input is available."""
        library = await ProfileLibrary.factory(self.flow.hass)
        model = ModelInfo(str(self.flow.sensor_config.get(CONF_MANUFACTURER)), str(user_input.get(CONF_MODEL)))
        profile = await library.get_profile(model, self.flow.source_entity, process_variables=False)

        previous = self.flow.selected_profile
        if previous and previous.allows_manual_power and previous.unique_id != profile.unique_id:
            self.flow.sensor_config.pop(CONF_LINEAR, None)
            self.flow.sensor_config.pop(CONF_MODE, None)
            self.flow.strategy = profile.calculation_strategy
            self.flow.selected_sub_profile = None

        self.flow.selected_profile = profile
        if await profile.needs_user_configuration:
            return user_input

        try:
            resolved_profile = await library.get_profile(model, self.flow.source_entity)
        except LibraryError as error:
            _LOGGER.exception("Problem loading model")
            raise SchemaFlowError("unknown") from error
        await self.flow.validate_strategy_config(power_profile=resolved_profile)
        return user_input

    async def async_step_post_library(self, _: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Complete the selected profile and its strategy before assigning groups."""
        profile = self.flow.selected_profile
        if not profile:
            return self.flow.async_abort(reason="model_not_supported")  # pragma: no cover

        profile_step = await self._async_next_profile_step(profile)
        if profile_step:
            return profile_step

        if not profile.supports_plug_totals:
            clear_plug_meters(self.flow.sensor_config)

        strategy_step = await self._async_next_strategy_step(profile)
        if strategy_step:
            return strategy_step

        return await self.flow.flow_handlers[FlowType.GROUP].async_step_assign_groups()  # type: ignore[no-any-return]

    async def _async_next_profile_step(self, profile: PowerProfile) -> ConfigFlowResult | None:
        """Return the next step needed to complete the profile itself, or None when nothing is left to ask."""
        handled_steps = self.flow.handled_steps

        if Step.LIBRARY_CUSTOM_FIELDS not in handled_steps and profile.has_custom_fields:
            return await self.async_step_library_custom_fields()

        if Step.SELECT_DEVICE not in handled_steps and profile.discovery_by == DiscoveryBy.CONFIG_ENTRY:
            return await self.async_step_select_device()

        if Step.AVAILABILITY_ENTITY not in handled_steps and profile.discovery_by == DiscoveryBy.DEVICE:
            result = await self.async_step_availability_entity()
            if result:
                return result

        if (
            Step.SUB_PROFILE not in handled_steps
            and Step.SUB_PROFILE_PER_DEVICE not in handled_steps
            and await profile.requires_manual_sub_profile_selection
        ):
            return await self.async_step_sub_profile()

        return None

    async def async_step_select_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask which device should receive the entities created for a config-entry profile."""
        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.SELECT_DEVICE,
                schema=self.build_select_device_schema(),
                next_step=Step.POST_LIBRARY,
            ),
            user_input,
        )

    def build_select_device_schema(self) -> vol.Schema:
        """Build the schema to select the device the Powercalc entities should be linked to."""
        profile = self.flow.selected_profile
        if not profile or profile.discovery_by != DiscoveryBy.CONFIG_ENTRY:
            return vol.Schema({vol.Required(CONF_DEVICE): selector.DeviceSelector()})

        # A config entry profile can only be linked to one of the source entry's devices.
        options = [
            selector.SelectOptionDict(value=device.id, label=device.name_by_user or device.name or device.id)
            for device in self.get_selectable_devices()
        ]
        return build_dropdown_schema(vol.Required(CONF_DEVICE), options)

    def get_selectable_devices(self) -> list[DeviceEntry]:
        """Return the devices belonging to the same config entry as the source of the profile."""
        config_entry_id = self.flow.source_entity.config_entry_id if self.flow.source_entity else None
        if config_entry_id:
            return get_devices_for_config_entry(self.flow.hass, config_entry_id)

        # The options flow has no reference to the source config entry anymore,
        # so resolve the candidates from the currently configured device instead.
        device_id: str | None = self.flow.sensor_config.get(CONF_DEVICE)
        return get_related_devices(self.flow.hass, device_id) if device_id else []

    async def _async_next_strategy_step(self, profile: PowerProfile) -> ConfigFlowResult | None:
        """Return the next step needed to configure the calculation strategy, or None when nothing is left to ask."""
        handled_steps = self.flow.handled_steps
        virtual_power_flow = self.flow.flow_handlers[FlowType.VIRTUAL_POWER]

        if (
            Step.SMART_SWITCH not in handled_steps
            and profile.device_type == DeviceType.SMART_SWITCH
            and profile.calculation_strategy == CalculationStrategy.FIXED
        ):
            return await self.async_step_smart_switch()

        if Step.FIXED not in handled_steps and profile.needs_fixed_config:  # pragma: no cover
            return await virtual_power_flow.async_step_fixed()  # type: ignore[no-any-return]

        if Step.LINEAR not in handled_steps and profile.needs_linear_config:
            return await virtual_power_flow.async_step_linear()  # type: ignore[no-any-return]

        if Step.MULTI_SWITCH not in handled_steps and profile.calculation_strategy == CalculationStrategy.MULTI_SWITCH:
            return await virtual_power_flow.async_step_multi_switch()  # type: ignore[no-any-return]

        return None

    async def async_step_library_custom_fields(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the flow for custom fields."""
        profile = self.flow.selected_profile
        assert profile is not None
        fields = profile.custom_fields
        saved_variables = self.flow.sensor_config.get(CONF_VARIABLES, {})
        form_data = {field.form_key: saved_variables[field.key] for field in fields if field.key in saved_variables}

        def _process_user_input(user_input: dict[str, Any]) -> dict[str, Any]:
            return {CONF_VARIABLES: {field.key: user_input[field.form_key] for field in fields}}

        form_kwarg: dict[str, Any] | None = None
        if profile.documentation_url:
            form_kwarg = {
                "description_placeholders": {
                    "documentation_url": profile.documentation_url,
                },
            }

        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.LIBRARY_CUSTOM_FIELDS,
                schema=build_dynamic_field_schema(
                    self.flow.hass,
                    profile,
                    self.flow.source_entity,
                ),
                next_step=Step.POST_LIBRARY,
                validate_user_input=_process_user_input,
                form_kwarg=form_kwarg,
                form_data=form_data,
            ),
            user_input,
        )

    async def async_step_sub_profile(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Choose a subprofile or manual power settings for a compatible driver."""
        selected = self.flow.selected_profile
        assert selected is not None
        step = Step.SUB_PROFILE_PER_DEVICE if selected.discovery_by == DiscoveryBy.DEVICE else Step.SUB_PROFILE

        # Reload the base model so a previous subprofile does not hide the manual option.
        library = await ProfileLibrary.factory(self.flow.hass)
        config = self.flow.sensor_config
        model = ModelInfo(str(config.get(CONF_MANUFACTURER)), str(config.get(CONF_MODEL)))
        profile = await library.get_profile(model, self.flow.source_entity, process_variables=False)
        allows_manual_power = profile.allows_manual_power and profile.needs_linear_config

        remarks = profile.config_flow_sub_profile_remarks
        remarks = f"\n\n{remarks}" if remarks else ""
        manual_power_label = None
        if allows_manual_power:
            config_translations = await self._get_translations("config")
            common_translations = await self._get_translations("common")
            manual_power_label = config_translations[f"component.{DOMAIN}.config.step.user.menu_options.virtual_power"]
            remarks += f"\n\n{common_translations[f'component.{DOMAIN}.common.remarks_smart_dimmer']}"

        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=step,
                schema=await build_sub_profile_schema(profile, self.flow.selected_sub_profile, manual_power_label),
                next_step=Step.POST_LIBRARY,
                validate_user_input=partial(self._apply_sub_profile, profile, allows_manual_power),
                form_kwarg={
                    "description_placeholders": {
                        "entity_id": self.flow.source_entity_id,
                        "remarks": remarks,
                    },
                },
            ),
            user_input,
        )

    async def _apply_sub_profile(
        self,
        profile: PowerProfile,
        allows_manual_power: bool,
        user_input: dict[str, Any],
    ) -> dict[str, str]:
        sub_profile = str(user_input[CONF_SUB_PROFILE])
        model = profile.model
        if not allows_manual_power or sub_profile != MANUAL_POWER_OPTION:
            await profile.select_sub_profile(sub_profile)
            model = f"{model}/{sub_profile}"

        if allows_manual_power:
            strategy = profile.calculation_strategy
            self.flow.strategy = strategy
            self.flow.sensor_config[CONF_MODE] = strategy
            if strategy == CalculationStrategy.LUT:
                self.flow.sensor_config.pop(CONF_LINEAR, None)
        self.flow.selected_profile = profile
        return {CONF_MODEL: model}

    async def async_step_sub_profile_per_device(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        return await self.async_step_sub_profile(user_input)

    def _get_appliance_meters(self) -> ApplianceMeters:
        profile = self.flow.selected_profile
        if not profile or not profile.supports_plug_totals:
            return ApplianceMeters()
        source = self.flow.source_entity
        return find_appliance_meters(self.flow.hass, source.device_id if source else None)

    def can_configure_plug_totals(self) -> bool:
        # Allow users to disable existing totals even if the profile or meter changed.
        return CONF_APPLIANCE_POWER_SENSOR in self.flow.sensor_config or bool(
            self._get_appliance_meters().power_sensors
        )

    async def async_step_plug_totals(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The absence of a power meter means totals are disabled."""
        if user_input is None:
            return await self._show_plug_totals()
        if user_input.get(CONF_INCLUDE_APPLIANCE_POWER):
            return await self.async_step_appliance_power()
        clear_plug_meters(self.flow.sensor_config)
        return self.flow.persist_config_entry()

    async def _metering_description(self) -> dict[str, str]:
        profile = self.flow.selected_profile
        scope = profile.metering_scope if profile else {}
        lines = []
        if scope:
            translations = await self._get_translations("common")
            for key, unit in [("power", "W"), ("energy", "kWh")]:
                if value := scope.get(key):
                    label = translations.get(f"component.{DOMAIN}.common.meter_{value}")
                    if label:
                        lines.append(f"**{unit}** — {label}")
            if notes := scope.get("notes"):
                lines.append(notes)
        return {"metering_scope": "\n\n".join(lines)}

    async def _show_plug_totals(self, error: str | None = None) -> ConfigFlowResult:
        enabled = CONF_APPLIANCE_POWER_SENSOR in self.flow.sensor_config
        return self.flow.async_show_form(
            step_id=Step.PLUG_TOTALS,
            description_placeholders=await self._metering_description(),
            errors={"base": error} if error else {},
            data_schema=vol.Schema(
                {vol.Optional(CONF_INCLUDE_APPLIANCE_POWER, default=enabled): selector.BooleanSelector()}
            ),
            last_step=False,
        )

    async def async_step_appliance_power(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        meters = self._get_appliance_meters()
        candidates = meters.power_sensors
        if not candidates:
            return await self._show_plug_totals("no_appliance_power_sensor")
        counters = {}
        if self.flow.has_main_energy_sensor():
            counters = {
                entity.entity_id: entity.name or entity.original_name or entity.entity_id
                for entity in meters.energy_counters
            }

        config = self.flow.sensor_config
        if user_input is not None:
            power = user_input[CONF_APPLIANCE_POWER_SENSOR]
            energy = user_input[CONF_APPLIANCE_ENERGY_SENSOR]
            if power in candidates and (energy == CALCULATE_FROM_POWER or energy in counters):
                clear_plug_meters(config)
                config[CONF_APPLIANCE_POWER_SENSOR] = power
                if energy != CALCULATE_FROM_POWER:
                    config[CONF_APPLIANCE_ENERGY_SENSOR] = energy
                return self.flow.persist_config_entry()

        current = config.get(CONF_APPLIANCE_POWER_SENSOR)
        default = current if current in candidates else vol.UNDEFINED
        if len(candidates) == 1:
            default = candidates[0]
        meter_selector = selector.EntitySelector(
            selector.EntitySelectorConfig(
                domain=SENSOR_DOMAIN, device_class=SensorDeviceClass.POWER, include_entities=candidates
            )
        )
        schema = vol.Schema({vol.Required(CONF_APPLIANCE_POWER_SENSOR, default=default): meter_selector})
        energy_schema = await self._energy_source_schema(counters)
        return self.flow.async_show_form(
            step_id=Step.APPLIANCE_POWER,
            description_placeholders=await self._metering_description(),
            data_schema=schema.extend(energy_schema.schema),
            last_step=True,
        )

    async def _energy_source_schema(self, counters: dict[str, str]) -> vol.Schema:
        """Keep an existing choice and require an explicit choice for ambiguous counters."""
        config = self.flow.sensor_config
        default = config.get(CONF_APPLIANCE_ENERGY_SENSOR, vol.UNDEFINED)
        if CONF_APPLIANCE_POWER_SENSOR in config or not counters:
            if default not in counters:
                default = CALCULATE_FROM_POWER
        elif len(counters) == 1:
            default = next(iter(counters))

        options = [
            selector.SelectOptionDict(
                value=entity_id, label=f"{name} ({entity_id})" if name != entity_id else entity_id
            )
            for entity_id, name in counters.items()
        ]
        translations = await self._get_translations("common")
        label = translations[f"component.{DOMAIN}.common.calculate_from_power"]
        options.append(selector.SelectOptionDict(value=CALCULATE_FROM_POWER, label=label))
        field = vol.Required(CONF_APPLIANCE_ENERGY_SENSOR, default=default)
        return build_dropdown_schema(field, options)

    async def async_step_smart_switch(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the power draw of the appliance connected to the smart switch."""

        if self.can_configure_plug_totals():
            return await self.async_step_plug_totals()

        if self.flow.selected_profile and not self.flow.selected_profile.needs_fixed_config:
            return self.flow.persist_config_entry()

        def _validate(user_input: dict[str, Any]) -> dict[str, Any]:
            return {
                CONF_SELF_USAGE_INCLUDED: user_input.get(CONF_SELF_USAGE_INCLUDED),
                CONF_MODE: CalculationStrategy.FIXED,
                CONF_FIXED: {CONF_POWER: user_input.get(CONF_POWER, 0)},
            }

        self_usage_on = self.flow.selected_profile.standby_power_on if self.flow.selected_profile else 0
        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.SMART_SWITCH,
                schema=SCHEMA_POWER_SMART_SWITCH,
                validate_user_input=_validate,
                next_step=Step.POWER_ADVANCED,
                form_kwarg={"description_placeholders": {"self_usage_power": str(self_usage_on)}},
            ),
            user_input,
        )

    async def async_step_availability_entity(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult | None:
        """Use the first resolved entity or let the user choose a device entity."""
        profile = self.flow.selected_profile
        assert profile is not None
        if entity_id := self._resolve_availability_entity(profile):
            self.flow.sensor_config[CONF_AVAILABILITY_ENTITY] = entity_id
            self.flow.handled_steps.append(Step.AVAILABILITY_ENTITY)
            return None

        device_type = profile.device_type
        assert device_type is not None
        domains = DEVICE_TYPE_DOMAIN[device_type]
        entity_selector = self.flow.create_device_entity_selector(
            list(domains) if isinstance(domains, set) else [domains],
        )
        candidates = entity_selector.config["include_entities"]
        if not candidates:
            self.flow.handled_steps.append(Step.AVAILABILITY_ENTITY)
            return None

        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.AVAILABILITY_ENTITY,
                schema=vol.Schema(
                    {
                        vol.Optional(CONF_AVAILABILITY_ENTITY, default=candidates[0]): entity_selector,
                    },
                ),
                next_step=Step.POST_LIBRARY,
            ),
            user_input,
        )

    def _resolve_availability_entity(self, profile: PowerProfile) -> str | None:
        source = self.flow.source_entity
        if not source or not source.device_entry:
            return None
        return next((entity_id for entity_id in self._iter_required_entity_ids(profile) if entity_id), None)

    def _iter_required_entity_ids(self, profile: PowerProfile) -> Iterator[str | None]:
        """Yield one result per required placeholder, including None for missing entities."""
        placeholders = collect_placeholders(profile.json_data)
        for placeholder in iter_related_entity_placeholders(placeholders, include_optional=False):
            yield resolve_related_entity_placeholder(self.flow.hass, placeholder, source_entity=self.flow.source_entity)

    def _get_library_device_types(self, discovery_by: DiscoveryBy | None) -> set[DeviceType] | None:
        """Determine which device types should be shown in the library selectors."""
        if discovery_by in (DiscoveryBy.CONFIG_ENTRY, DiscoveryBy.DEVICE):
            return None

        if self.flow.source_entity:
            return DOMAIN_DEVICE_TYPE_MAPPING.get(self.flow.source_entity.domain, set())

        return None  # pragma: no cover

    def _get_library_discovery_by(self) -> DiscoveryBy | None:
        """Determine whether listing should be filtered by discovery mode."""
        source_entity = self.flow.source_entity
        if not source_entity:
            return None

        if source_entity.config_entry_id:
            return DiscoveryBy.CONFIG_ENTRY
        if not source_entity.is_dummy:
            return None

        profile = self.flow.selected_profile
        if profile and profile.discovery_by == DiscoveryBy.CONFIG_ENTRY:
            return DiscoveryBy.CONFIG_ENTRY
        return DiscoveryBy.DEVICE

    async def _get_translations(self, category: str) -> dict[str, str]:
        """The library flow can open before Home Assistant has cached the integration's translations."""
        hass = self.flow.hass
        return await translation.async_get_translations(hass, hass.config.language, category, integrations={DOMAIN})

    @staticmethod
    def _build_profile_placeholders(profile: PowerProfile, translations: dict[str, str]) -> dict[str, str]:
        details = ""
        if not profile.is_custom_profile:
            label = translations[f"component.{DOMAIN}.common.view_measurement_details"]
            details = f"\n\n[{label}]({profile_url(profile.manufacturer, profile.model)})"
        return {"manufacturer": profile.manufacturer, "model": profile.model, "profile_details": details}


class LibraryConfigFlow(LibraryFlow):
    def __init__(self, flow: PowercalcConfigFlow) -> None:
        super().__init__(flow)
        self.flow: PowercalcConfigFlow = flow

    async def async_step_library_multi_profile(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Ask which discovered profile to use for the source entity."""
        if user_input is not None:
            profile = self.flow.discovered_profiles.get(user_input.get(CONF_MODEL, ""))
            if profile is None:  # pragma: no cover
                return self.flow.async_abort(reason="invalid_profile")
            return await self._use_discovered_profile(profile)

        options = [
            selector.SelectOptionDict(value=profile.unique_id, label=profile.model)
            for profile in self.flow.discovered_profiles.values()
        ]
        manufacturer = str(self.flow.sensor_config.get(CONF_MANUFACTURER))
        model = str(self.flow.sensor_config.get(CONF_MODEL))
        return self.flow.async_show_form(
            step_id=Step.LIBRARY_MULTI_PROFILE,
            data_schema=build_dropdown_schema(vol.Required(CONF_MODEL), options),
            description_placeholders={
                "library_link": f"{LIBRARY_URL}/?manufacturer={manufacturer}",
                "manufacturer": manufacturer,
                "model": model,
            },
            last_step=False,
        )

    async def async_step_library(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Confirm an autodiscovered profile or select the manufacturer manually."""
        if user_input is not None:
            if user_input.get(CONF_CONFIRM_AUTODISCOVERED_MODEL) and self.flow.selected_profile:
                return await self._use_discovered_profile(self.flow.selected_profile)
            return await self.async_step_manufacturer()

        await self._async_autodiscover_profile()
        profile = self.flow.selected_profile
        if not profile:
            return await self.async_step_manufacturer()

        translations = await self._get_translations("common")
        placeholders: dict[str, Any] = self._build_profile_placeholders(profile, translations)
        placeholders["remarks"] = self._build_library_remarks(profile)
        placeholders["source"] = self._get_profile_source(profile, translations)
        return self.flow.async_show_form(
            step_id=Step.LIBRARY,
            description_placeholders=placeholders,
            data_schema=SCHEMA_POWER_AUTODISCOVERED,
            errors={},
            last_step=False,
        )

    async def _use_discovered_profile(self, profile: PowerProfile) -> ConfigFlowResult:
        self.flow.selected_profile = profile
        self.flow.sensor_config[CONF_MANUFACTURER] = profile.manufacturer
        self.flow.sensor_config[CONF_MODEL] = profile.model
        return await self.async_step_post_library()

    async def _async_autodiscover_profile(self) -> None:
        """Populate the selected profile from the source entity when possible."""
        if (
            not self.flow.source_entity
            or not self.flow.source_entity.entity_entry
            or self.flow.selected_profile is not None
        ):
            return

        self.flow.selected_profile = await get_power_profile_by_source_entity(self.flow.hass, self.flow.source_entity)
        if self.flow.selected_profile is None and self.flow.source_entity.device_entry:
            self.flow.selected_profile = await get_power_profile_by_source_device(
                self.flow.hass,
                self.flow.source_entity,
            )

    def _build_library_remarks(self, profile: PowerProfile) -> str | None:
        """Build the remarks text for the autodiscovered profile confirmation form."""
        remarks = profile.config_flow_discovery_remarks or None
        source = self.flow.source_entity
        if remarks and source and source.device_entry and all(self._iter_required_entity_ids(profile)):
            remarks = None
        if remarks:
            remarks = "\n\n" + remarks

        if profile.documentation_url:
            return (remarks or "") + f"\n\n[Documentation]({profile.documentation_url})"

        return remarks

    def _get_profile_source(self, profile: PowerProfile, translations: dict[str, str]) -> str:
        """Build the autodiscovery source description."""
        source_entity = self.flow.source_entity
        if source_entity and profile.discovery_by == DiscoveryBy.CONFIG_ENTRY:
            config_entry_id = source_entity.config_entry_id
            if config_entry_id:
                return source_entity.name or config_entry_id

        device_entry = source_entity.device_entry if source_entity else None
        if profile.discovery_by == DiscoveryBy.DEVICE and device_entry:
            label = translations.get(f"component.{DOMAIN}.common.source_device")
            return f"{label}: {device_entry.name}"

        return f"{translations.get(f'component.{DOMAIN}.common.source_entity')}: {self.flow.source_entity_id}"


class LibraryOptionsFlow(LibraryFlow):
    def __init__(self, flow: PowercalcOptionsFlow) -> None:
        super().__init__(flow)
        self.flow: PowercalcOptionsFlow = flow

    async def async_step_select_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the device the Powercalc entities are linked to."""
        return await self.flow.async_handle_options_step(
            user_input,
            self.build_select_device_schema(),
            Step.SELECT_DEVICE,
        )

    async def async_step_library_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the basic options flow."""
        self.flow.is_library_flow = True
        profile = self.flow.selected_profile
        assert profile is not None
        self.flow.selected_sub_profile = profile.sub_profile
        if profile.allows_manual_power and profile.sub_profile is None:
            self.flow.selected_sub_profile = MANUAL_POWER_OPTION
        if user_input is not None:
            return await self.async_step_manufacturer()

        translations = await self._get_translations("common")
        return self.flow.async_show_form(
            step_id=Step.LIBRARY_OPTIONS,
            description_placeholders=self._build_profile_placeholders(profile, translations),
            last_step=False,
        )
