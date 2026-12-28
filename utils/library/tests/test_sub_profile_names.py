from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest

SCRIPT = Path(__file__).parents[3] / ".github/scripts/profile_library/validate_model_json.py"
SPEC = importlib.util.spec_from_file_location("validate_model_json_ci", SCRIPT)
assert SPEC
assert SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

sub_profile_name_errors = MODULE.sub_profile_name_errors


@pytest.mark.parametrize(
    "name",
    [
        "+wlan",
        "+wlan_+eco",
        "+wlan_+bt_+led",
        "+wlan_+eco_+bt_+led",
        "+wlan_+lan_+eco_+bt_display_50",
        "+wlan_+eco_-led",
        "+eth_+wifi_ap_+wifi_clnt_+bt",
        "+addon_+wlan_+eco_+ap_+bt",
        "nightlight",
        "default",
        "other",
        "top",
        "bottom",
        "length_2m",
        "120v",
        "eco",
        "dynamisch - network standby off",
    ],
)
def test_accepts_documented_and_semantic_names(name: str) -> None:
    assert sub_profile_name_errors(name) == []


@pytest.mark.parametrize(
    "name,message",
    [
        ("wlan_bt_eco", "signed feature token"),
        ("eth+wifi_clnt+bt", "signed feature token"),
        ("eth+wifi_clnt", "signed feature token"),
        ("wifi_clnt+bt", "signed feature token"),
        ("+wlan_+bt_+bt", "appear more than once"),
        ("+wlan_+led_-led", "conflicting variants"),
        ("+wlan_+display", "display suffix must be numeric"),
        ("+wlan_+bt_+eco", "documented order"),
        ("+wlan_+ap_+eco", "documented order"),
        ("+wlan_+led +eco_+bt", "contains a space"),
        ("+wlan_bt", "unknown feature token"),
        ("+wlan_+bt_display_50_extra", "display suffix must be numeric"),
        ("+wlan_+display_50_+led", "unknown feature token"),
    ],
)
def test_reports_scheme_violations(name: str, message: str) -> None:
    errors = sub_profile_name_errors(name)
    assert errors
    assert message in errors[0]


def test_unsigned_single_feature_word_is_only_reported_next_to_signed_siblings() -> None:
    assert sub_profile_name_errors("wlan") == []
    assert "signed feature token" in sub_profile_name_errors("wlan", has_signed_sibling=True)[0]
