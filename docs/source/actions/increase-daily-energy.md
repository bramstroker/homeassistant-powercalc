# Increase daily energy

[![Open your Home Assistant instance and show your service developer tools with a specific action selected.](https://my.home-assistant.io/badges/developer_call_service.svg)](https://my.home-assistant.io/redirect/developer_call_service/?service=powercalc.increase_daily_energy)

To increase the sensor with a given value use the `powercalc.increase_daily_energy` action.

!!! tip

    This can be useful in automations where you want to increase the energy sensor when a certain event occurs (using triggers).
    For example use a NFC tag to register a dishwasher cycle and increase the sensor with the known kWh for one cycle.
    Or measure the kWh once for certain programs of your smart washing machine, and use the program states in automation to increase the energy sensor.

## Example

```yaml
action: powercalc.increase_daily_energy
data:
  value: 100
target:
  entity_id: sensor.my_energy
```

This adds 100 in the energy sensor’s displayed unit (normally kWh). See [Count a dishwasher cycle](../cookbook/automations.md#count-a-dishwasher-cycle-with-an-nfc-tag) for an example that adds 0.85 kWh per scan.
