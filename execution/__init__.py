"""Execution Gateway package for OKX SWAP automated execution (Phase 2: OFF -> SHADOW -> TESTNET)."""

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
    ExecutionOrder,
    InstrumentSpec,
    IntentStatus,
    OrderPlan,
    SignalIntentRequest,
    TickerSnapshot,
    make_client_order_id,
    make_signal_key,
    timeframe_rank,
)
from execution.okx_private import (
    OKXApiResponse,
    OKXCredentials,
    OKXPrivateClient,
    format_okx_timestamp,
    sign_okx_request,
)
from execution.okx_specs import OKX_INSTRUMENTS_URL, OKX_TICKER_URL, OKXPublicClient
from execution.sizing import build_order_plan, build_tp_ladder_for_position, compute_dca_order_qty, floor_to_step, round_to_tick
from execution.store import ExecutionStore

__all__ = [
    "DEFAULT_EXECUTION_ASSETS",
    "EXECUTION_MODES",
    "ExecutionConfig",
    "ExecutionDecision",
    "ExecutionIntent",
    "ExecutionManager",
    "ExecutionMode",
    "ExecutionOrder",
    "ExecutionStore",
    "InstrumentSpec",
    "IntentStatus",
    "OKXApiResponse",
    "OKXCredentials",
    "OKXPrivateClient",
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
    "build_tp_ladder_for_position",
    "compute_dca_order_qty",
    "floor_to_step",
    "format_okx_timestamp",
    "make_client_order_id",
    "make_signal_key",
    "round_to_tick",
    "sign_okx_request",
    "timeframe_rank",
]
