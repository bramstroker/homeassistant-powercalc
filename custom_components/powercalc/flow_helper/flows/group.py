"""Group-related logic for the config flow."""

from collections import Counter
from collections.abc import Callable
import logging
from string import punctuation
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlowResult
from homeassistant.const import (
    ATTR_FRIENDLY_NAME,
    CONF_DEVICE,
    CONF_DOMAIN,
    CONF_ENTITY_ID,
    CONF_NAME,
    CONF_UNIQUE_ID,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.helpers.schema_config_entry_flow import SchemaFlowError
from homeassistant.helpers.selector import TextSelector
from homeassistant.util import dt as dt_util

from custom_components.powercalc.const import (
    CONF_AREA,
    CONF_CREATE_ENERGY_SENSOR,
    CONF_CREATE_UTILITY_METERS,
    CONF_EXCLUDE_ENTITIES,
    CONF_FLOOR,
    CONF_FORCE_CALCULATE_GROUP_ENERGY,
    CONF_GROUP,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_ENERGY_START_AT_ZERO,
    CONF_GROUP_HISTORY_BACKFILLED,
    CONF_GROUP_HISTORY_IMPORT_ID,
    CONF_GROUP_MEMBER_DEVICES,
    CONF_GROUP_MEMBER_SENSORS,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_TRACKED_AUTO,
    CONF_GROUP_TRACKED_POWER_ENTITIES,
    CONF_GROUP_TYPE,
    CONF_HIDE_MEMBERS,
    CONF_INCLUDE_NON_POWERCALC_SENSORS,
    CONF_MAIN_POWER_SENSOR,
    CONF_NEW_GROUP,
    CONF_SENSOR_TYPE,
    CONF_SUB_GROUPS,
    CONF_SUBTRACT_ENTITIES,
    DOMAIN,
    GroupType,
    SensorType,
)
from custom_components.powercalc.flow_helper.common import (
    PowercalcFormStep,
    Step,
    fill_schema_defaults,
    flatten_sections,
)
from custom_components.powercalc.flow_helper.schema import SCHEMA_ENERGY_SENSOR_TOGGLE, SCHEMA_UTILITY_METER_TOGGLE
from custom_components.powercalc.group_include.include import find_entities
from custom_components.powercalc.sensors.group.config_entry_utils import get_group_entries
from custom_components.powercalc.sensors.group.custom import resolve_entity_ids_recursively
from custom_components.powercalc.sensors.group.history import async_remove_history, async_save_plan, is_recorder_loaded
from custom_components.powercalc.sensors.group.history_plan import (
    EPOCH,
    PLAN_ENERGY_UNIT,
    HistoryKind,
    HistoryPlan,
    HistoryPlanError,
    async_plan_backfill,
    async_plan_history,
    get_history_cutoff,
)
from custom_components.powercalc.sensors.group.tracked_untracked import find_auto_tracked_power_entities
from custom_components.powercalc.sensors.power import PowerSensor
from custom_components.powercalc.validation import vol

if TYPE_CHECKING:
    from custom_components.powercalc.config_flow import PowercalcCommonFlow, PowercalcConfigFlow, PowercalcOptionsFlow

_LOGGER = logging.getLogger(__name__)

# Constants
UNIQUE_ID_TRACKED_UNTRACKED = "pc_tracked_untracked"

SECTION_GROUP_MEMBERS = "members"
SECTION_GROUP_OPTIONS = "options"
IMPORT_HISTORY = "import_history"
_MARKDOWN_ESCAPES = str.maketrans({char: f"\\{char}" for char in punctuation})


def _format_history_sources(hass: HomeAssistant, sources: set[str], gaps: set[str]) -> dict[str, str]:
    """Use display names where available, keeping duplicate names distinguishable."""
    names = {}
    for entity_id in sources | gaps:
        state = hass.states.get(entity_id)
        name = state.attributes.get(ATTR_FRIENDLY_NAME) if state else None
        names[entity_id] = " ".join(name.split()) if isinstance(name, str) else ""

    counts = Counter(name.casefold() for name in names.values())
    labels = {}
    for entity_id, name in names.items():
        if not name or name == entity_id:
            labels[entity_id] = f"`{entity_id}`"
        elif counts[name.casefold()] > 1:
            labels[entity_id] = f"{name.translate(_MARKDOWN_ESCAPES)} (`{entity_id}`)"
        else:
            labels[entity_id] = name.translate(_MARKDOWN_ESCAPES)

    return {
        "sources": "\n".join(f"- {labels[entity_id]}" for entity_id in sorted(sources)),
        "gaps": "\n".join(f"- {labels[entity_id]}" for entity_id in sorted(gaps)) or "—",
    }


# Schemas
SCHEMA_GROUP = vol.Schema(
    {
        vol.Required(CONF_NAME): str,
        vol.Optional(CONF_DEVICE): selector.DeviceSelector(),
    },
)

SCHEMA_GROUP_DOMAIN_OPTIONS = vol.Schema(
    {
        vol.Required(CONF_DOMAIN): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=["all"] + [cls.value for cls in Platform],
                mode=selector.SelectSelectorMode.DROPDOWN,
            ),
        ),
        vol.Optional(CONF_EXCLUDE_ENTITIES): selector.EntitySelector(
            selector.EntitySelectorConfig(
                domain=Platform.SENSOR,
                device_class=[SensorDeviceClass.ENERGY, SensorDeviceClass.POWER],
                multiple=True,
            ),
        ),
    },
)

SCHEMA_GROUP_DOMAIN = vol.Schema(
    {
        vol.Required(CONF_NAME): str,
        **SCHEMA_GROUP_DOMAIN_OPTIONS.schema,
        **SCHEMA_ENERGY_SENSOR_TOGGLE.schema,
        **SCHEMA_UTILITY_METER_TOGGLE.schema,
    },
)

SCHEMA_GROUP_SUBTRACT_OPTIONS = vol.Schema(
    {
        vol.Required(CONF_ENTITY_ID): selector.EntitySelector(
            selector.EntitySelectorConfig(
                domain=Platform.SENSOR,
                device_class=SensorDeviceClass.POWER,
                multiple=False,
            ),
        ),
        vol.Optional(CONF_SUBTRACT_ENTITIES): selector.EntitySelector(
            selector.EntitySelectorConfig(
                domain=Platform.SENSOR,
                device_class=SensorDeviceClass.POWER,
                multiple=True,
            ),
        ),
    },
)

SCHEMA_GROUP_SUBTRACT = vol.Schema(
    {
        vol.Required(CONF_NAME): selector.TextSelector(),
        **SCHEMA_GROUP_SUBTRACT_OPTIONS.schema,
        **SCHEMA_ENERGY_SENSOR_TOGGLE.schema,
        **SCHEMA_UTILITY_METER_TOGGLE.schema,
    },
)

SCHEMA_GROUP_TRACKED_UNTRACKED = vol.Schema(
    {
        vol.Optional(CONF_MAIN_POWER_SENSOR): selector.EntitySelector(
            selector.EntitySelectorConfig(
                domain=Platform.SENSOR,
                device_class=SensorDeviceClass.POWER,
            ),
        ),
        vol.Required(CONF_GROUP_TRACKED_AUTO): selector.BooleanSelector(),
        **SCHEMA_ENERGY_SENSOR_TOGGLE.schema,
        **SCHEMA_UTILITY_METER_TOGGLE.schema,
    },
)

SCHEMA_GROUP_TRACKED_UNTRACKED_MANUAL = vol.Schema(
    {
        vol.Required(CONF_GROUP_TRACKED_POWER_ENTITIES): selector.EntitySelector(
            selector.EntitySelectorConfig(
                domain=Platform.SENSOR,
                device_class=SensorDeviceClass.POWER,
                multiple=True,
            ),
        ),
    },
)

MENU_GROUP = [
    Step.GROUP_CUSTOM,
    Step.GROUP_DOMAIN,
    Step.GROUP_SUBTRACT,
    Step.GROUP_TRACKED_UNTRACKED,
]

# Mappings
GROUP_SCHEMAS: dict[GroupType, vol.Schema] = {
    GroupType.CUSTOM: SCHEMA_GROUP,
    GroupType.DOMAIN: SCHEMA_GROUP_DOMAIN,
    GroupType.SUBTRACT: SCHEMA_GROUP_SUBTRACT,
    GroupType.TRACKED_UNTRACKED: SCHEMA_GROUP_TRACKED_UNTRACKED,
}

GROUP_STEP_MAPPING: dict[GroupType, Step] = {
    GroupType.CUSTOM: Step.GROUP_CUSTOM,
    GroupType.DOMAIN: Step.GROUP_DOMAIN,
    GroupType.STANDBY: Step.GROUP_DOMAIN,
    GroupType.SUBTRACT: Step.GROUP_SUBTRACT,
    GroupType.TRACKED_UNTRACKED: Step.GROUP_TRACKED_UNTRACKED,
}


def validate_group_input(user_input: dict[str, Any] | None = None) -> None:
    """Validate the group form."""
    required_keys = {
        CONF_SUB_GROUPS,
        CONF_GROUP_POWER_ENTITIES,
        CONF_GROUP_ENERGY_ENTITIES,
        CONF_GROUP_MEMBER_SENSORS,
        CONF_GROUP_MEMBER_DEVICES,
        CONF_AREA,
        CONF_FLOOR,
    }

    if not any((user_input or {}).get(key) for key in required_keys):
        raise SchemaFlowError("group_mandatory")


def create_schema_group_custom(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None = None,
    is_option_flow: bool = False,
) -> vol.Schema:
    """Create config schema for groups.

    Presented in the GUI as two collapsible sections (members and options).
    """
    member_sensors = [
        selector.SelectOptionDict(value=config_entry.entry_id, label=config_entry.title)
        for config_entry in hass.config_entries.async_entries(DOMAIN)
        if config_entry.data.get(CONF_SENSOR_TYPE)
        in [SensorType.VIRTUAL_POWER, SensorType.REAL_POWER, SensorType.DAILY_ENERGY]
        and config_entry.unique_id is not None
        and config_entry.title is not None
    ]
    member_sensor_selector = selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=member_sensors,
            multiple=True,
            mode=selector.SelectSelectorMode.DROPDOWN,
        ),
    )

    members_schema = vol.Schema(
        {
            vol.Optional(CONF_GROUP_MEMBER_SENSORS): member_sensor_selector,
            vol.Optional(CONF_GROUP_MEMBER_DEVICES): selector.DeviceSelector(
                selector.DeviceSelectorConfig(
                    multiple=True,
                    entity=selector.EntityFilterSelectorConfig(
                        device_class=[SensorDeviceClass.POWER, SensorDeviceClass.ENERGY],
                    ),
                ),
            ),
            vol.Optional(CONF_GROUP_POWER_ENTITIES): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain=Platform.SENSOR,
                    device_class=SensorDeviceClass.POWER,
                    multiple=True,
                ),
            ),
            vol.Optional(CONF_GROUP_ENERGY_ENTITIES): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain=Platform.SENSOR,
                    device_class=SensorDeviceClass.ENERGY,
                    multiple=True,
                ),
            ),
            vol.Optional(CONF_SUB_GROUPS): create_group_selector(hass, current_entry=config_entry),
            vol.Optional(CONF_AREA): selector.AreaSelector(),
            vol.Optional(CONF_FLOOR): selector.FloorSelector(),
        },
    )

    options_schema = vol.Schema(
        {
            vol.Optional(CONF_DEVICE): selector.DeviceSelector(),
            vol.Optional(CONF_HIDE_MEMBERS, default=False): selector.BooleanSelector(),
            vol.Optional(CONF_INCLUDE_NON_POWERCALC_SENSORS, default=True): selector.BooleanSelector(),
            vol.Optional(CONF_FORCE_CALCULATE_GROUP_ENERGY, default=False): selector.BooleanSelector(),
        },
    )

    if not is_option_flow:
        options_schema = options_schema.extend(
            {
                vol.Optional(CONF_GROUP_ENERGY_START_AT_ZERO, default=True): selector.BooleanSelector(),
                **SCHEMA_ENERGY_SENSOR_TOGGLE.schema,
                **SCHEMA_UTILITY_METER_TOGGLE.schema,
            },
        )

    if not is_option_flow and is_recorder_loaded(hass):
        options_schema = options_schema.extend(
            {
                vol.Optional(IMPORT_HISTORY, default=False): selector.BooleanSelector(),
            }
        )

    return vol.Schema(
        {
            vol.Required(SECTION_GROUP_MEMBERS): section(members_schema),
            vol.Required(SECTION_GROUP_OPTIONS): section(options_schema),
        },
    )


def create_group_selector(
    hass: HomeAssistant,
    current_entry: ConfigEntry | None = None,
    group_entries: list[ConfigEntry] | None = None,
) -> selector.Selector[selector.SelectSelectorConfig]:
    """Create the group selector."""
    options = [
        selector.SelectOptionDict(
            value=config_entry.entry_id,
            label=config_entry.title,
        )
        for config_entry in (group_entries or get_group_entries(hass, GroupType.CUSTOM))
        if current_entry is None or config_entry.entry_id != current_entry.entry_id
    ]

    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            multiple=True,
            mode=selector.SelectSelectorMode.DROPDOWN,
            custom_value=True,
        ),
    )


async def create_schema_tracked_untracked_auto(hass: HomeAssistant) -> vol.Schema:
    """Handle the flow for tracked/untracked group sensor."""
    tracked_entities = await find_auto_tracked_power_entities(hass)

    return vol.Schema(
        {
            vol.Optional(CONF_EXCLUDE_ENTITIES): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    multiple=True,
                    include_entities=list(tracked_entities),
                ),
            ),
        },
    )


async def create_schema_group_tracked_untracked_manual(
    hass: HomeAssistant,
    user_input: dict[str, Any] | None = None,
    schema: vol.Schema | None = None,
) -> vol.Schema:
    """Handle the flow for tracked/untracked group sensor."""
    if not schema:
        schema = SCHEMA_GROUP_TRACKED_UNTRACKED_MANUAL

    if not user_input:
        result = await find_entities(hass)
        tracked_entities = [entity.entity_id for entity in result.resolved if isinstance(entity, PowerSensor)]
        schema = fill_schema_defaults(schema, {CONF_GROUP_TRACKED_POWER_ENTITIES: tracked_entities})

    return schema


class GroupFlow:
    def __init__(self, flow: PowercalcCommonFlow) -> None:
        self.flow = flow
        self._history_plan: HistoryPlan | None = None

    async def async_step_assign_groups(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the flow for assigning groups."""
        group_entries = get_group_entries(self.flow.hass, GroupType.CUSTOM)
        if not group_entries:
            return await self.flow.handle_final_steps()

        schema = vol.Schema(
            {
                vol.Optional(CONF_GROUP): create_group_selector(self.flow.hass, group_entries=group_entries),
                vol.Optional(CONF_NEW_GROUP): TextSelector(),
            },
        )

        def _validate(user_input: dict[str, Any]) -> dict[str, Any]:
            groups = user_input.get(CONF_GROUP) or []
            new_group = user_input.get(CONF_NEW_GROUP)
            if new_group:
                groups.append(new_group)
            return {CONF_GROUP: groups}

        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.ASSIGN_GROUPS,
                schema=schema,
                continue_advanced_step=True,
                continue_utility_meter_options_step=True,
                validate_user_input=_validate,
            ),
            user_input,
        )

    async def async_step_group_history(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Read the selected members' history for the preview."""
        if user_input is not None and not user_input[IMPORT_HISTORY]:
            return self._finish_history()
        try:
            self._history_plan = await self._async_plan_history()
        except (HomeAssistantError, TimeoutError) as err:
            return self.flow.async_show_form(
                step_id=Step.GROUP_HISTORY,
                data_schema=vol.Schema({vol.Required(IMPORT_HISTORY, default=False): selector.BooleanSelector()}),
                errors={"base": self._get_history_error_key(err)},
            )
        return await self.async_step_group_history_preview()

    async def _async_plan_history(self) -> HistoryPlan:
        hass = self.flow.hass
        config = self.flow.sensor_config
        energy_members = await resolve_entity_ids_recursively(hass, config, SensorDeviceClass.ENERGY)
        power_members = await resolve_entity_ids_recursively(hass, config, SensorDeviceClass.POWER)
        return await async_plan_history(
            hass, energy_members, power_members, start_at_zero=bool(config.get(CONF_GROUP_ENERGY_START_AT_ZERO, True))
        )

    @staticmethod
    def _get_history_error_key(err: HomeAssistantError | TimeoutError) -> str:
        if isinstance(err, HistoryPlanError):
            _LOGGER.debug("Group history selection is not usable: %s", err)
            return err.error_key
        _LOGGER.warning("Could not read the group history: %s", str(err) or type(err).__name__)
        if isinstance(err, TimeoutError):
            return "history_read_timeout"
        return "history_read_failed"

    async def async_step_group_history_preview(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Confirm the exact history that PowerCalc will import."""
        plan = self._history_plan
        assert plan is not None
        if user_input is None:
            return self._show_history_preview(plan)
        if not user_input[IMPORT_HISTORY]:
            return self._finish_history()

        if not plan.backfill_targets and plan.cutoff != get_history_cutoff():
            try:
                self._history_plan = await self._async_plan_history()
            except (HomeAssistantError, TimeoutError) as err:
                return self._show_history_preview(plan, self._get_history_error_key(err))
            return self._show_history_preview(self._history_plan, "history_preview_updated")

        try:
            return await self._async_confirm_history(str(uuid4()), plan)
        except HistoryPlanError as err:
            return self._show_history_preview(plan, self._get_history_error_key(err))
        except HomeAssistantError as err:
            _LOGGER.warning("Could not save the group history plan: %s", err)
            return self._show_history_preview(plan, "history_save_failed")

    def _show_history_preview(self, plan: HistoryPlan, error: str | None = None) -> ConfigFlowResult:
        total = plan.energy_total
        return self.flow.async_show_form(
            step_id=Step.GROUP_HISTORY_PREVIEW,
            data_schema=vol.Schema({vol.Required(IMPORT_HISTORY, default=True): selector.BooleanSelector()}),
            description_placeholders={
                "start": dt_util.as_local(plan.first_hour).strftime("%Y-%m-%d %H:%M"),
                "end": dt_util.as_local(plan.cutoff).strftime("%Y-%m-%d %H:%M"),
                "total": f"{total:.3f} {PLAN_ENERGY_UNIT}" if total is not None else "—",
                **_format_history_sources(self.flow.hass, plan.sources, plan.gaps),
            },
            errors={"base": error} if error else None,
        )

    async def _async_confirm_history(self, import_id: str, plan: HistoryPlan) -> ConfigFlowResult:
        await async_save_plan(self.flow.hass, import_id, plan)
        self.flow.sensor_config[CONF_GROUP_HISTORY_IMPORT_ID] = import_id
        return self._finish_history()

    def _finish_history(self) -> ConfigFlowResult:
        self.flow.sensor_config.pop(IMPORT_HISTORY, None)
        return self.flow.persist_config_entry()


class GroupConfigFlow(GroupFlow):
    """
    Encapsulates all group-related steps for config & options flows.
    Composition-based: call from ConfigFlow/OptionsFlow and delegate here.
    Expects the parent 'flow' to expose:
      - hass
      - sensor_config: dict
      - name: str | None
      - selected_sensor_type: str | None
      - async_set_unique_id(), _abort_if_unique_id_configured()
      - handle_form_step(PowercalcFormStep, user_input) -> ConfigFlowResult
      - async_show_menu(...), fill_schema_defaults(...),
      - create_group_selector(...), create_schema_group_custom(...)

    We deliberately keep this controller dumb: it only handles group UX.
    """

    def __init__(self, flow: PowercalcConfigFlow) -> None:
        super().__init__(flow)
        self.flow: PowercalcConfigFlow = flow

    async def async_step_menu_group(self, _: dict[str, Any] | None = None) -> ConfigFlowResult:
        menu = [Step.GROUP_CUSTOM, Step.GROUP_DOMAIN, Step.GROUP_SUBTRACT, Step.GROUP_TRACKED_UNTRACKED]
        # Hide tracked/untracked if already present
        entry = self.flow.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN,
            UNIQUE_ID_TRACKED_UNTRACKED,
        )
        if entry:
            menu.remove(Step.GROUP_TRACKED_UNTRACKED)
        return self.flow.async_show_menu(step_id=Step.MENU_GROUP, menu_options=menu)

    async def handle_group_step(
        self,
        group_type: GroupType,
        user_input: dict[str, Any] | None = None,
        schema: vol.Schema | None = None,
        next_step: Callable[[dict[str, Any]], Step | None] | None = None,
    ) -> ConfigFlowResult:
        resolved_schema = schema or GROUP_SCHEMAS[group_type]

        def _validate(ui: dict[str, Any]) -> dict[str, Any]:
            # Flatten collapsible sections (e.g. the custom group members/options) back to flat keys.
            ui = flatten_sections(ui, resolved_schema)
            if group_type == GroupType.CUSTOM:
                validate_group_input(ui)
                if ui.get(IMPORT_HISTORY) and (
                    not is_recorder_loaded(self.flow.hass)
                    or not ui.get(CONF_CREATE_ENERGY_SENSOR, True)
                    or ui.get(CONF_FORCE_CALCULATE_GROUP_ENERGY)
                ):
                    raise SchemaFlowError("history_unavailable")

            self.flow.name = ui.get(CONF_NAME)
            self.flow.sensor_config.update(ui)
            self.flow.sensor_config.update({CONF_GROUP_TYPE: group_type})
            return ui

        self.flow.selected_sensor_type = SensorType.GROUP
        step = GROUP_STEP_MAPPING[group_type]

        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=step,
                schema=resolved_schema,
                validate_user_input=_validate,
                continue_utility_meter_options_step=True,
                next_step=next_step,
            ),
            user_input,
        )

    async def async_step_group_custom(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # Keep the name at top level; the remaining fields are grouped into collapsible sections.
        schema = vol.Schema({vol.Required(CONF_NAME): str}).extend(create_schema_group_custom(self.flow.hass).schema)

        def next_step(config: dict[str, Any]) -> Step | None:
            if not config.get(IMPORT_HISTORY):
                self.flow.sensor_config.pop(IMPORT_HISTORY, None)
                return None
            return Step.UTILITY_METER_OPTIONS if config.get(CONF_CREATE_UTILITY_METERS) else Step.GROUP_HISTORY

        return await self.handle_group_step(
            GroupType.CUSTOM,
            user_input,
            schema,
            next_step=next_step,
        )

    async def async_step_group_domain(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.handle_group_step(GroupType.DOMAIN, user_input)

    async def async_step_group_subtract(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.handle_group_step(GroupType.SUBTRACT, user_input)

    async def async_step_group_tracked_untracked(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.flow.async_set_unique_id(UNIQUE_ID_TRACKED_UNTRACKED)
        self.flow.abort_if_unique_id_configured()
        if user_input is not None:
            user_input[CONF_NAME] = "Tracked / Untracked"

        def _next(ui: dict[str, Any]) -> Step | None:
            return (
                Step.GROUP_TRACKED_UNTRACKED_AUTO
                if bool(ui.get("group_tracked_auto", True))
                else Step.GROUP_TRACKED_UNTRACKED_MANUAL
            )

        return await self.handle_group_step(
            GroupType.TRACKED_UNTRACKED,
            user_input,
            schema=SCHEMA_GROUP_TRACKED_UNTRACKED,
            next_step=_next,
        )

    async def async_step_group_tracked_untracked_auto(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        schema = await create_schema_tracked_untracked_auto(self.flow.hass)
        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.GROUP_TRACKED_UNTRACKED_AUTO,
                schema=schema,
                continue_utility_meter_options_step=True,
            ),
            user_input,
        )

    async def async_step_group_tracked_untracked_manual(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        schema = await create_schema_group_tracked_untracked_manual(self.flow.hass, user_input)
        return await self.flow.handle_form_step(
            PowercalcFormStep(
                step=Step.GROUP_TRACKED_UNTRACKED_MANUAL,
                schema=schema,
                continue_utility_meter_options_step=True,
            ),
            user_input,
        )


class GroupOptionsFlow(GroupFlow):
    """Handle an option flow for PowerCalc."""

    def __init__(self, flow: PowercalcOptionsFlow) -> None:
        super().__init__(flow)
        self.flow: PowercalcOptionsFlow = flow

    async def async_step_group_custom(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the group options flow."""
        return await self.flow.async_handle_options_step(
            user_input,
            create_schema_group_custom(self.flow.hass, self.flow.config_entry, True),
            Step.GROUP_CUSTOM,
        )

    def _can_backfill_history(self) -> bool:
        entry = self.flow.config_entry
        data = entry.data
        return (
            entry.state == ConfigEntryState.LOADED
            and data.get(CONF_GROUP_TYPE, GroupType.CUSTOM) == GroupType.CUSTOM
            and not data.get(CONF_FORCE_CALCULATE_GROUP_ENERGY)
            and not data.get(CONF_GROUP_HISTORY_IMPORT_ID)
            and not data.get(CONF_GROUP_HISTORY_BACKFILLED)
            and is_recorder_loaded(self.flow.hass)
        )

    async def _async_plan_history(self) -> HistoryPlan:
        if not self._can_backfill_history():
            raise HistoryPlanError("This group no longer supports backfill", "history_group_changed")
        hass, entry = self.flow.hass, self.flow.config_entry
        self.flow.sensor_config = dict(entry.data)
        registry = er.async_get(hass)
        group_unique_id = str(entry.data.get(CONF_UNIQUE_ID, entry.unique_id) or entry.entry_id)
        targets = {}
        creation_dates = [entry.created_at]
        for kind, unique_id in [
            (HistoryKind.ENERGY, f"{group_unique_id}_energy"),
            (HistoryKind.POWER, group_unique_id),
        ]:
            entity_id = registry.async_get_entity_id(Platform.SENSOR, DOMAIN, unique_id)
            if entity_id is None or (entity := registry.async_get(entity_id)) is None:
                continue
            if entity.config_entry_id == entry.entry_id and not entity.disabled:
                targets[kind] = entity_id
                creation_dates.append(entity.created_at)

        energy_members = await resolve_entity_ids_recursively(hass, entry, SensorDeviceClass.ENERGY)
        power_members = await resolve_entity_ids_recursively(hass, entry, SensorDeviceClass.POWER)
        created_at = min((value for value in creation_dates if value > EPOCH), default=EPOCH)
        return await async_plan_backfill(hass, created_at, targets, energy_members, power_members)

    async def _async_confirm_history(self, import_id: str, plan: HistoryPlan) -> ConfigFlowResult:
        hass, entry = self.flow.hass, self.flow.config_entry
        if self.flow.sensor_config != entry.data or not self._can_backfill_history():
            raise HistoryPlanError("The group changed after the preview", "history_group_changed")
        await async_save_plan(hass, import_id, plan)
        if self.flow.sensor_config != entry.data or not self._can_backfill_history():
            await async_remove_history(hass, import_id)
            raise HistoryPlanError("The group changed while the plan was saved", "history_group_changed")
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_GROUP_HISTORY_IMPORT_ID: import_id, CONF_GROUP_HISTORY_BACKFILLED: True}
        )
        return self._finish_history()

    def _finish_history(self) -> ConfigFlowResult:
        return self.flow.async_create_entry(title="", data={})

    async def async_step_group_domain(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the group options flow."""
        return await self.flow.async_handle_options_step(user_input, SCHEMA_GROUP_DOMAIN_OPTIONS, Step.GROUP_DOMAIN)

    async def async_step_group_subtract(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the group options flow."""
        return await self.flow.async_handle_options_step(user_input, SCHEMA_GROUP_SUBTRACT_OPTIONS, Step.GROUP_SUBTRACT)

    async def async_step_group_tracked_untracked(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the group options flow."""
        schema = SCHEMA_GROUP_TRACKED_UNTRACKED
        if self.flow.sensor_config.get(CONF_GROUP_TRACKED_AUTO, True):
            schema = schema.extend((await create_schema_tracked_untracked_auto(self.flow.hass)).schema)
        else:
            schema = schema.extend(SCHEMA_GROUP_TRACKED_UNTRACKED_MANUAL.schema)

        return await self.flow.async_handle_options_step(user_input, schema, Step.GROUP_TRACKED_UNTRACKED)

    def build_group_menu(self) -> list[Step]:
        """Build the group menu."""
        group_type = self.flow.sensor_config.get(CONF_GROUP_TYPE, GroupType.CUSTOM)
        if group_type == GroupType.DOMAIN:
            return [Step.GROUP_DOMAIN]
        if group_type == GroupType.SUBTRACT:
            return [Step.GROUP_SUBTRACT]
        if group_type == GroupType.TRACKED_UNTRACKED:
            return [Step.GROUP_TRACKED_UNTRACKED]
        return [Step.GROUP_CUSTOM, Step.GROUP_HISTORY] if self._can_backfill_history() else [Step.GROUP_CUSTOM]
