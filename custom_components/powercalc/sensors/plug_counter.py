"""Calculate energy increments from a smart plug's cumulative readings."""

from dataclasses import dataclass
from decimal import Decimal

from custom_components.powercalc.const import ENERGY_COUNTER_RESET_THRESHOLD

SELF_USAGE_KEY = "self"


@dataclass(slots=True)
class PlugCounter:
    """Track the last trusted reading and any unconfirmed reset of a single meter."""

    key: str
    previous: Decimal | None = None
    pending_reset: Decimal | None = None

    @property
    def is_self_usage(self) -> bool:
        return self.key == SELF_USAGE_KEY

    def record(self, reading: Decimal, *, initial: bool = False) -> Decimal:
        """Return the increase since the last trusted reading, including confirmed resets."""
        previous = self.previous
        if previous is None:
            # Only include lifetime values when first creating the total.
            previous = Decimal(0) if initial else reading

        pending = self.pending_reset
        self.pending_reset = None
        if reading < previous:
            if self.is_self_usage:
                # The plug's own calibration takes effect immediately.
                self.previous = reading
                return Decimal(0)
            if reading >= previous * ENERGY_COUNTER_RESET_THRESHOLD:
                return Decimal(0)
            # Ignore a transient zero until the lower counter advances.
            if pending is None or reading <= pending:
                self.pending_reset = reading
                return Decimal(0)
            previous = Decimal(0)

        self.previous = reading
        return reading - previous
