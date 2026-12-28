from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import cast

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

COMMENT_MARKER = "<!-- model.json validate action comment -->"
PROFILE_DIRECTORY = "profile_library"


@dataclass(frozen=True)
class ProfileJson:
    """A profile library JSON file kind and where it lives inside the library."""

    file_name: str
    # Number of path parts, including the profile_library directory itself:
    # profile_library/<manufacturer>/<model>/model.json is 4, one less for manufacturer.json.
    path_length: int


MODEL_JSON = ProfileJson(file_name="model.json", path_length=4)
MANUFACTURER_JSON = ProfileJson(file_name="manufacturer.json", path_length=3)
PROFILE_JSON_KINDS = (MODEL_JSON, MANUFACTURER_JSON)

# Signed feature tokens a sub profile directory may carry, in the order the docs require:
# network interfaces first, then ECO, AP (repeater), Bluetooth and LED, display last.
SUB_PROFILE_FEATURE_ORDER = {
    "addon": 0,
    "wlan": 1,
    "lan": 2,
    "eth": 3,
    "wifi_ap": 4,
    "wifi_clnt": 5,
    "eco": 6,
    "ap": 7,
    "bt": 8,
    "led": 9,
    "display": 10,
}
SUB_PROFILE_DIRECTORY_DOC = "docs/source/library/sub-profiles.md"


def _feature_tokens(directory_name: str) -> tuple[list[str], str | None, bool]:
    """Split a signed sub profile directory name into feature tokens and suffixes."""
    display: str | None = None
    display_marker = "_display_"
    if display_marker in directory_name:
        base, _, value = directory_name.rpartition(display_marker)
        if not value.isdigit():
            return [], value, True
        directory_name = base
        display = value

    led_off = directory_name.endswith("_-led")
    if led_off:
        directory_name = directory_name[: -len("_-led")]

    chunks = directory_name.split("_+")
    if not chunks[0].startswith("+"):
        return [], chunks[0], led_off
    tokens = [chunks[0][1:], *chunks[1:]]
    return tokens, display, led_off


def sub_profile_name_errors(directory_name: str, has_signed_sibling: bool = False) -> list[str]:  # noqa: C901
    """Return the naming scheme violations of a sub profile directory name.

    Unsigned names are only reported when they clearly describe a feature combination, so semantic
    names such as `nightlight`, `top` or Sagemcom's `eco` mode are left alone.
    """
    if not directory_name.startswith("+"):
        words = re.findall(r"wifi_(?:ap|clnt)(?![a-z0-9])|[a-z0-9]+", directory_name.lower())
        feature_words = [word for word in words if word in SUB_PROFILE_FEATURE_ORDER]
        if len(feature_words) >= 2 or (feature_words and has_signed_sibling):
            return ["the name must start with a signed feature token such as `+wlan`"]
        return []

    if " " in directory_name:
        return ["the directory name contains a space"]

    tokens, display, led_off = _feature_tokens(directory_name)
    if display is not None and not display.isdigit():
        return ["the display suffix must be numeric"]
    if not tokens and display is None:
        return ["the directory name must contain signed feature tokens"]

    if "display" in tokens:
        return ["the display suffix must be numeric"]

    unknown = sorted({feature for feature in tokens if feature not in SUB_PROFILE_FEATURE_ORDER})
    if unknown:
        return [f"unknown feature token(s): {', '.join(unknown)}"]

    duplicates = sorted({feature for feature in tokens if tokens.count(feature) > 1})
    if duplicates:
        return [f"feature token(s) appear more than once: {', '.join(duplicates)}"]
    if led_off and "led" in tokens:
        return ["`led` and `-led` are conflicting variants"]

    ranks = [SUB_PROFILE_FEATURE_ORDER[feature] for feature in tokens]
    if ranks != sorted(ranks):
        ordered = ", ".join(name for name, _ in sorted(SUB_PROFILE_FEATURE_ORDER.items(), key=lambda item: item[1]))
        return [f"the feature tokens are not in the documented order ({ordered})"]

    if display is None and "display" in directory_name:
        return ["the display suffix must be numeric"]
    return []


def _model_directories(changed_files: list[Path]) -> set[Path]:
    """Return the model directories whose sub profiles a PR touched."""
    directories: set[Path] = set()
    for path in changed_files:
        parts = path.parts
        if len(parts) not in (4, 5) or parts[0] != PROFILE_DIRECTORY or parts[-1] != "model.json":
            continue
        directories.add(path.parent if len(parts) == 4 else path.parent.parent)
    return directories


def _sub_profile_name_errors(changed_files: list[Path]) -> dict[Path, list[str]]:
    """Check the sub profile directory names of every model a PR touched."""
    errors: dict[Path, list[str]] = {}
    for model_directory in sorted(_model_directories(changed_files)):
        if not model_directory.is_dir():
            continue
        sub_profiles = sorted(path for path in model_directory.iterdir() if path.is_dir())
        has_signed_sibling = any(path.name.startswith("+") for path in sub_profiles)
        for sub_profile in sub_profiles:
            if sub_profile.name in {"other", "default"}:
                continue
            messages = sub_profile_name_errors(sub_profile.name, has_signed_sibling)
            if messages:
                errors[sub_profile] = messages
    return errors


def _format_path(error: ValidationError) -> str:
    if not error.absolute_path:
        return "$"

    return "$." + ".".join(str(part) for part in error.absolute_path)


def _format_error(error: ValidationError) -> str:
    details = [
        f"- Path: `{_format_path(error)}`",
        f"- Validator: `{error.validator}`",
        f"- Message:\n\n  ```text\n  {error.message}\n  ```",
    ]

    return "\n".join(details)


def _load_json(path: Path) -> object:
    with path.open(encoding="utf-8") as file:
        return json.load(file)


def _load_changed_files(path: Path) -> list[Path]:
    return [Path(filename) for filename in cast(list[str], _load_json(path))]


def _profile_json_files(changed_files: list[Path], profile_json: ProfileJson) -> list[Path]:
    return [
        path
        for path in changed_files
        if len(path.parts) == profile_json.path_length
        and path.parts[0] == PROFILE_DIRECTORY
        and path.parts[-1] == profile_json.file_name
        and path.is_file()
    ]


def _validate_files(changed_files: list[Path], schemas: dict[ProfileJson, Path]) -> dict[Path, list[ValidationError]]:
    errors_by_file: dict[Path, list[ValidationError]] = {}
    for profile_json, schema_path in schemas.items():
        validator = Draft202012Validator(cast(dict[str, object], _load_json(schema_path)))
        for path in _profile_json_files(changed_files, profile_json):
            errors = sorted(validator.iter_errors(_load_json(path)), key=lambda error: list(error.absolute_path))
            if errors:
                errors_by_file[path] = errors

    return errors_by_file


def _validated_file_names() -> str:
    return " and ".join(f"`{profile_json.file_name}`" for profile_json in PROFILE_JSON_KINDS)


def _build_report(
    errors_by_file: dict[Path, list[ValidationError]],
    name_errors: dict[Path, list[str]] | None = None,
) -> str:
    name_errors = name_errors or {}
    if not errors_by_file and not name_errors:
        return f"{COMMENT_MARKER}\n\nAll changed {_validated_file_names()} files are valid."

    sections = [COMMENT_MARKER]
    if errors_by_file:
        sections.append(f"JSON Schema validation failed for changed {_validated_file_names()} files.")
        for path, errors in errors_by_file.items():
            sections.append(f"## `{path}`")
            sections.extend(_format_error(error) for error in errors)

    if name_errors:
        sections.append(
            f"Sub profile directory names do not follow the naming scheme in `{SUB_PROFILE_DIRECTORY_DOC}`.",
        )
        for path, messages in name_errors.items():
            sections.append(f"## `{path}`")
            sections.extend(f"- {message}" for message in messages)

    return "\n\n".join(sections)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-schema", type=Path, required=True)
    parser.add_argument("--manufacturer-schema", type=Path, required=True)
    parser.add_argument("--changed-files", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--status", type=Path, required=True)
    args = parser.parse_args()

    changed_files = _load_changed_files(args.changed_files)
    errors_by_file = _validate_files(
        changed_files,
        {MODEL_JSON: args.model_schema, MANUFACTURER_JSON: args.manufacturer_schema},
    )
    name_errors = _sub_profile_name_errors(changed_files)

    # Paths come from the workflow definition, not from user input.
    args.report.write_text(_build_report(errors_by_file, name_errors), encoding="utf-8")  # NOSONAR
    args.status.write_text(
        "failure" if errors_by_file or name_errors else "success",
        encoding="utf-8",
    )  # NOSONAR

    return 1 if errors_by_file or name_errors else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
