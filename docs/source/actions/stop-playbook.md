# Stop Playbook

[![Open your Home Assistant instance and show your service developer tools with a specific action selected.](https://my.home-assistant.io/badges/developer_call_service.svg)](https://my.home-assistant.io/redirect/developer_call_service/?service=powercalc.stop_playbook)

This service is used to stop a running playbook.
It only works with virtual power sensors having the [playbook strategy](../strategies/playbook.md) configured.

## Example

```yaml
action: powercalc.stop_playbook
target:
  entity_id: sensor.washing_machine_power
```
