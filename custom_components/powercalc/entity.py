from typing import cast

from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.typing import ConfigType

from custom_components.powercalc.device_binding import bind_entity_to_registry_metadata
from custom_components.powercalc.device_naming import DeviceName, EntityNaming


class BaseEntity(Entity):
    _attr_has_entity_name = True
    device_name: DeviceName | None = None
    naming: EntityNaming | None = None
    _powercalc_device_entry: DeviceEntry | None = None

    def configure_name(self, hass: HomeAssistant) -> None:
        """Apply translations after all dependent entities have generated their IDs."""
        if self.device_name is None or self.naming is None:
            return
        device = self._powercalc_device_entry if self.unique_id else None
        name = self.naming.resolve(hass, self.device_name, device)
        if isinstance(name, str):
            self._attr_name = name or None
            return
        self.set_translated_name(name)

    def set_translated_name(self, name: DeviceName) -> None:
        # Power uses the sensor device class. Energy also has an integration icon.
        self._attr_translation_key = None if name.translation_key == "power" else name.translation_key
        self._attr_translation_placeholders = name.placeholders or {}
        del self._attr_name

    async def async_added_to_hass(self) -> None:
        """Bind configured registry metadata."""
        await super().async_added_to_hass()

        # Remove previous_device_id and the listener refresh below once
        # MIN_HA_VERSION reaches 2026.11.0. Earlier versions subscribe using
        # the old registry entry when a YAML entity is bound to a device.
        previous_device_id = self.registry_entry.device_id if self.registry_entry else None
        bind_entity_to_registry_metadata(
            self.hass,
            self.entity_id,
            self._powercalc_device_entry,
            cast(ConfigType | None, getattr(self, "_sensor_config", None)),
        )
        if self.registry_entry and self.registry_entry.device_id != previous_device_id:
            self._async_subscribe_device_updates()


def set_entity_naming(entities: list[Entity], naming: EntityNaming) -> None:
    for entity in entities:
        if isinstance(entity, BaseEntity):
            entity.naming = naming
