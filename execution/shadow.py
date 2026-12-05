"""Self-contained X5-DCA shadow position lifecycle helper for SHADOW_APPROVED intents."""

from __future__ import annotations

import json
from typing import Any, Optional

from x5dca_simulation import (
    Candle as X5Candle,
    Direction as X5Direction,
    Position as X5Position,
    PositionLedger as X5PositionLedger,
    PositionStatus as X5PositionStatus,
    SimConfig as X5SimConfig,
    X5DCASimulator,
)

from execution.models import ExecutionIntent


def _serialize_position(pos: X5Position, free_cash: float) -> str:
    payload = {
        "stage": "OPEN" if pos.is_open else "CLOSED",
        "free_cash": float(free_cash),
        "pos": {
            "pos_id": pos.pos_id,
            "asset": pos.asset,
            "timeframe": pos.timeframe,
            "direction": pos.direction.value,
            "entry_ts": int(pos.entry_ts),
            "entry_price": float(pos.entry_price),
            "planned_entry": float(pos.planned_entry),
            "qty": float(pos.qty),
            "current_notional": float(pos.current_notional),
            "initial_notional": float(pos.initial_notional),
            "ladder_base_qty": float(pos.ladder_base_qty),
            "tp_hit_flags": list(pos.tp_hit_flags),
            "sl_active": bool(pos.sl_active),
            "sl_price": float(pos.sl_price) if pos.sl_price is not None else None,
            "dca_count": int(pos.dca_count),
            "last_dca_candle_ts": int(pos.last_dca_candle_ts) if pos.last_dca_candle_ts is not None else None,
            "dca_trigger_reset": bool(pos.dca_trigger_reset),
            "status": pos.status.value,
            "last_avg_entry": float(pos.last_avg_entry) if pos.last_avg_entry is not None else None,
            "ledger": {
                "initial_margin": float(pos.ledger.initial_margin),
                "total_dca_margin_added": float(pos.ledger.total_dca_margin_added),
                "margin_balance": float(pos.ledger.margin_balance),
                "gross_realized_pnl": float(pos.ledger.gross_realized_pnl),
                "fees_paid_by_account": float(pos.ledger.fees_paid_by_account),
                "funding_net": float(pos.ledger.funding_net),
                "forfeited_margin": float(pos.ledger.forfeited_margin),
                "margin_refund": float(pos.ledger.margin_refund),
                "insurance_deficit": float(pos.ledger.insurance_deficit),
            },
        },
    }
    return json.dumps(payload, sort_keys=True)


def _deserialize_position(pos_data: dict[str, Any]) -> X5Position:
    led_data = pos_data.get("ledger", {})
    ledger = X5PositionLedger(
        initial_margin=float(led_data.get("initial_margin", 0.0)),
        total_dca_margin_added=float(led_data.get("total_dca_margin_added", 0.0)),
        margin_balance=float(led_data.get("margin_balance", 0.0)),
        gross_realized_pnl=float(led_data.get("gross_realized_pnl", 0.0)),
        fees_paid_by_account=float(led_data.get("fees_paid_by_account", 0.0)),
        funding_net=float(led_data.get("funding_net", 0.0)),
        forfeited_margin=float(led_data.get("forfeited_margin", 0.0)),
        margin_refund=float(led_data.get("margin_refund", 0.0)),
        insurance_deficit=float(led_data.get("insurance_deficit", 0.0)),
    )
    return X5Position(
        pos_id=str(pos_data["pos_id"]),
        asset=str(pos_data["asset"]),
        timeframe=str(pos_data["timeframe"]),
        direction=X5Direction(str(pos_data["direction"])),
        entry_ts=int(pos_data["entry_ts"]),
        entry_price=float(pos_data["entry_price"]),
        planned_entry=float(pos_data["planned_entry"]),
        qty=float(pos_data["qty"]),
        current_notional=float(pos_data["current_notional"]),
        initial_notional=float(pos_data["initial_notional"]),
        ladder_base_qty=float(pos_data["ladder_base_qty"]),
        tp_hit_flags=list(pos_data.get("tp_hit_flags", [False, False, False])),
        sl_active=bool(pos_data.get("sl_active", False)),
        sl_price=float(pos_data["sl_price"]) if pos_data.get("sl_price") is not None else None,
        dca_count=int(pos_data.get("dca_count", 0)),
        last_dca_candle_ts=(
            int(pos_data["last_dca_candle_ts"]) if pos_data.get("last_dca_candle_ts") is not None else None
        ),
        dca_trigger_reset=bool(pos_data.get("dca_trigger_reset", True)),
        ledger=ledger,
        status=X5PositionStatus(str(pos_data.get("status", X5PositionStatus.OPEN.value))),
        last_avg_entry=float(pos_data["last_avg_entry"]) if pos_data.get("last_avg_entry") is not None else None,
    )


def step_shadow_position(
    state_json: Optional[str],
    intent: ExecutionIntent,
    candle_ts: int,
    candle_ohlc: tuple[float, float, float, float],
    sim_cfg: Optional[X5SimConfig] = None,
) -> tuple[str, Optional[str], dict[str, Any]]:
    """
    Advance an active SHADOW_APPROVED (`now`) intent by one closed OHLC candle using X5DCASimulator.
    Returns `(new_state_json, close_reason_or_none, details)`.
    """
    cfg = sim_cfg or X5SimConfig(ENABLE_X5_DCA=True, ENABLE_TP1_BREAKEVEN_SL=True)
    o_px, h_px, l_px, c_px = (float(candle_ohlc[0]), float(candle_ohlc[1]), float(candle_ohlc[2]), float(candle_ohlc[3]))

    loaded: Optional[dict[str, Any]] = None
    if state_json:
        try:
            obj = json.loads(state_json)
            if isinstance(obj, dict):
                loaded = obj
        except Exception:
            loaded = None

    if loaded is None or loaded.get("stage") != "OPEN" or not isinstance(loaded.get("pos"), dict):
        sim = X5DCASimulator(cfg)
        fixed_margin = float(cfg.INITIAL_EQUITY) * float(cfg.INITIAL_MARGIN_PCT)
        try:
            planned_f = float(intent.planned_entry)
        except (ValueError, TypeError):
            planned_f = o_px
        pos = sim.open_position(
            pos_id=intent.signal_key,
            asset=intent.asset,
            timeframe=intent.timeframe,
            direction=X5Direction.BUY if intent.direction == "BUY" else X5Direction.SELL,
            planned_entry=planned_f,
            actual_entry=o_px,
            entry_ts=int(candle_ts),
            fixed_margin=fixed_margin,
        )
        if pos is None:
            return json.dumps({"stage": "AWAITING_FILL"}), None, {}
        # Entry-bar suppression matches SignalOutcomeTracker: no exit evaluation on fill candle
        return _serialize_position(pos, sim.free_cash), None, {}

    sim = X5DCASimulator(cfg)
    sim.free_cash = float(loaded.get("free_cash", cfg.INITIAL_EQUITY))
    pos = _deserialize_position(loaded["pos"])
    sim.positions[pos.pos_id] = pos
    if not pos.is_open:
        return _serialize_position(pos, sim.free_cash), str(pos.status.value), {}

    x5_bar = X5Candle(
        ts=int(candle_ts),
        open=o_px,
        high=h_px,
        low=l_px,
        close=c_px,
        asset=intent.asset,
        timeframe=intent.timeframe,
    )
    sim.step_candle(x5_bar)

    close_reason: Optional[str] = None
    details: dict[str, Any] = {}
    if not pos.is_open:
        if pos.status == X5PositionStatus.CLOSED_TP:
            close_reason = "CLOSED_TP3"
        elif pos.status == X5PositionStatus.CLOSED_SL:
            close_reason = "CLOSED_SL"
        elif pos.status == X5PositionStatus.LIQUIDATED:
            close_reason = "LIQUIDATED"
        else:
            close_reason = str(pos.status.value)
        details = {
            "candle_ts": int(candle_ts),
            "close_price": c_px,
            "close_reason": close_reason,
            "audit_logs": list(sim.audit_logs),
        }

    return _serialize_position(pos, sim.free_cash), close_reason, details
