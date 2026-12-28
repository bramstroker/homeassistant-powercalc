# Sub profiles

Some profiles might have multiple profiles. This is useful when a device has different power consumption based on the state of the device.
This can be used for example for different infrared modes of a light. Or lights having different effects.

Each sub profile has it's own subdirectory `{manufacturer}/{modelid}/{subprofile}`, which contains a `model.json` file.
You can also define `sub_profile_select` in the main `model.json` to automatically select the sub profile based on the state of the device.
When no `sub_profile_select` is defined, the user will be asked to select the sub profile during discovery or while setting up manually from library.

Examples:

- [lifx/LIFX A19 Night Vision](https://github.com/bramstroker/homeassistant-powercalc/tree/master/profile_library/lifx/LIFX%20A19%20Night%20Vision)
- [eufy/T8400](https://github.com/bramstroker/homeassistant-powercalc/tree/master/profile_library/eufy/T8400)

## Naming

Sub profiles for the same device often differ only in which features are turned on. Name those
sub profiles with one signed token per feature and keep a fixed order: network interfaces first
(WLAN, LAN, Ethernet, WiFi AP, WiFi client), then ECO, AP (repeater), Bluetooth and LED.

```text
+wlan
+wlan_+lan_+eco
+wlan_+eco_+ap
+wlan_+eco_+ap_+bt
+wlan_+eco_+bt_+led
+eth_+wifi_clnt_+bt
```

Use `-led` for a variant where the LED is explicitly turned off, for example `+wlan_+eco_-led`.
A display brightness is a value, not a feature, so it stays an unsigned suffix:
`+wlan_+eco_+bt_display_50`.
Keep the `name` label in the same order ("WLAN + ECO + Bluetooth + LED"), so the picker and the
directory read the same way. A published directory name is stored in user configurations, so
renames need the `legacy_ids` described below.

## Config flow remarks

Profiles with sub profiles should use the same introductory wording in
`config_flow_sub_profile_remarks`, so the picker reads the same everywhere:

```text
You need to select the profile that matches your device settings.
The measured values only apply to the configuration named in the profile; enabling any other
setting changes the power draw.
```

Device-specific notes (display, LED indication, interfaces, outlets) go after that, separated by a
blank line.

## Sub profile select

### Entity ID

```json
{
    "sub_profile_select": {
        "matchers": [
            {
                "type": "entity_id",
                "pattern": ".*_nightlight$",
                "profile": "nightlight"
            }
        ],
        "default": "default"
    }
}
```

## Entity state

```json
{
    "sub_profile_select": {
        "matchers": [
            {
                "type": "entity_state",
                "entity_id": "select.{{source_object_id}}_infrared_brightness",
                "map": {
                    "Disabled": "infrared_off",
                    "25%": "infrared_25",
                    "50%": "infrared_50",
                    "100%": "infrared_100"
                }
            }
        ],
        "default": "infrared_off"
    }
}
```

## Attribute

```json
{
    "sub_profile_select": {
        "matchers": [
            {
                "type": "attribute",
                "entity_id": "select.{{source_object_id}}_infrared_brightness",
                "map": {
                    "effect1": "effect1",
                    "effect2": "effect2"
                }
            }
        ],
        "default": "default"
    }
}
```

## Integration

```json
{
    "sub_profile_select": {
        "matchers": [
            {
                "type": "integration",
                "integration": "deconz",
                "profile": "deconz"
            }
        ],
        "default": "default"
    }
}
```

## Entity registry property

Use this when a sub profile depends on any field from the Home Assistant entity registry entry,
for example `translation_key`, `device_class`, `entity_category`, `original_name`, or `aliases`.

```json
{
    "sub_profile_select": {
        "matchers": [
            {
                "type": "entity_registry",
                "property": "translation_key",
                "value": "smart_plug",
                "profile": "smart_plug"
            }
        ],
        "default": "default"
    }
}
```

## Model ID

Could be used when a single physical device is represented by multiple devices in Home Assistant.
For example Hue Datura light has a top and bottom light, these are 2 different devices in HA.

See: [signify/929003736201](https://github.com/bramstroker/homeassistant-powercalc/tree/master/profile_library/signify/929003736201)

```json
{
    "sub_profile_select": {
        "matchers": [
            {
                "type": "model_id",
                "model_id": "929003736201_02",
                "profile": "bottom"
            }
        ],
        "default": "top"
    }
}
```

## Renaming or removing a sub profile

The sub profile directory name is stored in the user's configuration (`model: {modelid}/{subprofile}`),
so renaming or removing a published sub profile would leave those configurations pointing at nothing.
To keep them working, list the old names in `legacy_ids` of the sub profile that replaces them:

```json
{
    "name": "ECO on",
    "legacy_ids": [
        "+wlan_+eco_+bt",
        "+wlan_+eco_+led"
    ],
    "standby_power": 0.24,
    "standby_power_on": 0.51
}
```

A stored old name loads the sub profile that lists it, and config entries are rewritten to the new name
when Powercalc starts. Update any `sub_profile_select` matchers in the main `model.json` to the new names as well.

When a stored sub profile is not found at all, the sensor keeps working on the values of the main `model.json`
and Powercalc raises a repair, so the user can choose a sub profile again.
