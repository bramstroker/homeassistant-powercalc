# Analytics

Powercalc can optionally send aggregated usage data under a randomly generated installation ID. This helps us understand real-world usage and improve the integration over time.

This feature is **opt-in**, can be disabled at any time.

!!! note

    This feature was introduced in v1.20.0-beta.1. Versions before this do not send analytics.

---

## Why we collect analytics

We collect analytics to:

- understand how Powercalc is used in real installations
- prioritize development and maintenance work
- improve accuracy and library coverage (e.g. which manufacturers/models are most used)
- spot breaking changes more quickly (e.g. version adoption)

---

## What data is collected

Powercalc sends aggregate counts and installation details, including the following information.

- total number of Powercalc entities
- counts per sensor type (e.g. virtual power, group, daily energy)
- counts per manufacturer and model (aggregated)
- counts per device type (e.g. light, smart_switch)
- counts per calculation strategy (e.g. lut, fixed)
- counts per source domain (e.g. light, switch, input_boolean)
- counts per source integration (e.g. Hue, MQTT or ZHA)
- outcomes of the last complete automatic discovery scan, grouped by entity, device and configuration entry
- counts of accepted and ignored discovery suggestions still in Home Assistant
- counts per group type (e.g. custom, standby)
- counts per entity type (e.g. power_sensor, energy_sensor, utility_meter)
- group sizes (number of entities in each group)
- whether group includes are used
- whether the Powercalc Measure app is used
- Powercalc version and Home Assistant version
- installation date
- your country-code (derived server-side from your IP-address), example: "NL" for Netherlands.

Powercalc reports the domain of each source integration, including custom integrations.
If Powercalc cannot identify a single source integration, it reports `unknown`.

Each discovery candidate contributes one outcome per phase. A scan can skip a low-priority integration,
find incomplete model information, find no matching profile, recognize an existing or pending suggestion,
start a new suggestion, or encounter an error. Repeated scans replace the previous counts.
The same device can appear in more than one phase. Accepted and ignored entries can come from earlier scans.

### Models without a matching power profile

When analytics is enabled, Powercalc also sends the manufacturer, model ID (or model name)
and device count for up to 50 unmatched models per installation. This includes devices
you haven't configured in Powercalc. These product labels come from Home Assistant integrations.
Integrations can supply arbitrary product labels. Powercalc filters out common identifier
formats and skips labels that contain the device's registered serial number.

Powercalc checks enabled control entities against the locally available library, including aliases
and custom profiles. It groups linked devices, skips services, devices with battery sensors and
some virtual or generic integrations, and prioritizes the most common models. If library downloads
are disabled, Powercalc skips this report.

The server checks the latest report from each qualifying installation against the current library
on each aggregation run. A model appears publicly only when at least five distinct installations
report it. Only installations seen on more than one day qualify. An unfamiliar model may need
a new alias or a new profile.

### Sensor health

With analytics enabled, Powercalc takes a snapshot about ten minutes after Home Assistant starts
and then once a day. It reports counts for these categories.

- **Sensors** include loaded Powercalc sensors from the UI and YAML, including groups.
- **Sources** count the primary source of each virtual power sensor that has one. Two sensors
  using the same source contribute two counts.
- **Sensor types and states** split loaded sensors by kind, including virtual power, energy,
  group power, group energy, daily energy, utility meters, cost and other sensors.
- **Sensor and source states** pair each virtual power sensor with its own primary source.
  For example, `unavailable:available` means the sensor is unavailable while the source is
  available. This can also happen when another dependency is unavailable. Sensors without
  a primary source contribute only to the sensor counts.
- **Configuration entries** include setup errors, migration errors and entries waiting for
  another setup attempt. Disabled entries, ignored discoveries and global settings are excluded.
- **Repairs** count open Powercalc issues by category. Dismissed and hidden issues are excluded.

The sensor and source counts distinguish available, unavailable, unknown and missing.
A registered entity with no current state counts as unavailable. An entity with neither a state
nor a registry entry counts as missing. These snapshots cannot tell how long a problem lasted.

Powercalc also counts profile downloads that succeeded, fell back to an installed copy or failed
without a usable copy. Retries count as one operation. These counters stay in memory until a
successful submission or a Home Assistant restart.

Health data contains no readings, entity IDs, repair messages or error details.

??? abstract "example JSON payload"

    ```json
    {
      "counts": {
        "by_model": {
          "signify:LCT024": 2,
          "signify:LLC020": 2,
          "shelly:shelly plug s": 1
        },
        "by_missing_model": {
          "acme:lp-1": 2
        },
        "by_config_type": {
          "gui": 8
        },
        "by_sensor_type": {
          "group": 1,
          "real_power": 1,
          "virtual_power": 6
        },
        "by_manufacturer": {
          "shelly": 1,
          "signify": 4
        },
        "by_device_type": {
          "light": 4,
          "plug": 1
        },
        "by_strategy": {
          "lut": 4,
          "fixed": 1
        },
        "by_source_domain": {
          "light": 4,
          "switch": 1
        },
        "by_source_integration": {
          "hue": 4,
          "shelly": 2,
          "custom_plug": 1
        },
        "by_sensor_state": {
          "available": 12,
          "unavailable": 2,
          "unknown": 1
        },
        "by_source_state": {
          "available": 4,
          "unavailable": 1,
          "missing": 1
        },
        "by_sensor_type_state": {
          "virtual_power:available": 4,
          "virtual_power:unavailable": 2,
          "energy:available": 8,
          "energy:unknown": 1
        },
        "by_sensor_source_state": {
          "available:available": 3,
          "available:unavailable": 1,
          "unavailable:available": 1,
          "unavailable:missing": 1
        },
        "by_config_entry_state": {
          "loaded": 7,
          "setup_retry": 1
        },
        "by_repair_type": {
          "missing_entity": 1
        },
        "by_profile_download": {
          "success": 3,
          "fallback": 1,
          "failed": 1
        },
        "by_discovery_entity": {
          "low_priority_integration": 1,
          "no_model_info": 2,
          "no_profile_match": 3,
          "already_known": 4,
          "flows_initiated": 1,
          "errors": 0
        },
        "by_discovery_device": {
          "low_priority_integration": 0,
          "no_model_info": 2,
          "no_profile_match": 5,
          "already_known": 1,
          "flows_initiated": 0,
          "errors": 0
        },
        "by_discovery_config_entry": {
          "low_priority_integration": 0,
          "no_model_info": 1,
          "no_profile_match": 2,
          "already_known": 0,
          "flows_initiated": 0,
          "errors": 0
        },
        "by_discovery_decision": {
          "accepted": 3,
          "ignored": 1
        },
        "by_group_type": {
          "custom": 1,
          "standby": 1
        },
        "by_entity_type": {
          "power_sensor": 5,
          "energy_sensor": 3
        }
      },
      "ha_version": "2025.10.0.dev0",
      "install_id": "081ac191-2667-4242-8226-ecc66b1f7e9e",
      "install_date": "2023-01-15T12:34:56Z",
      "language": "en",
      "group_sizes": {
        "2": 1,
        "5": 1
      },
      "powercalc_version": "0.1.1",
      "config_entry_count": 8,
      "custom_profile_count": 12,
      "has_global_gui_config": true,
      "has_group_include": false,
      "has_measure_app": true
    }
    ```

---

## What data is *not* collected

We do **not** collect:

- entity IDs, device names, areas, or configuration contents
- your Home Assistant URL, username, or any credentials
- energy usage, power readings, or historical sensor data
- IP addresses or precise location data

---

## Opt-in and disabling

Analytics is **disabled by default**.

### How to enable analytics

You can enable analytics in two ways:

#### Using the GUI

Open [Global Configuration](../configuration/global-configuration.md) and enable analytics in the advanced section.

#### Using YAML configuration

Add the following to your `configuration.yaml` file:

```yaml
powercalc:
  enable_analytics: true
```

### Disabling analytics

If you've enabled analytics, you can disable it at any time by:

- Turning off the option in the GUI configuration
- Setting `enable_analytics: false` in your YAML configuration

---

## Data retention and access

We keep analytics data only as long as needed to support development and maintenance of Powercalc.

Access to individual reports is restricted to Powercalc maintainers. The public dashboards show aggregated results.

---

## Questions or concerns?

If you have questions about what is collected or why, please open a discussion or issue on the Powercalc GitHub repository.

## Insights

There are some nice dashboards available that use the collected analytics data to provide insights into Powercalc usage.
They can be found on the Powercalc website: https://library.powercalc.nl/analytics/
