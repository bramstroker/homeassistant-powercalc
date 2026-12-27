from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def compatible_powercalc_version() -> None:
    """Expose profiles introduced in the current library version to config-flow tests."""
    with patch(
        "custom_components.powercalc.power_profile.loader.remote.async_get_integration",
        new=AsyncMock(return_value=SimpleNamespace(version="1.28.0")),
    ):
        yield
