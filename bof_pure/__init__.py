"""Pure SSRN-5851462 BOF (Breakout Failure) strategy package.

Implements the Visible Reversal Zone (VRZ) + Breakout Failure (BOF) model
strictly as specified in Suresh Duraisamy's paper (ssrn-5851462.pdf).
"""

from .engine import BOFPureEngine, compute_bof_metrics
from .models import (
    BOFPureConfig,
    BOFPureMetrics,
    BOFPureSignal,
    BOFPureTrade,
    Direction,
    EntryFillMode,
    ExitReason,
    RegimeFilter,
    SLAnchorMode,
    TrendState,
    VRZPivot,
    VRZZone,
    VRZZoneMode,
)
from .vrz import CausalVRZDetector

__all__ = [
    "BOFPureConfig",
    "BOFPureEngine",
    "BOFPureMetrics",
    "BOFPureSignal",
    "BOFPureTrade",
    "CausalVRZDetector",
    "Direction",
    "EntryFillMode",
    "ExitReason",
    "RegimeFilter",
    "SLAnchorMode",
    "TrendState",
    "VRZPivot",
    "VRZZone",
    "VRZZoneMode",
    "compute_bof_metrics",
]
