"""
Tableau Analytics: T vs T+1 vintage analysis of the Cohortwise POS matrices,
served locally.

Public surface:

    from bounce import Config, load_matrices, build_payload

    cfg = Config()
    payload = build_payload(load_matrices(cfg), cfg)
"""
from .analysis import build_payload
from .config import Config
from .detect import Thresholds, scan, spread_series
from .tableau import (MeasureUnavailable, NoDataAvailable, TableauError,
                      discover_measures, fetch_extract, load_matrices,
                      matrices_from)

__version__ = "1.0.0"

__all__ = [
    "Config",
    "MeasureUnavailable",
    "NoDataAvailable",
    "TableauError",
    "Thresholds",
    "build_payload",
    "discover_measures",
    "fetch_extract",
    "load_matrices",
    "matrices_from",
    "scan",
    "spread_series",
    "__version__",
]
