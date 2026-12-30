"""Adapter interfaces for market data (M), external data (O), and execution (E)."""

from gammatrade.adapters.base import ExecutionAdapter, ExternalAdapter, MarketAdapter
from gammatrade.adapters.external import (
    EXTERNAL_ADAPTERS,
    CSVExternalAdapter,
    OpenMeteoAdapter,
    available_external_adapters,
    create_external_adapter,
    find_external_adapter,
    load_events_csv,
)

__all__ = [
    "EXTERNAL_ADAPTERS",
    "CSVExternalAdapter",
    "ExecutionAdapter",
    "ExternalAdapter",
    "MarketAdapter",
    "OpenMeteoAdapter",
    "available_external_adapters",
    "create_external_adapter",
    "find_external_adapter",
    "load_events_csv",
]
