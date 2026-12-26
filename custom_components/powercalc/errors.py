"""Errors for the power component."""

from homeassistant.exceptions import HomeAssistantError


class PowercalcSetupError(HomeAssistantError):
    """Raised when an error occurred during powercalc sensor setup."""


class SensorConfigurationError(PowercalcSetupError):
    """Raised when sensor configuration is invalid."""


class SensorAlreadyConfiguredError(SensorConfigurationError):
    """Raised when a new sensor conflicts with an existing configuration."""

    def __init__(self, source_entity_id: str) -> None:
        super().__init__(
            f"{source_entity_id}: This entity has already configured a power sensor. "
            "When you want to configure it twice make sure to give it a unique_id",
        )


class StrategyConfigurationError(PowercalcSetupError):
    """Raised when strategy is not setup correctly."""

    def __init__(self, message: str, config_flow_trans_key: str | None = None) -> None:
        super().__init__(message)
        self._config_flow_trans_key = config_flow_trans_key

    def get_config_flow_translate_key(self) -> str | None:
        return self._config_flow_trans_key


class ModelNotSupportedError(StrategyConfigurationError):
    """Raised when model is not supported."""


class SubProfileNotFoundError(ModelNotSupportedError):
    """Raised when a profile has no sub profile with the requested name, nor one listing it in `legacy_ids`."""


class UnsupportedStrategyError(PowercalcSetupError):
    """Mode not supported."""


class LutFileNotFoundError(PowercalcSetupError):
    """Raised when LUT CSV file does not exist."""
