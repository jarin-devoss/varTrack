"""
app/api/options.py
───────────────────
How the API runs: how many processes serve its HTTP, and how many requests each answers at once.

Each setting is read from the first of these that names it:

  1. the environment   (VARTRACK_API_PROCESSES, VARTRACK_API_MAX_IN_FLIGHT)
  2. config.cue's api  (processes, max_in_flight; settings.API)
  3. the default

The size of a machine is the machine's to say, so the environment is over the file, as it is for the workers
(app/worker/options.py). A value that is not a whole number in range stops the start with a message that names where it
came from.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

DEFAULT_PROCESSES = 1
DEFAULT_MAX_IN_FLIGHT = 64

MIN_PROCESSES, MAX_PROCESSES = 1, 64            # the ranges config.cue's api block is checked against (bundle.proto)
MIN_IN_FLIGHT, MAX_IN_FLIGHT = 1, 10000

ENV_PROCESSES = "VARTRACK_API_PROCESSES"
ENV_MAX_IN_FLIGHT = "VARTRACK_API_MAX_IN_FLIGHT"


class ApiOptionError(ValueError):
    """An API setting is not usable. The message names the setting and where it was read."""


@dataclass(frozen=True)
class Setting:
    value: int
    source: str          # where it was read, as the operator would name it

    def __str__(self) -> str:
        return f"{self.value} ({self.source})"


@dataclass(frozen=True)
class ApiOptions:
    processes: Setting
    max_in_flight: Setting

    def describe(self) -> str:
        return f"api: processes={self.processes}, max_in_flight={self.max_in_flight}"


def _whole_number(raw: Any, where: str, low: int, high: int) -> int:
    if isinstance(raw, bool):
        raise ApiOptionError(f"{where} is {raw!r}, not a whole number from {low} to {high}")
    if isinstance(raw, int):
        number = raw
    else:
        text = str(raw).strip()
        if not text.isascii() or not text.isdigit():           # "4.5", "four", "-1" and "0x10" are not what was meant
            raise ApiOptionError(f"{where} is {text!r}, not a whole number from {low} to {high}")
        number = int(text)
    if not low <= number <= high:
        raise ApiOptionError(f"{where} is {number}, outside {low} to {high}")
    return number


def _first(candidates: list[tuple[Any, str]], low: int, high: int, default: int) -> Setting:
    for raw, where in candidates:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        return Setting(_whole_number(raw, where, low, high), where)
    return Setting(default, "default")


def resolve(env: Mapping[str, str] | None = None, bundle_api: Mapping[str, Any] | None = None) -> ApiOptions:
    """The API's settings from the environment and config.cue's api block (either spelling of a key is read)."""
    env = env or {}
    cue = bundle_api or {}
    return ApiOptions(
        processes=_first([(env.get(ENV_PROCESSES), ENV_PROCESSES), (cue.get("processes"), "config.cue api.processes")],
                         MIN_PROCESSES, MAX_PROCESSES, DEFAULT_PROCESSES),
        max_in_flight=_first(
            [(env.get(ENV_MAX_IN_FLIGHT), ENV_MAX_IN_FLIGHT),
             (cue.get("max_in_flight", cue.get("maxInFlight")), "config.cue api.max_in_flight")],
            MIN_IN_FLIGHT, MAX_IN_FLIGHT, DEFAULT_MAX_IN_FLIGHT),
    )
