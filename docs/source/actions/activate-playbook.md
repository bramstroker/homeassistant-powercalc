# Activate Playbook

[![Open your Home Assistant instance and show your service developer tools with a specific action selected.](https://my.home-assistant.io/badges/developer_call_service.svg)](https://my.home-assistant.io/redirect/developer_call_service/?service=powercalc.activate_playbook)

Use this action to start a playbook on a virtual power sensor configured with the [playbook strategy](../strategies/playbook.md).

Use the playbook ID from the sensor settings. If the ID is unknown or Powercalc cannot load the selected playbook, the action fails and the current playbook continues on its original schedule.
You can check which playbook is running with [`powercalc.get_active_playbook`](get-active-playbook.md).

## Example

```yaml
action: powercalc.activate_playbook
data:
  playbook_id: program1
target:
  entity_id: sensor.washing_machine_power
```
