"""X5-DCA Position Lifecycle Manager for Phase 3 TESTNET (3 TP reduceOnly, capped DCA, BE SL, cleanup)."""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Optional, Sequence

from execution.models import (
    ExecutionConfig,
    ExecutionIntent,
    ExecutionOrder,
    is_equity_floor_breached,
    make_client_order_id,
)
from execution.okx_private import (
    OKXApiResponse,
    OKXPrivateClient,
    extract_usdt_balance_snapshot,
    redact_okx_secrets,
)
from execution.okx_specs import OKXPublicClient
from execution.sizing import (
    build_tp_ladder_for_position,
    compute_dca_order_qty,
    floor_to_step,
    format_decimal_plain,
    round_to_tick,
)
from execution.store import ExecutionStore

logger = logging.getLogger("IndicatorEngine.Execution.Position")

RECON_UPDATED = "UPDATED"
RECON_VERIFIED = "VERIFIED"
RECON_UNVERIFIED = "UNVERIFIED"

TERMINAL_REGULAR_ORDER_STATES = frozenset({"filled", "canceled", "rejected", "not_found"})
TERMINAL_ALGO_ORDER_STATES = frozenset({"effective", "canceled", "order_failed", "rejected", "not_found"})
VALID_OKX_ORDER_STATES = frozenset({"live", "partially_filled", "filled", "canceled", "mmp_canceled"})
VALID_OKX_ALGO_STATES = frozenset({"live", "pause", "effective", "canceled", "order_failed", "partially_effective"})
ACTIVE_ALGO_ORDER_STATES = frozenset({"live", "pause", "partially_effective"})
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
    avg_px = format_decimal_plain(avg_dec) if (avg_dec is not None and avg_dec > Decimal("0")) else None
    ord_id_raw = str(row.get("ordId", "") or "").strip()
    return {
        "ord_id": ord_id_raw or None,
        "state": norm_state,
        "acc_fill_sz": acc_fill,
        "filled_sz_str": format_decimal_plain(acc_fill),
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
        "actual_sz_str": format_decimal_plain(actual_sz) if actual_sz is not None else None,
        "actual_px_str": format_decimal_plain(actual_px) if (actual_px is not None and actual_px > Decimal("0")) else None,
    }


def find_matching_position_sz(
    positions: Sequence[Mapping[str, Any]],
    inst_id: str,
    side: str,
    pos_side: Optional[str],
    td_mode: str = "isolated",
) -> Optional[Decimal]:
    """Sum matching exchange position contract sizes for (instId, side/posSide, tdMode)."""
    side_norm = str(side or "").strip().lower()
    exp_ps = str(pos_side or "").strip().lower() or None
    exp_mgn = str(td_mode or "isolated").strip().lower()
    total = Decimal("0")
    for row in positions:
        if str(row.get("instId", "") or "").strip() != inst_id:
            continue
        pos_dec = parse_finite_decimal(row.get("pos"))
        if pos_dec is None:
            return None
        if abs(pos_dec) == Decimal("0"):
            continue
        if str(row.get("mgnMode", "") or "").strip().lower() != exp_mgn:
            continue
        row_ps = str(row.get("posSide", "") or "").strip().lower()
        if exp_ps in ("long", "short"):
            if row_ps == exp_ps:
                total += abs(pos_dec)
        elif row_ps in ("", "net"):
            if (side_norm == "buy" and pos_dec > 0) or (side_norm == "sell" and pos_dec < 0):
                total += abs(pos_dec)
    return total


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


def _collect_pending_candles(pos_state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Read normalized chronological queue of pending closed candles from `position_state`."""
    candles: dict[int, dict[str, Any]] = {}
    legacy = pos_state.get("pending_dca_candle")
    if isinstance(legacy, Mapping) and int(legacy.get("ts", 0) or 0) > 0:
        candles[int(legacy["ts"])] = dict(legacy)
    for item in (pos_state.get("pending_dca_candles") or []):
        if isinstance(item, Mapping) and int(item.get("ts", 0) or 0) > 0:
            candles[int(item["ts"])] = dict(item)
    return [candles[ts] for ts in sorted(candles)]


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

    async def _prepare_retryable_child_order(
        self,
        intent: ExecutionIntent,
        role: str,
        order_data: Mapping[str, Any],
        now_ts: int,
        allow_new_suffix_states: tuple[str, ...] = (),
        event_type: str = "",
        details: Optional[dict[str, Any]] = None,
    ) -> tuple[ExecutionOrder, bool]:
        """
        Single Commit-Before-Submit helper for regular & algo child orders:
        - If absent: insert row with deterministic `make_client_order_id(signal_key, role)`.
        - If `not_found`/`rejected`: atomically re-arm existing `cl_ord_id` back to `'submitting'`.
        - If `allow_new_suffix_states` matches (e.g. `canceled`/`order_failed` on `BE_SL`/`BE_SL_EMERGENCY`/`TP`):
          generate a deterministic retry suffix `role:R{n}` so OKX receives a fresh `clOrdId`/`algoClOrdId`.
        """
        assert intent.intent_id is not None
        existing = self.store.get_order_by_role(intent.signal_key, role)
        if existing is not None:
            if existing.exchange_state in ("not_found", "rejected"):
                updated = self.store.update_order_by_cl_ord_id(
                    existing.cl_ord_id,
                    now_ts=now_ts,
                    order_updates={
                        "ord_id": None,
                        "sz": format_decimal_plain(order_data["sz"]),
                        "px": order_data.get("px"),
                        "exchange_state": "submitting",
                        "last_error_code": None,
                        "last_error_msg": None,
                    },
                    event_type=event_type,
                    details=details,
                )
                return updated or existing, True
            if existing.exchange_state in allow_new_suffix_states:
                prior_attempts = len([o for o in self.store.list_orders(intent.signal_key) if o.role == role])
                retry_cl_id = make_client_order_id(intent.signal_key, f"{role}:R{prior_attempts}")
                new_payload = dict(order_data)
                new_payload["cl_ord_id"] = retry_cl_id
                return self.store.upsert_child_order(
                    intent_id=intent.intent_id,
                    signal_key=intent.signal_key,
                    role=role,
                    order_data=new_payload,
                    now_ts=now_ts,
                    event_type=event_type,
                    details=details,
                )
            return existing, False

        fresh_payload = dict(order_data)
        if not fresh_payload.get("cl_ord_id"):
            fresh_payload["cl_ord_id"] = make_client_order_id(intent.signal_key, role)
        return self.store.upsert_child_order(
            intent_id=intent.intent_id,
            signal_key=intent.signal_key,
            role=role,
            order_data=fresh_payload,
            now_ts=now_ts,
            event_type=event_type,
            details=details,
        )

    async def _sync_regular_child_order(self, order: ExecutionOrder, inst_id: str) -> tuple[ExecutionOrder, bool, bool]:
        """Query OKX for one regular child order. Returns (order, updated, verified)."""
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
        c_resp = await self.private_client.cancel_order(
            inst_id=order.inst_id,
            cl_ord_id=order.cl_ord_id,
            ord_id=order.ord_id,
        )
        cancel_confirmed = c_resp.ok or c_resp.s_code in ("51400", "51603") or c_resp.code == "51603"
        synced, _, verified = await self._sync_regular_child_order(order, order.inst_id)
        if synced.exchange_state == "not_found" and not cancel_confirmed:
            return synced, False
        return synced, verified and (synced.exchange_state in TERMINAL_REGULAR_ORDER_STATES)

    async def _cancel_and_verify_algo_order(self, order: ExecutionOrder) -> tuple[ExecutionOrder, bool]:
        """Cancel a conditional algo order (`BE_SL`) and verify terminal exchange state."""
        item: dict[str, str] = {"instId": order.inst_id, "algoClOrdId": order.cl_ord_id}
        if order.ord_id:
            item["algoId"] = order.ord_id
        c_resp = await self.private_client.cancel_algo_orders([item])
        cancel_confirmed = c_resp.ok or c_resp.s_code in ("51400", "51603") or c_resp.code == "51603"
        synced, _, verified = await self._sync_algo_order(order)
        if synced.exchange_state == "not_found" and not cancel_confirmed:
            return synced, False
        return synced, verified and (synced.exchange_state in TERMINAL_ALGO_ORDER_STATES)

    async def _trigger_be_sl_emergency(
        self,
        intent: ExecutionIntent,
        entry_order: ExecutionOrder,
        pos_sz: Decimal,
        reason: str,
    ) -> bool:
        """Close remaining position immediately via market reduceOnly when breakeven is breached."""
        now_ts = int(self._clock())
        close_side = "sell" if entry_order.side.lower() == "buy" else "buy"
        em_sz_str = format_decimal_plain(pos_sz)
        em_order, created = await self._prepare_retryable_child_order(
            intent,
            "BE_SL_EMERGENCY",
            {
                "inst_id": entry_order.inst_id,
                "side": close_side,
                "pos_side": entry_order.pos_side,
                "ord_type": "market",
                "td_mode": entry_order.td_mode,
                "px": None,
                "sz": em_sz_str,
                "exchange_state": "submitting",
            },
            now_ts=now_ts,
            allow_new_suffix_states=("canceled", "filled"),
            event_type="BE_SL_EMERGENCY_SUBMITTING",
            details={"reason": reason, "sz": em_sz_str},
        )
        cl_id = em_order.cl_ord_id
        self.store.merge_position_state(
            intent.signal_key,
            updates={"be_sl_active": True, "be_sl_emergency": True},
            now_ts=now_ts,
            event_type="BE_SL_EMERGENCY_TRIGGERED",
            reason_code=reason,
            details={"cl_ord_id": cl_id, "sz": em_sz_str},
        )
        if not created:
            return em_order.exchange_state not in ("submitting", "unknown")

        p_resp = await self.private_client.place_order(
            inst_id=entry_order.inst_id,
            td_mode=entry_order.td_mode,
            side=close_side,
            ord_type="market",
            sz=em_sz_str,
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
        _, _, ver = await self._sync_regular_child_order(
            self.store.get_order_by_cl_ord_id(cl_id) or em_order,
            entry_order.inst_id,
        )
        return ver

    async def _ensure_be_protection(
        self,
        intent: ExecutionIntent,
        entry_order: ExecutionOrder,
        spec: Any,
        pos_sz: Decimal,
        pos_avg_px: Optional[Decimal],
        pos_state: dict[str, Any],
    ) -> tuple[bool, bool, bool]:
        """
        Ensure active breakeven protection when `dca_locked` is True and `pos_sz > 0`.
        Verifies live state of `BE_SL` / `BE_SL_EMERGENCY` every cycle (recovers `order_failed`,
        `not_found`, and timed-out emergency closes instead of trusting stale booleans).
        Returns `(any_updated, all_verified, pos_mutated)`.
        """
        any_updated = False
        all_verified = True
        pos_mutated = False

        em_ord = self.store.get_order_by_role(intent.signal_key, "BE_SL_EMERGENCY")
        if em_ord is not None and em_ord.exchange_state in ("submitting", "unknown"):
            return False, False, False

        if pos_state.get("be_sl_emergency"):
            ok_em = await self._trigger_be_sl_emergency(intent, entry_order, pos_sz, "BE_SL_EMERGENCY_RETRY")
            return True, ok_em, True

        be_existing = self.store.get_order_by_role(intent.signal_key, "BE_SL")
        if be_existing is not None and be_existing.exchange_state in ("submitting", "unknown"):
            return False, False, False
        if be_existing is not None and be_existing.exchange_state in ACTIVE_ALGO_ORDER_STATES:
            be_sz_dec = parse_non_negative_decimal(be_existing.sz) or Decimal("0")
            if pos_sz <= be_sz_dec:
                if not pos_state.get("be_sl_active"):
                    self.store.merge_position_state(intent.signal_key, updates={"be_sl_active": True}, now_ts=int(self._clock()))
                    any_updated = True
                return any_updated, True, False
            # [Major 3] Position grew (e.g. concurrent DCA fill after TP1) -> replace undersized BE_SL at full pos_sz
            _, terminated = await self._cancel_and_verify_algo_order(be_existing)
            any_updated = True
            pos_mutated = True
            if not terminated:
                self.store.merge_position_state(intent.signal_key, updates={"be_sl_active": False}, now_ts=int(self._clock()))
                return True, False, True

        # BE_SL is missing, rejected, order_failed, canceled, not_found, or effective while pos_sz > 0
        raw_be = parse_non_negative_decimal(pos_state.get("be_sl_price")) or pos_avg_px
        if raw_be is None or raw_be <= Decimal("0") or spec is None:
            return any_updated, False, False
        sl_px = round_to_tick(raw_be, spec.tick_sz)

        ticker = await self.okx_public.get_ticker(intent.asset)
        already_breached = False
        if ticker is not None:
            if intent.direction == "BUY" and ticker.bid <= sl_px:
                already_breached = True
            elif intent.direction == "SELL" and ticker.ask >= sl_px:
                already_breached = True

        if already_breached:
            ok_em = await self._trigger_be_sl_emergency(intent, entry_order, pos_sz, "BE_SL_PRICE_ALREADY_BREACHED")
            return True, ok_em, True

        close_side = "sell" if entry_order.side.lower() == "buy" else "buy"
        sl_px_str = format_decimal_plain(sl_px)
        be_sz_str = format_decimal_plain(pos_sz)
        be_row, _ = await self._prepare_retryable_child_order(
            intent,
            "BE_SL",
            {
                "inst_id": entry_order.inst_id,
                "side": close_side,
                "pos_side": entry_order.pos_side,
                "ord_type": "conditional",
                "td_mode": entry_order.td_mode,
                "px": sl_px_str,
                "sz": be_sz_str,
                "exchange_state": "submitting",
            },
            now_ts=int(self._clock()),
            allow_new_suffix_states=("canceled", "order_failed", "effective"),
        )
        algo_cl_id = be_row.cl_ord_id
        sl_resp = await self.private_client.place_algo_order(
            inst_id=entry_order.inst_id,
            td_mode=entry_order.td_mode,
            side=close_side,
            sz=be_sz_str,
            sl_trigger_px=sl_px_str,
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
                details={"algo_cl_ord_id": algo_cl_id, "algo_id": algo_id, "sl_px": sl_px_str, "sz": be_sz_str},
            )
            self.store.merge_position_state(
                intent.signal_key,
                updates={"be_sl_active": True, "be_sl_price": sl_px_str},
                now_ts=after_sl_ts,
            )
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
            ok_em = await self._trigger_be_sl_emergency(intent, entry_order, pos_sz, f"BE_SL_REJECT_{err_code}")
            return True, ok_em, True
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
            self.store.merge_position_state(intent.signal_key, updates={"be_sl_active": False}, now_ts=after_sl_ts)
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
            self.store.merge_position_state(intent.signal_key, updates={"be_sl_active": False}, now_ts=after_sl_ts)
            all_verified = False

        return any_updated, all_verified, pos_mutated

    async def _ensure_tp_ladder(
        self,
        intent: ExecutionIntent,
        entry_order: ExecutionOrder,
        spec: Any,
        avg_px: Optional[Decimal],
        pos_sz: Decimal,
        tp_gen: int,
    ) -> tuple[bool, bool]:
        """
        Cancel any prior-generation TPs and place/heal missing TP legs for `G{tp_gen}`.
        Requires valid exchange `avg_px > 0`. Returns `(any_updated, all_verified)`.
        """
        orders = self.store.list_orders(intent.signal_key)
        any_updated = False
        all_verified = True
        close_side = "sell" if entry_order.side.lower() == "buy" else "buy"

        # 1. Cancel prior generation non-terminal TPs first; detect if any old TP1 filled right during cancel [Major 1]
        old_tp_pending = False
        old_cancel_filled_delta = False
        for o in orders:
            gen = _parse_tp_generation_from_role(o.role)
            if gen is not None and gen < tp_gen and o.exchange_state not in TERMINAL_REGULAR_ORDER_STATES:
                pre_fill = parse_non_negative_decimal(o.filled_sz) or Decimal("0")
                synced, terminated = await self._cancel_and_verify_regular_order(o)
                any_updated = True
                post_fill = parse_non_negative_decimal(synced.filled_sz) or Decimal("0")
                if post_fill > pre_fill or (synced.exchange_state == "filled" and pre_fill <= Decimal("0")):
                    old_cancel_filled_delta = True
                if not terminated:
                    old_tp_pending = True
                    all_verified = False
        if old_tp_pending:
            return any_updated, False
        if old_cancel_filled_delta:
            # Refresh authoritative position before pricing/sizing new generation TPs
            pos_ref = await self.private_client.get_positions(inst_type="SWAP", inst_id=entry_order.inst_id)
            if not pos_ref.ok:
                return any_updated, False
            fresh_sz = find_matching_position_sz(
                pos_ref.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
            )
            fresh_avg = find_matching_position_avg_px(
                pos_ref.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
            )
            if fresh_sz is None:
                return any_updated, False
            if fresh_sz <= Decimal("0"):
                return any_updated, True
            if fresh_avg is None or fresh_avg <= Decimal("0"):
                return any_updated, False
            pos_sz = fresh_sz
            avg_px = fresh_avg

        # [R4 / Major 8] Require valid live exchange avgPx before creating/recalibrating TPs
        if spec is None or avg_px is None or avg_px <= Decimal("0"):
            return any_updated, False

        # 2. Inspect current-generation TPs using latest row per prefix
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

        # Do not place duplicates while any leg in this generation is submitting or unknown
        for existing in cur_gen_by_prefix.values():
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

        # Compute full 3-tier price map only AFTER build_tp_ladder_for_position validated 3 tiers [Blocker fix]
        latest_state = (self.store.get_intent_by_signal_key(intent.signal_key) or intent).position_state or {}
        gen_avg_map = latest_state.get("tp_gen_avg_px") or {}
        price_ref_avg = parse_non_negative_decimal(gen_avg_map.get(str(tp_gen))) or avg_px
        tier_px_map: dict[str, Decimal] = {}
        for idx, pfx in enumerate(("TP1", "TP2", "TP3")):
            tier = self.config.tp_tiers[idx]
            mult = (Decimal("1") + tier) if intent.direction == "BUY" else (Decimal("1") - tier)
            tier_px_map[pfx] = round_to_tick(price_ref_avg * mult, spec.tick_sz)

        # Record the exact avgPx governing this generation (`G{tp_gen}`) for accurate BE_SL locking
        self.store.merge_position_state(
            intent.signal_key,
            tp_gen_avg_px_entry=(str(tp_gen), format_decimal_plain(avg_px)),
            now_ts=int(self._clock()),
        )

        # If any leg in G{tp_gen} already filled, preserve all originally committed prefixes (incl. missing TP2 on 2-leg shrink [Major 4])
        if any_cur_gen_filled:
            ladder_prefixes = {lp[0] for lp in ladder}
            missing_legs: list[tuple[str, Decimal, Decimal]] = []
            for pfx in ("TP1", "TP2", "TP3"):
                ex_ord = cur_gen_by_prefix.get(pfx)
                if ex_ord is not None:
                    if ex_ord.exchange_state in ("not_found", "rejected", "canceled"):
                        missing_legs.append((pfx, tier_px_map[pfx], Decimal("0")))
                elif pfx in ladder_prefixes and not cur_gen_by_prefix:
                    missing_legs.append((pfx, tier_px_map[pfx], Decimal("0")))
                elif pfx in ladder_prefixes and ex_ord is None and any(lp[0] == pfx for lp in ladder):
                    missing_legs.append((pfx, tier_px_map[pfx], Decimal("0")))
            if not missing_legs:
                return any_updated, all_verified
            live_covered_sz = Decimal("0")
            for o in cur_gen_by_prefix.values():
                if o.exchange_state in ("live", "partially_filled"):
                    o_sz = parse_non_negative_decimal(o.sz) or Decimal("0")
                    o_fill = parse_non_negative_decimal(o.filled_sz) or Decimal("0")
                    live_covered_sz += max(Decimal("0"), o_sz - o_fill)
            uncovered_sz = pos_sz - live_covered_sz
            if uncovered_sz < spec.min_sz:
                return any_updated, all_verified
            if len(missing_legs) == 1:
                legs_to_place = [(missing_legs[0][0], missing_legs[0][1], uncovered_sz)]
            else:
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
            tp_px_str = format_decimal_plain(tp_px)
            tp_sz_str = format_decimal_plain(tp_sz)
            tp_row, created_or_rearmed = await self._prepare_retryable_child_order(
                intent,
                role,
                {
                    "inst_id": entry_order.inst_id,
                    "side": close_side,
                    "pos_side": entry_order.pos_side,
                    "ord_type": "limit",
                    "td_mode": entry_order.td_mode,
                    "px": tp_px_str,
                    "sz": tp_sz_str,
                    "exchange_state": "submitting",
                },
                now_ts=int(self._clock()),
                allow_new_suffix_states=("canceled",),
            )
            if not created_or_rearmed and tp_row.exchange_state != "submitting":
                continue

            cl_id = tp_row.cl_ord_id
            p_resp = await self.private_client.place_order(
                inst_id=entry_order.inst_id,
                td_mode=entry_order.td_mode,
                side=close_side,
                ord_type="limit",
                sz=tp_sz_str,
                cl_ord_id=cl_id,
                px=tp_px_str,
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
                details={"role": role, "px": tp_px_str, "sz": tp_sz_str, "ord_id": ord_id},
            )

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
        pre_orders = self.store.list_orders(intent.signal_key)
        pre_fills = {
            o.cl_ord_id: (parse_non_negative_decimal(o.filled_sz) or Decimal("0"))
            for o in pre_orders
            if o.role != "ENTRY" and o.ord_type != "conditional"
        }
        for o in pre_orders:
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
        # [Major 2] If any child fill increased during Step A, re-read live positions/avgPx BEFORE rolling TPs or BE_SL
        child_fill_increased = any(
            (parse_non_negative_decimal(o.filled_sz) or Decimal("0")) > pre_fills.get(o.cl_ord_id, Decimal("0"))
            for o in refreshed_orders
            if o.role != "ENTRY" and o.ord_type != "conditional"
        )
        effective_positions: Sequence[Mapping[str, Any]] = positions_data
        if child_fill_increased:
            fresh_pos_resp = await self.private_client.get_positions(inst_type="SWAP", inst_id=entry_order.inst_id)
            if not fresh_pos_resp.ok:
                return RECON_UNVERIFIED, False, pos_mutated
            effective_positions = fresh_pos_resp.data
            pos_mutated = True

        pos_sz = find_matching_position_sz(
            effective_positions,
            entry_order.inst_id,
            entry_order.side,
            entry_order.pos_side,
            td_mode=entry_order.td_mode,
        )
        if pos_sz is None:
            return RECON_UNVERIFIED, False, pos_mutated

        latest_intent = self.store.get_intent_by_signal_key(intent.signal_key) or intent
        pos_state: dict[str, Any] = dict(latest_intent.position_state or {})
        spec = await self.okx_public.get_spec(latest_intent.asset)
        pos_avg_px = find_matching_position_avg_px(
            effective_positions,
            entry_order.inst_id,
            entry_order.side,
            entry_order.pos_side,
            td_mode=entry_order.td_mode,
        )
        if child_fill_increased and pos_sz > Decimal("0") and (pos_avg_px is None or pos_avg_px <= Decimal("0")):
            return RECON_UNVERIFIED, False, pos_mutated
        entry_avg_px = parse_non_negative_decimal(entry_order.avg_px)
        prev_known_avg = parse_non_negative_decimal(pos_state.get("last_known_avg_px"))
        fallback_avg = pos_avg_px or prev_known_avg or (entry_avg_px if (entry_avg_px and entry_avg_px > 0) else None)

        state_updates: dict[str, Any] = {}
        entry_filled_dec = parse_non_negative_decimal(entry_order.filled_sz) or parse_non_negative_decimal(entry_order.sz) or Decimal("0")
        if "initial_entry_avg_px" not in pos_state and fallback_avg is not None and fallback_avg > Decimal("0"):
            state_updates["initial_entry_avg_px"] = format_decimal_plain(fallback_avg)
        if (
            "initial_entry_notional" not in pos_state
            and spec is not None
            and fallback_avg is not None
            and fallback_avg > Decimal("0")
            and entry_filled_dec > Decimal("0")
        ):
            state_updates["initial_entry_notional"] = format_decimal_plain(fallback_avg * entry_filled_dec * spec.ct_val)
        if pos_avg_px is not None and pos_avg_px > Decimal("0"):
            state_updates["last_known_avg_px"] = format_decimal_plain(pos_avg_px)

        cur_tp_gen = int(pos_state.get("tp_generation", 0))
        cur_dca_count = int(pos_state.get("dca_count", 0))
        if "tp_generation" not in pos_state:
            state_updates["tp_generation"] = cur_tp_gen
        if "dca_count" not in pos_state:
            state_updates["dca_count"] = cur_dca_count
        if "dca_locked" not in pos_state:
            state_updates["dca_locked"] = False
        if "be_sl_active" not in pos_state:
            state_updates["be_sl_active"] = False
        if "dca_trigger_reset" not in pos_state:
            state_updates["dca_trigger_reset"] = True
        if "last_dca_candle_ts" not in pos_state:
            state_updates["last_dca_candle_ts"] = 0

        # [R4 / R6 / Major 7] Track cumulative DCA fills so partial -> full DCA fills bump tp_generation
        dca_filled_map = dict(pos_state.get("dca_filled_sz_by_role") or {})
        dca_orders_sorted = sorted(
            [o for o in refreshed_orders if o.role.startswith("DCA_")],
            key=lambda x: x.order_row_id or 0,
        )
        for o in dca_orders_sorted:
            d_fill = parse_non_negative_decimal(o.filled_sz) or Decimal("0")
            if d_fill <= Decimal("0") and o.exchange_state != "filled":
                continue
            try:
                d_idx = int(o.role.split("_", 1)[1])
            except (ValueError, IndexError):
                d_idx = 0
            cur_dca_count = max(cur_dca_count, d_idx)
            prev_rec = parse_non_negative_decimal(dca_filled_map.get(o.role)) or Decimal("0")
            if d_fill > prev_rec:
                dca_filled_map[o.role] = format_decimal_plain(d_fill)
                cur_tp_gen = max(cur_tp_gen + 1, d_idx)
                state_updates["dca_count"] = cur_dca_count
                state_updates["tp_generation"] = cur_tp_gen
                state_updates["dca_trigger_reset"] = False
                any_updated = True
        state_updates["dca_filled_sz_by_role"] = dca_filled_map

        # [R5 / Major 10] Detect earliest filled TP1 generation and lock BE using that generation's avgPx
        tp1_filled_gens: list[int] = []
        for o in refreshed_orders:
            if o.role.startswith("TP1_") and (
                o.exchange_state == "filled" or (parse_non_negative_decimal(o.filled_sz) or Decimal("0")) > Decimal("0")
            ):
                g_num = _parse_tp_generation_from_role(o.role)
                if g_num is not None:
                    tp1_filled_gens.append(g_num)
        if tp1_filled_gens and not pos_state.get("dca_locked"):
            earliest_gen = min(tp1_filled_gens)
            gen_avg_map = pos_state.get("tp_gen_avg_px") or {}
            be_raw = (
                parse_non_negative_decimal(gen_avg_map.get(str(earliest_gen)))
                or pos_avg_px
                or prev_known_avg
            )
            state_updates["dca_locked"] = True
            if spec is not None and be_raw is not None and be_raw > Decimal("0"):
                state_updates["be_sl_price"] = format_decimal_plain(round_to_tick(be_raw, spec.tick_sz))
            elif be_raw is not None and be_raw > Decimal("0"):
                state_updates["be_sl_price"] = format_decimal_plain(be_raw)
            any_updated = True

        merged_intent = self.store.merge_position_state(
            latest_intent.signal_key,
            updates=state_updates,
            now_ts=int(self._clock()),
            event_type="TP1_DCA_LOCKED" if state_updates.get("dca_locked") else "",
            details={"be_sl_price": state_updates.get("be_sl_price")} if state_updates.get("dca_locked") else None,
        )
        if merged_intent is not None and merged_intent.position_state is not None:
            pos_state = dict(merged_intent.position_state)
        else:
            pos_state.update(state_updates)

        # Step C: Position Closed (pos_sz == 0) -> Mandatory Child-Order Cleanup before CLOSED_EXCHANGE
        if pos_sz <= Decimal("0"):
            if entry_order.cl_ord_id in pending_cl_ids:
                return RECON_UNVERIFIED, False, False

            rem_pending_cl = set(pending_cl_ids)
            rem_pending_algo = set(pending_algo_cl_ids)
            cleanup_conflict = False
            for o in refreshed_orders:
                if o.role == "ENTRY":
                    continue
                if o.ord_type == "conditional":
                    if o.exchange_state not in TERMINAL_ALGO_ORDER_STATES or o.cl_ord_id in rem_pending_algo:
                        synced, terminated = await self._cancel_and_verify_algo_order(o)
                        any_updated = True
                        if synced.exchange_state == "not_found" and o.cl_ord_id in pending_algo_cl_ids:
                            cleanup_conflict = True
                            all_verified = False
                        elif terminated:
                            rem_pending_algo.discard(o.cl_ord_id)
                            pos_mutated = True
                        else:
                            all_verified = False
                else:
                    if o.exchange_state not in TERMINAL_REGULAR_ORDER_STATES or o.cl_ord_id in rem_pending_cl:
                        synced, terminated = await self._cancel_and_verify_regular_order(o)
                        any_updated = True
                        if synced.exchange_state == "not_found" and o.cl_ord_id in pending_cl_ids:
                            cleanup_conflict = True
                            all_verified = False
                        elif terminated:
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
            if has_open_child or not all_verified or cleanup_conflict:
                self.store.merge_position_state(intent.signal_key, updates={"cleanup_pending": True}, now_ts=int(self._clock()))
                return RECON_UNVERIFIED, False, pos_mutated

            # Authoritative fresh exchange snapshot re-read before committing CLOSED_EXCHANGE [R7 / Major 11]
            f_pos = await self.private_client.get_positions(inst_type="SWAP", inst_id=entry_order.inst_id)
            f_pend = await self.private_client.get_pending_orders(inst_type="SWAP", inst_id=entry_order.inst_id)
            f_algo = await self.private_client.get_pending_algo_orders(ord_type="conditional", inst_type="SWAP", inst_id=entry_order.inst_id)
            if not f_pos.ok or not f_pend.ok or not f_algo.ok:
                self.store.merge_position_state(intent.signal_key, updates={"cleanup_pending": True}, now_ts=int(self._clock()))
                return RECON_UNVERIFIED, False, pos_mutated

            f_pos_sz = find_matching_position_sz(
                f_pos.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
            )
            if f_pos_sz is None:
                self.store.merge_position_state(intent.signal_key, updates={"cleanup_pending": True}, now_ts=int(self._clock()))
                return RECON_UNVERIFIED, False, pos_mutated
            if f_pos_sz > Decimal("0"):
                self.store.merge_position_state(intent.signal_key, updates={"cleanup_pending": False}, now_ts=int(self._clock()))
                pos_sz = f_pos_sz
                pos_avg_px = find_matching_position_avg_px(
                    f_pos.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
                )
                pos_mutated = True
                any_updated = True
            else:
                f_pend_ids = {str(r.get("clOrdId", "") or "").strip() for r in f_pend.data if str(r.get("clOrdId", "") or "").strip()}
                f_algo_ids = {str(r.get("algoClOrdId", "") or "").strip() for r in f_algo.data if str(r.get("algoClOrdId", "") or "").strip()}
                child_still_live = any(
                    (o.role != "ENTRY")
                    and (
                        (o.ord_type == "conditional" and o.cl_ord_id in f_algo_ids)
                        or (o.ord_type != "conditional" and o.cl_ord_id in f_pend_ids)
                    )
                    for o in latest_orders
                )
                if child_still_live:
                    self.store.merge_position_state(intent.signal_key, updates={"cleanup_pending": True}, now_ts=int(self._clock()))
                    return RECON_UNVERIFIED, False, pos_mutated

                be_sl_hit = any(
                    (o.role == "BE_SL" and o.exchange_state == "effective")
                    or (o.role == "BE_SL_EMERGENCY" and (parse_non_negative_decimal(o.filled_sz) or Decimal("0")) > Decimal("0"))
                    for o in latest_orders
                )
                tp3_hit = any(o.role.startswith("TP3_") and o.exchange_state == "filled" for o in latest_orders)
                close_reason = "CLOSED_BE_SL" if be_sl_hit else ("CLOSED_TP3" if tp3_hit else "POSITION_CLOSED_ON_EXCHANGE")

                self.store.merge_position_state(intent.signal_key, updates={"cleanup_pending": False}, now_ts=int(self._clock()))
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
        if spec is None:
            return RECON_UNVERIFIED, False, False

        # 1) Live Breakeven SL / Emergency protection (NEVER blocked by kill-switch)
        if pos_state.get("dca_locked"):
            be_upd, be_ver, be_mut = await self._ensure_be_protection(
                latest_intent, entry_order, spec, pos_sz, pos_avg_px, pos_state
            )
            any_updated = any_updated or be_upd
            all_verified = all_verified and be_ver
            pos_mutated = pos_mutated or be_mut
            refreshed_ps = (self.store.get_intent_by_signal_key(intent.signal_key) or latest_intent).position_state or {}
            if pos_state.get("be_sl_emergency") or refreshed_ps.get("be_sl_emergency"):
                outcome = RECON_UNVERIFIED if not all_verified else (RECON_UPDATED if any_updated else RECON_VERIFIED)
                return outcome, False, pos_mutated

        # 2) Ensure 3 TP reduceOnly ladder + lock/protect immediately if prior-gen TP1 filled [R5/R6 M1]
        tp_gen = int(pos_state.get("tp_generation", 0))
        tp_upd, tp_ver, emergency_halt = await self._rollover_tp_and_lock_tp1(
            latest_intent, entry_order, spec, pos_avg_px, pos_sz, tp_gen, fallback_avg
        )
        any_updated = any_updated or tp_upd
        all_verified = all_verified and tp_ver
        pos_mutated = pos_mutated or tp_upd
        if emergency_halt:
            outcome = RECON_UNVERIFIED if not all_verified else (RECON_UPDATED if any_updated else RECON_VERIFIED)
            return outcome, False, pos_mutated

        # 3) Capped DCA evaluation over pending closed-candle FIFO queue
        candles_q = _collect_pending_candles(
            (self.store.get_intent_by_signal_key(intent.signal_key) or latest_intent).position_state or {}
        )
        if candles_q:
            dca_mut, dca_upd, dca_ver = await self._evaluate_dca_queue(
                intent=latest_intent,
                entry_order=entry_order,
                spec=spec,
                pos_avg_px=pos_avg_px,
                fallback_avg=fallback_avg,
                candles_q=candles_q,
            )
            any_updated = any_updated or dca_upd
            all_verified = all_verified and dca_ver
            pos_mutated = pos_mutated or dca_mut

        outcome = RECON_UNVERIFIED if not all_verified else (RECON_UPDATED if any_updated else RECON_VERIFIED)
        return outcome, False, pos_mutated

    async def _evaluate_dca_queue(
        self,
        intent: ExecutionIntent,
        entry_order: ExecutionOrder,
        spec: Any,
        pos_avg_px: Optional[Decimal],
        fallback_avg: Optional[Decimal],
        candles_q: list[dict[str, Any]],
    ) -> tuple[bool, bool, bool]:
        """Process queued closed candles chronologically for DCA / hysteresis. Returns (pos_mutated, any_updated, all_verified)."""
        any_updated = False
        all_verified = True
        pos_mutated = False
        cur_avg = pos_avg_px or fallback_avg

        for candle in candles_q:
            fresh_intent = self.store.get_intent_by_signal_key(intent.signal_key) or intent
            pos_state = dict(fresh_intent.position_state or {})
            c_ts = int(candle.get("ts", 0))
            c_open = parse_finite_decimal(candle.get("open"))
            c_high = parse_finite_decimal(candle.get("high"))
            c_low = parse_finite_decimal(candle.get("low"))
            c_close = parse_finite_decimal(candle.get("close"))

            if (
                c_ts <= 0
                or c_open is None
                or c_high is None
                or c_low is None
                or c_close is None
                or cur_avg is None
                or cur_avg <= Decimal("0")
            ):
                self.store.merge_position_state(intent.signal_key, remove_candle_ts=c_ts, now_ts=int(self._clock()))
                any_updated = True
                continue

            def _finish_bar(reset_ref_avg: Decimal, reset_override: Optional[bool] = None) -> None:
                upd: dict[str, Any] = {}
                if reset_override is not None:
                    upd["dca_trigger_reset"] = reset_override
                else:
                    mv = self.config.dca_margin_loss_trigger / self.config.leverage
                    if intent.direction == "BUY":
                        if c_close > reset_ref_avg * (Decimal("1") - mv):
                            upd["dca_trigger_reset"] = True
                    elif c_close < reset_ref_avg * (Decimal("1") + mv):
                        upd["dca_trigger_reset"] = True
                self.store.merge_position_state(
                    intent.signal_key,
                    updates=upd,
                    remove_candle_ts=c_ts,
                    now_ts=int(self._clock()),
                )

            dca_count = int(pos_state.get("dca_count", 0))
            orders_now = self.store.list_orders(intent.signal_key)
            has_inflight_dca = any(
                o.role.startswith("DCA_") and o.exchange_state in ("submitting", "unknown", "live", "partially_filled")
                for o in orders_now
            )
            # Check whether any TP1 order of ANY generation has filled [Major 1]
            any_hist_tp1_fill = any(
                o.role.startswith("TP1_")
                and (o.exchange_state == "filled" or (parse_non_negative_decimal(o.filled_sz) or Decimal("0")) > Decimal("0"))
                for o in orders_now
            )
            if (
                self.config.kill_switch
                or pos_state.get("dca_locked")
                or any_hist_tp1_fill
                or dca_count >= int(self.config.max_dca_per_position)
                or has_inflight_dca
                or int(pos_state.get("last_dca_candle_ts", 0)) == c_ts
                or not bool(pos_state.get("dca_trigger_reset", True))
            ):
                _finish_bar(cur_avg)
                any_updated = True
                continue

            move_pct = self.config.dca_margin_loss_trigger / self.config.leverage
            if intent.direction == "BUY":
                trig_px = round_to_tick(cur_avg * (Decimal("1") - move_pct), spec.tick_sz)
                gap_hit = c_open <= trig_px
                hit = gap_hit or (c_low <= trig_px)
                exec_ref_px = c_open if gap_hit else trig_px
            else:
                trig_px = round_to_tick(cur_avg * (Decimal("1") + move_pct), spec.tick_sz)
                gap_hit = c_open >= trig_px
                hit = gap_hit or (c_high >= trig_px)
                exec_ref_px = c_open if gap_hit else trig_px

            if not hit:
                _finish_bar(cur_avg)
                any_updated = True
                continue

            init_notional = parse_non_negative_decimal(pos_state.get("initial_entry_notional"))
            if init_notional is None or init_notional <= Decimal("0"):
                _finish_bar(cur_avg)
                any_updated = True
                continue

            dca_qty = compute_dca_order_qty(spec, init_notional, self.config.dca_notional_pct, exec_ref_px)
            if dca_qty is None:
                _finish_bar(cur_avg)
                any_updated = True
                continue

            # 1) Fetch USDT balance BEFORE final live TP1 gate [Major 1]
            bal_resp = await self.private_client.get_balance("USDT")
            bal_snap = extract_usdt_balance_snapshot(bal_resp)
            if bal_snap is None:
                all_verified = False
                break
            avail_usdt, equity_usdt = bal_snap
            if is_equity_floor_breached(equity_usdt, self.config.min_equity_usdt):
                self.store.merge_position_state(
                    intent.signal_key,
                    updates={"dca_trigger_reset": False},
                    remove_candle_ts=c_ts,
                    now_ts=int(self._clock()),
                    event_type="DCA_REJECTED_EQUITY_FLOOR",
                    details={
                        "equity_usdt": format_decimal_plain(equity_usdt),
                        "min_equity_usdt": format_decimal_plain(self.config.min_equity_usdt),
                    },
                )
                logger.warning(
                    f"[Execution.{self.config.mode.value}] DCA_REJECTED_EQUITY_FLOOR [{intent.signal_key}] "
                    f"equity={format_decimal_plain(equity_usdt)} min_equity={format_decimal_plain(self.config.min_equity_usdt)}"
                )
                any_updated = True
                continue
            req_margin = ((dca_qty * exec_ref_px * spec.ct_val) / self.config.leverage) * self.config.entry_margin_buffer_mult
            if avail_usdt < req_margin:
                self.store.merge_position_state(
                    intent.signal_key,
                    updates={"dca_trigger_reset": False},
                    remove_candle_ts=c_ts,
                    now_ts=int(self._clock()),
                    event_type="DCA_REJECTED_INSUFFICIENT_FUNDS",
                    details={"avail_usdt": format_decimal_plain(avail_usdt), "required_usdt": format_decimal_plain(req_margin)},
                )
                any_updated = True
                continue

            # 2) FINAL GATE: Live OKX verification of TP1 immediately before DCA submit [Major 1 / Major 6]
            cur_orders_live = self.store.list_orders(intent.signal_key)
            tp1_fill_gens = [
                g_num
                for o in cur_orders_live
                if o.role.startswith("TP1_")
                and (o.exchange_state == "filled" or (parse_non_negative_decimal(o.filled_sz) or Decimal("0")) > Decimal("0"))
                for g_num in [_parse_tp_generation_from_role(o.role)]
                if g_num is not None
            ]
            tp_gen = int((self.store.get_intent_by_signal_key(intent.signal_key) or fresh_intent).position_state.get("tp_generation", 0))
            if not tp1_fill_gens:
                tp1_order = self.store.get_order_by_role(intent.signal_key, f"TP1_G{tp_gen}")
                if tp1_order is None:
                    all_verified = False
                    break
                synced_tp1, _, tp1_ver = await self._sync_regular_child_order(tp1_order, entry_order.inst_id)
                if not tp1_ver or synced_tp1.exchange_state in ("not_found", "unknown", "submitting"):
                    all_verified = False
                    break
                tp1_fill = parse_non_negative_decimal(synced_tp1.filled_sz) or Decimal("0")
                if synced_tp1.exchange_state == "filled" or tp1_fill > Decimal("0"):
                    tp1_fill_gens.append(tp_gen)

            if tp1_fill_gens:
                earliest_gen = min(tp1_fill_gens)
                latest_state = (self.store.get_intent_by_signal_key(intent.signal_key) or fresh_intent).position_state or {}
                gen_avg_map = latest_state.get("tp_gen_avg_px") or {}
                be_ref = parse_non_negative_decimal(gen_avg_map.get(str(earliest_gen))) or cur_avg
                be_px_str = format_decimal_plain(round_to_tick(be_ref, spec.tick_sz))
                self.store.merge_position_state(
                    intent.signal_key,
                    updates={"dca_locked": True, "be_sl_price": be_px_str},
                    remove_candle_ts=c_ts,
                    now_ts=int(self._clock()),
                    event_type="DCA_ABORTED_TP1_FILLED",
                )
                any_updated = True
                # Trigger breakeven SL protection immediately; never return verified if refresh fails [Major 6]
                cur_p = await self.private_client.get_positions(inst_type="SWAP", inst_id=entry_order.inst_id)
                if not cur_p.ok:
                    all_verified = False
                    break
                cur_p_sz = find_matching_position_sz(
                    cur_p.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
                )
                if cur_p_sz is None:
                    all_verified = False
                    break
                if cur_p_sz > Decimal("0"):
                    ref_avg = find_matching_position_avg_px(
                        cur_p.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
                    )
                    be_upd, be_ver, be_mut = await self._ensure_be_protection(
                        intent,
                        entry_order,
                        spec,
                        cur_p_sz,
                        ref_avg,
                        (self.store.get_intent_by_signal_key(intent.signal_key) or fresh_intent).position_state or {},
                    )
                    any_updated = any_updated or be_upd
                    all_verified = all_verified and be_ver
                    pos_mutated = pos_mutated or be_mut
                break

            # 3) Commit-Before-Submit DCA_{next_k} (re-arms not_found/rejected and zero-fill canceled [Major 4 / Major 7])
            next_k = dca_count + 1
            dca_role = f"DCA_{next_k}"
            existing_dca = self.store.get_order_by_role(intent.signal_key, dca_role)
            allow_dca_suffix: tuple[str, ...] = ()
            if (
                existing_dca is not None
                and existing_dca.exchange_state == "canceled"
                and (parse_non_negative_decimal(existing_dca.filled_sz) or Decimal("0")) == Decimal("0")
            ):
                allow_dca_suffix = ("canceled",)
            now_ts = int(self._clock())
            dca_sz_str = format_decimal_plain(dca_qty)
            dca_trig_str = format_decimal_plain(exec_ref_px)
            dca_order, can_submit = await self._prepare_retryable_child_order(
                intent,
                dca_role,
                {
                    "inst_id": entry_order.inst_id,
                    "side": entry_order.side,
                    "pos_side": entry_order.pos_side,
                    "ord_type": "market",
                    "td_mode": entry_order.td_mode,
                    "px": None,
                    "sz": dca_sz_str,
                    "exchange_state": "submitting",
                },
                now_ts=now_ts,
                allow_new_suffix_states=allow_dca_suffix,
                event_type="DCA_SUBMITTING",
                details={"dca_index": next_k, "sz": dca_sz_str, "trigger_px": dca_trig_str, "candle_ts": c_ts},
            )
            if not can_submit:
                _finish_bar(cur_avg)
                any_updated = True
                continue

            dca_cl_id = dca_order.cl_ord_id
            p_resp = await self.private_client.place_order(
                inst_id=entry_order.inst_id,
                td_mode=entry_order.td_mode,
                side=entry_order.side,
                ord_type="market",
                sz=dca_sz_str,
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
                self.store.merge_position_state(intent.signal_key, remove_candle_ts=c_ts, now_ts=after_ts)
                return pos_mutated, True, False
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
                _finish_bar(cur_avg)
                any_updated = True
                continue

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
                self.store.merge_position_state(intent.signal_key, remove_candle_ts=c_ts, now_ts=int(self._clock()))
                return True, True, False

            dca_fill_sz = parse_non_negative_decimal(synced_dca.filled_sz) or Decimal("0")
            if dca_fill_sz <= Decimal("0"):
                _finish_bar(cur_avg)
                any_updated = True
                continue

            new_tp_gen = max(tp_gen + 1, next_k)
            pos_refresh = await self.private_client.get_positions(inst_type="SWAP", inst_id=entry_order.inst_id)
            refreshed_avg: Optional[Decimal] = None
            new_pos_sz: Optional[Decimal] = None
            if pos_refresh.ok:
                new_pos_sz = find_matching_position_sz(
                    pos_refresh.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
                )
                refreshed_avg = find_matching_position_avg_px(
                    pos_refresh.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
                )
            dca_updates: dict[str, Any] = {
                "dca_count": next_k,
                "last_dca_candle_ts": c_ts,
                "dca_trigger_reset": False,
                "tp_generation": new_tp_gen,
            }
            if refreshed_avg is not None and refreshed_avg > Decimal("0"):
                cur_avg = refreshed_avg
                dca_updates["last_known_avg_px"] = format_decimal_plain(refreshed_avg)

            self.store.merge_position_state(
                intent.signal_key,
                updates=dca_updates,
                dca_filled_sz_entry=(dca_role, format_decimal_plain(dca_fill_sz)),
                remove_candle_ts=c_ts,
                now_ts=int(self._clock()),
            )
            pos_mutated = True
            any_updated = True
            if new_pos_sz is not None and new_pos_sz > Decimal("0") and refreshed_avg is not None and refreshed_avg > Decimal("0"):
                ro_upd, ro_ver, ro_emergency = await self._rollover_tp_and_lock_tp1(
                    intent, entry_order, spec, refreshed_avg, new_pos_sz, new_tp_gen, cur_avg
                )
                any_updated = any_updated or ro_upd
                if not ro_ver:
                    all_verified = False
                if ro_emergency or not ro_ver:
                    break
            else:
                all_verified = False

        return pos_mutated, any_updated, all_verified

    async def _rollover_tp_and_lock_tp1(
        self,
        intent: ExecutionIntent,
        entry_order: ExecutionOrder,
        spec: Any,
        avg_px: Optional[Decimal],
        pos_sz: Decimal,
        tp_gen: int,
        fallback_avg: Optional[Decimal] = None,
    ) -> tuple[bool, bool, bool]:
        """
        Single source of truth for TP generation rollover + post-cancel TP1 fill lock & BE protection.
        Returns `(any_updated, all_verified, emergency_halt)`.
        """
        pre_state = (self.store.get_intent_by_signal_key(intent.signal_key) or intent).position_state or {}
        was_dca_locked = bool(pre_state.get("dca_locked"))
        any_updated, all_verified = await self._ensure_tp_ladder(intent, entry_order, spec, avg_px, pos_sz, tp_gen)

        if was_dca_locked:
            return any_updated, all_verified, False

        post_orders = self.store.list_orders(intent.signal_key)
        post_tp1_gens = [
            g_num
            for o in post_orders
            if o.role.startswith("TP1_")
            and (o.exchange_state == "filled" or (parse_non_negative_decimal(o.filled_sz) or Decimal("0")) > Decimal("0"))
            for g_num in [_parse_tp_generation_from_role(o.role)]
            if g_num is not None
        ]
        if not post_tp1_gens:
            return any_updated, all_verified, False

        post_state = (self.store.get_intent_by_signal_key(intent.signal_key) or intent).position_state or {}
        gen_avg_map = post_state.get("tp_gen_avg_px") or {}
        earliest_gen = min(post_tp1_gens)
        be_ref = parse_non_negative_decimal(gen_avg_map.get(str(earliest_gen))) or avg_px or fallback_avg
        be_upd_map: dict[str, Any] = {"dca_locked": True}
        if be_ref is not None and be_ref > Decimal("0"):
            be_upd_map["be_sl_price"] = format_decimal_plain(round_to_tick(be_ref, spec.tick_sz))
        self.store.merge_position_state(
            intent.signal_key,
            updates=be_upd_map,
            now_ts=int(self._clock()),
            event_type="TP1_DCA_LOCKED",
            details={"be_sl_price": be_upd_map.get("be_sl_price")},
        )
        any_updated = True

        cur_p_tp1 = await self.private_client.get_positions(inst_type="SWAP", inst_id=entry_order.inst_id)
        if not cur_p_tp1.ok:
            return any_updated, False, False
        cur_p_sz = find_matching_position_sz(
            cur_p_tp1.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
        )
        if cur_p_sz is None:
            return any_updated, False, False
        if cur_p_sz <= Decimal("0"):
            return any_updated, all_verified, False

        cur_p_avg = find_matching_position_avg_px(
            cur_p_tp1.data, entry_order.inst_id, entry_order.side, entry_order.pos_side, td_mode=entry_order.td_mode
        )
        be_upd2, be_ver2, _ = await self._ensure_be_protection(
            intent,
            entry_order,
            spec,
            cur_p_sz,
            cur_p_avg,
            (self.store.get_intent_by_signal_key(intent.signal_key) or intent).position_state or {},
        )
        any_updated = any_updated or be_upd2
        all_verified = all_verified and be_ver2
        refreshed_ps = (self.store.get_intent_by_signal_key(intent.signal_key) or intent).position_state or {}
        return any_updated, all_verified, bool(refreshed_ps.get("be_sl_emergency"))
