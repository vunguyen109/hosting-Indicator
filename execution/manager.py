"""Single Source of Truth orchestrator for Execution Gateway (Phase 1: OFF -> SHADOW)."""

from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional, Sequence

from execution.models import (
    OKX_SWAP_SYMBOLS,
    ExecutionConfig,
    ExecutionIntent,
    ExecutionMode,
    IntentStatus,
    SignalIntentRequest,
    make_signal_key,
    timeframe_rank,
)
from execution.okx_specs import OKXPublicClient
from execution.sizing import build_order_plan
from execution.store import ExecutionStore

logger = logging.getLogger("IndicatorEngine.Execution.Manager")


class ExecutionManager:
    """
    Coordinates intent idempotency, kill-switch, market staleness/basis guards,
    Decimal ladder sizing, atomic slot checks, and SHADOW pending expiry/invalidation.
    """

    def __init__(
        self,
        config: ExecutionConfig,
        okx_client: Optional[OKXPublicClient] = None,
        store: Optional[ExecutionStore] = None,
        clock: Optional[Callable[[], float]] = None,
        asset_order: Optional[Sequence[str]] = None,
    ) -> None:
        self.config = config
        self._clock = clock or time.time
        self._asset_rank = {
            str(a).strip().upper(): idx
            for idx, a in enumerate(asset_order or config.assets)
        }
        self._async_lock: Optional[asyncio.Lock] = None

        if self.config.mode == ExecutionMode.OFF:
            # Invariant [R1]: Zero side-effects in OFF mode (no DB tables, no HTTP client).
            self.store: Optional[ExecutionStore] = None
            self.okx_client: Optional[OKXPublicClient] = None
            self._sim_cfg = None
        else:
            db_target = self.config.db_path or "signal_tracker.db"
            self.store = store or ExecutionStore(db_target)
            self.okx_client = okx_client or OKXPublicClient(clock=self._clock)
            self._sim_cfg = self.config.to_x5_sim_config()

    @property
    def is_enabled(self) -> bool:
        return self.config.mode != ExecutionMode.OFF

    def _get_lock(self) -> asyncio.Lock:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def attach_session(self, session: Any) -> None:
        if self.okx_client is not None and session is not None:
            self.okx_client.attach_session(session)

    async def close(self) -> None:
        if self.okx_client is not None:
            await self.okx_client.close()

    def _sort_requests(self, requests: Sequence[SignalIntentRequest]) -> list[SignalIntentRequest]:
        fallback = len(self._asset_rank)
        return sorted(
            requests,
            key=lambda r: (
                int(r.signal_candle_ts),
                timeframe_rank(r.timeframe),
                self._asset_rank.get(str(r.asset).strip().upper(), fallback),
                str(r.asset).strip().upper(),
                str(r.direction).strip().upper(),
            ),
        )

    async def process_signal_batch(self, requests: Sequence[SignalIntentRequest]) -> list[ExecutionIntent]:
        """Evaluate a batch of signals in deterministic candle/timeframe priority (4h before 1h)."""
        if not self.is_enabled or not requests:
            return []
        ordered = self._sort_requests(requests)
        results: list[ExecutionIntent] = []
        for req in ordered:
            intent = await self.on_signal_intent(req)
            if intent is not None:
                results.append(intent)
        return results

    async def on_signal_intent(self, request: SignalIntentRequest) -> Optional[ExecutionIntent]:
        """Single Source of Truth entrypoint for evaluating a live trade signal intent."""
        if not self.is_enabled or self.store is None:
            return None

        entry_norm = str(request.entry_type or "").strip().lower()
        if entry_norm not in ("now", "wait_pullback"):
            raise ValueError(
                f"Unsupported entry_type={request.entry_type!r}; expected 'now' or 'wait_pullback'."
            )

        async with self._get_lock():
            return await self._evaluate_signal_intent(request)

    async def _evaluate_signal_intent(self, request: SignalIntentRequest) -> Optional[ExecutionIntent]:
        assert self.store is not None
        now_ts_float = float(self._clock())
        now_ts = int(now_ts_float)
        signal_key = request.signal_key

        # [R2] Fast idempotency check: duplicate replay/restart returns existing intent without HTTP or DB writes
        existing = self.store.get_intent_by_signal_key(signal_key)
        if existing is not None:
            return existing

        tf_norm = str(request.timeframe or "").strip().lower()
        effective_bar_limit = max(
            1,
            int(
                request.pending_bar_limit
                if request.pending_bar_limit is not None
                else self.config.pending_expiry_candles.get(tf_norm, 5)
            ),
        )

        def _reject(
            reason_code: str,
            details: Optional[dict[str, Any]] = None,
            decision_ts: Optional[int] = None,
        ) -> ExecutionIntent:
            intent, _ = self.store.record_intent_with_slot_check(
                request=request,
                proposed_status=IntentStatus.SHADOW_REJECTED.value,
                reason_code=reason_code,
                order_plan=None,
                details=details,
                max_active_positions=self.config.max_active_positions,
                now_ts=now_ts if decision_ts is None else int(decision_ts),
                pending_bar_limit=effective_bar_limit,
            )
            return intent

        # [R1] Fail-closed if non-enabled execution mode is configured in Phase 1
        if self.config.mode != ExecutionMode.SHADOW:
            return _reject(
                "REJECTED_MODE_NOT_ENABLED",
                {"configured_mode": self.config.raw_mode, "phase": 1},
            )

        # [R7] Kill-switch blocks all new intents immediately before hitting OKX or slots
        if self.config.kill_switch:
            return _reject("REJECTED_KILL_SWITCH", {"kill_switch": True})

        asset_norm = str(request.asset or "").strip().upper()
        if asset_norm not in self.config.assets or asset_norm not in OKX_SWAP_SYMBOLS:
            return _reject("REJECTED_ASSET_NOT_ENABLED", {"asset": asset_norm})

        # [R5] Stale signal check: engine.py stores signal_candle_ts strictly as close_ts_utc
        candle_close_ts = int(request.signal_candle_ts)
        age_sec = now_ts_float - float(candle_close_ts)
        if age_sec > float(self.config.stale_sec):
            return _reject(
                "REJECTED_STALE_SIGNAL",
                {
                    "signal_candle_ts": int(request.signal_candle_ts),
                    "candle_close_ts": candle_close_ts,
                    "now_ts": now_ts,
                    "age_sec": round(age_sec, 3),
                    "stale_sec": self.config.stale_sec,
                },
            )

        try:
            planned_dec = (
                request.planned_entry
                if isinstance(request.planned_entry, Decimal)
                else Decimal(str(request.planned_entry))
            )
        except (InvalidOperation, ValueError, TypeError):
            return _reject("REJECTED_INVALID_SPEC", {"reason": "invalid_planned_entry", "planned_entry": str(request.planned_entry)})

        if not planned_dec.is_finite() or planned_dec <= Decimal("0"):
            return _reject("REJECTED_INVALID_SPEC", {"reason": "non_positive_planned_entry", "planned_entry": str(planned_dec)})

        # [R5] Fetch live/injected OKX public instrument spec & ticker
        if self.okx_client is None:
            return _reject("REJECTED_MARKET_DATA_UNAVAILABLE", {"reason": "missing_okx_client"})

        spec = await self.okx_client.get_spec(asset_norm)
        ticker = await self.okx_client.get_ticker(asset_norm)
        if spec is None or ticker is None:
            return _reject(
                "REJECTED_MARKET_DATA_UNAVAILABLE",
                {"has_spec": spec is not None, "has_ticker": ticker is not None},
            )

        # Re-read clock after external HTTP awaits so decision-time staleness never slips past max age
        decision_ts_float = float(self._clock())
        decision_now_ts = int(decision_ts_float)
        decision_age_sec = decision_ts_float - float(candle_close_ts)
        if decision_age_sec > float(self.config.stale_sec):
            return _reject(
                "REJECTED_STALE_SIGNAL",
                {
                    "signal_candle_ts": int(request.signal_candle_ts),
                    "candle_close_ts": candle_close_ts,
                    "now_ts": decision_now_ts,
                    "age_sec": round(decision_age_sec, 3),
                    "stale_sec": self.config.stale_sec,
                },
                decision_ts=decision_now_ts,
            )

        if ticker.ts_sec > 0 and (decision_ts_float - float(ticker.ts_sec)) > float(self.config.stale_sec):
            return _reject(
                "REJECTED_MARKET_DATA_UNAVAILABLE",
                {
                    "reason": "stale_okx_ticker",
                    "ticker_ts": ticker.ts_sec,
                    "now_ts": decision_ts_float,
                    "stale_sec": self.config.stale_sec,
                },
                decision_ts=decision_now_ts,
            )

        # [R5] Basis guard against OKX mid price
        okx_mid = (ticker.bid + ticker.ask) / Decimal("2")
        if okx_mid <= Decimal("0"):
            return _reject("REJECTED_MARKET_DATA_UNAVAILABLE", {"reason": "non_positive_okx_mid"}, decision_ts=decision_now_ts)

        basis_pct = abs(planned_dec - okx_mid) / okx_mid
        if basis_pct > self.config.max_basis_pct:
            return _reject(
                "REJECTED_BASIS_EXCEEDED",
                {
                    "signal_price": str(planned_dec),
                    "okx_mid": str(okx_mid),
                    "bid": str(ticker.bid),
                    "ask": str(ticker.ask),
                    "basis_pct": str(basis_pct),
                    "max_basis_pct": str(self.config.max_basis_pct),
                },
                decision_ts=decision_now_ts,
            )

        # [R4] Full Decimal ladder sizing check before acquiring slot
        plan, size_err, size_details = build_order_plan(
            spec=spec,
            direction=request.direction,
            entry_type=request.entry_type,
            planned_entry=planned_dec,
            equity_usdt=self.config.equity_usdt,
            initial_margin_pct=self.config.initial_margin_pct,
            leverage=self.config.leverage,
            tp_tiers=self.config.tp_tiers,
            tp_pcts=self.config.tp_pcts,
            dca_margin_loss_trigger=self.config.dca_margin_loss_trigger,
            dca_notional_pct=self.config.dca_notional_pct,
        )
        if size_err is not None or plan is None:
            return _reject(size_err or "REJECTED_INVALID_SPEC", size_details, decision_ts=decision_now_ts)

        # [R3] Atomic SQLite slot check & persist
        entry_norm = str(request.entry_type).strip().lower()
        proposed_status = (
            IntentStatus.SHADOW_PENDING.value
            if entry_norm == "wait_pullback"
            else IntentStatus.SHADOW_APPROVED.value
        )
        decision_details = {
            **size_details,
            "signal_price": str(planned_dec),
            "okx_mid": str(okx_mid),
            "basis_pct": str(basis_pct),
        }
        intent, _ = self.store.record_intent_with_slot_check(
            request=request,
            proposed_status=proposed_status,
            reason_code=None,
            order_plan=plan.to_json_dict(),
            details=decision_details,
            max_active_positions=self.config.max_active_positions,
            now_ts=decision_now_ts,
            pending_bar_limit=effective_bar_limit,
        )
        return intent

    def on_closed_candle(
        self,
        asset: str,
        timeframe: str,
        candle_ts: int,
        latest_advice_validity_status: Optional[str] = None,
        candle_ohlc: Optional[tuple[float, float, float, float]] = None,
    ) -> list[ExecutionIntent]:
        """
        Update active SHADOW intents on a closed candle:
        - SHADOW_PENDING: 5-bar/configured expiry or INVALIDATED cancellation.
        - SHADOW_APPROVED: step shadow X5DCASimulator position when `candle_ohlc` is provided.
        Kill-switch MUST NOT block pending order cancellations or open-position exits.
        """
        if not self.is_enabled or self.store is None:
            return []
        if self.config.mode != ExecutionMode.SHADOW:
            return []
        return self.store.evaluate_closed_candle(
            asset=asset,
            timeframe=timeframe,
            candle_ts=int(candle_ts),
            validity_status=latest_advice_validity_status,
            now_ts=int(self._clock()),
            candle_ohlc=candle_ohlc,
            sim_cfg=self._sim_cfg,
        )

    def on_shadow_track_closed(
        self,
        signal_key: str,
        reason: str = "paper_track_closed",
    ) -> Optional[ExecutionIntent]:
        """
        SHADOW-only cleanup hook releasing the held slot when the paper track completes.
        Phase 2+ (TESTNET/LIVE) will NOT rely on this hook and will reconcile directly from exchange fills/positions.
        """
        if self.config.mode != ExecutionMode.SHADOW or self.store is None:
            return None
        return self.store.close_shadow_intent(
            signal_key=signal_key,
            reason=reason,
            now_ts=int(self._clock()),
        )

    def get_pending_intent(self, asset: str, timeframe: str) -> Optional[ExecutionIntent]:
        if not self.is_enabled or self.store is None:
            return None
        return self.store.get_pending_intent(asset, timeframe)

    def build_signal_key(self, asset: str, timeframe: str, signal_candle_ts: int, direction: str) -> str:
        return make_signal_key(asset, timeframe, signal_candle_ts, direction)
