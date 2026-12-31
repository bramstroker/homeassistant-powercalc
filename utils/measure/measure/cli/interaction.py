from measure.runner.interaction import ImmediateInteraction
from measure.start import MeasurementStart


class ConsoleInteraction(ImmediateInteraction):
    """Interactive terminal implementation of the execution boundary."""

    def __init__(self, start: MeasurementStart | None = None) -> None:
        self.start = start

    def confirm(self, message: str, *, action: str | None = None) -> None:
        if self.start and action == self.start.action and self.start.guidance:
            steps = "\n".join(f"{index}. {step}" for index, step in enumerate(self.start.guidance, start=1))
            message = f"{message}\n\n{self.start.guidance_title}:\n{steps}"
        input(f"{message}\nPress enter to continue...")

    def notify(self, message: str) -> None:
        print(message)

    def choose(self, message: str, *, default: bool) -> bool:
        suffix = "Y/n" if default else "y/N"
        answer = input(f"{message} [{suffix}] ").strip().casefold()
        if not answer:
            return default
        return answer in {"y", "yes"}
