# Sensor Naming

This page described how entities are named by default in Powercalc and the options to change that behaviour.

## Default naming convention

Let's assume you have a source sensor `light.patio` with name "Patio".
Powercalc will create the following sensors by default.

- sensor.patio_power (Patio power)
- sensor.patio_energy (Patio energy)

!!! note

    Utility meters will use the energy name as a base and suffix with `_daily`, `_weekly`, `_monthly`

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

When you rename a device from **Patio** to **Terrace**, Home Assistant can update **Patio Power**
to **Terrace Power** while keeping the entity ID `sensor.patio_power`. Renaming only the source
entity does not trigger this change.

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

Home Assistant translates the names of the generated power, energy, standby energy, utility meter,
cost and tariff selection entities. Powercalc keeps their entity IDs, unique IDs, totals and statistics.
It also preserves custom names saved in the entity settings. If Home Assistant saved a previous
device name as a custom entity name, clear that override to follow the device again.
Turning the option off restores Powercalc's configured names. Home Assistant may still display
the device name as a prefix.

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
