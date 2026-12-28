"""Find explicit entity references in Powercalc configuration."""

from collections.abc import Iterator, Mapping

from homeassistant.const import CONF_ABOVE, CONF_BELOW, CONF_ENTITIES, CONF_ENTITY_ID
from homeassistant.core import valid_entity_id
from homeassistant.helpers.template import Template, is_template_string
from jinja2 import Environment, TemplateSyntaxError, nodes

from .const import (
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_AVAILABILITY_ENTITY,
    CONF_CALCULATION_ENABLED_CONDITION,
    CONF_CURRENT_ENTITY,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_ENERGY_SENSOR_ID,
    CONF_EXCLUDE_ENTITIES,
    CONF_GROUP,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_TRACKED_POWER_ENTITIES,
    CONF_MAIN_POWER_SENSOR,
    CONF_POWER,
    CONF_POWER_SENSOR_ID,
    CONF_POWER_TEMPLATE,
    CONF_STANDBY_POWER,
    CONF_STATES_POWER,
    CONF_SUBTRACT_ENTITIES,
    CONF_TEMPLATE,
    CONF_VALUE_TEMPLATE,
    CONF_VARIABLES,
    DUMMY_ENTITY_ID,
)

# Group members selected by config entry or device use registry IDs, not entity IDs.
_ENTITY_FIELDS = {
    CONF_APPLIANCE_ENERGY_SENSOR,
    CONF_APPLIANCE_POWER_SENSOR,
    CONF_ENTITY_ID,
    CONF_POWER_SENSOR_ID,
    CONF_ENERGY_SENSOR_ID,
    CONF_AVAILABILITY_ENTITY,
    CONF_ENERGY_PRICE_SENSOR,
    CONF_GROUP_POWER_ENTITIES,
    CONF_GROUP_ENERGY_ENTITIES,
    CONF_GROUP_TRACKED_POWER_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    CONF_SUBTRACT_ENTITIES,
    CONF_MAIN_POWER_SENSOR,
    CONF_CURRENT_ENTITY,
    CONF_ENTITIES,
    CONF_GROUP,
    CONF_ABOVE,
    CONF_BELOW,
}

_TEMPLATE_FIELDS = {
    CONF_POWER_TEMPLATE,
    CONF_VALUE_TEMPLATE,
    CONF_CALCULATION_ENABLED_CONDITION,
    CONF_POWER,
    CONF_STATES_POWER,
    CONF_STANDBY_POWER,
    CONF_TEMPLATE,
}
_TEMPLATE_FUNCTIONS = {"states", "is_state", "state_attr", "is_state_attr", "has_value"}
_PARSER = Environment(extensions=["jinja2.ext.do", "jinja2.ext.loopcontrols"], autoescape=True)


def _template_entities(source: str) -> Iterator[str]:
    """Read literal references without running user templates or guessing dynamic IDs."""
    try:
        tree = _PARSER.parse(source)
    except TemplateSyntaxError:
        # A template using unsupported syntax must not prevent sensor setup.
        return

    for call in tree.find_all(nodes.Call):
        if isinstance(call.node, nodes.Name) and call.node.name in _TEMPLATE_FUNCTIONS and call.args:
            arg = call.args[0]
            if isinstance(arg, nodes.Const) and isinstance(arg.value, str):
                yield arg.value

    for item in tree.find_all(nodes.Getitem):
        if (
            isinstance(item.node, nodes.Name)
            and item.node.name == "states"
            and isinstance(item.arg, nodes.Const)
            and isinstance(item.arg.value, str)
        ):
            yield item.arg.value

    # Attribute access such as states.sensor.temperature.state.
    for attr in tree.find_all(nodes.Getattr):
        domain = attr.node
        if isinstance(domain, nodes.Getattr) and isinstance(domain.node, nodes.Name) and domain.node.name == "states":
            yield f"{domain.attr}.{attr.attr}"


def _field_entities(value: object, key: str) -> Iterator[str]:
    if isinstance(value, Template):
        yield from _template_entities(value.template)
    elif isinstance(value, str):
        if key in _ENTITY_FIELDS:
            yield value
        elif key in _TEMPLATE_FIELDS and is_template_string(value):
            yield from _template_entities(value)


def collect_entity_references(config: Mapping[str, object]) -> dict[str, list[str]]:
    """Map each configured entity ID to the fields that depend on it."""
    references: dict[str, list[str]] = {}

    def visit(value: object, key: str, path: str) -> None:
        if isinstance(value, Mapping):
            for field, child in value.items():
                if field != CONF_VARIABLES:
                    visit(child, key if key == CONF_STATES_POWER else field, f"{path}.{field}" if path else field)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, key, f"{path}[{index}]" if isinstance(item, Mapping) else path)
        else:
            for entity_id in _field_entities(value, key):
                if entity_id == DUMMY_ENTITY_ID or not valid_entity_id(entity_id):
                    continue
                locations = references.setdefault(entity_id, [])
                if path not in locations:
                    locations.append(path)

    visit(config, "", "")
    return references
