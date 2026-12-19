"""Core models, enums, and configuration parsing for the Execution Gateway."""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Mapping, Optional

logger = logging.getLogger("IndicatorEngine.Execution")


class ExecutionMode(str, Enum):
    OFF = "OFF"
    SHADOW = "SHADOW"
    TESTNET = "TESTNET"
    LIVE = "LIVE"
    INVALID = "INVALID"


EXECUTION_MODES = frozenset({
    ExecutionMode.OFF.value,
    ExecutionMode.SHADOW.value,
    ExecutionMode.TESTNET.value,
    ExecutionMode.LIVE.value,
})


class IntentStatus(str, Enum):
    SHADOW_PENDING = "SHADOW_PENDING"
    SHADOW_APPROVED = "SHADOW_APPROVED"
    SHADOW_REJECTED = "SHADOW_REJECTED"
    SUBMITTING = "SUBMITTING"
    OPEN_ORDER = "OPEN_ORDER"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    ORDER_UNKNOWN = "ORDER_UNKNOWN"
    CANCEL_PENDING = "CANCEL_PENDING"
    REJECTED_PREFLIGHT = "REJECTED_PREFLIGHT"
    REJECTED_EXCHANGE = "REJECTED_EXCHANGE"
    CANCELLED_EXPIRED = "CANCELLED_EXPIRED"
    CANCELLED_INVALIDATED = "CANCELLED_INVALIDATED"
    SHADOW_CLOSED = "SHADOW_CLOSED"
    CLOSED_EXCHANGE = "CLOSED_EXCHANGE"


SLOT_HOLDING_STATUSES = frozenset({
    IntentStatus.SHADOW_PENDING.value,
    IntentStatus.SHADOW_APPROVED.value,
    IntentStatus.SUBMITTING.value,
    IntentStatus.OPEN_ORDER.value,
    IntentStatus.PARTIALLY_FILLED.value,
    IntentStatus.FILLED.value,
    IntentStatus.ORDER_UNKNOWN.value,
    IntentStatus.CANCEL_PENDING.value,
})

OKX_SWAP_SYMBOLS: dict[str, str] = {
    "BTC": "BTC-USDT-SWAP",
    "ETH": "ETH-USDT-SWAP",
    "XAU": "XAU-USDT-SWAP",
    "XAG": "XAG-USDT-SWAP",
    "WTI": "CL-USDT-SWAP",
    "BRENT": "BZ-USDT-SWAP",
}

DEFAULT_EXECUTION_ASSETS: tuple[str, ...] = ("BTC", "ETH", "XAU", "XAG", "WTI", "BRENT")

TIMEFRAME_SECONDS: dict[str, int] = {
    "15m": 900,
    "15min": 900,
    "1h": 3600,
    "4h": 14400,
}


def timeframe_rank(tf: str) -> int:
    """Deterministic portfolio execution priority rank (4h strictly precedes 1h)."""
    norm = str(tf or "").strip().lower()
    if norm == "4h":
        return 0
    if norm == "1h":
        return 1
    return 99


def make_signal_key(asset: str, timeframe: str, signal_candle_ts: int, direction: str) -> str:
    """Build deterministic replay-safe signal identity key."""
    return f"{str(asset).strip().upper()}:{str(timeframe).strip().lower()}:{int(signal_candle_ts)}:{str(direction).strip().upper()}"


def make_client_order_id(signal_key: str, role: str = "ENTRY") -> str:
    """Build a deterministic OKX-compliant clOrdId (<= 32 alphanumeric lowercase chars)."""
    digest = hashlib.sha256(f"{role}:{signal_key}".encode("utf-8")).hexdigest()[:29]
    return f"ind{digest}"


def is_equity_floor_breached(equity_usdt: Decimal, min_equity_usdt: Decimal) -> bool:
    """SSOT equity floor predicate: triggered when min_equity_usdt > 0 and equity_usdt <= min_equity_usdt."""
    return min_equity_usdt > Decimal("0") and equity_usdt <= min_equity_usdt


def parse_bool_flag(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if not s:
        return default
    if s in ("1", "true", "yes", "on", "y"):
        return True
    if s in ("0", "false", "no", "off", "n"):
        return False
    return default


def _parse_decimal(val: Any, default: Decimal) -> Decimal:
    if val is None or val == "":
        return default
    try:
        dec = Decimal(str(val).strip())
        if not dec.is_finite():
            return default
        return dec
    except (InvalidOperation, ValueError, TypeError):
        return default


def _parse_int(val: Any, default: int) -> int:
    if val is None or val == "":
        return default
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return default


def _parse_assets(val: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if val is None:
        return default
    if isinstance(val, str):
        parts = [p.strip().upper() for p in val.split(",") if p.strip()]
        return tuple(parts) if parts else default
    if isinstance(val, (list, tuple, set)):
        parts = [str(p).strip().upper() for p in val if str(p).strip()]
        return tuple(parts)
    return default


@dataclass(frozen=True)
class ExecutionConfig:
    mode: ExecutionMode = ExecutionMode.OFF
    raw_mode: str = "OFF"
    db_path: str = ""
    equity_usdt: Decimal = Decimal("100.0")
    max_basis_pct: Decimal = Decimal("0.015")
    stale_sec: int = 900
    reconcile_sec: int = 30
    okx_base_url: str = "https://www.okx.com"
    kill_switch: bool = False
    live_armed: bool = False
    dynamic_equity: bool = True
    min_equity_usdt: Decimal = Decimal("0")
    entry_margin_buffer_mult: Decimal = Decimal("1.05")
    max_dca_per_position: int = 2
    sl_trigger_px_type: str = "mark"
    assets: tuple[str, ...] = DEFAULT_EXECUTION_ASSETS
    leverage: Decimal = Decimal("5")
    initial_margin_pct: Decimal = Decimal("0.15")
    max_active_positions: int = 5
    dca_margin_loss_trigger: Decimal = Decimal("0.80")
    dca_notional_pct: Decimal = Decimal("0.25")
    tp_tiers: tuple[Decimal, ...] = (Decimal("0.010"), Decimal("0.015"), Decimal("0.020"))
    tp_pcts: tuple[Decimal, ...] = (Decimal("0.40"), Decimal("0.35"), Decimal("0.25"))
    pending_expiry_candles: dict[str, int] = field(default_factory=lambda: {"1h": 5, "4h": 5})
    max_pullback_pct: Decimal = Decimal("0.15")

    @classmethod
    def from_config_and_env(
        cls,
        cfg: Optional[Mapping[str, Any]] = None,
        env: Optional[Mapping[str, str]] = None,
        db_path_override: Optional[str] = None,
    ) -> ExecutionConfig:
        c = cfg or {}
        e = os.environ if env is None else env

        raw_mode_val = e.get("EXECUTION_MODE", c.get("EXECUTION_MODE", "OFF"))
        raw_mode_str = str(raw_mode_val if raw_mode_val is not None else "OFF").strip().upper() or "OFF"
        try:
            mode = ExecutionMode(raw_mode_str)
            if mode == ExecutionMode.INVALID:
                mode = ExecutionMode.INVALID
        except ValueError:
            logger.error(f"[Execution] Invalid EXECUTION_MODE={raw_mode_str!r}; enforcing fail-closed mode.")
            mode = ExecutionMode.INVALID

        raw_db = e.get("EXECUTION_DB_PATH") or c.get("EXECUTION_DB_PATH") or db_path_override or c.get("TRACKER_DB_PATH") or ""
        db_path = os.path.abspath(str(raw_db)) if raw_db else ""

        equity = _parse_decimal(
            e.get("EXECUTION_EQUITY_USDT", c.get("EXECUTION_EQUITY_USDT", c.get("X5DCA_INITIAL_EQUITY", "100.0"))),
            Decimal("100.0"),
        )
        max_basis = _parse_decimal(
            e.get("EXECUTION_MAX_BASIS_PCT", c.get("EXECUTION_MAX_BASIS_PCT", "0.015")),
            Decimal("0.015"),
        )
        max_pullback = _parse_decimal(
            e.get(
                "EXECUTION_MAX_PULLBACK_PCT",
                c.get("execution_max_pullback_pct", c.get("EXECUTION_MAX_PULLBACK_PCT", "0.15")),
            ),
            Decimal("0.15"),
        )
        if max_pullback < Decimal("0"):
            max_pullback = Decimal("0.15")
        stale_sec = max(0, _parse_int(e.get("EXECUTION_STALE_SEC", c.get("EXECUTION_STALE_SEC", 900)), 900))
        reconcile_sec = max(1, _parse_int(e.get("EXECUTION_RECONCILE_SEC", c.get("EXECUTION_RECONCILE_SEC", 30)), 30))
        raw_base_url = e.get("EXECUTION_OKX_BASE_URL", c.get("EXECUTION_OKX_BASE_URL", "https://www.okx.com"))
        okx_base_url = (str(raw_base_url or "https://www.okx.com").strip().rstrip("/")) or "https://www.okx.com"
        kill_switch = parse_bool_flag(
            e.get("EXECUTION_KILL_SWITCH", c.get("EXECUTION_KILL_SWITCH", False)),
            default=False,
        )
        live_armed = parse_bool_flag(
            e.get("EXECUTION_LIVE_ARMED", c.get("EXECUTION_LIVE_ARMED", False)),
            default=False,
        )
        dynamic_equity = parse_bool_flag(
            e.get("EXECUTION_DYNAMIC_EQUITY", c.get("EXECUTION_DYNAMIC_EQUITY", True)),
            default=True,
        )
        min_equity_usdt = _parse_decimal(
            e.get("EXECUTION_MIN_EQUITY_USDT", c.get("EXECUTION_MIN_EQUITY_USDT", "0")),
            Decimal("0"),
        )
        if min_equity_usdt < Decimal("0"):
            min_equity_usdt = Decimal("0")
        entry_margin_buffer_mult = _parse_decimal(
            e.get("EXECUTION_ENTRY_MARGIN_BUFFER_MULT", c.get("EXECUTION_ENTRY_MARGIN_BUFFER_MULT", "1.05")),
            Decimal("1.05"),
        )
        if entry_margin_buffer_mult < Decimal("1.0"):
            entry_margin_buffer_mult = Decimal("1.0")
        max_dca = max(
            0,
            _parse_int(e.get("EXECUTION_MAX_DCA_PER_POSITION", c.get("EXECUTION_MAX_DCA_PER_POSITION", 2)), 2),
        )
        raw_trig_type = str(
            e.get("EXECUTION_SL_TRIGGER_PX_TYPE", c.get("EXECUTION_SL_TRIGGER_PX_TYPE", "mark")) or "mark"
        ).strip().lower()
        sl_trigger_px_type = raw_trig_type if raw_trig_type in ("mark", "last", "index") else "mark"
        assets = _parse_assets(
            e.get("EXECUTION_ASSETS", c.get("EXECUTION_ASSETS", DEFAULT_EXECUTION_ASSETS)),
            DEFAULT_EXECUTION_ASSETS,
        )

        leverage = _parse_decimal(c.get("X5DCA_LEVERAGE", "5.0"), Decimal("5"))
        init_margin = _parse_decimal(c.get("X5DCA_INITIAL_MARGIN_PCT", "0.15"), Decimal("0.15"))
        x5_max_pos = max(1, _parse_int(c.get("X5DCA_MAX_ACTIVE_POSITIONS", 5), 5))
        raw_max_pos_env = e.get("EXECUTION_MAX_ACTIVE_POSITIONS")
        raw_cfg_exec_pos = c.get("EXECUTION_MAX_ACTIVE_POSITIONS")
        if raw_max_pos_env is not None and str(raw_max_pos_env).strip() != "":
            raw_max_pos = raw_max_pos_env
        elif raw_cfg_exec_pos is not None and str(raw_cfg_exec_pos).strip() != "":
            raw_max_pos = raw_cfg_exec_pos
        else:
            raw_max_pos = x5_max_pos
        max_pos = max(1, _parse_int(raw_max_pos, x5_max_pos))
        dca_trig = _parse_decimal(c.get("X5DCA_DCA_MARGIN_LOSS_TRIGGER", "0.80"), Decimal("0.80"))
        dca_pct = _parse_decimal(c.get("X5DCA_DCA_NOTIONAL_PCT", "0.25"), Decimal("0.25"))

        raw_tiers = c.get("X5DCA_TP_TIERS", (0.010, 0.015, 0.020))
        tp_tiers = tuple(_parse_decimal(x, Decimal("0.010")) for x in raw_tiers)
        raw_tp_pcts = c.get("X5DCA_TP_PCTS", (0.40, 0.35, 0.25))
        tp_pcts = tuple(_parse_decimal(x, Decimal("0.33")) for x in raw_tp_pcts)

        raw_exp = c.get("TRACK_PENDING_EXPIRY_CANDLES", {"1h": 5, "4h": 5})
        pending_exp = {
            str(k).strip().lower(): max(1, _parse_int(v, 5))
            for k, v in (raw_exp.items() if isinstance(raw_exp, Mapping) else [("1h", 5), ("4h", 5)])
        }
        return cls(
            mode=mode,
            raw_mode=raw_mode_str,
            db_path=db_path,
            equity_usdt=equity,
            max_basis_pct=max_basis,
            max_pullback_pct=max_pullback,
            stale_sec=stale_sec,
            reconcile_sec=reconcile_sec,
            okx_base_url=okx_base_url,
            kill_switch=kill_switch,
            live_armed=live_armed,
            dynamic_equity=dynamic_equity,
            min_equity_usdt=min_equity_usdt,
            entry_margin_buffer_mult=entry_margin_buffer_mult,
            max_dca_per_position=max_dca,
            sl_trigger_px_type=sl_trigger_px_type,
            assets=assets,
            leverage=leverage,
            initial_margin_pct=init_margin,
            max_active_positions=max_pos,
            dca_margin_loss_trigger=dca_trig,
            dca_notional_pct=dca_pct,
            tp_tiers=tp_tiers,
            tp_pcts=tp_pcts,
            pending_expiry_candles=pending_exp,
        )

    def to_x5_sim_config(self):
        from x5dca_simulation import SimConfig as X5SimConfig

        return X5SimConfig(
            ENABLE_X5_DCA=True,
            ENABLE_TP1_BREAKEVEN_SL=True,
            INITIAL_EQUITY=float(self.equity_usdt),
            LEVERAGE=float(self.leverage),
            INITIAL_MARGIN_PCT=float(self.initial_margin_pct),
            MAX_ACTIVE_POSITIONS=int(self.max_active_positions),
            DCA_MARGIN_LOSS_TRIGGER=float(self.dca_margin_loss_trigger),
            DCA_NOTIONAL_PCT=float(self.dca_notional_pct),
            TP_TIERS=tuple(float(x) for x in self.tp_tiers),
            TP_PCTS=tuple(float(x) for x in self.tp_pcts),
        )


@dataclass(frozen=True)
class InstrumentSpec:
    inst_id: str
    ct_val: Decimal
    min_sz: Decimal
    lot_sz: Decimal
    tick_sz: Decimal
    max_lev: Decimal
    ct_val_ccy: str = ""
    state: str = "live"


@dataclass(frozen=True)
class TickerSnapshot:
    inst_id: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    ts_sec: float


@dataclass(frozen=True)
class OrderPlan:
    inst_id: str
    direction: str
    entry_type: str
    entry_price: Decimal
    entry_contracts: Decimal
    entry_notional_usdt: Decimal
    tp_prices: tuple[Decimal, Decimal, Decimal]
    tp_contracts: tuple[Decimal, Decimal, Decimal]
    dca_trigger_price: Decimal
    dca_contracts: Decimal
    dca_notional_usdt: Decimal
    leverage: Decimal

    def to_json_dict(self) -> dict[str, Any]:
        from execution.sizing import format_decimal_plain

        return {
            "inst_id": self.inst_id,
            "direction": self.direction,
            "entry_type": self.entry_type,
            "entry_price": format_decimal_plain(self.entry_price),
            "entry_contracts": format_decimal_plain(self.entry_contracts),
            "entry_notional_usdt": format_decimal_plain(self.entry_notional_usdt),
            "tp_prices": [format_decimal_plain(p) for p in self.tp_prices],
            "tp_contracts": [format_decimal_plain(c) for c in self.tp_contracts],
            "dca_trigger_price": format_decimal_plain(self.dca_trigger_price),
            "dca_contracts": format_decimal_plain(self.dca_contracts),
            "dca_notional_usdt": format_decimal_plain(self.dca_notional_usdt),
            "leverage": format_decimal_plain(self.leverage),
        }


@dataclass(frozen=True)
class SignalIntentRequest:
    asset: str
    timeframe: str
    direction: str
    entry_type: str
    signal_candle_ts: int
    planned_entry: Decimal
    pending_bar_limit: Optional[int] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    reference_price: Optional[Decimal] = None

    @property
    def signal_key(self) -> str:
        return make_signal_key(self.asset, self.timeframe, self.signal_candle_ts, self.direction)


@dataclass
class ExecutionIntent:
    signal_key: str
    asset: str
    timeframe: str
    direction: str
    entry_type: str
    signal_candle_ts: int
    planned_entry: str
    status: str
    reason_code: Optional[str] = None
    pending_bars_elapsed: int = 0
    pending_bar_limit: int = 5
    last_evaluated_candle_ts: int = 0
    order_plan: Optional[dict[str, Any]] = None
    position_state: Optional[dict[str, Any]] = None
    created_at_ts: int = 0
    updated_at_ts: int = 0
    intent_id: Optional[int] = None


@dataclass
class ExecutionDecision:
    intent_id: int
    signal_key: str
    event_type: str
    status: str
    reason_code: Optional[str]
    details: dict[str, Any]
    ts: int


@dataclass
class ExecutionOrder:
    order_row_id: Optional[int]
    intent_id: int
    signal_key: str
    role: str
    inst_id: str
    cl_ord_id: str
    ord_id: Optional[str]
    side: str
    pos_side: Optional[str]
    ord_type: str
    td_mode: str
    px: Optional[str]
    sz: str
    filled_sz: str
    avg_px: Optional[str]
    exchange_state: str
    last_error_code: Optional[str] = None
    last_error_msg: Optional[str] = None
    created_at_ts: int = 0
    updated_at_ts: int = 0
