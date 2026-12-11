from measure.controller.light.capabilities import (
    common_effects,
    kelvin_to_mired,
    light_info_from_attributes,
    merge_light_infos,
    mired_to_kelvin,
    supported_light_modes,
)
from measure.controller.light.const import LutMode
from measure.controller.light.controller import LightInfo
import pytest


@pytest.mark.parametrize(
    "supported_color_modes, effects, expected",
    [
        (["color_temp"], ["candle"], [LutMode.COLOR_TEMP, LutMode.EFFECT]),
        (
            ["color_temp", "xy"],
            ["candle"],
            [LutMode.COLOR_TEMP, LutMode.HS, LutMode.EFFECT],
        ),
        (["rgb"], [], [LutMode.HS]),
        (["brightness"], [], [LutMode.BRIGHTNESS]),
        (["onoff"], [], []),
    ],
)
def test_supported_light_modes_normalizes_home_assistant_color_modes(
    supported_color_modes: list[str],
    effects: list[str],
    expected: list[LutMode],
) -> None:
    attributes = {
        "supported_color_modes": supported_color_modes,
        "effect_list": effects,
    }

    assert supported_light_modes(attributes) == expected


def test_merge_light_infos_requires_at_least_one_light() -> None:
    with pytest.raises(ValueError, match="empty set of light infos"):
        merge_light_infos([])


def test_merge_light_infos_uses_the_shared_temperature_range() -> None:
    info = merge_light_infos([LightInfo("one", 150, 450), LightInfo("two", 200, 500)])

    assert info.min_mired == 200
    assert info.max_mired == 450


@pytest.mark.parametrize(
    "effects, expected",
    [
        ([], []),
        ([["candle", "rainbow"]], ["candle", "rainbow"]),
        ([["rainbow", "candle"], ["candle", "rainbow"]], ["rainbow", "candle"]),
        ([["rainbow"], []], []),
    ],
)
def test_common_effects_preserves_order_and_requires_support_from_every_light(
    effects: list[list[str]],
    expected: list[str],
) -> None:
    assert common_effects(effects) == expected


def test_light_info_from_attributes_keeps_the_converted_range_within_bounds() -> None:
    """A 6500 K light must not turn into a 6535 K command after the mired round trip."""

    info = light_info_from_attributes({"min_color_temp_kelvin": 2700, "max_color_temp_kelvin": 6500})

    assert 2700 <= mired_to_kelvin(info.min_mired) <= 6500
    assert 2700 <= mired_to_kelvin(info.max_mired) <= 6500


def test_kelvin_to_mired_rounds_the_lower_bound_up() -> None:
    assert kelvin_to_mired(6500.0) == 153
    assert kelvin_to_mired(6500.0, round_up=True) == 154


def test_mired_to_kelvin_rounds_to_the_nearest_kelvin() -> None:
    assert mired_to_kelvin(154) == 6494
    assert mired_to_kelvin(153) == 6536
