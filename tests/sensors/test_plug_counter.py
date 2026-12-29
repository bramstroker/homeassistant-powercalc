from decimal import Decimal

import pytest

from custom_components.powercalc.sensors.plug_counter import SELF_USAGE_KEY, PlugCounter


@pytest.mark.parametrize(
    "samples, increments",
    [
        ([100, 90, 99, 101], [100, 0, 0, 1]),
        ([100, 0, 0, 100, 101], [100, 0, 0, 0, 1]),
        ([100, 5, 2, 3, 4], [100, 0, 0, 3, 1]),
        ([100, 0, 95, 96, 101], [100, 0, 0, 0, 1]),
    ],
)
def test_hardware_meter_increments(samples: list[int], increments: list[int]) -> None:
    meter = PlugCounter("hardware")
    assert [meter.record(Decimal(value), initial=i == 0) for i, value in enumerate(samples)] == increments


def test_new_self_consumption_baseline_after_calibration() -> None:
    meter = PlugCounter(SELF_USAGE_KEY)
    assert meter.record(Decimal(100)) == 0
    assert meter.record(Decimal(99)) == 0
    assert meter.record(Decimal("99.01")) == Decimal("0.01")
