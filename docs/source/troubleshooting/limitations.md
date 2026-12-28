# Known limitations

## Estimated power depends on the source

A virtual sensor follows the states and attributes Home Assistant receives. It cannot detect a change that the source never reports. Devices with the same model number can also differ in actual consumption. Use a meter and a [real power sensor](../sensor-types/real-power-sensor.md) when you need measured values.

If an entity lacks model details or brightness information, automatic profile selection or calculation may be incomplete. See [Matter limitations](../library/matter-limitations.md) and [missing profiles](faq/supported-model-not-discovered.md).

## Gaps and daily estimates

A source that becomes unavailable can interrupt energy integration. Only set a fallback wattage if you know what the device consumes while offline. See [unavailable sensors](faq/power-sensor-unavailable.md).

[Daily fixed energy](../sensor-types/daily-energy.md) distributes consumption over the day. A 12-hour runtime changes the daily total for a wattage input. It does not schedule a 12-hour operating window. Use a source that reports when the device runs if the timing matters for tariffs.

## Overlapping totals

Counting a group and its members together counts the same energy twice. Choose one level for the Energy dashboard. Likewise, exclude a whole-home meter or a power strip total from any group that already measures its individual loads. See [unexpected group totals](faq/group-power-too-high.md).

## Offline profiles

An installed compatible profile can remain usable during a download outage. A new installation still needs a download or a [local profile](../library/library.md#custom-models). An updated profile can require a newer Powercalc version.
