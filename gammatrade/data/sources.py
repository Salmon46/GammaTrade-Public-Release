"""External data adapter shortcuts re-exported from `gammatrade.adapters`."""

from __future__ import annotations

from typing import ClassVar

from gammatrade.adapters.base import ExternalAdapter
from gammatrade.adapters.external import CSVExternalAdapter, OpenMeteoAdapter, load_events_csv


class DataSource(ExternalAdapter):
    """Shorthand base class for `gammatrade.adapters.ExternalAdapter`."""

    _is_base: ClassVar[bool] = True


class OpenMeteo(OpenMeteoAdapter):
    """Open-Meteo weather adapter using the ``open-meteo`` source name."""

    name = "open-meteo"


__all__ = ["CSVExternalAdapter", "DataSource", "OpenMeteo", "OpenMeteoAdapter", "load_events_csv"]
