# Automation examples

Paste each example into the YAML editor of a new Home Assistant automation. Replace the example entity and tag IDs with your own.

## Check standby power at bedtime

This automation creates a notification at 23:00 if [total standby power](../sensor-types/group/standby.md) exceeds 40 W. The condition reads the value at bedtime, so it also catches power that was already high earlier in the evening.

```yaml
alias: Check standby power at bedtime
triggers:
  - trigger: time
    at: "23:00:00"
conditions:
  - condition: numeric_state
    entity_id: sensor.all_standby_power
    above: 40
actions:
  - action: persistent_notification.create
    data:
      title: High standby power
      message: Standby power is above 40 W. Check which devices are still drawing power.
      notification_id: powercalc_standby
mode: single
```

## Count a dishwasher cycle with an NFC tag

Create a [daily energy sensor](../sensor-types/daily-energy.md) with a value of zero and a unit of kWh. Register a tag in Home Assistant and attach it to the dishwasher. Scan it once per cycle to add the energy measured for that program. This example adds 0.85 kWh. Each scan counts, so avoid using it alongside another automation that records the same cycle.

```yaml
alias: Record a dishwasher cycle
triggers:
  - trigger: tag
    tag_id: dishwasher-eco
actions:
  - action: powercalc.increase_daily_energy
    target:
      entity_id: sensor.dishwasher_energy
    data:
      value: "0.85"
mode: single
```

Use [Increase daily energy](../actions/increase-daily-energy.md) for this sensor. An energy sensor that integrates power readings cannot accept this action.
