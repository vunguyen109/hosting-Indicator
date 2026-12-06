"""X5-DCA Position Lifecycle Manager for Phase 3 TESTNET (3 TP reduceOnly, capped DCA, BE SL, cleanup)."""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Optional, Sequence

from execution.models import (
    ExecutionConfig,
    ExecutionIntent,
    ExecutionOrder,
    make_client_order_id,
)
from execution.okx_private import OKXApiResponse, OKXPrivateClient, redact_okx_secrets
from execution.okx_specs import OKXPublicClient
from execution.sizing import build_tp_ladder_for_position, compute_dca_order_qty, round_to_tick
from execution.store import ExecutionStore

logger = logging.getLogger("IndicatorEngine.Execution.Position")

RECON_UPDATED = "UPDATED"
RECON_VERIFIED = "VERIFIED"
RECON_UNVERIFIED = "UNVERIFIED"

TERMINAL_REGULAR_ORDER_STATES = frozenset({"filled", "canceled", "rejected", "not_found"})
TERMINAL_ALGO_ORDER_STATES = frozenset({"effective", "canceled", "order_failed", "rejected", "not_found"})
VALID_OKX_ORDER_STATES = frozenset({"live", "partially_filled", "filled", "canceled", "mmp_canceled"})
VALID_OKX_ALGO_STATES = frozenset({"live", "pause", "effective", "canceled", "order_failed", "partially_effective"})
IMMEDIATE_SL_BREACH_CODES = frozenset({"51006", "51277", "51279", "51280"})


def parse_finite_decimal(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        dec = Decimal(s)
        if not dec.is_finite():
            return None
        return dec
    except (InvalidOperation, ValueError, TypeError):
        return None


def parse_non_negative_decimal(val: Any) -> Optional[Decimal]:
    dec = parse_finite_decimal(val)
    if dec is None or dec < Decimal("0"):
        return None
    return dec


def is_order_not_found(resp: OKXApiResponse) -> bool:
    return (not resp.transport_error) and (resp.code == "51603" or resp.s_code == "51603")


def is_timeout_or_transport(resp: OKXApiResponse) -> bool:
    return resp.transport_error or resp.code == "50004" or resp.s_code == "50004"


def is_ambiguous_place_error(resp: OKXApiResponse) -> bool:
    return is_timeout_or_transport(resp) or resp.code == "51016" or resp.s_code == "51016"


def extract_order_snapshot(row: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """Strictly validate an OKX regular order payload."""
    raw_state = str(row.get("state", "") or "").strip().lower()
    if raw_state not in VALID_OKX_ORDER_STATES:
        return None
    norm_state = "canceled" if raw_state == "mmp_canceled" else raw_state
    acc_fill = parse_non_negative_decimal(row.get("accFillSz"))
    if acc_fill is None:
        return None
    avg_dec = parse_non_negative_decimal(row.get("avgPx"))
    avg_px = str(row.get("avgPx", "") or "").strip() if (avg_dec is not None and avg_dec > Decimal("0")) else None
    ord_id_raw = str(row.get("ordId", "") or "").strip()
    return {
        "ord_id": ord_id_raw or None,
        "state": norm_state,
        "acc_fill_sz": acc_fill,
        "filled_sz_str": str(acc_fill),
        "avg_px": avg_px,
    }


def extract_algo_snapshot(row: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """Strictly validate an OKX conditional algo order payload."""
    raw_state = str(row.get("state", "") or "").strip().lower()
    if raw_state not in VALID_OKX_ALGO_STATES:
        return None
    actual_sz = parse_non_negative_decimal(row.get("actualSz")) if row.get("actualSz") not in (None, "") else None
    actual_px = parse_non_negative_decimal(row.get("actualPx")) if row.get("actualPx") not in (None, "") else None
    algo_id = str(row.get("algoId", "") or "").strip()
    return {
        "algo_id": algo_id or None,
        "state": raw_state,
        "actual_sz_str": str(actual_sz) if actual_sz is not None else None,
        "actual_px_str": str(row.get("actualPx", "") or "").strip() if (actual_px is not None and actual_px > Decimal("0")) else None,
    }


def find_matching_position_sz(
    positions: Sequence[Mapping[str, Any]],
    inst_id: str,
    side: str,
    pos_side: Optional[str],
    td_mode: str = "isolated",
) -> Optional[Decimal]:
    """
    Return absolute open position size matching an order's instrument, direction, and margin mode.
    Returns None if any position row for `inst_id` has missing/unparseable `pos`.
    """
    side_norm = str(side or "").strip().lower()
    exp_ps = str(pos_side or "").strip().lower() or None
    exp_mgn = str(td_mode or "isolated").strip().lower()
    matched = Decimal("0")
    for row in positions:
        if str(row.get("instId", "") or "").strip() != inst_id:
            continue
        pos_dec = parse_finite_decimal(row.get("pos"))
        if pos_dec is None:
            return None
        if abs(pos_dec) <= Decimal("0"):
            continue
        row_mgn = str(row.get("mgnMode", "") or "").strip().lower()
        if row_mgn != exp_mgn:
            continue
        row_ps = str(row.get("posSide", "") or "").strip().lower()
        if exp_ps in ("long", "short"):
            if row_ps == exp_ps:
                matched += abs(pos_dec)
        elif row_ps in ("", "net"):
            if (side_norm == "buy" and pos_dec > 0) or (side_norm == "sell" and pos_dec < 0):
                matched += abs(pos_dec)
    return matched


def find_matching_position_avg_px(
    positions: Sequence[Mapping[str, Any]],
    inst_id: str,
    side: str,
    pos_side: Optional[str],
    td_mode: str = "isolated",
) -> Optional[Decimal]:
    """Extract exchange position `avgPx` when present and positive."""
    side_norm = str(side or "").strip().lower()
    exp_ps = str(pos_side or "").strip().lower() or None
    exp_mgn = str(td_mode or "isolated").strip().lower()
    for row in positions:
        if str(row.get("instId", "") or "").strip() != inst_id:
            continue
        pos_dec = parse_finite_decimal(row.get("pos"))
        if pos_dec is None or abs(pos_dec) <= Decimal("0"):
            continue
        if str(row.get("mgnMode", "") or "").strip().lower() != exp_mgn:
            continue
        row_ps = str(row.get("posSide", "") or "").strip().lower()
        matched_dir = (
            row_ps == exp_ps
            if exp_ps in ("long", "short")
            else (row_ps in ("", "net") and ((side_norm == "buy" and pos_dec > 0) or (side_norm == "sell" and pos_dec < 0)))
        )
        if matched_dir:
            avg_dec = parse_non_negative_decimal(row.get("avgPx"))
            if avg_dec is not None and avg_dec > Decimal("0"):
                return avg_dec
    return None


def _parse_tp_generation_from_role(role: str) -> Optional[int]:
    if not role.startswith("TP") or "_G" not in role:
        return None
    try:
        return int(role.rsplit("_G", 1)[1])
    except (ValueError, IndexError):
        return None


class PositionLifecycleManager:
    """Handles post-fill X5-DCA lifecycle (3 TP reduceOnly, capped DCA, TP1->BE SL lock, cleanup)."""

    def __init__(
        self,
        config: ExecutionConfig,
        store: ExecutionStore,
        private_client: OKXPrivateClient,
        okx_public: OKXPublicClient,
        clock: Callable[[], float],
    ) -> None:
        self.config = config
        self.store = store
        self.private_client = private_client
        self.okx_public = okx_public
        self._clock = clock

    def _safe_err(self, raw: Any) -> str:
        creds = getattr(self.private_client, "_credentials", None)
        return redact_okx_secrets(str(raw or ""), creds)

    async def _reopen_or_upsert_order(
        self,
        intent: ExecutionIntent,
        role: str,
        order_data: Mapping[str, Any],
        now_ts: int,
        event_type: str = "",
        details: Optional[dict[str, Any]] = None,
    ) -> tuple[ExecutionOrder, bool]:
        """
        Commit-Before-Submit helper for child orders.
        If a prior record with same `cl_ord_id` had state `'not_found'` (confirmed 51603 absent on OKX),
        safely re-arms it back to `'submitting'` inside SQLite before retrying.
        """
        assert intent.intent_id is not None
        cl_id = str(order_data["cl_ord_id"])
        existing = self.store.get_order_by_cl_ord_id(cl_id)
        if existing is not None:
            if existing.exchange_state in ("not_found", "rejected") and role == "BE_SL":
                updated = self.store.update_order_by_cl_ord_id(
                    cl_id,
                    now_ts=now_ts,
                    order_updates={
                        "sz": str(order_data["sz"]),
                        "px": order_data.get("px"),
                        "exchange_state": "submitting",
                        "last_error_code": None,
                        "last_error_msg": None,
                    },
                    event_type=event_type,
                    details=details,
                )
                return updated or existing, True
            return existing, False
        return self.store.upsert_child_order(
            intent_id=intent.intent_id,
            signal_key=intent.signal_key,
            role=role,
            order_data=order_data,
            now_ts=now_ts,
            event_type=event_type,
            details=details,
        )

    async def _sync_regular_child_order(self, order: ExecutionOrder, inst_id: str) -> tuple[ExecutionOrder, bool, bool]:
        """Query OKX for one non-terminal regular child order. Returns (order, updated, verified)."""
        now_ts = int(self._clock())
        q_resp = await self.private_client.get_order(
            inst_id=inst_id,
            cl_ord_id=order.cl_ord_id,
            ord_id=order.ord_id,
        )
        if is_timeout_or_transport(q_resp):
            return order, False, False
        if is_order_not_found(q_resp):
            upd = self.store.update_order_by_cl_ord_id(
                order.cl_ord_id,
                now_ts=now_ts,
                order_updates={
                    "exchange_state": "not_found",
                    "last_error_code": "51603",
                    "last_error_msg": self._safe_err(q_resp.s_msg or q_resp.msg),
                },
            )
            return upd or order, True, True
        if not q_resp.ok or not q_resp.data:
            return order, False, False
        snap = extract_order_snapshot(q_resp.data[0])
        if snap is None:
            return order, False, False
        if (
            order.exchange_state == snap["state"]
            and order.filled_sz == snap["filled_sz_str"]
            and (snap["ord_id"] is None or order.ord_id == snap["ord_id"])
        ):
            return order, False, True
        upd = self.store.update_order_by_cl_ord_id(
            order.cl_ord_id,
            now_ts=now_ts,
            order_updates={
                "ord_id": snap["ord_id"] or order.ord_id,
                "filled_sz": snap["filled_sz_str"],
                "avg_px": snap["avg_px"] or order.avg_px,
                "exchange_state": snap["state"],
                "last_error_code": None,
                "last_error_msg": None,
            },
        )
        return upd or order, True, True

    async def _sync_algo_order(self, order: ExecutionOrder) -> tuple[ExecutionOrder, bool, bool]:
        """Query OKX for conditional algo order (`BE_SL`). Returns (order, updated, verified)."""
        now_ts = int(self._clock())
        a_resp = await self.private_client.get_algo_order(
            algo_cl_ord_id=order.cl_ord_id,
            algo_id=order.ord_id,
        )
        if is_timeout_or_transport(a_resp):
            return order, False, False
        if is_order_not_found(a_resp):
            upd = self.store.update_order_by_cl_ord_id(
                order.cl_ord_id,
                now_ts=now_ts,
                order_updates={
                    "exchange_state": "not_found",
                    "last_error_code": "51603",
                    "last_error_msg": self._safe_err(a_resp.s_msg or a_resp.msg),
                },
            )
            return upd or order, True, True
        if not a_resp.ok or not a_resp.data:
            return order, False, False
        snap = extract_algo_snapshot(a_resp.data[0])
        if snap is None:
            return order, False, False
        patch: dict[str, Any] = {
            "ord_id": snap["algo_id"] or order.ord_id,
            "exchange_state": snap["state"],
            "last_error_code": None,
            "last_error_msg": None,
        }
        if snap["actual_sz_str"] is not None:
            patch["filled_sz"] = snap["actual_sz_str"]
        if snap["actual_px_str"] is not None:
            patch["avg_px"] = snap["actual_px_str"]
        if (
            order.exchange_state == patch["exchange_state"]
            and order.ord_id == patch["ord_id"]
            and patch.get("filled_sz", order.filled_sz) == order.filled_sz
        ):
            return order, False, True
        upd = self.store.update_order_by_cl_ord_id(order.cl_ord_id, now_ts=now_ts, order_updates=patch)
        return upd or order, True, True

    async def _cancel_and_verify_regular_order(self, order: ExecutionOrder) -> tuple[ExecutionOrder, bool]:
        """Cancel a regular limit/market child order and verify terminal exchange state."""
        await self.private_client.cancel_order(
            inst_id=order.inst_id,
            cl_ord_id=order.cl_ord_id,
            ord_id=order.ord_id,
        )
        synced, _, verified = await self._sync_regular_child_order(order, order.inst_id)
        return synced, verified and (synced.exchange_state in TERMINAL_REGULAR_ORDER_STATES)

    async def _cancel_and_verify_algo_order(self, order: ExecutionOrder) -> tuple[ExecutionOrder, bool]:
        """Cancel a conditional algo order (`BE_SL`) and verify terminal exchange state."""
        item: dict[str, str] = {"instId": order.inst_id, "algoClOrdId": order.cl_ord_id}
        if order.ord_id:
            item["algoId"] = order.ord_id
        await self.private_client.cancel_algo_orders([item])
        synced, _, verified = await self._sync_algo_order(order)
        return synced, verified and (synced.exchange_state in TERMINAL_ALGO_ORDER_STATES)

    async def _trigger_be_sl_emergency(
        self,
        intent: ExecutionIntent,
        entry_order: ExecutionOrder,
        pos_sz: Decimal,
        pos_state: dict[str, Any],
        reason: str,
    ) -> bool:
        """Close remaining position immediately via market reduceOnly when breakeven is already breached."""
        now_ts = int(self._clock())
        close_side = "sell" if entry_order.side.lower() == "buy" else "buy"
        cl_id = make_client_order_id(intent.signal_key, "BE_SL_EMERGENCY")
        em_order, created = await self._reopen_or_upsert_order(
            intent,
            "BE_SL_EMERGENCY",
            {
                "inst_id": entry_order.inst_id,
                "cl_ord_id": cl_id,
                "side": close_side,
                "pos_side": entry_order.pos_side,
                "ord_type": "market",
                "td_mode": entry_order.td_mode,
                "px": None,
                "sz": str(pos_sz),
                "exchange_state": "submitting",
            },
            now_ts=now_ts,
            event_type="BE_SL_EMERGENCY_SUBMITTING",
            details={"reason": reason, "sz": str(pos_sz)},
        )
        pos_state["be_sl_active"] = True
        pos_state["be_sl_emergency"] = True
        self.store.update_position_state(
            intent.signal_key,
            pos_state,
            now_ts=now_ts,
            event_type="BE_SL_EMERGENCY_TRIGGERED",
            reason_code=reason,
            details={"cl_ord_id": cl_id, "sz": str(pos_sz)},
        )
        if not created and em_order.exchange_state not in ("submitting", "not_found"):
            return True

        p_resp = await self.private_client.place_order(
            inst_id=entry_order.inst_id,
            td_mode=entry_order.td_mode,
            side=close_side,
            ord_type="market",
            sz=str(pos_sz),
            cl_ord_id=cl_id,
            px=None,
            pos_side=entry_order.pos_side,
            reduce_only=True,
        )
        after_ts = int(self._clock())
        if is_ambiguous_place_error(p_resp):
            self.store.update_order_by_cl_ord_id(
                cl_id,
                now_ts=after_ts,
                order_updates={
                    "exchange_state": "unknown",
                    "last_error_code": p_resp.s_code or p_resp.code or "TRANSPORT",
                    "last_error_msg": self._safe_err(p_resp.s_msg or p_resp.msg),
                },
            )
            return False
        if not p_resp.ok:
            self.store.update_order_by_cl_ord_id(
                cl_id,
                now_ts=after_ts,
                order_updates={
                    "exchange_state": "rejected",
                    "last_error_code": p_resp.s_code or p_resp.code or "REJECTED",
                    "last_error_msg": self._safe_err(p_resp.s_msg or p_resp.msg),
                },
            )
            return False
        ord_id = str(p_resp.data[0].get("ordId", "") or "").strip() or None
        self.store.update_order_by_cl_ord_id(
            cl_id,
            now_ts=after_ts,
            order_updates={"ord_id": ord_id, "exchange_state": "live"},
        )
        await self._sync_regular_child_order(
            self.store.get_order_by_cl_ord_id(cl_id) or em_order,
            entry_order.inst_id,
        )
        return True

    async def _ensure_tp_ladder(
        self,
        intent: ExecutionIntent,
        entry_order: ExecutionOrder,
        spec: Any,
        avg_px: Decimal,
        pos_sz: Decimal,
        tp_gen: int,
    ) -> tuple[bool, bool]:
        """
        Cancel any prior-generation TPs and place/heal missing TP legs for `G{tp_gen}`.
        Returns `(any_updated, all_verified)`.
        """
        orders = self.store.list_orders(intent.signal_key)
        any_updated = False
        all_verified = True
        close_side = "sell" if entry_order.side.lower() == "buy" else "buy"

        # 1. Cancel prior generation non-terminal TPs first
        old_tp_pending = False
        for o in orders:
            gen = _parse_tp_generation_from_role(o.role)
            if gen is not None and gen < tp_gen and o.exchange_state not in TERMINAL_REGULAR_ORDER_STATES:
                synced, terminated = await self._cancel_and_verify_regular_order(o)
                any_updated = True
                if not terminated:
                    old_tp_pending = True
                    all_verified = False
        if old_tp_pending:
            return any_updated, False

        # 2. Inspect current-generation TPs already created
        cur_gen_by_prefix: dict[str, ExecutionOrder] = {}
        any_cur_gen_filled = False
        for o in self.store.list_orders(intent.signal_key):
            gen = _parse_tp_generation_from_role(o.role)
            if gen == tp_gen:
                prefix = o.role.split("_", 1)[0]
                cur_gen_by_prefix[prefix] = o
                filled_d = parse_non_negative_decimal(o.filled_sz) or Decimal("0")
                if filled_d > Decimal("0") or o.exchange_state == "filled":
                    any_cur_gen_filled = True

        # If a leg in this generation is unknown/submitting, do not place duplicates before Step A syncs it
        for prefix, existing in cur_gen_by_prefix.items():
            if existing.exchange_state in ("submitting", "unknown"):
                return any_updated, False

        ladder = build_tp_ladder_for_position(
            spec=spec,
            direction=intent.direction,
            avg_entry_px=avg_px,
            position_contracts=pos_sz,
            tp_tiers=self.config.tp_tiers,
            tp_pcts=self.config.tp_pcts,
        )
        if not ladder:
            return any_updated, False

        # If some TPs in G{tp_gen} already filled (e.g. TP1 partial/full on crash recovery), size only unplaced legs over remaining pos_sz
        if any_cur_gen_filled:
            missing_legs = [leg for leg in ladder if leg[0] not in cur_gen_by_prefix]
            if not missing_legs:
                return any_updated, all_verified
            # Rebalance remaining pos_sz proportionally across missing legs using first missing leg as TP1/etc.
            live_covered_sz = sum(
                parse_non_negative_decimal(o.sz) or Decimal("0")
                for o in cur_gen_by_prefix.values()
                if o.exchange_state in ("live", "partially_filled")
            )
            uncovered_sz = pos_sz - live_covered_sz
            if uncovered_sz < spec.min_sz:
                return any_updated, all_verified
            if len(missing_legs) == 1:
                legs_to_place = [(missing_legs[0][0], missing_legs[0][1], uncovered_sz)]
            else:
                # 2 remaining legs: TP2 + TP3
                from execution.sizing import floor_to_step
                rem_first = floor_to_step(uncovered_sz * Decimal("0.58"), spec.lot_sz)
                rem_last = (uncovered_sz - rem_first).normalize()
                if rem_first >= spec.min_sz and rem_last >= spec.min_sz and (rem_first + rem_last) == uncovered_sz:
                    legs_to_place = [
                        (missing_legs[0][0], missing_legs[0][1], rem_first),
                        (missing_legs[-1][0], missing_legs[-1][1], rem_last),
                    ]
                else:
                    legs_to_place = [(missing_legs[-1][0], missing_legs[-1][1], uncovered_sz)]
        else:
            legs_to_place = ladder

        for prefix, tp_px, tp_sz in legs_to_place:
            existing = cur_gen_by_prefix.get(prefix)
            if existing is not None and existing.exchange_state in ("live", "partially_filled", "filled"):
                continue
            role = f"{prefix}_G{tp_gen}"
            # Keep deterministic clOrdId on initial placement; only suffix if rejected/canceled before fill
            if existing is None or existing.exchange_state == "not_found":
                cl_id = existing.cl_ord_id if existing is not None else make_client_order_id(intent.signal_key, role)
            else:
                continue

            now_ts = int(self._clock())
            if existing is None:
                row_ord, _ = self.store.upsert_child_order(
                    intent_id=intent.intent_id or 0,
                    signal_key=intent.signal_key,
                    role=role,
                    order_data={
                        "inst_id": entry_order.inst_id,
                        "cl_ord_id": cl_id,
                        "side": close_side,
                        "pos_side": entry_order.pos_side,
                        "ord_type": "limit",
                        "td_mode": entry_order.td_mode,
                        "px": str(tp_px),
                        "sz": str(tp_sz),
                        "exchange_state": "submitting",
                    },
                    now_ts=now_ts,
                )
            else:
                row_ord = self.store.update_order_by_cl_ord_id(
                    cl_id,
                    now_ts=now_ts,
                    order_updates={
                        "px": str(tp_px),
                        "sz": str(tp_sz),
                        "exchange_state": "submitting",
                        "last_error_code": None,
                        "last_error_msg": None,
                    },
                ) or existing

            p_resp = await self.private_client.place_order(
                inst_id=entry_order.inst_id,
                td_mode=entry_order.td_mode,
                side=close_side,
                ord_type="limit",
                sz=str(tp_sz),
                cl_ord_id=cl_id,
                px=str(tp_px),
                pos_side=entry_order.pos_side,
                reduce_only=True,
            )
            after_ts = int(self._clock())
            any_updated = True
            if is_ambiguous_place_error(p_resp):
                self.store.update_order_by_cl_ord_id(
                    cl_id,
                    now_ts=after_ts,
                    order_updates={
                        "exchange_state": "unknown",
                        "last_error_code": p_resp.s_code or p_resp.code or "TRANSPORT",
                        "last_error_msg": self._safe_err(p_resp.s_msg or p_resp.msg),
                    },
                )
                all_verified = False
                continue
            if not p_resp.ok:
                self.store.update_order_by_cl_ord_id(
                    cl_id,
                    now_ts=after_ts,
                    order_updates={
                        "exchange_state": "rejected",
                        "last_error_code": p_resp.s_code or p_resp.code or "REJECTED",
                        "last_error_msg": self._safe_err(p_resp.s_msg or p_resp.msg),
                    },
                )
                all_verified = False
                continue
            ord_id = str(p_resp.data[0].get("ordId", "") or "").strip() or None
            self.store.update_order_by_cl_ord_id(
                cl_id,
                now_ts=after_ts,
                order_updates={"ord_id": ord_id, "exchange_state": "live"},
                event_type="TP_ORDER_PLACED",
                details={"role": role, "px": str(tp_px), "sz": str(tp_sz), "ord_id": ord_id},
            )
            _ = row_ord

        return any_updated, all_verified

    async def sync_and_manage_filled_intent(
        self,
        intent: ExecutionIntent,
        positions_data: Sequence[Mapping[str, Any]],
        pending_cl_ids: set[str],
        pending_algo_cl_ids: set[str],
    ) -> tuple[str, bool, bool]:
        """
        Synchronize child orders, manage TP/BE_SL/DCA lifecycle, or run full cleanup when pos == 0.
        Returns `(outcome, closed_now, position_mutated)`.
        """
        entry_order = self.store.get_entry_order(intent.signal_key)
        if entry_order is None:
            return RECON_UNVERIFIED, False, False

        any_updated = False
        all_verified = True
        pos_mutated = False

        # Step A: Sync all non-terminal regular child orders & BE_SL algo order
        for o in self.store.list_orders(intent.signal_key):
            if o.role == "ENTRY":
                continue
            if o.ord_type == "conditional":
                if o.exchange_state not in TERMINAL_ALGO_ORDER_STATES:
                    _, upd, ver = await self._sync_algo_order(o)
                    any_updated = any_updated or upd
                    all_verified = all_verified and ver
            else:
                if o.exchange_state not in TERMINAL_REGULAR_ORDER_STATES:
                    _, upd, ver = await self._sync_regular_child_order(o, entry_order.inst_id)
                    any_updated = any_updated or upd
                    all_verified = all_verified and ver

        refreshed_orders = self.store.list_orders(intent.signal_key)
        pos_sz = find_matching_position_sz(
            positions_data,
            entry_order.inst_id,
            entry_order.side,
            entry_order.pos_side,
            td_mode=entry_order.td_mode,
        )
        if pos_sz is None:
            return RECON_UNVERIFIED, False, False

        # Step B: Initialize/update position state & detect TP1 fill lock
        pos_state: dict[str, Any] = dict(intent.position_state or {})
        spec = await self.okx_public.get_spec(intent.asset)
        pos_avg_px = find_matching_position_avg_px(
            positions_data,
            entry_order.inst_id,
            entry_order.side,
            entry_order.pos_side,
            td_mode=entry_order.td_mode,
        )
        entry_avg_px = parse_non_negative_decimal(entry_order.avg_px)
        planned_px = parse_non_negative_decimal(intent.planned_entry)
        prev_known_avg = parse_non_negative_decimal(pos_state.get("last_known_avg_px"))
        active_avg_px = (
            pos_avg_px
            or prev_known_avg
            or (entry_avg_px if (entry_avg_px is not None and entry_avg_px > Decimal("0")) else None)
            or planned_px
            or Decimal("0")
        )

        entry_filled_dec = parse_non_negative_decimal(entry_order.filled_sz) or parse_non_negative_decimal(entry_order.sz) or Decimal("0")
        if "initial_entry_avg_px" not in pos_state and active_avg_px > Decimal("0"):
            pos_state["initial_entry_avg_px"] = str(active_avg_px)
        if "initial_entry_notional" not in pos_state and spec is not None and active_avg_px > Decimal("0") and entry_filled_dec > Decimal("0"):
            pos_state["initial_entry_notional"] = str((active_avg_px * entry_filled_dec * spec.ct_val).normalize())
        pos_state.setdefault("tp_generation", 0)
        pos_state.setdefault("dca_count", 0)
        pos_state.setdefault("dca_locked", False)
        pos_state.setdefault("be_sl_active", False)
        pos_state.setdefault("dca_trigger_reset", True)
        pos_state.setdefault("last_dca_candle_ts", 0)
        if active_avg_px > Decimal("0"):
            pos_state["last_known_avg_px"] = str(active_avg_px)

        # Self-heal dca_count & tp_generation if a DCA order filled right before a restart
        filled_dca_nums: list[int] = []
        for o in refreshed_orders:
            if o.role.startswith("DCA_"):
                d_fill = parse_non_negative_decimal(o.filled_sz) or Decimal("0")
                if o.exchange_state == "filled" or d_fill > Decimal("0"):
                    try:
                        filled_dca_nums.append(int(o.role.split("_", 1)[1]))
                    except (ValueError, IndexError):
                        pass
        max_filled_dca = max(filled_dca_nums, default=0)
        if max_filled_dca > int(pos_state.get("dca_count", 0)):
            pos_state["dca_count"] = max_filled_dca
            pos_state["tp_generation"] = max(int(pos_state.get("tp_generation", 0)), max_filled_dca)
            pos_state["dca_trigger_reset"] = False
            any_updated = True

        tp1_filled_seen = any(
            o.role.startswith("TP1_")
            and (
                o.exchange_state == "filled"
                or (parse_non_negative_decimal(o.filled_sz) or Decimal("0")) > Decimal("0")
            )
            for o in refreshed_orders
        )
        if tp1_filled_seen and not pos_state.get("dca_locked"):
            pos_state["dca_locked"] = True
            be_raw = pos_avg_px or prev_known_avg or active_avg_px
            if spec is not None and be_raw > Decimal("0"):
                pos_state["be_sl_price"] = str(round_to_tick(be_raw, spec.tick_sz))
            elif be_raw > Decimal("0"):
                pos_state["be_sl_price"] = str(be_raw)
            self.store.update_position_state(
                intent.signal_key,
                pos_state,
                now_ts=int(self._clock()),
                event_type="TP1_DCA_LOCKED",
                details={"be_sl_price": pos_state.get("be_sl_price")},
            )
            any_updated = True

        # Step C: Position Closed (pos_sz == 0) -> Mandatory Child-Order Cleanup before CLOSED_EXCHANGE
        if pos_sz <= Decimal("0"):
            if entry_order.cl_ord_id in pending_cl_ids:
                return (RECON_UPDATED if any_updated else RECON_VERIFIED if all_verified else RECON_UNVERIFIED), False, False

            rem_pending_cl = set(pending_cl_ids)
            rem_pending_algo = set(pending_algo_cl_ids)
            for o in refreshed_orders:
                if o.role == "ENTRY":
                    continue
                if o.ord_type == "conditional":
                    if o.exchange_state not in TERMINAL_ALGO_ORDER_STATES or o.cl_ord_id in rem_pending_algo:
                        _, terminated = await self._cancel_and_verify_algo_order(o)
                        any_updated = True
                        if terminated:
                            rem_pending_algo.discard(o.cl_ord_id)
                            pos_mutated = True
                        else:
                            all_verified = False
                else:
                    if o.exchange_state not in TERMINAL_REGULAR_ORDER_STATES or o.cl_ord_id in rem_pending_cl:
                        _, terminated = await self._cancel_and_verify_regular_order(o)
                        any_updated = True
                        if terminated:
                            rem_pending_cl.discard(o.cl_ord_id)
                            pos_mutated = True
                        else:
                            all_verified = False

            latest_orders = self.store.list_orders(intent.signal_key)
            has_open_child = any(
                (
                    o.role != "ENTRY"
                    and (
                        (o.ord_type == "conditional" and (o.exchange_state not in TERMINAL_ALGO_ORDER_STATES or o.cl_ord_id in rem_pending_algo))
                        or (o.ord_type != "conditional" and (o.exchange_state not in TERMINAL_REGULAR_ORDER_STATES or o.cl_ord_id in rem_pending_cl))
                    )
                )
                for o in latest_orders
            )
            if has_open_child or not all_verified:
                pos_state["cleanup_pending"] = True
                self.store.update_position_state(intent.signal_key, pos_state, now_ts=int(self._clock()))
                return (RECON_UNVERIFIED if not all_verified else RECON_UPDATED if any_updated else RECON_VERIFIED), False, pos_mutated

            # Determine close reason cleanly
            be_sl_hit = any(
                (o.role == "BE_SL" and o.exchange_state == "effective")
                or (o.role == "BE_SL_EMERGENCY" and (parse_non_negative_decimal(o.filled_sz) or Decimal("0")) > Decimal("0"))
                for o in latest_orders
            )
            tp3_hit = any(o.role.startswith("TP3_") and o.exchange_state == "filled" for o in latest_orders)
            close_reason = "CLOSED_BE_SL" if be_sl_hit else ("CLOSED_TP3" if tp3_hit else "POSITION_CLOSED_ON_EXCHANGE")

            pos_state["cleanup_pending"] = False
            self.store.update_position_state(intent.signal_key, pos_state, now_ts=int(self._clock()))
            self.store.transition_intent_and_order(
                signal_key=intent.signal_key,
                new_status="CLOSED_EXCHANGE",
                reason_code=close_reason,
                event_type="EXCHANGE_POSITION_CLOSED",
                now_ts=int(self._clock()),
                details={"inst_id": entry_order.inst_id, "close_reason": close_reason},
                allowed_from_statuses=("FILLED",),
            )
            return RECON_UPDATED, True, True

        # Step D: Position Open (pos_sz > 0)
        if spec is None or active_avg_px <= Decimal("0"):
            return RECON_UNVERIFIED, False, False

        self.store.update_position_state(intent.signal_key, pos_state, now_ts=int(self._clock()))

        # Check emergency closure state first
        if pos_state.get("be_sl_emergency"):
            return (RECON_UPDATED if any_updated else RECON_VERIFIED if all_verified else RECON_UNVERIFIED), False, pos_mutated

        # 1) On-exchange Breakeven SL placement (when TP1 has filled, NEVER blocked by kill-switch)
        if pos_state.get("dca_locked") and not pos_state.get("be_sl_active"):
            be_existing = self.store.get_order_by_role(intent.signal_key, "BE_SL")
            if be_existing is not None and be_existing.exchange_state in ("live", "effective"):
                pos_state["be_sl_active"] = True
                self.store.update_position_state(intent.signal_key, pos_state, now_ts=int(self._clock()))
                any_updated = True
            elif be_existing is None or be_existing.exchange_state in ("not_found", "rejected"):
                sl_px = round_to_tick(Decimal(str(pos_state.get("be_sl_price") or active_avg_px)), spec.tick_sz)
                ticker = await self.okx_public.get_ticker(intent.asset)
                already_breached = False
                if ticker is not None:
                    if intent.direction == "BUY" and ticker.bid <= sl_px:
                        already_breached = True
                    elif intent.direction == "SELL" and ticker.ask >= sl_px:
                        already_breached = True

                if already_breached:
                    await self._trigger_be_sl_emergency(intent, entry_order, pos_sz, pos_state, "BE_SL_PRICE_ALREADY_BREACHED")
                    return RECON_UPDATED, False, True

                close_side = "sell" if entry_order.side.lower() == "buy" else "buy"
                algo_cl_id = make_client_order_id(intent.signal_key, "BE_SL")
                await self._reopen_or_upsert_order(
                    intent,
                    "BE_SL",
                    {
                        "inst_id": entry_order.inst_id,
                        "cl_ord_id": algo_cl_id,
                        "side": close_side,
                        "pos_side": entry_order.pos_side,
                        "ord_type": "conditional",
                        "td_mode": entry_order.td_mode,
                        "px": str(sl_px),
                        "sz": str(pos_sz),
                        "exchange_state": "submitting",
                    },
                    now_ts=int(self._clock()),
                )
                sl_resp = await self.private_client.place_algo_order(
                    inst_id=entry_order.inst_id,
                    td_mode=entry_order.td_mode,
                    side=close_side,
                    sz=str(pos_sz),
                    sl_trigger_px=str(sl_px),
                    algo_cl_ord_id=algo_cl_id,
                    sl_ord_px="-1",
                    sl_trigger_px_type=self.config.sl_trigger_px_type,
                    reduce_only=True,
                    pos_side=entry_order.pos_side,
                )
                after_sl_ts = int(self._clock())
                any_updated = True
                pos_mutated = True
                err_code = sl_resp.s_code or sl_resp.code
                if sl_resp.ok:
                    algo_id = str(sl_resp.data[0].get("algoId", "") or "").strip() or None
                    self.store.update_order_by_cl_ord_id(
                        algo_cl_id,
                        now_ts=after_sl_ts,
                        order_updates={"ord_id": algo_id, "exchange_state": "live"},
                        event_type="BE_SL_PLACED",
                        details={"algo_cl_ord_id": algo_cl_id, "algo_id": algo_id, "sl_px": str(sl_px), "sz": str(pos_sz)},
                    )
                    pos_state["be_sl_active"] = True
                    self.store.update_position_state(intent.signal_key, pos_state, now_ts=after_sl_ts)
                elif err_code in IMMEDIATE_SL_BREACH_CODES:
                    self.store.update_order_by_cl_ord_id(
                        algo_cl_id,
                        now_ts=after_sl_ts,
                        order_updates={
                            "exchange_state": "rejected",
                            "last_error_code": err_code,
                            "last_error_msg": self._safe_err(sl_resp.s_msg or sl_resp.msg),
                        },
                    )
                    await self._trigger_be_sl_emergency(intent, entry_order, pos_sz, pos_state, f"BE_SL_REJECT_{err_code}")
                    return RECON_UPDATED, False, True
                elif is_timeout_or_transport(sl_resp):
                    self.store.update_order_by_cl_ord_id(
                        algo_cl_id,
                        now_ts=after_sl_ts,
                        order_updates={
                            "exchange_state": "unknown",
                            "last_error_code": err_code or "TRANSPORT",
                            "last_error_msg": self._safe_err(sl_resp.s_msg or sl_resp.msg),
                        },
                    )
                    all_verified = False
                else:
                    self.store.update_order_by_cl_ord_id(
                        algo_cl_id,
                        now_ts=after_sl_ts,
                        order_updates={
                            "exchange_state": "rejected",
                            "last_error_code": err_code or "REJECTED",
                            "last_error_msg": self._safe_err(sl_resp.s_msg or sl_resp.msg),
                        },
                    )
                    all_verified = False
            else:
                all_verified = False

        # 2) Ensure 3 TP reduceOnly ladder for current tp_generation (NEVER blocked by kill-switch)
        tp_gen = int(pos_state.get("tp_generation", 0))
        tp_upd, tp_ver = await self._ensure_tp_ladder(intent, entry_order, spec, active_avg_px, pos_sz, tp_gen)
        any_updated = any_updated or tp_upd
        all_verified = all_verified and tp_ver
        pos_mutated = pos_mutated or tp_upd

        # 3) Capped DCA evaluation (only on fresh closed candle when eligible & kill-switch OFF)
        pending_candle = pos_state.get("pending_dca_candle")
        if isinstance(pending_candle, Mapping):
            dca_mut, dca_upd, dca_ver = await self._evaluate_dca_on_candle(
                intent=intent,
                entry_order=entry_order,
                spec=spec,
                active_avg_px=active_avg_px,
                pos_state=pos_state,
                candle=pending_candle,
            )
            any_updated = any_updated or dca_upd
            all_verified = all_verified and dca_ver
            pos_mutated = pos_mutated or dca_mut

        outcome = RECON_UPDATED if any_updated else (RECON_VERIFIED if all_verified else RECON_UNVERIFIED)
        return outcome, False, pos_mutated

    async def _evaluate_dca_on_candle(
        self,
        intent: ExecutionIntent,
        entry_order: ExecutionOrder,
        spec: Any,
        active_avg_px: Decimal,
        pos_state: dict[str, Any],
        candle: Mapping[str, Any],
    ) -> tuple[bool, bool, bool]:
        """Evaluate closed candle OHLC for DCA trigger + hysteresis, returning (pos_mutated, any_updated, verified)."""
        c_ts = int(candle.get("ts", 0))
        c_open = parse_finite_decimal(candle.get("open"))
        c_high = parse_finite_decimal(candle.get("high"))
        c_low = parse_finite_decimal(candle.get("low"))
        c_close = parse_finite_decimal(candle.get("close"))
        if c_ts <= 0 or c_open is None or c_high is None or c_low is None or c_close is None:
            pos_state.pop("pending_dca_candle", None)
            self.store.update_position_state(intent.signal_key, pos_state, now_ts=int(self._clock()))
            return False, True, True

        def _finish_candle(reset_source_avg: Decimal, did_update: bool = True, verified: bool = True, mutated: bool = False) -> tuple[bool, bool, bool]:
            # Update hysteresis against current avg entry at close of bar
            move_pct = self.config.dca_margin_loss_trigger / self.config.leverage
            if intent.direction == "BUY":
                trig_close = reset_source_avg * (Decimal("1") - move_pct)
                if c_close > trig_close:
                    pos_state["dca_trigger_reset"] = True
            else:
                trig_close = reset_source_avg * (Decimal("1") + move_pct)
                if c_close < trig_close:
                    pos_state["dca_trigger_reset"] = True
            pos_state.pop("pending_dca_candle", None)
            self.store.update_position_state(intent.signal_key, pos_state, now_ts=int(self._clock()))
            return mutated, did_update, verified

        dca_count = int(pos_state.get("dca_count", 0))
        has_inflight_dca = any(
            o.role.startswith("DCA_") and o.exchange_state not in TERMINAL_REGULAR_ORDER_STATES
            for o in self.store.list_orders(intent.signal_key)
        )
        if (
            self.config.kill_switch
            or pos_state.get("dca_locked")
            or dca_count >= int(self.config.max_dca_per_position)
            or has_inflight_dca
            or int(pos_state.get("last_dca_candle_ts", 0)) == c_ts
            or not bool(pos_state.get("dca_trigger_reset", True))
        ):
            return _finish_candle(active_avg_px)

        move_pct = self.config.dca_margin_loss_trigger / self.config.leverage
        if intent.direction == "BUY":
            trig_px = round_to_tick(active_avg_px * (Decimal("1") - move_pct), spec.tick_sz)
            gap_hit = c_open <= trig_px
            low_hit = c_low <= trig_px
            hit = gap_hit or low_hit
            exec_ref_px = c_open if gap_hit else trig_px
        else:
            trig_px = round_to_tick(active_avg_px * (Decimal("1") + move_pct), spec.tick_sz)
            gap_hit = c_open >= trig_px
            high_hit = c_high >= trig_px
            hit = gap_hit or high_hit
            exec_ref_px = c_open if gap_hit else trig_px

        if not hit:
            return _finish_candle(active_avg_px)

        # Invariant [R6]: Mandatory pre-DCA live TP1 check to eliminate TP1-vs-DCA race!
        tp_gen = int(pos_state.get("tp_generation", 0))
        tp1_order = self.store.get_order_by_role(intent.signal_key, f"TP1_G{tp_gen}")
        if tp1_order is not None:
            synced_tp1, _, tp1_ver = await self._sync_regular_child_order(tp1_order, entry_order.inst_id)
            if not tp1_ver:
                return False, False, False
            tp1_fill = parse_non_negative_decimal(synced_tp1.filled_sz) or Decimal("0")
            if synced_tp1.exchange_state == "filled" or tp1_fill > Decimal("0"):
                pos_state["dca_locked"] = True
                if "be_sl_price" not in pos_state:
                    pos_state["be_sl_price"] = str(round_to_tick(active_avg_px, spec.tick_sz))
                pos_state.pop("pending_dca_candle", None)
                self.store.update_position_state(
                    intent.signal_key,
                    pos_state,
                    now_ts=int(self._clock()),
                    event_type="DCA_ABORTED_TP1_FILLED",
                )
                return False, True, True

        init_notional = parse_non_negative_decimal(pos_state.get("initial_entry_notional"))
        if init_notional is None or init_notional <= Decimal("0"):
            return _finish_candle(active_avg_px)

        dca_qty = compute_dca_order_qty(spec, init_notional, self.config.dca_notional_pct, exec_ref_px)
        if dca_qty is None:
            return _finish_candle(active_avg_px)

        # Available USDT balance check before submitting DCA
        bal_resp = await self.private_client.get_balance("USDT")
        if not bal_resp.ok or not bal_resp.data:
            return False, False, False
        avail_usdt = Decimal("0")
        for item in bal_resp.data[0].get("details", []):
            if str(item.get("ccy", "") or "").strip().upper() == "USDT":
                avail_usdt = parse_non_negative_decimal(item.get("availBal")) or Decimal("0")
                break
        dca_notional = dca_qty * exec_ref_px * spec.ct_val
        req_margin = (dca_notional / self.config.leverage) * Decimal("1.05")
        if avail_usdt < req_margin:
            pos_state["dca_trigger_reset"] = False
            self.store.update_position_state(
                intent.signal_key,
                pos_state,
                now_ts=int(self._clock()),
                event_type="DCA_REJECTED_INSUFFICIENT_FUNDS",
                details={"avail_usdt": str(avail_usdt), "required_usdt": str(req_margin)},
            )
            return _finish_candle(active_avg_px)

        # Commit-Before-Submit DCA_{k}
        next_k = dca_count + 1
        dca_role = f"DCA_{next_k}"
        dca_cl_id = make_client_order_id(intent.signal_key, dca_role)
        now_ts = int(self._clock())
        dca_order, created = self.store.upsert_child_order(
            intent_id=intent.intent_id or 0,
            signal_key=intent.signal_key,
            role=dca_role,
            order_data={
                "inst_id": entry_order.inst_id,
                "cl_ord_id": dca_cl_id,
                "side": entry_order.side,
                "pos_side": entry_order.pos_side,
                "ord_type": "market",
                "td_mode": entry_order.td_mode,
                "px": None,
                "sz": str(dca_qty),
                "exchange_state": "submitting",
            },
            now_ts=now_ts,
            event_type="DCA_SUBMITTING",
            details={"dca_index": next_k, "sz": str(dca_qty), "trigger_px": str(exec_ref_px)},
        )
        if not created:
            return _finish_candle(active_avg_px)

        p_resp = await self.private_client.place_order(
            inst_id=entry_order.inst_id,
            td_mode=entry_order.td_mode,
            side=entry_order.side,
            ord_type="market",
            sz=str(dca_qty),
            cl_ord_id=dca_cl_id,
            px=None,
            pos_side=entry_order.pos_side,
            reduce_only=False,
        )
        after_ts = int(self._clock())
        if is_ambiguous_place_error(p_resp):
            self.store.update_order_by_cl_ord_id(
                dca_cl_id,
                now_ts=after_ts,
                order_updates={
                    "exchange_state": "unknown",
                    "last_error_code": p_resp.s_code or p_resp.code or "TRANSPORT",
                    "last_error_msg": self._safe_err(p_resp.s_msg or p_resp.msg),
                },
            )
            pos_state.pop("pending_dca_candle", None)
            self.store.update_position_state(intent.signal_key, pos_state, now_ts=after_ts)
            return False, True, False
        if not p_resp.ok:
            self.store.update_order_by_cl_ord_id(
                dca_cl_id,
                now_ts=after_ts,
                order_updates={
                    "exchange_state": "rejected",
                    "last_error_code": p_resp.s_code or p_resp.code or "REJECTED",
                    "last_error_msg": self._safe_err(p_resp.s_msg or p_resp.msg),
                },
            )
            return _finish_candle(active_avg_px)

        ord_id = str(p_resp.data[0].get("ordId", "") or "").strip() or None
        self.store.update_order_by_cl_ord_id(
            dca_cl_id,
            now_ts=after_ts,
            order_updates={"ord_id": ord_id, "exchange_state": "live"},
        )
        synced_dca, _, ver = await self._sync_regular_child_order(
            self.store.get_order_by_cl_ord_id(dca_cl_id) or dca_order,
            entry_order.inst_id,
        )
        if not ver:
            pos_state.pop("pending_dca_candle", None)
            self.store.update_position_state(intent.signal_key, pos_state, now_ts=int(self._clock()))
            return True, True, False

        dca_fill_sz = parse_non_negative_decimal(synced_dca.filled_sz) or Decimal("0")
        if dca_fill_sz <= Decimal("0"):
            return _finish_candle(active_avg_px)

        # Confirmed DCA fill: update counters, refresh exchange pos/avgPx, roll over TP generation
        pos_state["dca_count"] = next_k
        pos_state["last_dca_candle_ts"] = c_ts
        pos_state["dca_trigger_reset"] = False
        pos_state["tp_generation"] = next_k

        pos_refresh = await self.private_client.get_positions(inst_type="SWAP", inst_id=entry_order.inst_id)
        new_avg_px = active_avg_px
        new_pos_sz: Optional[Decimal] = None
        if pos_refresh.ok:
            new_pos_sz = find_matching_position_sz(
                pos_refresh.data,
                entry_order.inst_id,
                entry_order.side,
                entry_order.pos_side,
                td_mode=entry_order.td_mode,
            )
            refreshed_avg = find_matching_position_avg_px(
                pos_refresh.data,
                entry_order.inst_id,
                entry_order.side,
                entry_order.pos_side,
                td_mode=entry_order.td_mode,
            )
            if refreshed_avg is not None:
                new_avg_px = refreshed_avg
                pos_state["last_known_avg_px"] = str(new_avg_px)

        _finish_candle(new_avg_px, mutated=True)
        if new_pos_sz is not None and new_pos_sz > Decimal("0"):
            await self._ensure_tp_ladder(intent, entry_order, spec, new_avg_px, new_pos_sz, next_k)
        return True, True, True
