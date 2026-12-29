# Sensor Naming

Powercalc uses the Home Assistant system language for generated names. You can change
the display name and the entity ID independently.

## Default naming convention

For a source named **Patio** without a device, the default English names are
**Patio power** (`sensor.patio_power`) and **Patio energy** (`sensor.patio_energy`).
Groups and YAML sensors without a unique ID also include their name in the measurement.

For a source that has the same name as its device, Home Assistant adds the device
name where needed. Here is how a Dutch installation displays a device named **Keuken**.

| Entity ID | Device page | Full name |
| --- | --- | --- |
| `sensor.keuken_power` | Vermogen | Keuken Vermogen |
| `sensor.keuken_energy` | Energie | Keuken Energie |
| `sensor.keuken_energy_daily` | Energie per dag | Keuken Energie per dag |
| `sensor.keuken_cost` | Kosten | Keuken Kosten |

Utility meters keep their cycle suffixes such as `_daily`, `_weekly` and `_monthly`.
Tariff names use the spelling and capitalization you configured.

## Upgrading existing sensors

You can keep your current UI and YAML configuration. Powercalc reuses registered entity
IDs and unique IDs. The naming change preserves meter readings, Recorder statistics
and custom entity names saved in Home Assistant. Check any templates that compare
`friendly_name` literally, since the text, capitalization or device prefix can change.

Powercalc remembers a matching device prefix in UI entries so it can still recognize it
after a device rename and reload. If a device had already been renamed before the
upgrade, its old name may look like a custom label. Enable **Follow device name** to
omit that label on supported sensors. If you set an entity name in Home Assistant
that includes the device name, remove the prefix from that override to avoid showing it twice.

## Change suffixes

To change the default suffixes `_power` and `_energy` you can use the `power_sensor_naming` and `energy_sensor_naming` options.
The following configuration:

```yaml
powercalc:
  energy_sensor_naming: "{} kWh consumed"
```

will create following sensors:

- sensor.patio_power (Patio power)
- sensor.patio_kwh_consumed (Patio kWh consumed)

## Friendly naming

This option allows you to separately change only the name (shown in GUI), it will not have effect on the entity id

```yaml
powercalc:
  energy_sensor_naming: "{} kwh"
  energy_sensor_friendly_naming: "{} Energy consumed"
```

will create following sensors:

- sensor.patio_kwh (Patio Energy consumed)

## Change full name

You can also change the base sensor name with the `name` option

```yaml
powercalc:
  sensors:
    - entity_id: light.patio
      name: Patio Light
```

will create:

- sensor.patio_light_power (Patio light power)
- sensor.patio_light_energy (Patio light energy)

## Follow device name

Home Assistant updates the device prefix when you rename a linked device. By default,
Powercalc keeps a distinct configured label. For example, a UI sensor named **Lamp**
on a device named **Patio** appears as **Patio Lamp power**. Enable **Follow device name**
to show **Patio Power** instead. Renaming the device to **Terrace** then changes the
display name to **Terrace Power**. The entity ID stays `sensor.lamp_power`.

Enable **Follow device name** under **Global configuration → Power sensor** or set it in YAML.

```yaml
powercalc:
  follow_device_name: true
```

This global option is off by default. A value in YAML takes precedence over the UI setting.
Changes in the UI reload Powercalc config entries automatically. To apply changes to YAML
sensors, run the `powercalc.reload` action or restart Home Assistant.

| Configuration | Device used for naming |
| --- | --- |
| Virtual power sensor (UI or YAML) | The assigned device or the source entity's device |
| Daily fixed energy sensor | The assigned device or the source entity's device |
| Custom group (UI) | The device you explicitly assign to the group. Powercalc never picks a group member's device automatically. |
| Standalone cost sensor (UI or YAML) | The tracked energy sensor's device |

Turning the option off restores the configured label. Translations remain active with either setting.

### When Powercalc keeps the configured name

- The device is missing or unnamed. If an explicitly assigned device is missing, Powercalc logs a warning and tries again on the next reload.
- The entity has no unique ID. Home Assistant needs one to link it to a device. For example, give a YAML `daily_fixed_energy` sensor a `unique_id` so its energy sensor and utility meters can follow a device rename.
- A virtual sensor has an explicit YAML `name`, a named source channel or a multi-switch configuration.
- Multiple virtual sensors, multiple groups or multiple standalone cost sensors share the same device. If a group shares a device with a virtual sensor, the group keeps its own name.
- A custom display-name pattern applies, including one inherited from the global configuration. You can customize the entity ID independently by keeping the standard display pattern, for example `power_sensor_friendly_naming: "{} power"`.
- A standalone cost sensor shares a device with a virtual sensor or group that also calculates costs. If the standalone sensor already uses the device name when you add a second cost sensor, the new sensor keeps its configured name until the next reload.

Powercalc checks for shared devices at setup. It counts sensors discovered together through
`include` and counts a sensor only once when a YAML group refers to its existing configuration.
After adding or removing a sensor on a shared device, run `powercalc.reload` or restart Home Assistant.

## Automatic group names

Home Assistant translates the power and energy totals for the automatic standby and active groups
even when **Follow device name** is off. Their default IDs remain `sensor.all_standby_power`,
`sensor.all_standby_energy`, `sensor.all_active_power` and `sensor.all_active_energy`.
