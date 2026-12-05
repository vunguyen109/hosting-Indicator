"""Execution Gateway package for OKX SWAP automated execution (Phase 1: OFF -> SHADOW)."""

from execution.manager import ExecutionManager
from execution.models import (
    DEFAULT_EXECUTION_ASSETS,
    EXECUTION_MODES,
    OKX_SWAP_SYMBOLS,
    SLOT_HOLDING_STATUSES,
    TIMEFRAME_SECONDS,
    ExecutionConfig,
    ExecutionDecision,
    ExecutionIntent,
    ExecutionMode,
    InstrumentSpec,
    IntentStatus,
    OrderPlan,
    SignalIntentRequest,
    TickerSnapshot,
    make_signal_key,
    timeframe_rank,
)
from execution.okx_specs import OKX_INSTRUMENTS_URL, OKX_TICKER_URL, OKXPublicClient
from execution.sizing import build_order_plan, floor_to_step, round_to_tick
from execution.store import ExecutionStore

__all__ = [
    "DEFAULT_EXECUTION_ASSETS",
    "EXECUTION_MODES",
    "ExecutionConfig",
    "ExecutionDecision",
    "ExecutionIntent",
    "ExecutionManager",
    "ExecutionMode",
    "ExecutionStore",
    "InstrumentSpec",
    "IntentStatus",
    "OKXPublicClient",
    "OKX_INSTRUMENTS_URL",
    "OKX_SWAP_SYMBOLS",
    "OKX_TICKER_URL",
    "OrderPlan",
    "SLOT_HOLDING_STATUSES",
    "SignalIntentRequest",
    "TIMEFRAME_SECONDS",
    "TickerSnapshot",
    "build_order_plan",
    "floor_to_step",
    "make_signal_key",
    "round_to_tick",
    "timeframe_rank",
]
