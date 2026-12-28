# Get Active Playbook

[![Open your Home Assistant instance and show your service developer tools with a specific action selected.](https://my.home-assistant.io/badges/developer_call_service.svg)](https://my.home-assistant.io/redirect/developer_call_service/?service=powercalc.get_active_playbook)

Use this action to check which playbook is running on a virtual power sensor configured with the [playbook strategy](../strategies/playbook.md).

## Example

In an automation or script, save the response in a variable so you can use it in later steps.

```yaml
action: powercalc.get_active_playbook
target:
  entity_id: sensor.washing_machine_power
response_variable: playbooks
```

The response contains one entry per targeted sensor. When `program1` is running, the response includes its ID.

```yaml
sensor.washing_machine_power:
  id: program1
```

When no playbook is running, the sensor's entry is empty.

```yaml
sensor.washing_machine_power: {}
```

Use `.get('id')` in a template condition so the check also works when the sensor is idle.

```yaml
condition: template
value_template: "{{ playbooks['sensor.washing_machine_power'].get('id') == 'program1' }}"
```
