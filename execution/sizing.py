"""Deterministic Decimal contract sizing and full X5-DCA ladder validation for OKX SWAP."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Optional, Sequence

from execution.models import InstrumentSpec, OrderPlan

_ONE = Decimal("1")
_ZERO = Decimal("0")


def format_decimal_plain(val: Any) -> str:
    """Format numeric/Decimal values in plain fixed-point notation without scientific exponents."""
    if val is None or isinstance(val, bool):
        return ""
    try:
        dec = val if isinstance(val, Decimal) else Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return str(val).strip()
    if not dec.is_finite():
        return str(dec)
    if dec == _ZERO:
        return "0"
    s = format(dec, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if not s or s == "-0":
        return "0"
    return s


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round `value` down to an exact non-negative multiple of `step`."""
    if step <= _ZERO or value <= _ZERO:
        return _ZERO
    steps = (value / step).to_integral_value(rounding=ROUND_DOWN)
    res = (steps * step).normalize()
    return res if res != _ZERO else _ZERO


def round_to_tick(price: Decimal, tick: Decimal) -> Decimal:
    """Round `price` to nearest multiple of `tick` using ROUND_HALF_UP."""
    if tick <= _ZERO or price <= _ZERO:
        return _ZERO
    ticks = (price / tick).to_integral_value(rounding=ROUND_HALF_UP)
    if ticks <= _ZERO:
        ticks = _ONE
    return (ticks * tick).normalize()


def _is_exact_step_multiple(value: Decimal, step: Decimal) -> bool:
    if value <= _ZERO or step <= _ZERO:
        return False
    return (value % step) == _ZERO


def _is_finite_pos(val: Any) -> bool:
    return isinstance(val, Decimal) and val.is_finite() and val > _ZERO


def build_order_plan(
    spec: Optional[InstrumentSpec],
    direction: str,
    entry_type: str,
    planned_entry: Any,
    equity_usdt: Decimal,
    initial_margin_pct: Decimal = Decimal("0.15"),
    leverage: Decimal = Decimal("5"),
    tp_tiers: Sequence[Decimal] = (Decimal("0.010"), Decimal("0.015"), Decimal("0.020")),
    tp_pcts: Sequence[Decimal] = (Decimal("0.40"), Decimal("0.35"), Decimal("0.25")),
    dca_margin_loss_trigger: Decimal = Decimal("0.80"),
    dca_notional_pct: Decimal = Decimal("0.25"),
) -> tuple[Optional[OrderPlan], Optional[str], dict[str, Any]]:
    """
    Validate instrument specs and compute an exact Decimal order ladder:
    - Entry contracts (floored to lot_sz, >= min_sz)
    - 3 TP legs (exact split summing to entry_contracts with zero dust, each >= min_sz)
    - DCA leg sized at the exact DCA trigger price (>= min_sz)
    Returns `(OrderPlan, None, details)` on success or `(None, reason_code, details)` on rejection.
    """
    dir_norm = str(direction or "").strip().upper()
    entry_norm = str(entry_type or "").strip().lower()

    try:
        entry_dec = planned_entry if isinstance(planned_entry, Decimal) else Decimal(str(planned_entry))
    except (InvalidOperation, ValueError, TypeError):
        return None, "REJECTED_INVALID_SPEC", {"reason": "invalid_planned_entry", "planned_entry": str(planned_entry)}

    if spec is None:
        return None, "REJECTED_INVALID_SPEC", {"reason": "missing_instrument_spec"}

    decimals_ok = (
        _is_finite_pos(spec.ct_val)
        and _is_finite_pos(spec.min_sz)
        and _is_finite_pos(spec.lot_sz)
        and _is_finite_pos(spec.tick_sz)
        and _is_finite_pos(spec.max_lev)
        and _is_finite_pos(entry_dec)
        and _is_finite_pos(equity_usdt)
        and _is_finite_pos(initial_margin_pct)
        and _is_finite_pos(leverage)
        and _is_finite_pos(dca_margin_loss_trigger)
        and _is_finite_pos(dca_notional_pct)
        and len(tp_tiers) == 3
        and len(tp_pcts) == 3
        and all(_is_finite_pos(x) for x in tp_tiers)
        and all(_is_finite_pos(x) for x in tp_pcts)
    )
    if (
        not decimals_ok
        or spec.state != "live"
        or dir_norm not in ("BUY", "SELL")
        or entry_norm not in ("now", "wait_pullback")
        or leverage > spec.max_lev
    ):
        return None, "REJECTED_INVALID_SPEC", {
            "inst_id": spec.inst_id,
            "state": spec.state,
            "ct_val": format_decimal_plain(spec.ct_val),
            "min_sz": format_decimal_plain(spec.min_sz),
            "lot_sz": format_decimal_plain(spec.lot_sz),
            "tick_sz": format_decimal_plain(spec.tick_sz),
            "max_lev": format_decimal_plain(spec.max_lev),
            "leverage": format_decimal_plain(leverage),
            "equity_usdt": format_decimal_plain(equity_usdt),
            "planned_entry": format_decimal_plain(entry_dec),
            "direction": dir_norm,
            "entry_type": entry_norm,
        }

    entry_price = round_to_tick(entry_dec, spec.tick_sz)
    if entry_price <= _ZERO:
        return None, "REJECTED_INVALID_SPEC", {"reason": "entry_price_rounded_to_zero"}

    target_notional = equity_usdt * initial_margin_pct * leverage
    per_contract_notional = entry_price * spec.ct_val
    if per_contract_notional <= _ZERO:
        return None, "REJECTED_INVALID_SPEC", {"reason": "invalid_contract_notional"}

    raw_entry_contracts = target_notional / per_contract_notional
    entry_contracts = floor_to_step(raw_entry_contracts, spec.lot_sz)

    if entry_contracts < spec.min_sz:
        return None, "REJECTED_MIN_SIZE", {
            "inst_id": spec.inst_id,
            "target_notional": format_decimal_plain(target_notional),
            "entry_price": format_decimal_plain(entry_price),
            "raw_entry_contracts": format_decimal_plain(raw_entry_contracts),
            "entry_contracts": format_decimal_plain(entry_contracts),
            "min_sz": format_decimal_plain(spec.min_sz),
            "lot_sz": format_decimal_plain(spec.lot_sz),
        }

    actual_entry_notional = entry_contracts * per_contract_notional

    # Split TP ladder across 3 tiers with zero unallocated dust
    tp1_sz = floor_to_step(entry_contracts * tp_pcts[0], spec.lot_sz)
    tp2_sz = floor_to_step(entry_contracts * tp_pcts[1], spec.lot_sz)
    tp3_sz = (entry_contracts - tp1_sz - tp2_sz).normalize()

    if (
        tp1_sz < spec.min_sz
        or tp2_sz < spec.min_sz
        or tp3_sz < spec.min_sz
        or not _is_exact_step_multiple(tp1_sz, spec.lot_sz)
        or not _is_exact_step_multiple(tp2_sz, spec.lot_sz)
        or not _is_exact_step_multiple(tp3_sz, spec.lot_sz)
        or (tp1_sz + tp2_sz + tp3_sz) != entry_contracts
    ):
        return None, "REJECTED_LADDER_UNSPLITTABLE", {
            "inst_id": spec.inst_id,
            "leg": "tp_ladder",
            "entry_contracts": format_decimal_plain(entry_contracts),
            "tp_contracts": [format_decimal_plain(tp1_sz), format_decimal_plain(tp2_sz), format_decimal_plain(tp3_sz)],
            "min_sz": format_decimal_plain(spec.min_sz),
            "lot_sz": format_decimal_plain(spec.lot_sz),
        }

    tp_mults = tuple(
        (_ONE + tier) if dir_norm == "BUY" else (_ONE - tier)
        for tier in tp_tiers
    )
    if any(m <= _ZERO for m in tp_mults):
        return None, "REJECTED_INVALID_SPEC", {"reason": "non_positive_tp_multiplier"}

    tp_prices = tuple(round_to_tick(entry_price * m, spec.tick_sz) for m in tp_mults)
    if any(p <= _ZERO for p in tp_prices):
        return None, "REJECTED_INVALID_SPEC", {"reason": "non_positive_tp_price"}

    # Validate DCA contract size at the actual DCA trigger price
    dca_move_pct = dca_margin_loss_trigger / leverage
    raw_dca_price = (
        entry_price * (_ONE - dca_move_pct)
        if dir_norm == "BUY"
        else entry_price * (_ONE + dca_move_pct)
    )
    if raw_dca_price <= _ZERO:
        return None, "REJECTED_INVALID_SPEC", {"reason": "non_positive_dca_price", "raw_dca_price": format_decimal_plain(raw_dca_price)}
    dca_trigger_price = round_to_tick(raw_dca_price, spec.tick_sz)

    dca_target_notional = actual_entry_notional * dca_notional_pct
    dca_per_contract_notional = dca_trigger_price * spec.ct_val
    dca_contracts = floor_to_step(dca_target_notional / dca_per_contract_notional, spec.lot_sz)

    if dca_contracts < spec.min_sz or not _is_exact_step_multiple(dca_contracts, spec.lot_sz):
        return None, "REJECTED_LADDER_UNSPLITTABLE", {
            "inst_id": spec.inst_id,
            "leg": "dca",
            "entry_contracts": format_decimal_plain(entry_contracts),
            "actual_entry_notional": format_decimal_plain(actual_entry_notional),
            "dca_trigger_price": format_decimal_plain(dca_trigger_price),
            "dca_target_notional": format_decimal_plain(dca_target_notional),
            "dca_contracts": format_decimal_plain(dca_contracts),
            "min_sz": format_decimal_plain(spec.min_sz),
            "lot_sz": format_decimal_plain(spec.lot_sz),
        }

    dca_actual_notional = dca_contracts * dca_per_contract_notional

    plan = OrderPlan(
        inst_id=spec.inst_id,
        direction=dir_norm,
        entry_type=entry_norm,
        entry_price=entry_price,
        entry_contracts=entry_contracts,
        entry_notional_usdt=actual_entry_notional.normalize(),
        tp_prices=(tp_prices[0], tp_prices[1], tp_prices[2]),
        tp_contracts=(tp1_sz, tp2_sz, tp3_sz),
        dca_trigger_price=dca_trigger_price,
        dca_contracts=dca_contracts,
        dca_notional_usdt=dca_actual_notional.normalize(),
        leverage=leverage,
    )
    return plan, None, {
        "inst_id": spec.inst_id,
        "entry_contracts": format_decimal_plain(entry_contracts),
        "tp_contracts": [format_decimal_plain(tp1_sz), format_decimal_plain(tp2_sz), format_decimal_plain(tp3_sz)],
        "dca_contracts": format_decimal_plain(dca_contracts),
        "entry_notional_usdt": format_decimal_plain(plan.entry_notional_usdt),
        "dca_notional_usdt": format_decimal_plain(plan.dca_notional_usdt),
    }


def build_tp_ladder_for_position(
    spec: Optional[InstrumentSpec],
    direction: str,
    avg_entry_px: Any,
    position_contracts: Any,
    tp_tiers: Sequence[Decimal] = (Decimal("0.010"), Decimal("0.015"), Decimal("0.020")),
    tp_pcts: Sequence[Decimal] = (Decimal("0.40"), Decimal("0.35"), Decimal("0.25")),
) -> list[tuple[str, Decimal, Decimal]]:
    """
    Recompute exact Decimal reduceOnly TP legs from actual exchange avg_entry_px and pos_sz.
    Supports 3 -> 2 -> 1 leg fallback on small partial fills with zero unallocated dust.
    Returns list of `(role_prefix, price, contracts)` tuples.
    """
    if spec is None:
        return []
    dir_norm = str(direction or "").strip().upper()
    if dir_norm not in ("BUY", "SELL"):
        return []
    try:
        avg_dec = avg_entry_px if isinstance(avg_entry_px, Decimal) else Decimal(str(avg_entry_px))
        pos_raw = position_contracts if isinstance(position_contracts, Decimal) else Decimal(str(position_contracts))
    except (InvalidOperation, ValueError, TypeError):
        return []

    if (
        not _is_finite_pos(spec.min_sz)
        or not _is_finite_pos(spec.lot_sz)
        or not _is_finite_pos(spec.tick_sz)
        or not _is_finite_pos(avg_dec)
        or not _is_finite_pos(pos_raw)
        or len(tp_tiers) != 3
        or len(tp_pcts) != 3
        or not all(_is_finite_pos(x) for x in tp_tiers)
        or not all(_is_finite_pos(x) for x in tp_pcts)
    ):
        return []

    pos_sz = floor_to_step(pos_raw, spec.lot_sz)
    if pos_sz < spec.min_sz or not _is_exact_step_multiple(pos_sz, spec.lot_sz):
        return []

    tp_mults = [(_ONE + tier) if dir_norm == "BUY" else (_ONE - tier) for tier in tp_tiers]
    if any(m <= _ZERO for m in tp_mults):
        return []
    tp_prices = [round_to_tick(avg_dec * m, spec.tick_sz) for m in tp_mults]
    if any(p <= _ZERO for p in tp_prices):
        return []

    # 1) Full 3-leg split: TP1 (40%), TP2 (35%), TP3 (25% + remainder)
    tp1_sz = floor_to_step(pos_sz * tp_pcts[0], spec.lot_sz)
    tp2_sz = floor_to_step(pos_sz * tp_pcts[1], spec.lot_sz)
    tp3_sz = (pos_sz - tp1_sz - tp2_sz).normalize()
    if (
        tp1_sz >= spec.min_sz
        and tp2_sz >= spec.min_sz
        and tp3_sz >= spec.min_sz
        and _is_exact_step_multiple(tp1_sz, spec.lot_sz)
        and _is_exact_step_multiple(tp2_sz, spec.lot_sz)
        and _is_exact_step_multiple(tp3_sz, spec.lot_sz)
        and (tp1_sz + tp2_sz + tp3_sz) == pos_sz
    ):
        return [
            ("TP1", tp_prices[0], tp1_sz),
            ("TP2", tp_prices[1], tp2_sz),
            ("TP3", tp_prices[2], tp3_sz),
        ]

    # 2) Fallback 2-leg split: TP1 + TP3
    split_1 = floor_to_step(pos_sz * tp_pcts[0], spec.lot_sz)
    if split_1 < spec.min_sz:
        split_1 = spec.min_sz
    split_3 = (pos_sz - split_1).normalize()
    if (
        split_1 >= spec.min_sz
        and split_3 >= spec.min_sz
        and _is_exact_step_multiple(split_1, spec.lot_sz)
        and _is_exact_step_multiple(split_3, spec.lot_sz)
        and (split_1 + split_3) == pos_sz
    ):
        return [
            ("TP1", tp_prices[0], split_1),
            ("TP3", tp_prices[2], split_3),
        ]

    # 3) Minimum viable 1-leg fallback: full pos on TP1 (still triggers BE SL lock if partially filled)
    return [("TP1", tp_prices[0], pos_sz)]


def compute_dca_order_qty(
    spec: Optional[InstrumentSpec],
    initial_notional_usdt: Any,
    dca_notional_pct: Any,
    trigger_price: Any,
) -> Optional[Decimal]:
    """Compute exact Decimal DCA contract size (`floor_to_step`), returning None if below minSz."""
    if spec is None:
        return None
    try:
        init_notional = initial_notional_usdt if isinstance(initial_notional_usdt, Decimal) else Decimal(str(initial_notional_usdt))
        dca_pct = dca_notional_pct if isinstance(dca_notional_pct, Decimal) else Decimal(str(dca_notional_pct))
        trig_px = trigger_price if isinstance(trigger_price, Decimal) else Decimal(str(trigger_price))
    except (InvalidOperation, ValueError, TypeError):
        return None

    if (
        not _is_finite_pos(spec.ct_val)
        or not _is_finite_pos(spec.min_sz)
        or not _is_finite_pos(spec.lot_sz)
        or not _is_finite_pos(init_notional)
        or not _is_finite_pos(dca_pct)
        or not _is_finite_pos(trig_px)
    ):
        return None

    per_contract = trig_px * spec.ct_val
    if per_contract <= _ZERO:
        return None
    dca_qty = floor_to_step((init_notional * dca_pct) / per_contract, spec.lot_sz)
    if dca_qty < spec.min_sz or not _is_exact_step_multiple(dca_qty, spec.lot_sz):
        return None
    return dca_qty
