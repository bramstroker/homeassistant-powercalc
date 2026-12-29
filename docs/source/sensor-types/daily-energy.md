# Daily fixed energy

Sometimes you want to keep track of energy usage of individual devices which are not managed by Home Assistant.
When you know the energy consumption in kWh or W powercalc can make it possible to create an energy sensor (which can also be used in the energy dashboard).
This can be helpful for devices which are always on and have a relatively fixed power draw. For example an IP camera, intercom, Google nest, Alexa, network switches etc.

## Configuration options

| Name                | Type    | Requirement  | Default  | Description                                                                                                          |
| ------------------- | ------- | ------------ | -------- | -------------------------------------------------------------------------------------------------------------------- |
| value               | float   | **Required** |          | Value either in watts or kWh. Can also be a [template](https://www.home-assistant.io/docs/configuration/templating/) |
| unit_of_measurement | string  | **Optional** | kWh      | `kWh` or `W`                                                                                                         |
| on_time             | period  | **Optional** | 24:00:00 | How long the device is on per day. Only applies when `unit_of_measurement` is set to `W`. Format `HH:MM:SS`          |
| start_time          | time    | **Optional** |          | YAML accepts a local time such as `"08:00:00"` for compatibility. It currently has no effect. Powercalc spreads the daily total evenly over 24 hours, including when you set `on_time`. |
| update_frequency    | integer | **Optional** | 1800     | Seconds between each increase in kWh                                                                                 |

## Examples

Give each YAML entry its own [permanent `unique_id`](../configuration/sensor-configuration.md#unique-ids-for-yaml-sensors) so you can manage its entities in Home Assistant. Put it next to `name`, outside the `daily_fixed_energy` block.

This camera uses 0.05 kWh per day. Powercalc creates both `sensor.ip_camera_upstairs_energy` and `sensor.ip_camera_upstairs_power` from the same entry.

```yaml
powercalc:
  sensors:
    - name: IP camera upstairs
      unique_id: upstairs_camera
      daily_fixed_energy:
        value: 0.05
```

You can also specify watts and the number of hours the device runs each day. The default is 24 hours.

```yaml
powercalc:
  sensors:
    - name: Intercom
      unique_id: entry_intercom
      daily_fixed_energy:
        value: 21
        unit_of_measurement: W
        on_time: "12:00:00"
```

The intercom uses 21 W for 12 hours a day, adding 0.252 kWh per day to `sensor.intercom_energy`. With an `on_time` shorter than 24 hours, Powercalc creates only the energy sensor.

## Actions

### Resetting sensor

To reset the energy sensor to zero use the `powercalc.reset_energy` action.

```yaml
action: powercalc.reset_energy
target:
  entity_id: sensor.my_energy
```

### Increasing sensor

To increase the sensor with a given value use the [`powercalc.increase_daily_energy` action](../actions/increase-daily-energy.md).
