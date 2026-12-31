import asyncio
from collections.abc import AsyncIterator
from functools import partial
import gzip
import json
import logging
import os
from pathlib import Path
import re
import shutil
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientError, ClientResponse
from aioresponses import aioresponses
from awesomeversion import AwesomeVersion
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import STORAGE_DIR
import pytest

from custom_components.powercalc.analytics.analytics import Analytics
from custom_components.powercalc.const import (
    BUILT_IN_LIBRARY_DIR,
    CONF_ENABLE_ANALYTICS,
    CONF_MANUFACTURER,
    CONF_MODEL,
    DATA_ANALYTICS,
    DOMAIN,
    DOMAIN_CONFIG,
    LIBRARY_DISCOVERY_LOW_PRIORITY_DOMAINS,
    SERVICE_UPDATE_LIBRARY,
)
from custom_components.powercalc.helpers import get_library_json_path, get_library_path
from custom_components.powercalc.power_profile.error import LibraryLoadingError, ProfileDownloadError
from custom_components.powercalc.power_profile.library import ModelInfo, ProfileLibrary
from custom_components.powercalc.power_profile.loader.profile_cache import save_resource
from custom_components.powercalc.power_profile.loader.remote import (
    ENDPOINT_DOWNLOAD,
    ENDPOINT_LIBRARY,
    LibraryModel,
    RemoteLoader,
    _read_capped,
    _validate_library_contents,
)
from custom_components.powercalc.power_profile.power_profile import DeviceType, DiscoveryBy
from tests.common import create_mock_config_entry, get_test_config_dir, get_test_profile_dir, run_powercalc_setup

pytestmark = pytest.mark.skip_remote_loader_mocking

TEST_MANIFEST_URL = f"{ENDPOINT_DOWNLOAD}/test/model?hash=test_download"
LIBRARY_URL_PREFIX = "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/profile_library"
LIBRARY_RESOURCE_URL = f"{LIBRARY_URL_PREFIX}/test/model/model.json"
LIBRARY_CSV_RESOURCE_URL = f"{LIBRARY_URL_PREFIX}/test/model/data.csv.gz"
LIBRARY_RAW_CSV_RESOURCE_URL = f"{LIBRARY_URL_PREFIX}/test/model/data.csv"
WINDOWS_ERROR_PRIVILEGE_NOT_HELD = 1314


@pytest.fixture
def mock_aioresponse() -> aioresponses:
    with aioresponses() as m:
        yield m


@pytest.fixture
def powercalc_config_dir(tmp_path: Path) -> str:
    """Start each real loader with empty storage so it only sees profiles installed by this test."""
    (tmp_path / STORAGE_DIR / BUILT_IN_LIBRARY_DIR).mkdir(parents=True)
    return str(tmp_path)


@pytest.fixture
def mock_library_json_response(mock_aioresponse: aioresponses) -> None:
    mock_aioresponse.get(ENDPOINT_LIBRARY, body=Path(get_library_json_path()).read_bytes())


@pytest.fixture
def remote_loader(hass: HomeAssistant) -> RemoteLoader:
    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    return loader


@pytest.fixture
async def initialized_loader(remote_loader: RemoteLoader, mock_library_json_response: None) -> RemoteLoader:
    await remote_loader.initialize()
    return remote_loader


@pytest.fixture
def mock_download_profile_endpoints(mock_aioresponse: aioresponses) -> list[dict]:
    remote_files = [
        {"path": filename, "url": f"{LIBRARY_URL_PREFIX}/signify/LCA001/{filename}"}
        for filename in ["color_temp.csv.gz", "hs.csv.gz", "model.json"]
    ]

    mock_aioresponse.get(
        re.compile(rf"{ENDPOINT_DOWNLOAD}/signify/LCA001.*"),
        status=200,
        payload=remote_files,
        repeat=True,
    )

    for remote_file in remote_files:
        resource = Path(get_test_profile_dir("signify_LCA001")) / remote_file["path"]
        mock_aioresponse.get(remote_file["url"], status=200, body=resource.read_bytes(), repeat=True)
    return remote_files


def _mock_resource_manifest(mock_aioresponse: aioresponses, resources: object) -> None:
    mock_aioresponse.get(TEST_MANIFEST_URL, status=200, payload=resources)


async def test_download(
    mock_aioresponse: aioresponses,
    remote_loader: RemoteLoader,
    mock_download_profile_endpoints: list[dict],
    tmp_path: Path,
) -> None:
    """Mock the API response for the download of a profile."""
    remote_files = mock_download_profile_endpoints

    storage_dir = str(tmp_path / "download")
    await remote_loader.download_profile("signify", "LCA001", storage_dir, "test_download")

    for remote_file in remote_files:
        assert await remote_loader.hass.async_add_executor_job(
            os.path.exists,
            os.path.join(storage_dir, remote_file["path"]),
        )


async def test_download_compresses_plain_csv_resources(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    csv_contents = b"bri,watt\n1,2.5\n"
    resources = [
        {"path": "nested/data.csv", "url": LIBRARY_RAW_CSV_RESOURCE_URL},
        {"path": "model.json", "url": LIBRARY_RESOURCE_URL},
    ]
    _mock_resource_manifest(mock_aioresponse, resources)
    mock_aioresponse.get(LIBRARY_RAW_CSV_RESOURCE_URL, status=200, body=csv_contents)
    mock_aioresponse.get(LIBRARY_RESOURCE_URL, status=200, body=b"{}")
    storage_path = tmp_path / "profiles"

    await remote_loader.download_profile("test", "model", str(storage_path), "test_download")

    assert not (storage_path / "nested" / "data.csv").exists()
    with gzip.open(storage_path / "nested" / "data.csv.gz", "rb") as csv_file:
        assert csv_file.read() == csv_contents
    assert (storage_path / "model.json").read_bytes() == b"{}"


async def test_download_preserves_gzipped_csv_resources(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    compressed_contents = gzip.compress(b"bri,watt\n1,2.5\n", mtime=123)
    resources = [{"path": "data.csv.gz", "url": LIBRARY_CSV_RESOURCE_URL}]
    _mock_resource_manifest(mock_aioresponse, resources)
    mock_aioresponse.get(LIBRARY_CSV_RESOURCE_URL, status=200, body=compressed_contents)
    storage_path = tmp_path / "profiles"

    await remote_loader.download_profile("test", "model", str(storage_path), "test_download")

    assert (storage_path / "data.csv.gz").read_bytes() == compressed_contents


@pytest.mark.parametrize(
    "resources",
    [
        [
            {"path": "data.csv", "url": LIBRARY_RAW_CSV_RESOURCE_URL},
            {"path": "data.csv.gz", "url": LIBRARY_CSV_RESOURCE_URL},
        ],
        [
            {"path": "data.csv.gz", "url": LIBRARY_CSV_RESOURCE_URL},
            {"path": "data.csv", "url": LIBRARY_RAW_CSV_RESOURCE_URL},
        ],
    ],
)
async def test_download_prefers_gzipped_csv_when_both_formats_are_available(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
    resources: list[dict[str, str]],
) -> None:
    compressed_contents = gzip.compress(b"bri,watt\n1,2.5\n", mtime=123)
    _mock_resource_manifest(mock_aioresponse, resources)
    mock_aioresponse.get(LIBRARY_CSV_RESOURCE_URL, status=200, body=compressed_contents)

    storage_path = tmp_path / "profiles"
    await remote_loader.download_profile("test", "model", str(storage_path), "test_download")

    assert (storage_path / "data.csv.gz").read_bytes() == compressed_contents


async def test_download_rejects_duplicate_resource_paths(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    resources = [
        {"path": "data.csv", "url": LIBRARY_RAW_CSV_RESOURCE_URL},
        {"path": "data.csv", "url": LIBRARY_RAW_CSV_RESOURCE_URL},
    ]
    _mock_resource_manifest(mock_aioresponse, resources)

    with pytest.raises(ProfileDownloadError, match="duplicate resource path"):
        await remote_loader.download_profile("test", "model", str(tmp_path / "profiles"), "test_download")


def test_cached_csv_migration_failure_keeps_installed_profile(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "model.json").write_text("{}")
    (tmp_path / "data.csv").write_text("bri,watt\n1,2.5\n")

    with patch(
        "custom_components.powercalc.power_profile.loader.remote.compress_installed_profile_csv_files",
        side_effect=OSError("read-only cache"),
    ):
        installed = RemoteLoader._read_and_compress_installed_profile(  # noqa: SLF001
            tmp_path,
            "model",
            "hash",
            AwesomeVersion("1.0.0"),
        )

    assert installed is not None
    assert installed.metadata["hash"] == "hash"
    assert "Could not compress cached CSV files" in caplog.text


async def test_download_keeps_existing_resources_when_a_later_download_fails(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    """Do not partially update a cached profile when one of its resources cannot be downloaded."""
    storage_path = tmp_path / "profiles"
    storage_path.mkdir()
    existing_resource = storage_path / "model.json"
    existing_resource.write_bytes(b'{"existing": true}')
    resources = [
        {
            "path": "model.json",
            "url": LIBRARY_RESOURCE_URL,
        },
        {
            "path": "data.csv.gz",
            "url": LIBRARY_CSV_RESOURCE_URL,
        },
    ]
    _mock_resource_manifest(mock_aioresponse, resources)
    mock_aioresponse.get(resources[0]["url"], status=200, body=b'{"new": true}')
    mock_aioresponse.get(resources[1]["url"], status=500)

    with pytest.raises(ProfileDownloadError, match="Failed to download github URL"):
        await remote_loader.download_profile("test", "model", str(storage_path), "test_download")

    assert existing_resource.read_bytes() == b'{"existing": true}'


def test_save_resource_flushes_to_disk_before_renaming(tmp_path: Path) -> None:
    """The contents must reach the disk before the rename, so a power loss cannot expose an empty file."""
    destination = tmp_path / "model.json"
    destination.write_bytes(b'{"existing": true}')
    call_order: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def _record_fsync(fd: int) -> None:
        call_order.append("fsync")
        real_fsync(fd)

    def _record_replace(source: object, target: object) -> None:
        call_order.append("replace")
        real_replace(cast(str, source), cast(str, target))

    with (
        patch("custom_components.powercalc.power_profile.loader.profile_cache.os.fsync", side_effect=_record_fsync),
        patch(
            "custom_components.powercalc.power_profile.loader.profile_cache.os.replace",
            side_effect=_record_replace,
        ),
    ):
        save_resource(b'{"new": true}', destination)

    assert destination.read_bytes() == b'{"new": true}'
    assert call_order[: call_order.index("replace")] == ["fsync"]
    assert not list(tmp_path.glob(".model.json.*"))


async def test_download_with_parenthesis(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    remote_files = [
        {
            "path": "model.json",
            "url": "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/profile_library/google/H0A/model.json",
        },
    ]

    mock_aioresponse.get(
        f"{ENDPOINT_DOWNLOAD}/google/Home Mini (HOA)?hash=test_download",
        status=200,
        payload=remote_files,
        repeat=True,
    )

    for remote_file in remote_files:
        with open(get_library_path("google/H0A") + f"/{remote_file['path']}", "rb") as f:
            mock_aioresponse.get(
                remote_file["url"],
                status=200,
                body=f.read(),
                repeat=True,
            )

    storage_dir = str(tmp_path / "download")
    await remote_loader.download_profile("google", "Home Mini (HOA)", storage_dir, "test_download")

    for remote_file in remote_files:
        assert await remote_loader.hass.async_add_executor_job(
            os.path.exists,
            os.path.join(storage_dir, remote_file["path"]),
        )


@pytest.mark.parametrize(
    "resource_url",
    [
        "http://raw.githubusercontent.com/example/profile/model.json",
        "https://example.com/profile/model.json",
        "https://raw.githubusercontent.com.example.com/profile/model.json",
        "https://github.com@127.0.0.1/profile/model.json",
        "https://github.com:444/profile/model.json",
        "https://github.com:invalid/profile/model.json",
        # Allowed host, but outside the profile library of the Powercalc repository.
        "https://raw.githubusercontent.com/attacker/evil/master/profile_library/test/model/model.json",
        "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/README.md",
        "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/profile_library/../../a/b/c.json",
        "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/profile_library/%2e%2e/%2e%2e/a/b.json",
        None,
    ],
)
async def test_download_rejects_untrusted_resource_url(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
    resource_url: str | None,
) -> None:
    _mock_resource_manifest(mock_aioresponse, [{"path": "model.json", "url": resource_url}])

    with pytest.raises(ProfileDownloadError, match="URL"):
        await remote_loader.download_profile("test", "model", str(tmp_path / "profiles"), "test_download")


@pytest.mark.parametrize("resource_path", ["../outside.json", "nested/../../outside.json", "", None])
async def test_download_rejects_invalid_resource_path(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
    resource_path: str | None,
) -> None:
    _mock_resource_manifest(mock_aioresponse, [{"path": resource_path, "url": LIBRARY_RESOURCE_URL}])

    with pytest.raises(ProfileDownloadError, match="path"):
        await remote_loader.download_profile("test", "model", str(tmp_path / "profiles"), "test_download")


async def test_download_rejects_invalid_storage_path(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
) -> None:
    _mock_resource_manifest(mock_aioresponse, [{"path": "model.json", "url": LIBRARY_RESOURCE_URL}])

    # Windows only rejects a null byte when the path is used, so force the resolution error.
    with (
        patch.object(Path, "resolve", side_effect=ValueError("embedded null byte")),
        pytest.raises(ProfileDownloadError, match="invalid path"),
    ):
        await remote_loader.download_profile("test", "model", "invalid\0path", "test_download")


@pytest.mark.parametrize(
    "manufacturer, model",
    [
        ("../outside", "model"),
        ("test", "../outside"),
        ("test/../../outside", "model"),
        ("test", "model\\..\\outside"),
    ],
)
def test_get_storage_path_rejects_unsafe_library_identifiers(
    remote_loader: RemoteLoader,
    manufacturer: str,
    model: str,
) -> None:
    with pytest.raises(ProfileDownloadError, match="invalid"):
        remote_loader.get_storage_path(manufacturer, model)


def _create_directory_symlink(link: Path, target: Path) -> None:
    """Create a directory symlink, skipping the test when Windows does not permit it."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as err:
        if getattr(err, "winerror", None) != WINDOWS_ERROR_PRIVILEGE_NOT_HELD:
            raise
        pytest.skip("Creating symlinks on Windows requires Developer Mode or administrator rights")


def test_get_storage_path_rejects_symlink_escape(
    remote_loader: RemoteLoader,
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "profiles"
    outside_path = tmp_path / "outside"
    storage_root.mkdir()
    outside_path.mkdir()
    _create_directory_symlink(storage_root / "linked", outside_path)

    with (
        patch.object(remote_loader.hass.config, "path", return_value=str(storage_root)),
        pytest.raises(ProfileDownloadError, match="outside"),
    ):
        remote_loader.get_storage_path("linked", "model")


def test_get_storage_path_handles_resolution_error(
    remote_loader: RemoteLoader,
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "profiles"

    with (
        patch.object(remote_loader.hass.config, "path", return_value=str(storage_root)),
        patch.object(Path, "resolve", side_effect=[storage_root, OSError("cannot resolve path")]),
        pytest.raises(ProfileDownloadError, match="invalid storage path"),
    ):
        remote_loader.get_storage_path("test", "model")


@pytest.mark.parametrize("resources", [{}, ["invalid"]])
async def test_download_rejects_invalid_resource_manifest(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
    resources: object,
) -> None:
    _mock_resource_manifest(mock_aioresponse, resources)

    with pytest.raises(ProfileDownloadError, match="invalid resources"):
        await remote_loader.download_profile("test", "model", str(tmp_path / "profiles"), "test_download")


async def test_download_rejects_a_manifest_that_is_not_json(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    """A manifest that is not JSON must surface as a download error rather than a decoding crash."""
    mock_aioresponse.get(TEST_MANIFEST_URL, status=200, body=b"<html>gateway error</html>")

    with pytest.raises(ProfileDownloadError, match="not valid JSON"):
        await remote_loader.download_profile("test", "model", str(tmp_path / "profiles"), "test_download")


async def test_download_rejects_absolute_resource_path(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    _mock_resource_manifest(mock_aioresponse, [{"path": str(tmp_path / "outside.json"), "url": LIBRARY_RESOURCE_URL}])

    with pytest.raises(ProfileDownloadError, match="path"):
        await remote_loader.download_profile("test", "model", str(tmp_path / "profiles"), "test_download")

    assert not (tmp_path / "outside.json").exists()


async def test_download_rejects_resource_path_through_symlink(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    storage_path = tmp_path / "profiles"
    outside_path = tmp_path / "outside"
    storage_path.mkdir()
    outside_path.mkdir()
    _create_directory_symlink(storage_path / "linked", outside_path)
    _mock_resource_manifest(mock_aioresponse, [{"path": "linked/model.json", "url": LIBRARY_RESOURCE_URL}])

    with pytest.raises(ProfileDownloadError, match="path"):
        await remote_loader.download_profile("test", "model", str(storage_path), "test_download")

    assert not (outside_path / "model.json").exists()


async def test_download_does_not_follow_resource_redirects(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    resource_url = LIBRARY_RESOURCE_URL
    redirected_url = "http://192.168.1.1/model.json"
    _mock_resource_manifest(mock_aioresponse, [{"path": "model.json", "url": resource_url}])
    mock_aioresponse.get(resource_url, status=302, headers={"Location": redirected_url})
    mock_aioresponse.get(redirected_url, status=200, body=b"untrusted")
    storage_path = tmp_path / "profiles"

    with pytest.raises(ProfileDownloadError, match="Failed to download github URL"):
        await remote_loader.download_profile("test", "model", str(storage_path), "test_download")

    assert not (storage_path / "model.json").exists()


async def test_download_rejects_oversized_resource(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    """A resource larger than the cap must be refused instead of buffered and written."""
    _mock_resource_manifest(mock_aioresponse, [{"path": "model.json", "url": LIBRARY_RESOURCE_URL}])
    mock_aioresponse.get(LIBRARY_RESOURCE_URL, status=200, body=b"x" * 64)
    storage_path = tmp_path / "profiles"

    with (
        patch("custom_components.powercalc.power_profile.loader.remote.MAX_RESOURCE_SIZE", 16),
        pytest.raises(ProfileDownloadError, match="larger than the maximum"),
    ):
        await remote_loader.download_profile("test", "model", str(storage_path), "test_download")

    assert not (storage_path / "model.json").exists()


async def test_download_rejects_too_many_resources(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
) -> None:
    resources = [
        {"path": "model.json", "url": LIBRARY_RESOURCE_URL},
        {"path": "data.csv.gz", "url": LIBRARY_CSV_RESOURCE_URL},
    ]
    _mock_resource_manifest(mock_aioresponse, resources)

    with (
        patch("custom_components.powercalc.power_profile.loader.remote.MAX_PROFILE_RESOURCES", 1),
        pytest.raises(ProfileDownloadError, match="maximum of 1 resources"),
    ):
        await remote_loader.download_profile("test", "model", str(tmp_path / "profiles"), "test_download")


@pytest.mark.parametrize(
    "model_size,csv_size,resource_limit",
    [
        pytest.param(8, 8, 10, id="combined-size-exceeds-limit"),
        pytest.param(12, 1, 12, id="first-resource-fills-limit"),
    ],
)
async def test_download_rejects_oversized_profile(
    remote_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    tmp_path: Path,
    model_size: int,
    csv_size: int,
    resource_limit: int,
) -> None:
    resources = [
        {"path": "model.json", "url": LIBRARY_RESOURCE_URL},
        {"path": "data.csv.gz", "url": LIBRARY_CSV_RESOURCE_URL},
    ]
    _mock_resource_manifest(mock_aioresponse, resources)
    mock_aioresponse.get(LIBRARY_RESOURCE_URL, status=200, body=b"x" * model_size)
    mock_aioresponse.get(LIBRARY_CSV_RESOURCE_URL, status=200, body=b"x" * csv_size)
    storage_path = tmp_path / "profiles"

    with (
        patch("custom_components.powercalc.power_profile.loader.remote.MAX_PROFILE_DOWNLOAD_SIZE", 12),
        patch("custom_components.powercalc.power_profile.loader.remote.MAX_RESOURCE_SIZE", resource_limit),
        pytest.raises(ProfileDownloadError, match="Remote profile is larger than the maximum"),
    ):
        await remote_loader.download_profile("test", "model", str(storage_path), "test_download")

    assert not (storage_path / "model.json").exists()
    assert not (storage_path / "data.csv.gz").exists()


async def _async_chunks(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def _streamed_response(chunks: list[bytes], content_length: int | None) -> ClientResponse:
    """Build a minimal stand-in for a streamed aiohttp response."""
    response = SimpleNamespace(
        content_length=content_length,
        content=SimpleNamespace(iter_chunked=lambda _size: _async_chunks(chunks)),
    )
    return cast(ClientResponse, response)


async def test_read_capped_returns_a_body_within_the_limit() -> None:
    assert await _read_capped(_streamed_response([b"abc", b"def"], 6), 16, "resource") == b"abcdef"


@pytest.mark.parametrize(
    "chunks, content_length",
    [
        ([b"x" * 32], 32),  # the server declares an oversized body up front
        ([b"x" * 32], None),  # the server declares no length and streams an oversized body
        ([b"x" * 8] * 4, 4),  # the server understates the body it then streams
    ],
)
async def test_read_capped_rejects_an_oversized_body(chunks: list[bytes], content_length: int | None) -> None:
    response = _streamed_response(chunks, content_length)
    with pytest.raises(ProfileDownloadError, match="larger than the maximum"):
        await _read_capped(response, 16, "resource")


@pytest.mark.parametrize(
    "contents",
    [
        {},
        {"manufacturers": ["invalid"]},
        {"manufacturers": [{"dir_name": "test", "models": {}}]},
        {"manufacturers": [{"dir_name": "test", "models": ["invalid"]}]},
    ],
)
def test_validate_library_contents_rejects_invalid_structure(contents: object) -> None:
    with pytest.raises(ProfileDownloadError, match="invalid"):
        _validate_library_contents(contents)


async def test_get_manufacturer_listing(initialized_loader: RemoteLoader) -> None:
    manufacturers = await initialized_loader.get_manufacturer_listing({DeviceType.LIGHT})
    assert ("signify", "Signify") in manufacturers
    assert len(manufacturers) > 40
    assert ("signify", "Signify") in await initialized_loader.get_manufacturer_listing(None, DiscoveryBy.DEVICE)


async def test_get_discovery_low_priority_domains(remote_loader: RemoteLoader) -> None:
    remote_loader.library_contents[LIBRARY_DISCOVERY_LOW_PRIORITY_DOMAINS] = ["low_priority", "other"]

    assert remote_loader.get_discovery_low_priority_domains() == {"low_priority", "other"}


async def test_get_model_listing(initialized_loader: RemoteLoader) -> None:
    models = await initialized_loader.get_model_listing("signify", {DeviceType.LIGHT})
    assert ("LCT010", "Hue White and Color Ambiance A19 E26 (Gen 3)") in models
    assert len(models) > 40
    device_models = await initialized_loader.get_model_listing("signify", None, DiscoveryBy.DEVICE)
    assert ("BSB002", "Hue Bridge V2") in device_models
    assert ("LCT010", "Hue White and Color Ambiance A19 E26 (Gen 3)") not in device_models


async def test_get_model_listing_manual_profile(initialized_loader: RemoteLoader) -> None:
    """Manual profiles are listed only when explicitly requested."""
    manual_models = await initialized_loader.get_model_listing("netgear", None, DiscoveryBy.MANUAL)
    entity_models = await initialized_loader.get_model_listing("netgear", None, DiscoveryBy.ENTITY)

    # Matched on the model id alone: the display name beside it is profile metadata, and gets
    # rewritten whenever a manufacturer's profiles are normalized.
    assert "GS110MX" in {model_id for model_id, _name in manual_models}
    assert "GS110MX" not in {model_id for model_id, _name in entity_models}


async def test_get_model_metadata_rejects_invalid_device_type(remote_loader: RemoteLoader) -> None:
    remote_loader.model_infos["test/invalid"] = cast(
        "LibraryModel",
        {"id": "invalid", "hash": "hash", "device_type": "invalid"},
    )

    assert await remote_loader.get_model_metadata("test", "invalid") is None


async def test_get_model_metadata_rejects_invalid_discovery_by(remote_loader: RemoteLoader) -> None:
    remote_loader.model_infos["test/invalid"] = cast(
        "LibraryModel",
        {"id": "invalid", "hash": "hash", "device_type": "light", "discovery_by": "invalid"},
    )

    assert await remote_loader.get_model_metadata("test", "invalid") is None


async def test_listings_skip_models_with_unknown_values(hass: HomeAssistant, mock_aioresponse: aioresponses) -> None:
    """Models using a device type or discovery mode introduced in a newer Powercalc version must be ignored.

    They may never break the listings for the installed version.
    """
    mock_aioresponse.get(
        ENDPOINT_LIBRARY,
        status=200,
        payload={
            "manufacturers": [
                {
                    "name": "future",
                    "full_name": "Future",
                    "dir_name": "future",
                    "models": [
                        {"id": "unknown_device_type", "device_type": "spaceship", "hash": "dummy"},
                        {
                            "id": "unknown_discovery_by",
                            "device_type": "light",
                            "discovery_by": "galaxy",
                            "hash": "dummy",
                        },
                    ],
                },
                {
                    "name": "known",
                    "full_name": "Known",
                    "dir_name": "known",
                    "models": [{"id": "some_light", "device_type": "light", "hash": "dummy"}],
                },
            ],
        },
    )

    loader = RemoteLoader(hass)
    await loader.initialize()

    for device_types in (None, {DeviceType.LIGHT}):
        manufacturers = await loader.get_manufacturer_listing(device_types, DiscoveryBy.ENTITY)
        assert ("known", "Known") in manufacturers
        assert ("future", "Future") not in manufacturers

    assert await loader.get_model_listing("future", None) == set()
    assert await loader.get_model_metadata("future", "unknown_discovery_by") is None


async def test_manufacturer_listing_skips_models_requiring_newer_version(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
) -> None:
    mock_aioresponse.get(
        ENDPOINT_LIBRARY,
        status=200,
        payload={
            "manufacturers": [
                {
                    "name": "test_manu",
                    "full_name": "Test manufacturer",
                    "dir_name": "test_manu",
                    "models": [
                        {"id": "future_profile", "device_type": "light", "hash": "dummy", "min_version": "v99.0.0"},
                    ],
                },
            ],
        },
    )

    loader = RemoteLoader(hass)
    await loader.initialize()

    assert await loader.get_manufacturer_listing(None) == set()


async def test_find_model_migration(hass: HomeAssistant, mock_aioresponse: aioresponses) -> None:
    mock_aioresponse.get(
        ENDPOINT_LIBRARY,
        status=200,
        payload={
            "manufacturers": [
                {
                    "name": "eglo",
                    "dir_name": "eglo",
                    "aliases": ["EGLO Leuchten"],
                    "models": [
                        {
                            "id": "900053",
                            "device_type": "light",
                            "legacy_ids": ["33955"],
                            "updated_at": "2026-03-25T15:08:09Z",
                            "hash": "dummy",
                        },
                    ],
                },
            ],
        },
    )

    library = await ProfileLibrary.factory(hass)

    assert await library.find_model_migration(ModelInfo("eglo", "33955")) == ModelInfo("eglo", "900053", None)
    assert await library.find_model_migration(ModelInfo("EGLO Leuchten".lower(), "33955")) == ModelInfo(
        "eglo",
        "900053",
        None,
    )


async def test_load_model_raises_library_exception_on_non_existing_model(initialized_loader: RemoteLoader) -> None:
    with pytest.raises(LibraryLoadingError):
        await initialized_loader.load_model("signify", "NON_EXISTING_MODEL")


@pytest.mark.parametrize(
    "response,expected_state",
    [
        ({"exception": TimeoutError()}, ConfigEntryState.SETUP_RETRY),
        ({"status": 503}, ConfigEntryState.SETUP_RETRY),
        ({"status": 404}, ConfigEntryState.SETUP_ERROR),
    ],
)
async def test_config_entry_profile_download_failure(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
    initialized_loader: RemoteLoader,
    response: dict,
    expected_state: ConfigEntryState,
) -> None:
    """Only temporary failures without a usable local copy should trigger a retry."""
    mock_aioresponse.get(re.compile(rf"{ENDPOINT_DOWNLOAD}/signify/LCA001.*"), repeat=True, **response)
    entry = await create_mock_config_entry(
        hass,
        {CONF_ENTITY_ID: "light.desk", CONF_MANUFACTURER: "signify", CONF_MODEL: "LCA001"},
        setup=False,
    )
    with patch.object(ProfileLibrary, "factory", return_value=ProfileLibrary(hass, initialized_loader)):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is expected_state
    if expected_state is ConfigEntryState.SETUP_RETRY:
        assert entry.error_reason_translation_key == "profile_unavailable"


async def test_download_profile_exception_unexpected_status_code(
    mock_aioresponse: aioresponses,
    remote_loader: RemoteLoader,
    tmp_path: Path,
) -> None:
    mock_aioresponse.get(
        f"{ENDPOINT_DOWNLOAD}/signify/LCA001?hash=test_download",
        status=500,
        repeat=True,
    )

    profile_dir = str(tmp_path / "download")
    with pytest.raises(ProfileDownloadError):
        await remote_loader.download_profile("signify", "LCA001", profile_dir, "test_download")


async def test_exception_is_raised_on_connection_error(
    mock_aioresponse: aioresponses,
    remote_loader: RemoteLoader,
    tmp_path: Path,
) -> None:
    mock_aioresponse.get(f"{ENDPOINT_DOWNLOAD}/signify/LCA001?hash=test_download", exception=ClientError("test"))

    profile_dir = str(tmp_path / "download")
    with pytest.raises(ProfileDownloadError):
        await remote_loader.download_profile("signify", "LCA001", profile_dir, "test_download")


async def test_exception_is_raised_on_github_resource_unavailable(
    mock_aioresponse: aioresponses,
    initialized_loader: RemoteLoader,
) -> None:
    manufacturer = "signify"
    model = "LCA001"
    remote_file = {
        "path": "color_temp.csv.gz",
        "url": "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/profile_library/signify/LCA001/color_temp.csv.gz",
    }

    mock_aioresponse.get(
        f"{ENDPOINT_DOWNLOAD}/{manufacturer}/{model}?hash=6288837291e73d208e2d408b6b66c8f0",
        status=200,
        payload=[remote_file],
        repeat=True,
    )

    mock_aioresponse.get(
        remote_file["url"],
        status=500,
        repeat=True,
    )

    with pytest.raises(ProfileDownloadError):
        await initialized_loader.load_model(manufacturer, model)


async def test_eventual_success_after_download_retry(
    mock_aioresponse: aioresponses,
    remote_loader: RemoteLoader,
) -> None:
    manufacturer = "signify"
    model = "LCA001"
    storage_path = remote_loader.get_storage_path(manufacturer, model)

    remote_file = {
        "path": "color_temp.csv.gz",
        "url": "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/profile_library/signify/LCA001/color_temp.csv.gz",
    }

    mock_aioresponse.get(
        f"{ENDPOINT_DOWNLOAD}/{manufacturer}/{model}?hash=test_download",
        status=200,
        payload=[remote_file],
        repeat=True,
    )

    mock_aioresponse.get(remote_file["url"], status=500)
    mock_aioresponse.get(remote_file["url"], status=200)

    callback = partial(remote_loader.download_profile, manufacturer, model, storage_path, "test_download")
    await remote_loader.download_with_retry(callback)

    assert await remote_loader.hass.async_add_executor_job(os.path.exists, storage_path)


@pytest.mark.parametrize(
    "profile_hash,local_hash,exists_locally,expected_download",
    [
        ("018de85593a1b22b906f863677bb4891", None, True, True),
        ("018de85593a1b22b906f863677bb4891", "b3e12b2e89ca7db698abeb39e2d7d2d3", True, True),
        ("018de85593a1b22b906f863677bb4891", "018de85593a1b22b906f863677bb4891", True, False),
        ("018de85593a1b22b906f863677bb4891", "018de85593a1b22b906f863677bb4891", False, True),
    ],
)
@pytest.mark.usefixtures("mock_download_profile_endpoints")
async def test_profile_redownloaded_when_newer_version_available(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
    profile_hash: str | None,
    local_hash: str | None,
    exists_locally: bool,
    expected_download: bool,
) -> None:
    def _count_download_requests() -> int:
        for req, calls in mock_aioresponse.requests.items():
            if str(req[1]).startswith(ENDPOINT_DOWNLOAD):
                return len(calls)
        return 0

    def _mock_library_json() -> None:
        mock_aioresponse.get(
            ENDPOINT_LIBRARY,
            status=200,
            payload={
                "manufacturers": [
                    {
                        "name": "signify",
                        "dir_name": "signify",
                        "models": [
                            {
                                "id": "LCA001",
                                "device_type": "light",
                                "hash": profile_hash,
                            },
                        ],
                    },
                ],
            },
            repeat=True,
        )

    _mock_library_json()

    loader = RemoteLoader(hass)

    # When scenario exists_locally=True, we download the profile first, to fake the local existence
    local_storage_path = loader.get_storage_path("signify", "LCA001")

    if local_hash:
        loader._write_profile_hashes({"signify/LCA001": local_hash})  # noqa: SLF001

    await loader.initialize()

    if exists_locally:
        await loader.download_profile("signify", "LCA001", local_storage_path, profile_hash)

    await loader.load_model("signify", "LCA001")

    actual_call_count = _count_download_requests()
    if exists_locally:
        actual_call_count -= 1

    expected_call_count = 1 if expected_download else 0
    assert actual_call_count == expected_call_count


@pytest.mark.parametrize(
    "response_kwargs",
    [
        pytest.param({"status": 404}, id="not found"),
        # See: https://github.com/bramstroker/homeassistant-powercalc/issues/2277
        pytest.param({"status": 200, "exception": ClientError("test")}, id="connection error"),
        pytest.param({"status": 200, "exception": TimeoutError("test")}, id="timeout"),
    ],
)
async def test_fallback_to_local_library(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
    caplog: pytest.LogCaptureFixture,
    response_kwargs: dict,
) -> None:
    """
    Test that the local library is used when the remote library is not available.
    When unavailable, it should retry 3 times before falling back to the local library.
    """
    shutil.copy(get_library_json_path(), hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json"))

    caplog.set_level(logging.WARNING)
    mock_aioresponse.get(ENDPOINT_LIBRARY, repeat=True, **response_kwargs)

    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    await loader.initialize()

    assert "signify" in loader.model_lookup
    assert "Could not update the power profile library" in caplog.text


async def test_update_action_reports_failure_with_cached_library(
    hass: HomeAssistant, mock_aioresponse: aioresponses, caplog: pytest.LogCaptureFixture
) -> None:
    shutil.copy(get_library_json_path(), hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json"))
    await run_powercalc_setup(hass)
    library = await ProfileLibrary.factory(hass)
    caplog.clear()
    for _ in range(6):
        mock_aioresponse.get(ENDPOINT_LIBRARY, status=503)
    with patch.object(RemoteLoader, "retry_timeout", 0):
        for _ in range(2):
            with pytest.raises(HomeAssistantError) as err:
                await hass.services.async_call(DOMAIN, SERVICE_UPDATE_LIBRARY, blocking=True)
            assert err.value.translation_key == "library_update_failed"
            assert isinstance(err.value.__cause__, ProfileDownloadError)
    assert caplog.text.count("Could not update the power profile library") == 1
    assert "Failed to download, retrying" not in caplog.text
    assert await library.find_manufacturers("signify")
    mock_aioresponse.get(ENDPOINT_LIBRARY, payload={"manufacturers": []})
    await hass.services.async_call(DOMAIN, SERVICE_UPDATE_LIBRARY, blocking=True)
    assert "Power profile library downloads have resumed" in caplog.text


async def test_fallback_to_local_library_fails(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After 3 retries with no prior library.json in .storage, it should raise ProfileDownloadError."""

    caplog.set_level(logging.WARNING)
    mock_aioresponse.get(
        ENDPOINT_LIBRARY,
        status=404,
        repeat=True,
    )

    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    with pytest.raises(ProfileDownloadError):
        await loader.initialize()


async def test_prefer_cached_skips_download(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
) -> None:
    """With a library.json in local storage, initialize must not touch the download API."""
    shutil.copy(get_library_json_path(), hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json"))

    # Any request to the library endpoint fails the test, nothing may be downloaded.
    mock_aioresponse.get(ENDPOINT_LIBRARY, repeat=True, exception=AssertionError("library.json was downloaded"))

    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    await loader.initialize(prefer_cached=True)

    assert "signify" in loader.model_lookup


async def test_prefer_cached_downloads_when_no_local_copy(
    hass: HomeAssistant,
    mock_library_json_response: None,
) -> None:
    """On a fresh install there is nothing cached yet, so it must still download."""
    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    await loader.initialize(prefer_cached=True)

    assert "signify" in loader.model_lookup


async def test_prefer_cached_redownloads_when_local_copy_is_corrupt(
    hass: HomeAssistant,
    mock_library_json_response: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A truncated library.json must not brick setup, it has to be discarded and downloaded again."""
    local_path = hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json")
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    with open(local_path, "w") as f:
        f.write('{"manufacturers": [')

    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    await loader.initialize(prefer_cached=True)

    assert "signify" in loader.model_lookup
    assert "Local library.json is unusable" in caplog.text
    with open(local_path) as f:
        assert json.load(f)


def test_oversized_local_library_is_discarded(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    local_path = Path(hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json"))
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(b"x" * 32)
    loader = RemoteLoader(hass)

    with patch("custom_components.powercalc.power_profile.loader.remote.MAX_LIBRARY_SIZE", 16):
        assert loader._read_local_library_json() is None  # noqa: SLF001

    assert "Local library is larger than the maximum" in caplog.text


async def test_library_json_falls_back_when_download_fails_and_local_copy_is_corrupt(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
) -> None:
    """With no usable local copy and no connection there is nothing to load, so setup must fail loudly."""
    local_path = hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json")
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    with open(local_path, "w") as f:
        f.write("not json at all")

    mock_aioresponse.get(ENDPOINT_LIBRARY, repeat=True, exception=ClientError("no connection"))

    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    with pytest.raises(ProfileDownloadError):
        await loader.initialize()


async def test_library_json_is_written_atomically(
    hass: HomeAssistant,
    mock_library_json_response: None,
) -> None:
    """The downloaded library.json must land via a rename, never by truncating the existing copy."""
    local_path = hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json")
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    with open(local_path, "w") as f:
        f.write('{"manufacturers": []}')

    loader = RemoteLoader(hass)
    loader.retry_timeout = 0

    real_replace = os.replace
    renamed: list[str] = []

    def _record_replace(source: object, target: object) -> None:
        renamed.append(str(target))
        real_replace(cast(str, source), cast(str, target))

    with patch(
        "custom_components.powercalc.power_profile.loader.remote.os.replace",
        side_effect=_record_replace,
    ):
        await loader.initialize()

    assert local_path in renamed
    assert "signify" in loader.model_lookup


async def test_download_rejects_oversized_library(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
) -> None:
    mock_aioresponse.get(ENDPOINT_LIBRARY, status=200, body=b"x" * 64)
    loader = RemoteLoader(hass)

    with (
        patch("custom_components.powercalc.power_profile.loader.remote.MAX_LIBRARY_SIZE", 16),
        pytest.raises(ProfileDownloadError, match="Remote library is larger than the maximum"),
    ):
        await loader._download_remote_library_json()  # noqa: SLF001


@pytest.mark.parametrize(
    "manufacturer, model",
    [
        ("../outside", "model"),
        ("test", "../outside"),
    ],
)
async def test_download_rejects_unsafe_library_paths_before_caching(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
    manufacturer: str,
    model: str,
) -> None:
    local_path = Path(hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json"))
    local_path.parent.mkdir(parents=True, exist_ok=True)
    original_contents = b'{"manufacturers": []}'
    await hass.async_add_executor_job(local_path.write_bytes, original_contents)
    mock_aioresponse.get(
        ENDPOINT_LIBRARY,
        status=200,
        payload={
            "manufacturers": [
                {
                    "name": "Test",
                    "dir_name": manufacturer,
                    "models": [{"id": model, "hash": "dummy"}],
                },
            ],
        },
    )
    loader = RemoteLoader(hass)

    with pytest.raises(ProfileDownloadError, match="invalid"):
        await loader._download_remote_library_json()  # noqa: SLF001

    assert await hass.async_add_executor_job(local_path.read_bytes) == original_contents


async def test_corrupt_profile_hashes_are_discarded(
    hass: HomeAssistant,
    mock_library_json_response: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A truncated .profile_hashes must not fail setup, it only costs one extra download round."""
    hash_file = hass.config.path(STORAGE_DIR, "powercalc_profiles", ".profile_hashes")
    os.makedirs(os.path.dirname(hash_file), exist_ok=True)
    with open(hash_file, "w") as f:
        f.write('{"signify/LCA001": ')

    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    await loader.initialize()

    assert loader.profile_hashes == {}
    assert "Profile hashes file is unusable" in caplog.text


async def test_profile_hashes_are_written_atomically(hass: HomeAssistant) -> None:
    """The hashes file must land via a rename, so a crash cannot leave it half written."""
    hash_file = hass.config.path(STORAGE_DIR, "powercalc_profiles", ".profile_hashes")
    os.makedirs(os.path.dirname(hash_file), exist_ok=True)
    with open(hash_file, "w") as f:
        f.write('{"signify/LCA001": "old"}')

    loader = RemoteLoader(hass)
    real_replace = os.replace
    renamed: list[str] = []

    def _record_replace(source: object, target: object) -> None:
        renamed.append(str(target))
        real_replace(cast(str, source), cast(str, target))

    with patch(
        "custom_components.powercalc.power_profile.loader.remote.os.replace",
        side_effect=_record_replace,
    ):
        await hass.async_add_executor_job(loader._write_profile_hashes, {"signify/LCA001": "new"})  # noqa: SLF001

    assert renamed == [hash_file]
    with open(hash_file) as f:
        assert json.load(f) == {"signify/LCA001": "new"}


async def test_library_update_refreshes_from_remote(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
) -> None:
    """The periodic update must re-download, even though a local copy exists."""
    shutil.copy(get_library_json_path(), hass.config.path(STORAGE_DIR, "powercalc_profiles", "library.json"))

    mock_aioresponse.get(
        ENDPOINT_LIBRARY,
        status=200,
        payload={
            "manufacturers": [
                {
                    "name": "acme",
                    "dir_name": "acme",
                    "models": [{"id": "widget", "device_type": "light", "hash": "dummy"}],
                },
            ],
        },
    )

    loader = RemoteLoader(hass)
    loader.retry_timeout = 0
    await loader.initialize()

    assert "acme" in loader.model_lookup
    assert "signify" not in loader.model_lookup


async def test_profile_download_outcomes_after_retries(
    hass: HomeAssistant,
    initialized_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
) -> None:
    """Count a profile once, even when retries or a cached copy are involved."""
    hass.data[DOMAIN] = {DOMAIN_CONFIG: {CONF_ENABLE_ANALYTICS: True}, DATA_ANALYTICS: {}}
    url = re.compile(rf"{ENDPOINT_DOWNLOAD}/signify/LCA001.*")
    mock_aioresponse.get(url, status=503, repeat=True)
    with pytest.raises(ProfileDownloadError):
        await initialized_loader.load_model("signify", "LCA001")

    mock_aioresponse.clear()
    mock_aioresponse.get(url, status=503)
    mock_aioresponse.get(url, payload=[{"path": "model.json", "url": LIBRARY_RESOURCE_URL}])
    resource = Path(get_test_profile_dir("signify_LCA001")) / "model.json"
    mock_aioresponse.get(LIBRARY_RESOURCE_URL, body=resource.read_bytes())
    assert await initialized_loader.load_model("signify", "LCA001")

    mock_aioresponse.get(url, status=503, repeat=True)
    assert await initialized_loader.load_model("signify", "LCA001", force_update=True)
    payload = await Analytics(hass)._prepare_payload()  # noqa: SLF001
    assert payload["counts"]["by_profile_download"] == {"failed": 1, "success": 1, "fallback": 1}


async def test_fallback_to_local_profile(
    mock_aioresponse: aioresponses,
    initialized_loader: RemoteLoader,
) -> None:
    manufacturer = "signify"
    model = "LCA001"
    local_storage_path = initialized_loader.get_storage_path(manufacturer, model)
    shutil.copytree(get_library_path(f"{manufacturer}/{model}"), local_storage_path)

    mock_aioresponse.get(
        f"{ENDPOINT_DOWNLOAD}/{manufacturer}/{model}",
        status=500,
        repeat=True,
    )

    assert await initialized_loader.load_model(manufacturer, model, force_update=True)


async def test_fallback_to_local_profile_on_timeout(
    hass: HomeAssistant,
    mock_aioresponse: aioresponses,
    initialized_loader: RemoteLoader,
) -> None:
    manufacturer = "signify"
    model = "LCA001"
    local_storage_path = initialized_loader.get_storage_path(manufacturer, model)
    shutil.copytree(get_library_path(f"{manufacturer}/{model}"), local_storage_path)

    mock_aioresponse.get(
        f"{ENDPOINT_DOWNLOAD}/{manufacturer}/{model}",
        status=200,
        repeat=True,
        exception=TimeoutError("test"),
    )

    assert await initialized_loader.load_model(manufacturer, model, force_update=True)


@pytest.mark.usefixtures("mock_download_profile_endpoints")
async def test_profile_redownloaded_when_model_json_missing(
    hass: HomeAssistant,
    initialized_loader: RemoteLoader,
) -> None:
    """Test profile is redownloaded when model.json is missing."""
    local_storage_path = initialized_loader.get_storage_path("signify", "LCA001")
    os.makedirs(local_storage_path)

    (__, storage_path) = await initialized_loader.load_model("signify", "LCA001")
    assert Path(storage_path) == Path(local_storage_path) / ".powercalc" / "current"


async def test_concurrent_model_loads_only_download_profile_once(initialized_loader: RemoteLoader) -> None:
    """Concurrent entities using the same profile must not write the cached files concurrently."""
    manufacturer = "signify"
    model = "LCA001"
    download_started = asyncio.Event()
    release_download = asyncio.Event()

    async def _download_profile(
        requested_manufacturer: str,
        requested_model: str,
        storage_path: str,
        model_hash: str,
    ) -> None:
        download_started.set()
        assert (requested_manufacturer, requested_model, model_hash) == (
            manufacturer,
            model,
            initialized_loader.model_infos[f"{manufacturer}/{model}"]["hash"],
        )
        await release_download.wait()
        shutil.copytree(get_test_profile_dir("signify_LCA001"), storage_path, dirs_exist_ok=True)

    with patch.object(initialized_loader, "download_profile", side_effect=_download_profile) as mock_download:
        first_load = asyncio.create_task(initialized_loader.load_model(manufacturer, model))
        await download_started.wait()
        second_load = asyncio.create_task(initialized_loader.load_model(manufacturer, model))
        await asyncio.sleep(0)

        assert mock_download.await_count == 1
        release_download.set()
        first_result, second_result = await asyncio.gather(first_load, second_load)

    assert mock_download.await_count == 1
    assert first_result == second_result


async def test_profile_redownloaded_when_model_json_corrupt(
    initialized_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Corrupt the model.json file and check if it is redownloaded."""
    local_storage_path = initialized_loader.get_storage_path("apple", "A2374")
    os.makedirs(local_storage_path)

    remote_files = [
        {
            "path": "model.json",
            "url": "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/profile_library/apple/A2374/model.json",
        },
    ]

    mock_aioresponse.get(
        re.compile(rf"{ENDPOINT_DOWNLOAD}/apple/A2374.*"),
        status=200,
        payload=remote_files,
        repeat=True,
    )

    mock_aioresponse.get(
        remote_files[0]["url"],
        status=200,
        body="invalid json",
    )
    with open(get_library_path("apple/A2374/model.json"), "rb") as f:
        mock_aioresponse.get(
            remote_files[0]["url"],
            status=200,
            body=f.read(),
        )

    await initialized_loader.load_model("apple", "A2374")

    recovery_records = [record for record in caplog.records if "Failed to download, retrying" in record.message]
    assert len(recovery_records) == 1
    assert recovery_records[0].levelno == logging.WARNING
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_profile_redownloaded_when_model_json_corrupt_retry_limit(
    initialized_loader: RemoteLoader,
    mock_aioresponse: aioresponses,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    When model.json is corrupt, retry 3 times before giving up.
    After 3 attempts it should raise a ProfileDownloadError without installing corrupt files.
    """
    local_storage_path = initialized_loader.get_storage_path("apple", "A2374")
    os.makedirs(local_storage_path)

    remote_files = [
        {
            "path": "model.json",
            "url": "https://raw.githubusercontent.com/bramstroker/homeassistant-powercalc/master/profile_library/apple/A2374/model.json",
        },
    ]

    mock_aioresponse.get(
        re.compile(rf"{ENDPOINT_DOWNLOAD}/apple/A2374.*"),
        status=200,
        payload=remote_files,
        repeat=True,
    )

    mock_aioresponse.get(
        remote_files[0]["url"],
        status=200,
        body="invalid json",
        repeat=True,
    )

    with pytest.raises(ProfileDownloadError):
        await initialized_loader.load_model("apple", "A2374")

    recovery_records = [record for record in caplog.records if "Failed to download, retrying" in record.message]
    assert len(recovery_records) == 2
    assert all(record.levelno == logging.WARNING for record in recovery_records)
    assert not await initialized_loader.hass.async_add_executor_job(
        Path(local_storage_path, ".powercalc", "current").exists,
    )


@pytest.mark.parametrize(
    "manufacturer,phrases,expected_models,library_dir",
    [
        ("apple", {"HomePod (gen 2)"}, ["A2825"], None),
        ("athom", {"athom.rgbww-light"}, ["LB01-7W-E27"], None),
        ("free", {"Freebox v8 (r1) (fbxgw8-r1)"}, ["Freebox v8 (r1)"], None),
        ("google", {"Google Home Mini"}, ["H0A"], None),
        ("google", {"Google Nest Mini"}, ["H2C"], None),
        (
            "ikea",
            {"TRADFRI LED driver, 30 w (ICPSHC24-30EU-IL-1/ICPSHC24-10EU-IL-2"},
            ["ICPSHC24-30EU-IL-1"],
            None,
        ),
        ("lidl", {"TS0502A"}, ["HG06492A"], None),
        ("lidl", {"TS0505B"}, ["HG08383A"], None),
        ("mammotion", {"YUKA mini 600 (YUKA mini 600)"}, ["YUKA mini 600"], None),
        ("mueller-licht", {"404094 (16W)"}, ["404094"], None),
        ("signify", {"LST003"}, ["LST004"], None),
        ("signify", {"9290018187B"}, ["LST004"], None),
        ("signify", {"929003099201"}, ["LTC013"], None),
        ("signify", {"929003099301"}, ["LTC016"], None),
        ("signify", {"9290031346"}, ["LCD006"], None),
        ("apple", {"Non existing model"}, [], None),
        ("signify", {"LCA001", "LCT010"}, ["LCA001", "LCT010"], None),
        ("signify", {"lca001"}, ["LCA001"], None),
        ("test_manu", {"CCT Light"}, ["model1", "model2"], "multi_profile"),
        ("eq-3", {"HMIP-PSM"}, ["HmIP-PSM"], None),
        ("shelly", {"Shelly 1PM mini gen3"}, ["S3SW-001P8EU"], None),
    ],
)
@pytest.mark.skip_remote_loader_mocking
async def test_find_model(
    hass: HomeAssistant,
    compatible_powercalc_version: None,
    manufacturer: str,
    phrases: set[str],
    expected_models: list[str],
    library_dir: str,
) -> None:
    with patch(
        "custom_components.powercalc.power_profile.loader.remote.RemoteLoader.load_library_json",
    ) as mock_load_lib:

        def load_library_json(*_args: object, **_kwargs: object) -> dict:
            library_path = (
                get_test_config_dir(f"library_mock/{library_dir}/library.json")
                if library_dir
                else get_library_json_path()
            )
            with open(library_path) as f:
                return json.load(f)

        mock_load_lib.side_effect = load_library_json

        loader = RemoteLoader(hass)
        loader.retry_timeout = 0
        await loader.initialize()
        actual_models = await loader.find_model(manufacturer, phrases)
        assert sorted(actual_models) == expected_models


async def test_initialize_clears_cached_library_lookups(hass: HomeAssistant) -> None:
    first_library = {
        "manufacturers": [
            {
                "name": "Test",
                "dir_name": "test",
                "models": [
                    {
                        "id": "old_model",
                        "name": "Old Model",
                        "device_type": "light",
                    },
                ],
            },
        ],
    }
    second_library = {
        "manufacturers": [
            {
                "name": "Test",
                "dir_name": "test",
                "models": [
                    {
                        "id": "new_model",
                        "name": "New Model",
                        "device_type": "light",
                    },
                ],
            },
        ],
    }

    with patch(
        "custom_components.powercalc.power_profile.loader.remote.RemoteLoader.load_library_json",
        new_callable=AsyncMock,
        side_effect=[first_library, second_library],
    ):
        loader = RemoteLoader(hass)
        cached_model = loader.get_storage_path("test", "old_model")
        await hass.async_add_executor_job(shutil.copytree, get_test_profile_dir("fixed"), cached_model)

        await loader.initialize()
        assert "test/old_model" in loader.installed_profiles
        assert await loader.find_model("test", {"old_model"}) == ["old_model"]
        assert await loader.get_model_listing("test", {DeviceType.LIGHT}) == {("old_model", "Old Model")}

        await loader.initialize()
        assert "test/old_model" not in loader.installed_profiles
        assert await loader.find_model("test", {"old_model"}) == []
        assert await loader.find_model("test", {"new_model"}) == ["new_model"]
        assert await loader.get_model_listing("test", {DeviceType.LIGHT}) == {("new_model", "New Model")}


async def test_multiple_manufacturer_aliases(hass: HomeAssistant, mock_aioresponse: aioresponses) -> None:
    mock_aioresponse.get(
        ENDPOINT_LIBRARY,
        status=200,
        payload={
            "manufacturers": [
                {
                    "name": "manufacturer1",
                    "dir_name": "manufacturer1",
                    "aliases": ["my-alias"],
                    "models": [
                        {
                            "id": "model1",
                            "device_type": "light",
                            "updated_at": "2021-01-01T00:00:00",
                        },
                    ],
                },
                {
                    "name": "manufacturer2",
                    "dir_name": "manufacturer2",
                    "aliases": ["my-alias"],
                    "models": [
                        {
                            "id": "model1",
                            "device_type": "light",
                            "updated_at": "2021-01-01T00:00:00",
                        },
                    ],
                },
            ],
        },
    )

    library = await ProfileLibrary.factory(hass)

    manufacturers = await library.find_manufacturers("my-alias")
    assert manufacturers == {"manufacturer1", "manufacturer2"}
    manufacturers = await library.find_manufacturers("MY-ALIAS")
    assert manufacturers == {"manufacturer1", "manufacturer2"}

    model_listing = await library.get_model_listing("my-alias", {DeviceType.LIGHT})
    assert len(model_listing) == 2

    models = await library.find_models(ModelInfo("my-alias", "model1"))
    assert sorted(models) == [ModelInfo("manufacturer1", "model1"), ModelInfo("manufacturer2", "model1")]
    models = await library.find_models(ModelInfo("MY-ALIAS", "model1"))
    assert sorted(models) == [ModelInfo("manufacturer1", "model1"), ModelInfo("manufacturer2", "model1")]


@pytest.mark.parametrize(
    "version,expect_model",
    [
        ("1.50.0", True),
        ("0.40.0", False),
    ],
)
async def test_min_version(hass: HomeAssistant, version: str, expect_model: bool) -> None:
    with patch(
        "custom_components.powercalc.power_profile.loader.remote.RemoteLoader.load_library_json",
    ) as mock_load_lib:

        def load_library_json(*_args: object, **_kwargs: object) -> dict:
            with open(get_test_config_dir("library_mock/min_version/library.json")) as f:
                return json.load(f)

        mock_load_lib.side_effect = load_library_json

        with patch(
            "custom_components.powercalc.power_profile.loader.remote.async_get_integration",
            new=AsyncMock(return_value=Mock(version=AwesomeVersion(version))),
        ):
            loader = RemoteLoader(hass)
            await loader.initialize()

            models = await loader.get_model_listing("test_manu", None)
            if expect_model:
                assert ("min_version", "Test profile") in models
            else:
                assert ("min_version", "Test profile") not in models
