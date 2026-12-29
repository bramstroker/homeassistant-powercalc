"""Config flow for Powercalc integration."""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from inspect import isawaitable
import logging
from typing import Any
import uuid

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryBaseFlow,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    CONF_DEVICE,
    CONF_ENTITY_ID,
    CONF_NAME,
    CONF_UNIQUE_ID,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.helpers.schema_config_entry_flow import SchemaFlowError
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from custom_components.powercalc.configuration.entry import get_entry_config, split_entry_config
from custom_components.powercalc.configuration.plug_meters import clear_plug_meters_if_device_changed
from custom_components.powercalc.validation import vol

from .common import SourceEntity, create_source_entity
from .const import (
    CONF_CALIBRATE,
    CONF_CREATE_COST_SENSOR,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_ENERGY_SENSORS,
    CONF_CREATE_STANDBY_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_ENERGY_SENSOR_PRECISION,
    CONF_GROUP_HISTORY_BACKFILLED,
    CONF_GROUP_HISTORY_IMPORT_ID,
    CONF_LINEAR,
    CONF_MANUFACTURER,
    CONF_MAX_POWER,
    CONF_MODE,
    CONF_MODEL,
    CONF_POWER,
    CONF_SENSOR_TYPE,
    CONF_STANDBY_POWER,
    DISCOVERY_INTEGRATION_NAME,
    DISCOVERY_POWER_PROFILES,
    DISCOVERY_SOURCE_ENTITY,
    DOMAIN,
    DUMMY_ENTITY_ID,
    ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
    CalculationStrategy,
    SensorType,
)
from .device_binding import (
    get_child_devices,
    resolve_device_discovery_source,
    resolve_source_device,
    resolve_structural_parent,
)
from .errors import ModelNotSupportedError, StrategyConfigurationError
from .flow_helper.common import (
    FlowType,
    FormFieldError,
    PowercalcFormStep,
    Step,
    fill_schema_defaults,
    flatten_sections,
)
from .flow_helper.flows.cost import CostConfigFlow, CostOptionsFlow
from .flow_helper.flows.daily_energy import (
    DailyEnergyConfigFlow,
    DailyEnergyOptionsFlow,
)
from .flow_helper.flows.global_configuration import (
    GlobalConfigurationConfigFlow,
    GlobalConfigurationOptionsFlow,
    get_global_powercalc_config,
)
from .flow_helper.flows.group import (
    IMPORT_HISTORY,
    GroupConfigFlow,
    GroupOptionsFlow,
)
from .flow_helper.flows.library import SCHEMA_POWER_SMART_SWITCH, LibraryConfigFlow, LibraryOptionsFlow
from .flow_helper.flows.real_power import RealPowerConfigFlow, RealPowerOptionsFlow
from .flow_helper.flows.virtual_power import (
    SCHEMA_POWER_ADVANCED,
    STRATEGY_STEP_MAPPING,
    VirtualPowerConfigFlow,
    VirtualPowerOptionsFlow,
)
from .flow_helper.profile_preview import async_setup_preview as async_setup_powercalc_preview
from .flow_helper.schema import (
    COST_DOCS_URI,
    SCHEMA_COST_SENSOR_TOGGLE,
    SCHEMA_ENERGY_SENSOR_TOGGLE,
    SCHEMA_SENSOR_ENERGY_OPTIONS,
    SCHEMA_STANDBY_ENERGY_SENSOR_TOGGLE,
    SCHEMA_UTILITY_METER_OPTIONS,
    SCHEMA_UTILITY_METER_TOGGLE,
    build_cost_pricing_schema,
    validate_sources,
)
from .power_profile.factory import get_power_profile
from .power_profile.power_profile import SUPPORTED_DOMAINS, DeviceType, DiscoveryBy, PowerProfile
from .runtime_data import PowercalcConfigEntry
from .strategy.factory import PowerCalculatorStrategyFactory

_LOGGER = logging.getLogger(__name__)

MENU_SENSOR_TYPE = [
    Step.VIRTUAL_POWER,
    Step.MENU_LIBRARY,
    Step.MENU_GROUP,
    Step.DAILY_ENERGY,
    Step.REAL_POWER,
    Step.COST,
]

MENU_OPTIONS = [
    Step.FIXED,
    Step.LINEAR,
    Step.MULTI_SWITCH,
    Step.PLAYBOOK,
    Step.WLED,
]

# Order matters: async_step() delegates to the first handler that defines the requested step.
FLOW_HANDLERS: dict[FlowType, dict[str, type[Any]]] = {
    FlowType.GLOBAL_CONFIGURATION: {
        "config": GlobalConfigurationConfigFlow,
        "options": GlobalConfigurationOptionsFlow,
    },
    FlowType.LIBRARY: {
        "config": LibraryConfigFlow,
        "options": LibraryOptionsFlow,
    },
    FlowType.VIRTUAL_POWER: {
        "config": VirtualPowerConfigFlow,
        "options": VirtualPowerOptionsFlow,
    },
    FlowType.GROUP: {
        "config": GroupConfigFlow,
        "options": GroupOptionsFlow,
    },
    FlowType.DAILY_ENERGY: {
        "config": DailyEnergyConfigFlow,
        "options": DailyEnergyOptionsFlow,
    },
    FlowType.REAL_POWER: {
        "config": RealPowerConfigFlow,
        "options": RealPowerOptionsFlow,
    },
    FlowType.COST: {
        "config": CostConfigFlow,
        "options": CostOptionsFlow,
    },
}


# noinspection PyTypeChecker
class PowercalcCommonFlow(ABC, ConfigEntryBaseFlow):
    def __init__(self) -> None:
        """Initialize options flow."""
        self.sensor_config: ConfigType = {}
        self.global_config: ConfigType = {}
        self.source_entity: SourceEntity | None = None
        self.source_entity_id: str | None = None
        self.selected_profile: PowerProfile | None = None
        self.selected_sub_profile: str | None = None
        self.is_library_flow: bool = False
        self.skip_advanced_step: bool = False
        self.selected_sensor_type: SensorType | None = None
        self.is_options_flow: bool = isinstance(self, OptionsFlow)
        self.strategy: CalculationStrategy | None = None
        self.name: str | None = None
        self.handled_steps: list[Step] = []

        # Initialize flow handlers. Iteration order follows FLOW_HANDLERS, which async_step() relies on.
        flow_key = "options" if self.is_options_flow else "config"
        self.flow_handlers = {flow_type: handlers[flow_key](self) for flow_type, handlers in FLOW_HANDLERS.items()}

        for step in Step:
            step_method = f"async_step_{step}"
            if hasattr(self, step_method):
                continue
            setattr(self, step_method, self._async_step(step))

        super().__init__()

    @staticmethod
    async def async_setup_preview(hass: HomeAssistant) -> None:
        """Set up the config flow preview websocket command."""
        await async_setup_powercalc_preview(hass)

    @abstractmethod
    @callback
    def persist_config_entry(self) -> ConfigFlowResult:
        pass  # pragma: no cover

    def _async_step(self, step: Step) -> Callable[[dict[str, Any] | None], Awaitable[ConfigFlowResult]]:
        """Generate a step handler."""

        async def _async_step(
            user_input: dict[str, Any] | None = None,
        ) -> ConfigFlowResult:
            """Handle a config flow step."""
            return await self.async_step(step, user_input)

        return _async_step

    async def async_step(self, step: Step, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle a config flow step by delegating to specific handler."""
        step_method = f"async_step_{step}"
        for handler in self.flow_handlers.values():
            if hasattr(handler, step_method):
                return await getattr(handler, step_method)(user_input)  # type: ignore[no-any-return]
        raise SchemaFlowError("No handler defined")  # pragma: nocover

    async def validate_strategy_config(
        self,
        user_input: dict[str, Any] | None = None,
        power_profile: PowerProfile | None = None,
    ) -> None:
        """Validate the strategy config."""
        profile = power_profile or self.selected_profile
        strategy_name = CalculationStrategy(
            self.sensor_config.get(CONF_MODE) or profile.calculation_strategy,  # type: ignore
        )
        config = user_input or self.sensor_config
        if profile and profile.allows_manual_power and strategy_name == CalculationStrategy.LINEAR:
            linear_config = config.get(CONF_LINEAR)
            if linear_config and not linear_config.get(CONF_CALIBRATE):
                linear_config.pop(CONF_CALIBRATE, None)
                if linear_config and CONF_MAX_POWER not in linear_config:
                    raise SchemaFlowError("linear_mandatory")

        factory = PowerCalculatorStrategyFactory(self.hass)
        assert self.source_entity is not None
        try:
            await factory.create(
                config,
                strategy_name,
                profile,
                self.source_entity,
            )
        except StrategyConfigurationError as error:
            _LOGGER.error(str(error))
            raise SchemaFlowError(error.get_config_flow_translate_key() or "unknown") from error

    def create_source_entity_selector(
        self,
    ) -> selector.Selector[selector.EntitySelectorConfig]:
        """Create the entity selector for the source entity."""
        if self.is_library_flow:
            return selector.EntitySelector(
                selector.EntitySelectorConfig(domain=list(SUPPORTED_DOMAINS)),
            )
        return selector.EntitySelector()

    def create_device_entity_selector(
        self, domains: list[str], multiple: bool = False
    ) -> selector.Selector[selector.EntitySelectorConfig]:
        entity_registry = er.async_get(self.hass)
        entities: list[str] = []
        if self.source_entity and self.source_entity.device_entry:
            # A multi-channel device is one physical device plus one structural child per channel.
            # Resolve the selected device to the physical device first, so starting from any channel
            # offers all sibling relays of that device. Only structural parentage counts here:
            # following `via_device_id` like discovery does would replace a relay behind a hub by the
            # parent's structural children and drop the relay the user selected.
            source_device = self.source_entity.device_entry
            physical_device = resolve_structural_parent(self.hass, source_device)
            device_ids = [physical_device.id, *(child.id for child in get_child_devices(self.hass, physical_device.id))]
            for device_id in device_ids:
                entities.extend(
                    entity.entity_id
                    for entity in entity_registry.entities.get_entries_for_device_id(device_id)
                    if entity.domain in domains
                )

        return selector.EntitySelector(
            selector.EntitySelectorConfig(
                domain=domains,
                multiple=multiple,
                include_entities=entities,
            ),
        )

    async def handle_form_step(
        self,
        form_step: PowercalcFormStep,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle the current step."""
        if user_input is None:
            return await self._show_form(form_step)

        try:
            user_input = await self._validate_form_step_input(form_step, user_input)
        except SchemaFlowError as exc:
            return await self._show_form(form_step, exc)

        self._store_form_step_input(form_step, user_input)
        next_step = await self._resolve_next_step(form_step, user_input)
        if next_step is None:
            return await self.handle_final_steps(
                skip_advanced=not form_step.continue_advanced_step,
                skip_utility_meter_options=not form_step.continue_utility_meter_options_step,
            )

        return await getattr(self, f"async_step_{next_step}")()  # type: ignore[no-any-return]

    @staticmethod
    async def _validate_form_step_input(
        form_step: PowercalcFormStep,
        user_input: dict[str, Any],
    ) -> dict[str, Any]:
        if form_step.validate_user_input is None:
            return user_input

        validated_input = form_step.validate_user_input(user_input)
        return await validated_input if isawaitable(validated_input) else validated_input

    def _store_form_step_input(
        self,
        form_step: PowercalcFormStep,
        user_input: dict[str, Any],
    ) -> None:
        if CONF_NAME in user_input:
            self.name = user_input[CONF_NAME]

        self.sensor_config.update(user_input)
        self.handled_steps.append(form_step.step)

    @staticmethod
    async def _resolve_next_step(
        form_step: PowercalcFormStep,
        user_input: dict[str, Any],
    ) -> Step | None:
        if not callable(form_step.next_step):
            return form_step.next_step

        next_step = form_step.next_step(user_input)
        return await next_step if isawaitable(next_step) else next_step

    async def handle_final_steps(
        self,
        skip_advanced: bool = False,
        skip_utility_meter_options: bool = False,
    ) -> ConfigFlowResult:
        """Handle the final steps of the flow if needed and persist the config entry."""
        if not skip_advanced and self.selected_sensor_type == SensorType.VIRTUAL_POWER:
            return await self.flow_handlers[FlowType.VIRTUAL_POWER].async_step_power_advanced()  # type: ignore[no-any-return]
        if not skip_utility_meter_options and self.sensor_config.get(CONF_CREATE_UTILITY_METERS):
            return await self.async_step_utility_meter_options()
        return self.persist_config_entry()

    async def _show_form(self, form_step: PowercalcFormStep, error: SchemaFlowError | None = None) -> ConfigFlowResult:
        # Show form for next step
        last_step = None
        if not callable(form_step.next_step):
            last_step = form_step.next_step is None

        schema = await self._get_schema(form_step)
        # noinspection PyTypeChecker
        form_data = form_step.form_data
        if form_data is None:
            form_data = {**self.sensor_config, **get_global_powercalc_config(self)}
        return self.async_show_form(
            step_id=form_step.step,
            data_schema=fill_schema_defaults(schema, form_data),
            errors={"base": str(error)} if error else {},
            last_step=last_step,
            **(form_step.form_kwarg or {}),
        )

    async def _get_schema(self, form_step: PowercalcFormStep) -> vol.Schema:
        if isinstance(form_step.schema, vol.Schema):
            return form_step.schema
        schema = await form_step.schema()
        if schema is None:  # pragma: no cover
            return vol.Schema({})
        return schema

    async def async_step_utility_meter_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the flow for utility meter options."""
        return await self.handle_form_step(
            PowercalcFormStep(
                step=Step.UTILITY_METER_OPTIONS,
                schema=SCHEMA_UTILITY_METER_OPTIONS,
                next_step=Step.GROUP_HISTORY if self.sensor_config.get(IMPORT_HISTORY) else None,
            ),
            user_input,
        )

    def has_main_energy_sensor(self) -> bool:
        default = get_global_powercalc_config(self).get(CONF_CREATE_ENERGY_SENSORS, True)
        return bool(self.sensor_config.get(CONF_CREATE_ENERGY_SENSOR, default))

    def has_energy_sensor(self) -> bool:
        return self.has_main_energy_sensor() or bool(self.sensor_config.get(CONF_CREATE_STANDBY_ENERGY_SENSOR))

    def get_energy_form_data(self) -> dict[str, Any]:
        defaults = get_global_powercalc_config(self).copy()
        # Prefilling the global precision would save it as an explicit override on submit.
        defaults.pop(CONF_ENERGY_SENSOR_PRECISION, None)
        return {**defaults, **self.sensor_config}


class PowercalcConfigFlow(PowercalcCommonFlow, ConfigFlow, domain=DOMAIN):
    """Handle a config flow for PowerCalc."""

    VERSION = 10

    def __init__(self) -> None:
        """Initialize options flow."""
        self.discovered_profiles: dict[str, PowerProfile] = {}
        super().__init__()

    async def async_step_energy_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.handle_form_step(
            PowercalcFormStep(
                step=Step.ENERGY_OPTIONS,
                schema=SCHEMA_SENSOR_ENERGY_OPTIONS,
                form_data=self.get_energy_form_data(),
                continue_utility_meter_options_step=True,
            ),
            user_input,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: PowercalcConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return PowercalcOptionsFlow(config_entry)

    @callback
    def abort_if_unique_id_configured(self) -> None:
        self._abort_if_unique_id_configured()

    async def async_step_integration_discovery(
        self,
        discovery_info: DiscoveryInfoType,
    ) -> ConfigFlowResult:
        """Handle integration discovery."""
        _LOGGER.debug("Starting discovery flow: %s", discovery_info)

        await self.async_set_unique_id(discovery_info.get(CONF_UNIQUE_ID, str(uuid.uuid4())))
        self._abort_if_unique_id_configured()
        self.selected_sensor_type = SensorType.VIRTUAL_POWER
        self.source_entity = discovery_info[DISCOVERY_SOURCE_ENTITY]
        del discovery_info[DISCOVERY_SOURCE_ENTITY]
        if not self.source_entity:
            return self.async_abort(reason="No source entity set")  # pragma: no cover

        self.source_entity_id = self.source_entity.entity_id
        self.name = self.source_entity.name
        integration_name = discovery_info.pop(DISCOVERY_INTEGRATION_NAME, None)

        power_profiles: list[PowerProfile] = []
        if DISCOVERY_POWER_PROFILES in discovery_info:
            power_profiles = discovery_info[DISCOVERY_POWER_PROFILES]
            self.discovered_profiles = {profile.unique_id: profile for profile in power_profiles}
            del discovery_info[DISCOVERY_POWER_PROFILES]

        self.sensor_config = discovery_info.copy()

        self.context["title_placeholders"] = {
            "name": f"{self.name} - {integration_name}" if integration_name else self.name or "",
            "manufacturer": str(self.sensor_config.get(CONF_MANUFACTURER)),
            "model": str(self.sensor_config.get(CONF_MODEL)),
        }

        self.skip_advanced_step = True  # We don't want to ask advanced options when discovered
        self.is_library_flow = True

        if discovery_info.get(CONF_MODE) == CalculationStrategy.WLED:
            return await self.flow_handlers[FlowType.VIRTUAL_POWER].async_step_wled()  # type: ignore[no-any-return]

        if len(power_profiles) > 1:
            return await self.flow_handlers[FlowType.LIBRARY].async_step_library_multi_profile()  # type: ignore[no-any-return]

        self.selected_profile = power_profiles[0]
        return await self.flow_handlers[FlowType.LIBRARY].async_step_library()  # type: ignore[no-any-return]

    async def async_step_reconfigure(self, user_input: ConfigType | None = None) -> ConfigFlowResult:
        """Edit this sensor in place, keeping its identity, history and options."""
        entry = self._get_reconfigure_entry()
        if entry.unique_id == ENTRY_GLOBAL_CONFIG_UNIQUE_ID:
            return self.async_abort(reason="global_options")

        # Every sensor handler implements the same step, so select it by entry type.
        flow_type = FlowType(entry.data.get(CONF_SENSOR_TYPE) or SensorType.VIRTUAL_POWER)
        return await self.flow_handlers[flow_type].async_step_reconfigure(entry, user_input)  # type: ignore[no-any-return]

    async def async_handle_reconfigure_step(
        self,
        entry: ConfigEntry,
        form_step: PowercalcFormStep,
        user_input: ConfigType | None,
    ) -> ConfigFlowResult:
        """Validate and update the displayed fields without changing the entry's identity or options."""
        schema = await self._get_schema(form_step)
        errors = {}
        if user_input is not None:
            try:
                if CONF_NAME in user_input and not user_input[CONF_NAME].strip():
                    raise FormFieldError(CONF_NAME, "invalid_name")
                values = await self._validate_form_step_input(form_step, user_input)
                validate_sources(self.hass, entry, schema, user_input)
            except FormFieldError as err:
                errors[err.field] = str(err)
            except SchemaFlowError as err:
                errors["base"] = str(err)
            else:
                return self._update_reconfigured_entry(entry, schema, values)

        defaults = {**entry.data, **(form_step.form_data or {})}
        defaults[CONF_NAME] = defaults.get(CONF_NAME) or entry.title
        return self.async_show_form(
            step_id=form_step.step,
            data_schema=fill_schema_defaults(schema, defaults if user_input is None else user_input),
            errors=errors,
        )

    def _is_duplicate_virtual_power(self, data: ConfigType, current: ConfigEntry | None = None) -> bool:
        """A single source can control several appliances with distinct names."""
        source = data.get(CONF_ENTITY_ID)
        if (
            not source
            or source == DUMMY_ENTITY_ID
            or data.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER) != SensorType.VIRTUAL_POWER
        ):
            return False

        name = str(data.get(CONF_NAME) or "").strip().casefold()
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if (
                entry is current
                or entry.data.get(CONF_SENSOR_TYPE, SensorType.VIRTUAL_POWER) != SensorType.VIRTUAL_POWER
            ):
                continue
            if entry.data.get(CONF_ENTITY_ID) != source:
                continue
            if (entry.data.get(CONF_NAME) or entry.title).strip().casefold() == name:
                return True
        return False

    @callback
    def _update_reconfigured_entry(
        self, entry: ConfigEntry, schema: vol.Schema, values: ConfigType
    ) -> ConfigFlowResult:
        # Remove omitted optional fields while retaining settings outside this form.
        data = {key: value for key, value in entry.data.items() if key not in schema.schema}
        data.update(values)
        clear_plug_meters_if_device_changed(self.hass, entry, data)
        title = entry.title
        if CONF_NAME in values:
            data[CONF_NAME] = values[CONF_NAME].strip()
            if title == entry.data.get(CONF_NAME):
                title = data[CONF_NAME]
        if self._is_duplicate_virtual_power(data, entry):
            return self.async_abort(reason="already_configured")
        if entry.state in {ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY}:
            return self.async_update_reload_and_abort(entry, data=data, title=title)
        # Loaded entries already reload through the integration's update listener.
        return self.async_update_and_abort(entry, data=data, title=title)

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Start flow when initialized by the user."""

        self.is_library_flow = False
        global_config_entry = self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN,
            ENTRY_GLOBAL_CONFIG_UNIQUE_ID,
        )
        menu = MENU_SENSOR_TYPE.copy()
        if not global_config_entry:
            menu.insert(0, Step.GLOBAL_CONFIGURATION)

        await self.async_set_unique_id(str(uuid.uuid4()))

        return self.async_show_menu(step_id=Step.USER, menu_options=menu)

    async def async_step_menu_library(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the Virtual power (library) step.
        We forward to the virtual_power step, but without the strategy selector displayed.
        """
        self.is_library_flow = True
        return await self.flow_handlers[FlowType.VIRTUAL_POWER].async_step_virtual_power(user_input)  # type: ignore[no-any-return]

    @callback
    def persist_config_entry(self) -> ConfigFlowResult:
        """Create the config entry."""
        if self.unique_id == ENTRY_GLOBAL_CONFIG_UNIQUE_ID:
            return self.async_create_entry(title="Global Configuration", data={}, options=self.global_config)

        entry_data: ConfigType = {
            **self.sensor_config,
            CONF_SENSOR_TYPE: self.selected_sensor_type,
            CONF_NAME: self.name,
        }

        if self.source_entity_id:
            entry_data[CONF_ENTITY_ID] = self.source_entity_id

        profile = self.selected_profile
        source_entity = self.source_entity
        if profile and source_entity and source_entity.device_entry:
            # A multi switch entry belongs to the physical device, so its sensors and the relay picker
            # stay together even when the flow was started from one channel entity.
            device_scoped = (
                profile.discovery_by == DiscoveryBy.DEVICE
                or profile.calculation_strategy == CalculationStrategy.MULTI_SWITCH
            )
            if device_scoped:
                entry_data[CONF_DEVICE] = resolve_device_discovery_source(self.hass, source_entity.device_entry).id

        if self._is_duplicate_virtual_power(entry_data):
            return self.async_abort(reason="already_configured")
        settings = split_entry_config(entry_data)
        return self.async_create_entry(title=str(self.name), data=settings.data, options=settings.options)


class PowercalcOptionsFlow(PowercalcCommonFlow, OptionsFlow):
    """Handle an option flow for PowerCalc."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""
        super().__init__()
        self.sensor_config = get_entry_config(config_entry)
        self.strategy = self.sensor_config.get(CONF_MODE)

    @callback
    def abort_if_unique_id_configured(self) -> None:
        """Return if unique_id is already configured."""
        # pragma: nocover

    async def async_set_unique_id(self, unique_id: str | None, raise_on_progress: bool = True) -> None:
        """Set the unique ID of the flow."""
        # pragma: nocover

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle options flow."""
        self.selected_sensor_type = self.sensor_config.get(CONF_SENSOR_TYPE) or SensorType.VIRTUAL_POWER
        self.source_entity_id = self.sensor_config.get(CONF_ENTITY_ID)

        if self.config_entry.unique_id == ENTRY_GLOBAL_CONFIG_UNIQUE_ID:
            self.global_config = get_global_powercalc_config(self)
            return self.async_show_menu(
                step_id=Step.INIT,
                menu_options=self.flow_handlers[FlowType.GLOBAL_CONFIGURATION].build_global_config_menu(),
            )

        if self.source_entity_id:
            self.source_entity = resolve_source_device(
                self.hass,
                self.sensor_config,
                create_source_entity(
                    self.source_entity_id,
                    self.hass,
                ),
            )
            result = await self.initialize_library_profile()
            if result:
                return result

        return self.async_show_menu(step_id=Step.INIT, menu_options=self.build_menu())

    async def initialize_library_profile(self) -> ConfigFlowResult | None:
        """Initialize the library profile, when manufacturer and model are set."""
        manufacturer: str | None = self.sensor_config.get(CONF_MANUFACTURER)
        model: str | None = self.sensor_config.get(CONF_MODEL)
        if not manufacturer or not model:
            return None

        try:
            self.selected_profile = await get_power_profile(
                self.hass,
                self.sensor_config,
                self.source_entity,
                process_variables=False,
            )
            if self.selected_profile and not self.strategy:
                self.strategy = self.selected_profile.calculation_strategy
        except ModelNotSupportedError:
            return self.async_abort(reason="model_not_supported")
        return None

    def build_menu(self) -> list[Step]:
        """Build the options menu."""
        if self.selected_sensor_type == SensorType.COST:
            return [Step.COST]

        menu = [Step.BASIC_OPTIONS]
        if self.selected_sensor_type == SensorType.VIRTUAL_POWER:
            menu.extend(self.build_virtual_power_menu())
        if self.selected_sensor_type == SensorType.DAILY_ENERGY:
            menu.append(Step.DAILY_ENERGY)
        if self.selected_sensor_type == SensorType.REAL_POWER:
            menu.extend([Step.REAL_POWER, Step.ENERGY_OPTIONS])
        if self.selected_sensor_type == SensorType.GROUP:
            menu.extend(self.flow_handlers[FlowType.GROUP].build_group_menu())

        if self.sensor_config.get(CONF_CREATE_COST_SENSOR):
            menu.append(Step.COST_OPTIONS)

        if self.sensor_config.get(CONF_CREATE_UTILITY_METERS):
            menu.append(Step.UTILITY_METER_OPTIONS)

        return menu

    def build_virtual_power_menu(self) -> list[Step]:
        """Build the options menu entries specific to virtual power sensors."""
        menu: list[Step] = []
        if self.strategy and self.should_add_strategy_option_to_menu():
            menu.append(STRATEGY_STEP_MAPPING[self.strategy])
        if self.selected_profile:
            menu.append(Step.LIBRARY_OPTIONS)
            if self.flow_handlers[FlowType.LIBRARY].can_configure_plug_totals():
                menu.append(Step.PLUG_TOTALS)
        if self.should_add_select_device_to_menu():
            menu.append(Step.SELECT_DEVICE)
        menu.append(Step.ADVANCED_OPTIONS)
        if self.has_energy_sensor():
            menu.append(Step.ENERGY_OPTIONS)
        return menu

    def should_add_select_device_to_menu(self) -> bool:
        """Check whether the device selection should be added to the menu."""
        if not self.selected_profile or self.selected_profile.discovery_by not in [
            DiscoveryBy.DEVICE,
            DiscoveryBy.CONFIG_ENTRY,
        ]:
            return False

        if self.selected_profile.discovery_by == DiscoveryBy.CONFIG_ENTRY:
            # Only devices of the source config entry are selectable, so there must be something to choose from.
            return len(self.flow_handlers[FlowType.LIBRARY].get_selectable_devices()) > 1

        return True

    def should_add_strategy_option_to_menu(self) -> bool:
        """Check whether the strategy option should be added to the menu."""
        if not self.strategy or self.strategy not in STRATEGY_STEP_MAPPING:
            return False

        if self.selected_profile:
            if self.strategy == CalculationStrategy.FIXED and not self.selected_profile.needs_fixed_config:
                return False

            if self.strategy == CalculationStrategy.LINEAR and not self.selected_profile.needs_linear_config:
                return False

        return True

    async def async_step_basic_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the basic options flow."""
        return await self.async_handle_options_step(user_input, self.build_basic_options_schema(), Step.BASIC_OPTIONS)

    async def async_step_advanced_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the basic options flow."""
        return await self.async_handle_options_step(user_input, SCHEMA_POWER_ADVANCED, Step.ADVANCED_OPTIONS)

    async def async_step_utility_meter_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the basic options flow."""
        return await self.async_handle_options_step(
            user_input,
            SCHEMA_UTILITY_METER_OPTIONS,
            Step.UTILITY_METER_OPTIONS,
        )

    async def async_step_energy_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        schema = fill_schema_defaults(SCHEMA_SENSOR_ENERGY_OPTIONS, self.get_energy_form_data())
        return await self.async_handle_options_step(user_input, schema, Step.ENERGY_OPTIONS)

    async def async_step_cost_options(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the per sensor energy price override."""
        return await self.async_handle_options_step(
            user_input,
            build_cost_pricing_schema(self.hass, self.sensor_config.get(CONF_ENERGY_PRICE_SENSOR)),
            Step.COST_OPTIONS,
            form_kwarg={"description_placeholders": {"docs_uri": COST_DOCS_URI}},
        )

    async def async_handle_options_step(
        self,
        user_input: dict[str, Any] | None,
        schema: vol.Schema,
        step: Step,
        form_kwarg: dict[str, Any] | None = None,
        validate: Callable[[dict[str, Any]], dict[str, str] | None] | None = None,
    ) -> ConfigFlowResult:
        """
        Generic handler for all the option steps.
        processes user input against the select schema.
        And finally persist the changes on the config entry

        An optional `validate` callback receives the user input with any collapsible sections
        flattened, and returns errors to show on the form.
        """
        errors: dict[str, str] | None = {}
        schema = fill_schema_defaults(schema, self.sensor_config)
        if user_input is not None:
            errors = validate(flatten_sections(user_input, schema)) if validate else None
            if not errors:
                errors = await self.process_all_options(user_input, schema)
            if not errors:
                return self.persist_config_entry()
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors, **(form_kwarg or {}))

    def persist_config_entry(self) -> ConfigFlowResult:
        """Persist changed options on the config entry."""
        data = (
            self.config_entry.unique_id == ENTRY_GLOBAL_CONFIG_UNIQUE_ID and self.global_config
        ) or self.sensor_config
        if self.selected_sensor_type == SensorType.GROUP:
            for key in [CONF_GROUP_HISTORY_IMPORT_ID, CONF_GROUP_HISTORY_BACKFILLED]:
                if key in self.config_entry.data:
                    data[key] = self.config_entry.data[key]
                else:
                    data.pop(key, None)

        clear_plug_meters_if_device_changed(self.hass, self.config_entry, data)
        settings = split_entry_config(data, self.config_entry)
        # Home Assistant saves the returned options. Commit mixed changes together
        # so the update listener never reloads a half-updated sensor.
        if settings.data != self.config_entry.data:
            self.hass.config_entries.async_update_entry(self.config_entry, data=settings.data, options=settings.options)
        # Failed entries have no update listener to reload the corrected settings.
        if self.config_entry.state in {ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY}:
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        return self.async_create_entry(title="", data=settings.options)

    async def process_all_options(self, user_input: dict[str, Any], schema: vol.Schema) -> dict[str, str] | None:
        """
        Process the provided user input against the schema,
        and save the options data in current_config to save later on
        """

        assert self.cur_step is not None
        current_step: Step = Step(str(self.cur_step["step_id"]))
        is_strategy_step = current_step in STRATEGY_STEP_MAPPING.values()
        if self.strategy and is_strategy_step:
            if (
                self.strategy == CalculationStrategy.FIXED
                and self.selected_profile
                and self.selected_profile.device_type == DeviceType.SMART_SWITCH
            ):
                self._process_user_input(user_input, SCHEMA_POWER_SMART_SWITCH)
                user_input = {CONF_POWER: user_input.get(CONF_POWER, 0)}

            strategy_options = await self.flow_handlers[FlowType.VIRTUAL_POWER].build_strategy_config(user_input or {})

            if self.strategy != CalculationStrategy.LUT:
                self.sensor_config.update({str(self.strategy): strategy_options})

            try:
                await self.validate_strategy_config()
                return None
            except SchemaFlowError as exc:
                return {"base": str(exc)}

        self._process_user_input(user_input, schema)

        if CONF_ENTITY_ID in user_input:
            self.sensor_config[CONF_ENTITY_ID] = user_input[CONF_ENTITY_ID]

        return None

    def _process_user_input(
        self,
        user_input: dict[str, Any],
        schema: vol.Schema,
    ) -> None:
        """
        Process the provided user input against the schema.
        Update current_config with the new options. Used to save the data to the config entry later.
        """
        for key, val in schema.schema.items():
            base_key = key.schema if isinstance(key, vol.Marker) else key
            if isinstance(val, section):
                # Recurse into collapsible sections, whose values are nested under the section key.
                self._process_user_input(user_input.get(base_key) or {}, val.schema)
                continue
            if base_key in user_input:
                self.sensor_config[base_key] = user_input.get(base_key)
            elif base_key in self.sensor_config:
                self.sensor_config.pop(base_key)

    def build_basic_options_schema(self) -> vol.Schema:
        """Build the basic options schema. depending on the selected sensor type."""
        if self.selected_sensor_type in [SensorType.REAL_POWER, SensorType.DAILY_ENERGY]:
            return vol.Schema(
                {
                    **SCHEMA_COST_SENSOR_TOGGLE.schema,
                    **SCHEMA_UTILITY_METER_TOGGLE.schema,
                },
            )

        if self.selected_sensor_type == SensorType.GROUP:
            return vol.Schema(
                {
                    **SCHEMA_ENERGY_SENSOR_TOGGLE.schema,
                    **SCHEMA_COST_SENSOR_TOGGLE.schema,
                    **SCHEMA_UTILITY_METER_TOGGLE.schema,
                },
            )

        schema = vol.Schema({})

        if self.source_entity_id != DUMMY_ENTITY_ID:
            schema = schema.extend(
                {vol.Optional(CONF_ENTITY_ID): self.create_source_entity_selector()},
            )

        if not (self.selected_profile and self.selected_profile.only_self_usage):
            schema = schema.extend(
                {vol.Optional(CONF_STANDBY_POWER): vol.Coerce(float)},
            )

        return schema.extend(
            {
                **SCHEMA_ENERGY_SENSOR_TOGGLE.schema,
                **SCHEMA_STANDBY_ENERGY_SENSOR_TOGGLE.schema,
                **SCHEMA_COST_SENSOR_TOGGLE.schema,
                **SCHEMA_UTILITY_METER_TOGGLE.schema,
            },
        )
