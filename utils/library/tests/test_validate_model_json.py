from __future__ import annotations

import json
from pathlib import Path

import pytest

from utils.library.validate_model_json import (
    load_json,
    main,
    sub_profile_schema,
    validate_file,
    validate_files_with_glob,
    validate_manufacturers_with_glob,
    validate_models_with_glob,
)

NAME_SCHEMA = {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}
MODEL_SCHEMA = Path(__file__).parents[3] / "profile_library" / "model_schema.json"


@pytest.mark.parametrize(
    "voltage,valid",
    [
        (100, True),
        (110, True),
        (120, True),
        (127, True),
        (220, True),
        (230, True),
        (240, True),
        (231, False),
        (229.5, False),
        ("230", False),
    ],
)
def test_mains_voltage_schema(tmp_path: Path, voltage: object, valid: bool) -> None:
    """Only the nominal supply is restricted. Measurements can include other voltages."""
    profile = complete_model("generic_iot", mains_voltage=voltage, voltage_range={"min": 229.5, "max": 231})
    path = write_json(tmp_path / "model.json", profile)
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is valid


@pytest.mark.parametrize(
    "fields,valid",
    [
        ({}, True),
        ({"typical_power": 0}, True),
        ({"typical_power": 2.75, "typical_power_description": "12 hours in each mode"}, True),
        ({"typical_power": -1}, False),
        ({"typical_power": "2.75"}, False),
        ({"typical_power_description": "Daily average"}, False),
        ({"typical_power": 1, "typical_power_description": " "}, False),
    ],
)
def test_typical_power_schema(tmp_path: Path, fields: dict[str, object], valid: bool) -> None:
    path = write_json(tmp_path / "model.json", complete_model("generic_iot", **fields))
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is valid


@pytest.mark.parametrize(
    "translation_key,valid",
    [("perfume_amount_entity", True), ("relay_1_load", True), ("", False), (None, False), (42, False), ("a.b", False)],
)
def test_field_translation_key_schema(tmp_path: Path, translation_key: object, valid: bool) -> None:
    profile = complete_model(
        "generic_iot",
        fields={
            "amount_entity": {
                "label": "Amount entity",
                "selector": {"entity": {"domain": "number"}},
                "translation_key": translation_key,
            }
        },
    )
    path = write_json(tmp_path / "model.json", profile)
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is valid


@pytest.mark.parametrize(
    "auto_select,selector,valid",
    [
        ({"translation_key": "floodlight"}, {"entity": {"domain": "light"}}, True),
        ({"integration": "tapo_control", "unique_id_pattern": r"-floodlight\(timed\)$"}, {"entity": {}}, True),
        ({"translation_key": "floodlight", "unique_id_pattern": "-floodlight"}, {"entity": {"multiple": False}}, True),
        ({}, {"entity": {}}, False),
        ({"integration": "tapo_control"}, {"entity": {}}, False),
        ({"translation_key": ""}, {"entity": {}}, False),
        ({"unique_id_pattern": "["}, {"entity": {}}, False),
        ({"unique_id_pattern": ""}, {"entity": {}}, False),
        ({"unique_id_pattern": 42}, {"entity": {}}, False),
        ({"translation_key": "floodlight", "unknown": True}, {"entity": {}}, False),
        ({"translation_key": "floodlight"}, {"number": {}}, False),
        ({"translation_key": "floodlight"}, {"entity": {"multiple": True}}, False),
    ],
)
def test_entity_auto_select_schema(tmp_path: Path, auto_select: object, selector: object, valid: bool) -> None:
    profile = complete_model(
        "camera",
        fields={"spotlight": {"label": "Spotlight", "selector": selector, "auto_select": auto_select}},
    )
    path = write_json(tmp_path / "model.json", profile)
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is valid


def write_json(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def complete_model(device_type: str, **extra: object) -> dict[str, object]:
    """Return the smallest complete profile for exercising the real model schema."""
    return {
        "name": "Example device",
        "device_type": device_type,
        "measure_method": "manual",
        "measure_device": "Shelly PM Mini Gen3",
        "calculation_strategy": "fixed",
        "fixed_config": {"power": 5},
        "created_at": "2026-08-30T00:00:00Z",
        **extra,
    }


def test_load_json(tmp_path: Path) -> None:
    path = write_json(tmp_path / "model.json", {"name": "LCT010"})

    assert load_json(str(path)) == {"name": "LCT010"}


def test_valid_file_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = write_json(tmp_path / "model.json", {"name": "LCT010"})

    validate_file(str(path), NAME_SCHEMA)

    assert capsys.readouterr().out == f"VALID: {path}\n"


def test_file_violating_the_schema_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = write_json(tmp_path / "model.json", {"name": 42})

    validate_file(str(path), NAME_SCHEMA)

    assert capsys.readouterr().out == f"INVALID: {path}\nError: 42 is not of type 'string'\n"


def test_unreadable_file_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "model.json"
    path.write_text("{not json", encoding="utf-8")

    validate_file(str(path), NAME_SCHEMA)

    assert capsys.readouterr().out.startswith(f"ERROR: {path}\nError: ")


def test_generic_device_specs_allow_rated_power_and_connectivity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = write_json(
        tmp_path / "model.json",
        complete_model(
            "smart_speaker",
            device_specs={"rated_power": 15, "connectivity": ["wifi", "ethernet", "usb"]},
        ),
    )

    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is True
    assert capsys.readouterr().out == f"VALID: {path}\n"


def test_connectivity_is_not_allowed_at_the_model_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = write_json(tmp_path / "model.json", complete_model("smart_speaker", connectivity=["wifi"]))

    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is False
    assert "Additional properties are not allowed ('connectivity' was unexpected)" in capsys.readouterr().out


def test_light_specs_extend_generic_device_specs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = write_json(
        tmp_path / "model.json",
        complete_model(
            "light",
            standby_power=0.2,
            device_specs={
                "socket": "E27",
                "form_factor": "bulb",
                "lumens": 806,
                "rated_power": 9.5,
                "connectivity": ["zigbee"],
            },
        ),
    )

    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is True
    assert capsys.readouterr().out == f"VALID: {path}\n"


@pytest.mark.parametrize(
    "device_type,device_specs",
    [
        ("smart_switch", {"form_factor": "plug", "max_load_watts": 3680, "power_monitoring": True}),
        ("smart_dimmer", {"form_factor": "in_wall", "max_load_watts": 200, "power_monitoring": False}),
        ("network", {"form_factor": "router"}),
        ("fan", {"form_factor": "air_purifier"}),
        ("smart_speaker", {"form_factor": "soundbar"}),
    ],
)
def test_type_specific_device_specs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    device_type: str,
    device_specs: dict[str, object],
) -> None:
    path = write_json(
        tmp_path / device_type / "model.json",
        complete_model(device_type, device_specs={**device_specs, "connectivity": ["wifi"]}),
    )

    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is True
    assert capsys.readouterr().out == f"VALID: {path}\n"


def test_type_specific_device_specs_are_rejected_for_other_device_types(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = write_json(
        tmp_path / "model.json",
        complete_model("network", device_specs={"form_factor": "router", "power_monitoring": True}),
    )

    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is False
    assert "Unevaluated properties are not allowed ('power_monitoring' was unexpected)" in capsys.readouterr().out


def test_only_self_usage_requires_power_monitoring_for_switches(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = write_json(
        tmp_path / "model.json",
        complete_model(
            "smart_switch",
            only_self_usage=True,
            device_specs={"form_factor": "plug", "power_monitoring": False},
        ),
    )

    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is False
    assert "True was expected" in capsys.readouterr().out


def test_validate_files_with_glob_walks_matches_in_order(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    schema = write_json(tmp_path / "schema.json", NAME_SCHEMA)
    write_json(tmp_path / "signify" / "manufacturer.json", {"name": "signify"})
    write_json(tmp_path / "govee" / "manufacturer.json", {"name": "govee"})
    write_json(tmp_path / "govee" / "H61F5" / "model.json", {"name": "H61F5"})

    validate_files_with_glob(str(tmp_path), "*/manufacturer.json", str(schema))

    assert capsys.readouterr().out == (
        f"VALID: {tmp_path / 'govee' / 'manufacturer.json'}\nVALID: {tmp_path / 'signify' / 'manufacturer.json'}\n"
    )


def test_validate_models_with_glob_covers_profiles_and_their_sub_profiles(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    schema = write_json(tmp_path / "schema.json", NAME_SCHEMA)
    write_json(tmp_path / "signify" / "LCT010" / "model.json", {"name": "LCT010"})
    write_json(tmp_path / "signify" / "manufacturer.json", {"name": "signify"})
    write_json(tmp_path / "signify" / "LCT010" / "length_2m" / "model.json", {"name": "2 metre"})

    assert validate_models_with_glob(str(tmp_path), str(schema)) is True

    assert capsys.readouterr().out == (
        f"VALID: {tmp_path / 'signify' / 'LCT010' / 'model.json'}\n"
        f"VALID: {tmp_path / 'signify' / 'LCT010' / 'length_2m' / 'model.json'}\n"
    )


def test_validate_models_with_glob_reports_an_invalid_sub_profile(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    schema = write_json(tmp_path / "schema.json", {**NAME_SCHEMA, "additionalProperties": False})
    write_json(tmp_path / "signify" / "LCT010" / "model.json", {"name": "LCT010"})
    write_json(tmp_path / "signify" / "LCT010" / "length_2m" / "model.json", {"nope": True})

    assert validate_models_with_glob(str(tmp_path), str(schema)) is False

    assert "INVALID" in capsys.readouterr().out


def test_sub_profile_schema_drops_the_rules_that_only_hold_for_a_whole_profile() -> None:
    schema = {
        "type": "object",
        "required": ["name", "device_type"],
        "allOf": [{"if": {"const": "light"}, "then": {"required": ["standby_power"]}}],
        "additionalProperties": False,
        "properties": {"name": {"type": "string"}, "standby_power": {"type": "number", "minimum": 0.05}},
    }

    derived = sub_profile_schema(schema)

    assert "required" not in derived
    assert "allOf" not in derived
    assert derived["additionalProperties"] is False
    assert derived["properties"]["standby_power"]["minimum"] == 0
    assert schema["properties"]["standby_power"]["minimum"] == 0.05


def test_sub_profile_may_zero_a_power_value_a_complete_profile_may_not(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sub profile setting 0 is overriding its parent, not skipping a measurement."""
    schema = write_json(
        tmp_path / "schema.json",
        {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}, "standby_power": {"type": "number", "minimum": 0.05}},
        },
    )
    write_json(tmp_path / "signify" / "LCT010" / "model.json", {"name": "LCT010", "standby_power": 0.4})
    write_json(tmp_path / "signify" / "LCT010" / "nightlight" / "model.json", {"standby_power": 0})

    assert validate_models_with_glob(str(tmp_path), str(schema)) is True
    assert "INVALID" not in capsys.readouterr().out


def test_validate_manufacturers_with_glob_only_matches_manufacturer_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    schema = write_json(tmp_path / "schema.json", NAME_SCHEMA)
    write_json(tmp_path / "signify" / "manufacturer.json", {"name": "signify"})
    write_json(tmp_path / "signify" / "LCT010" / "model.json", {"nope": True})
    write_json(tmp_path / "manufacturer.json", {"nope": True})

    validate_manufacturers_with_glob(str(tmp_path), str(schema))

    assert capsys.readouterr().out == f"VALID: {tmp_path / 'signify' / 'manufacturer.json'}\n"


def test_main_validates_manufacturers_and_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "profile_library"
    write_json(library / "signify" / "manufacturer.json", {"name": "Signify", "aliases": ["Philips"]})
    write_json(
        library / "signify" / "LCT010" / "model.json",
        {
            "name": "Hue White and Color Ambiance",
            "device_type": "light",
            "calculation_strategy": "lut",
            "measure_method": "script",
            "measure_device": "Shelly PM Mini Gen3",
            "created_at": "2024-12-20T00:55:44Z",
            "standby_power": 0.4,
        },
    )
    monkeypatch.setattr("utils.library.validate_model_json.PROFILE_DIRECTORY", str(library))

    main()

    assert capsys.readouterr().out == (
        f"VALID: {library / 'signify' / 'manufacturer.json'}\nVALID: {library / 'signify' / 'LCT010' / 'model.json'}\n"
    )


@pytest.mark.parametrize("shape", ["standalone", "list", "object"])
@pytest.mark.parametrize(
    "config,valid",
    [
        ({"entity_id": "[[entity_by_device_class:battery]]", "energy_per_percent": 0.96}, True),
        (
            {
                "entity_id": "sensor.battery",
                "energy_per_percent": 0.96,
                "base_power": 3.5,
                "window": 600,
                "max_power": 60,
            },
            True,
        ),
        ({"entity_id": "sensor.battery"}, False),
        ({"energy_per_percent": 0.96}, False),
        ({"entity_id": "sensor.battery", "energy_per_percent": 0}, False),
        ({"entity_id": "sensor.battery", "energy_per_percent": 0.96, "window": 0}, False),
        ({"entity_id": "sensor.battery", "energy_per_percent": 0.96, "base_power": -1}, False),
        ({"entity_id": "sensor.battery", "energy_per_percent": 0.96, "extra": 1}, False),
    ],
)
def test_battery_rate_profile_schema(tmp_path: Path, shape: str, config: dict[str, object], valid: bool) -> None:
    if shape == "standalone":
        profile = complete_model("vacuum_robot", calculation_strategy="battery_rate", battery_rate_config=config)
    else:
        strategies = [{"battery_rate": config}]
        composite = strategies if shape == "list" else {"mode": "sum_all", "strategies": strategies}
        profile = complete_model("vacuum_robot", calculation_strategy="composite", composite_config=composite)
    path = write_json(tmp_path / "model.json", profile)
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is valid


def test_battery_rate_profile_requires_configuration(tmp_path: Path) -> None:
    profile = complete_model("vacuum_robot", calculation_strategy="battery_rate")
    path = write_json(tmp_path / "model.json", profile)
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is False


LAB = {"name": "Example Lighting", "type": "manufacturer_lab"}


@pytest.mark.parametrize(
    "sources,valid",
    [
        ([LAB], True),
        ([{**LAB, "fields": ["standby_power"]}], False),
        ([{**LAB, "type": "manufacturer_specification"}], False),
        ([{**LAB, "measured_on": "2026-02-29"}], False),
        ([{**LAB, "url": "http://example.org"}], False),
    ],
)
def test_complete_lab_source(tmp_path: Path, sources: list[dict[str, object]], valid: bool) -> None:
    model = complete_model("smart_switch", standby_power=0.3, measurement_sources=sources)
    del model["measure_device"], model["measure_method"]
    path = write_json(tmp_path / "model.json", model)
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is valid


@pytest.mark.parametrize(
    "sources,estimated,valid",
    [
        ([{**LAB, "fields": ["standby_power"]}], False, True),
        ([{**LAB, "fields": ["standby_power"]}], True, False),
        ([{**LAB, "fields": ["standby_power_on"]}], False, False),
        ([LAB, {**LAB, "fields": ["fixed_config.power"]}], False, False),
        ([{**LAB, "fields": ["standby_power"]}, {**LAB, "fields": ["fixed_config.power"]}], False, True),
    ],
)
def test_partial_sources(tmp_path: Path, sources: list[dict[str, object]], estimated: bool, valid: bool) -> None:
    model = complete_model(
        "smart_switch", standby_power=0.3, measurement_sources=sources, standby_power_estimated=estimated
    )
    path = write_json(tmp_path / "model.json", model)
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is valid


@pytest.mark.parametrize(
    "kind,monitoring,scope,valid",
    [
        ("smart_switch", True, {"power": "load_only", "energy": "load_and_device"}, True),
        ("smart_dimmer", True, {"energy": "configurable", "notes": "Check the setting."}, True),
        ("smart_switch", False, {"power": "load_only"}, False),
        ("light", True, {"power": "load_only"}, False),
        ("smart_switch", True, {"energy": "configurable"}, False),
        ("smart_switch", True, {"power": "unknown"}, False),
        ("smart_switch", True, {}, False),
    ],
)
def test_metering_scope(tmp_path: Path, kind: str, monitoring: bool, scope: dict[str, str], valid: bool) -> None:
    specs = {"power_monitoring": monitoring, "metering_scope": scope, "max_load_watts": 500}
    path = write_json(tmp_path / "model.json", complete_model(kind, device_specs=specs))
    assert validate_file(str(path), load_json(str(MODEL_SCHEMA))) is valid


def test_variant_must_credit_overridden_measurement(tmp_path: Path) -> None:
    folder = tmp_path / "example" / "plug"
    write_json(folder / "model.json", complete_model("smart_switch", standby_power=0.3, measurement_sources=[LAB]))
    variant = folder / "v2" / "model.json"
    write_json(variant, {"standby_power": 0.4})
    assert not validate_models_with_glob(str(tmp_path), str(MODEL_SCHEMA))
    write_json(variant, {"standby_power": 0.4, "measurement_sources": [LAB]})
    assert validate_models_with_glob(str(tmp_path), str(MODEL_SCHEMA))


def test_variant_checks_scope_against_parent_device_type(tmp_path: Path) -> None:
    folder = tmp_path / "example" / "light"
    write_json(folder / "model.json", complete_model("light", standby_power=0.2))
    specs = {"power_monitoring": True, "metering_scope": {"energy": "load_only"}}
    write_json(folder / "other" / "model.json", {"device_specs": specs})
    assert not validate_models_with_glob(str(tmp_path), str(MODEL_SCHEMA))


def test_variant_can_inherit_lut_credit_only_while_reusing_the_curve(tmp_path: Path) -> None:
    folder = tmp_path / "example" / "light"
    model = complete_model(
        "light", standby_power=0.2, calculation_strategy="lut", measurement_sources=[{**LAB, "fields": ["lut"]}]
    )
    del model["fixed_config"]
    write_json(folder / "model.json", model)
    variant = folder / "other" / "model.json"
    write_json(variant, {"standby_power": 0.3})
    assert validate_models_with_glob(str(tmp_path), str(MODEL_SCHEMA))
    write_json(variant, {"linked_lut": "example/different"})
    assert not validate_models_with_glob(str(tmp_path), str(MODEL_SCHEMA))
