"""Single Source of Truth orchestrator for Execution Gateway (OFF -> SHADOW -> TESTNET -> LIVE)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Optional, Sequence

from execution.models import (
    OKX_SWAP_SYMBOLS,
    SLOT_HOLDING_STATUSES,
    ExecutionConfig,
    ExecutionIntent,
    ExecutionMode,
    IntentStatus,
    OrderPlan,
    SignalIntentRequest,
    is_equity_floor_breached,
    make_client_order_id,
    make_signal_key,
    timeframe_rank,
)
from execution.okx_private import (
    OKXApiResponse,
    OKXCredentials,
    OKXPrivateClient,
    extract_usdt_balance_snapshot,
    redact_okx_secrets,
)
from execution.okx_specs import OKXPublicClient
from execution.position_manager import (
    RECON_UNVERIFIED as _RECON_UNVERIFIED,
    RECON_UPDATED as _RECON_UPDATED,
    RECON_VERIFIED as _RECON_VERIFIED,
    TERMINAL_ALGO_ORDER_STATES as _TERMINAL_ALGO_STATES,
    TERMINAL_REGULAR_ORDER_STATES as _TERMINAL_REGULAR_STATES,
    PositionLifecycleManager,
    extract_order_snapshot as _extract_order_snapshot,
    find_matching_position_sz as _find_matching_position_sz,
    is_ambiguous_place_error as _is_ambiguous_place_error,
    is_order_not_found as _is_order_not_found,
    is_timeout_or_transport as _is_timeout_or_transport,
    parse_finite_decimal as _parse_finite_decimal,
    parse_non_negative_decimal as _parse_non_negative_decimal,
)
from execution.sizing import build_order_plan, format_decimal_plain
from execution.store import ExecutionStore

logger = logging.getLogger("IndicatorEngine.Execution.Manager")

_OKX_SWAP_TO_ASSET: dict[str, str] = {inst_id: asset for asset, inst_id in OKX_SWAP_SYMBOLS.items()}

_TESTNET_SLOT_STATUSES: tuple[str, ...] = (
    IntentStatus.SUBMITTING.value,
    IntentStatus.OPEN_ORDER.value,
    IntentStatus.PARTIALLY_FILLED.value,
    IntentStatus.FILLED.value,
    IntentStatus.ORDER_UNKNOWN.value,
    IntentStatus.CANCEL_PENDING.value,
)

_SHADOW_CANDLE_STATUSES: tuple[str, ...] = (
    IntentStatus.SHADOW_PENDING.value,
    IntentStatus.SHADOW_APPROVED.value,
)

_TESTNET_CANDLE_STATUSES: tuple[str, ...] = (
    IntentStatus.OPEN_ORDER.value,
    IntentStatus.PARTIALLY_FILLED.value,
)

_TESTNET_CANDLE_WITH_FILLED_STATUSES: tuple[str, ...] = (
    IntentStatus.OPEN_ORDER.value,
    IntentStatus.PARTIALLY_FILLED.value,
    IntentStatus.FILLED.value,
)


def _is_transient_sqlite_error(exc: BaseException) -> bool:
    """Return True for transient SQLite contention/IO errors that should retry next cycle."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return any(tok in msg for tok in ("locked", "busy", "timeout", "i/o"))


def _resolve_pos_side(pos_mode: Optional[str], direction: str) -> Optional[str]:
    if str(pos_mode or "").strip().lower() == "long_short_mode":
        return "long" if str(direction).strip().upper() == "BUY" else "short"
    return None


def _attribute_position_fill_sz(pos_sz: Decimal, order_sz_raw: Any) -> Decimal:
    """Cap exchange position attribution to the tracked order's placed `sz`."""
    order_sz = _parse_non_negative_decimal(order_sz_raw)
    if order_sz is not None and order_sz > Decimal("0"):
        return min(pos_sz, order_sz)
    return pos_sz


class ExecutionManager:
    """
    Coordinates intent idempotency, kill-switch, market staleness/basis guards,
    Decimal ladder sizing, atomic slot checks, SHADOW tracking, and OKX Demo TESTNET lifecycle.
    """

    def __init__(
        self,
        config: ExecutionConfig,
        okx_client: Optional[OKXPublicClient] = None,
        store: Optional[ExecutionStore] = None,
        clock: Optional[Callable[[], float]] = None,
        asset_order: Optional[Sequence[str]] = None,
        private_client: Optional[OKXPrivateClient] = None,
        credentials: Optional[OKXCredentials] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.config = config
        self._clock = clock or time.time
        self._asset_rank = {
            str(a).strip().upper(): idx
            for idx, a in enumerate(asset_order or config.assets)
        }
        self._async_lock: Optional[asyncio.Lock] = None
        self.private_client: Optional[OKXPrivateClient] = None
        self._startup_reconciled: bool = False
        self._pos_mode: Optional[str] = None
        self._acct_lv: Optional[str] = None
        self._last_equity_usdt: Optional[Decimal] = None
        self._last_avail_usdt: Optional[Decimal] = None
        self._equity_floor_breached: bool = False
        self._configured_leverage: set[tuple[str, Optional[str], str]] = set()
        self._reconcile_halted_assets: set[str] = set()
        self._db_owner_confirmed_mismatch: bool = False
        self._db_owner_claimed: bool = False
        self._db_owner_error: Optional[str] = None

        if self.config.mode == ExecutionMode.OFF:
            # Invariant [R1]: Zero side-effects in OFF mode (no DB tables, no HTTP client).
            self.store: Optional[ExecutionStore] = None
            self.okx_client: Optional[OKXPublicClient] = None
            self._sim_cfg = None
        else:
            db_target = self.config.db_path or "signal_tracker.db"
            self.store = store or ExecutionStore(db_target)
            if self.config.mode == ExecutionMode.SHADOW or self.is_exchange_mode:
                try:
                    ok_owner, owner_err = self.store.check_mode_owner(self.config.mode.value)
                except Exception as exc:
                    if _is_transient_sqlite_error(exc):
                        ok_owner, owner_err = True, None
                        self._db_owner_error = f"Transient DB owner check error: {exc}"
                        logger.warning(
                            f"[Execution.{self.config.mode.value}] Transient DB owner check error on {db_target!r}; will retry: {exc}"
                        )
                    else:
                        ok_owner, owner_err = False, f"DB owner check failed: {exc}"
                if not ok_owner:
                    self._db_owner_confirmed_mismatch = True
                    self._db_owner_error = owner_err
                    logger.error(
                        f"[Execution.{self.config.mode.value}] Refusing shared/mismatched DB {db_target!r}: {owner_err}"
                    )
            self.okx_client = okx_client or OKXPublicClient(
                clock=self._clock,
                simulated=(self.config.mode == ExecutionMode.TESTNET),
            )
            self._sim_cfg = self.config.to_x5_sim_config()
            self.position_manager: Optional[PositionLifecycleManager] = None
            if self.is_exchange_mode:
                if private_client is not None:
                    if self.is_live and getattr(private_client, "_simulated", True):
                        raise ValueError("Cannot attach simulated OKXPrivateClient in LIVE mode")
                    if self.is_testnet and not getattr(private_client, "_simulated", True):
                        raise ValueError("Cannot attach non-simulated OKXPrivateClient in TESTNET mode")
                    self.private_client = private_client
                else:
                    creds = credentials or OKXCredentials.from_env(
                        self.config.mode,
                        env=env,
                        live_armed=self.config.live_armed,
                    )
                    if creds is not None:
                        self.private_client = OKXPrivateClient(
                            creds,
                            simulated=self.is_testnet,
                            allow_live=self.is_live,
                            base_url=self.config.okx_base_url,
                            clock=self._clock,
                        )
                if self.private_client is not None:
                    self.position_manager = PositionLifecycleManager(
                        config=self.config,
                        store=self.store,
                        private_client=self.private_client,
                        okx_public=self.okx_client,
                        clock=self._clock,
                    )

    @property
    def is_enabled(self) -> bool:
        return self.config.mode != ExecutionMode.OFF

    @property
    def is_testnet(self) -> bool:
        return self.config.mode == ExecutionMode.TESTNET

    @property
    def is_live(self) -> bool:
        return self.config.mode == ExecutionMode.LIVE and bool(self.config.live_armed)

    @property
    def is_exchange_mode(self) -> bool:
        return self.is_testnet or self.is_live

    @property
    def _is_valid_active_mode(self) -> bool:
        return self.config.mode == ExecutionMode.SHADOW or self.is_exchange_mode

    @property
    def _db_owner_ok(self) -> bool:
        return not self._db_owner_confirmed_mismatch

    def _get_lock(self) -> asyncio.Lock:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def _safe_error_msg(self, msg: Any) -> str:
        creds = getattr(self.private_client, "_credentials", None) if self.private_client is not None else None
        return redact_okx_secrets(str(msg or ""), creds)

    def attach_session(self, session: Any) -> None:
        if self.okx_client is not None and session is not None:
            self.okx_client.attach_session(session)
        if self.private_client is not None and session is not None:
            self.private_client.attach_session(session)

    async def close(self) -> None:
        if self.okx_client is not None:
            await self.okx_client.close()
        if self.private_client is not None:
            await self.private_client.close()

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

    async def reconcile_on_startup(self) -> bool:
        """Fetch OKX account config and synchronize persisted state before permitting new exchange entries."""
        if not self.is_enabled or not self.is_exchange_mode or self.store is None:
            return True
        async with self._get_lock():
            return await self._startup_sync_locked()

    async def reconcile_and_process_cancellations(self) -> dict[str, Any]:
        """Drain CANCEL_PENDING entries, resolve active/unknown orders, and check FILLED / drift."""
        summary: dict[str, Any] = {
            "reconciled": True,
            "cancellations_processed": 0,
            "orders_updated": 0,
            "closed_positions": 0,
            "halted_assets": [],
        }
        if not self.is_enabled or not self.is_exchange_mode or self.store is None:
            return summary
        async with self._get_lock():
            if not self._startup_reconciled:
                ok_init = await self._startup_sync_locked(summary=summary)
                summary["reconciled"] = ok_init
                summary["halted_assets"] = sorted(self._reconcile_halted_assets)
                return summary
            sync_ok = await self._reconcile_exchange_locked(summary=summary)
            summary["reconciled"] = bool(sync_ok)
            summary["halted_assets"] = sorted(self._reconcile_halted_assets)
            return summary

    def _verify_db_owner_for_hook(self) -> bool:
        """Read-only ownership gate for candle/summary/intent hooks (never claims owner, never writes foreign DB)."""
        if self.store is None or not self._is_valid_active_mode:
            return False
        if self._db_owner_confirmed_mismatch:
            return False
        if self._db_owner_claimed:
            return True
        try:
            ok_owner, owner_err = self.store.check_mode_owner(self.config.mode.value)
        except Exception as exc:
            if _is_transient_sqlite_error(exc):
                self._db_owner_error = f"Transient DB owner check error: {exc}"
                logger.warning(
                    f"[Execution.{self.config.mode.value}] Transient DB owner check error; skipping hook: {exc}"
                )
                return False
            self._db_owner_confirmed_mismatch = True
            self._db_owner_error = f"DB owner check failed: {exc}"
            self._startup_reconciled = False
            logger.error(f"[Execution.{self.config.mode.value}] DB mode ownership check failed: {exc}")
            return False
        if not ok_owner:
            self._db_owner_confirmed_mismatch = True
            self._db_owner_error = owner_err
            self._startup_reconciled = False
            logger.error(f"[Execution.{self.config.mode.value}] DB mode ownership mismatch: {owner_err}")
            return False
        self._db_owner_error = None
        return True

    def _ensure_db_owner_claimed(self) -> bool:
        """Verify/claim DB ownership atomically before any reconcile or write."""
        if self.store is None or not self._is_valid_active_mode:
            return False
        if self._db_owner_confirmed_mismatch:
            return False
        try:
            ok_owner, owner_err = self.store.claim_mode_owner(self.config.mode.value, now_ts=int(self._clock()))
        except Exception as exc:
            self._startup_reconciled = False
            if _is_transient_sqlite_error(exc):
                self._db_owner_error = f"Transient DB owner claim error: {exc}"
                logger.warning(
                    f"[Execution.{self.config.mode.value}] Transient SQLite error during DB owner claim; will retry: {exc}"
                )
                return False
            self._db_owner_confirmed_mismatch = True
            self._db_owner_error = f"DB owner claim failed: {exc}"
            logger.error(
                f"[Execution.{self.config.mode.value}] DB mode ownership mismatch: {self._db_owner_error}"
            )
            return False
        if not ok_owner:
            self._db_owner_confirmed_mismatch = True
            self._db_owner_error = owner_err
            self._startup_reconciled = False
            logger.error(
                f"[Execution.{self.config.mode.value}] DB mode ownership mismatch: {owner_err}"
            )
            return False
        self._db_owner_claimed = True
        self._db_owner_error = None
        return True

    def _active_mode_slot_statuses(self) -> tuple[str, ...]:
        if self.is_exchange_mode:
            return _TESTNET_SLOT_STATUSES
        if self.config.mode == ExecutionMode.SHADOW:
            return (IntentStatus.SHADOW_PENDING.value, IntentStatus.SHADOW_APPROVED.value)
        return tuple(SLOT_HOLDING_STATUSES)

    async def _startup_sync_locked(self, summary: Optional[dict[str, Any]] = None) -> bool:
        mode_tag = self.config.mode.value
        if not self._ensure_db_owner_claimed():
            self._startup_reconciled = False
            return False
        if self.is_live and self.config.min_equity_usdt <= Decimal("0"):
            self._startup_reconciled = False
            logger.error(f"[Execution.{mode_tag}] Startup reconciliation failed: EXECUTION_MIN_EQUITY_USDT must be > 0 in LIVE mode.")
            return False

        if self.private_client is None or not self.private_client.has_credentials:
            self._startup_reconciled = False
            cred_hint = "OKX_LIVE_*" if self.is_live else "OKX_DEMO_*"
            logger.error(f"[Execution.{mode_tag}] Startup reconciliation failed: missing {cred_hint} credentials.")
            return False

        cfg_resp = await self.private_client.get_account_config()
        if not cfg_resp.ok or not cfg_resp.data:
            self._startup_reconciled = False
            logger.warning(
                f"[Execution.{mode_tag}] Failed to load OKX account config: code={cfg_resp.code} msg={self._safe_error_msg(cfg_resp.msg)}"
            )
            return False

        cfg_row = cfg_resp.data[0]
        pos_mode = str(cfg_row.get("posMode", "") or "").strip().lower()
        if pos_mode not in ("net_mode", "long_short_mode"):
            self._startup_reconciled = False
            logger.warning(f"[Execution.{mode_tag}] Unsupported OKX posMode={pos_mode!r}; blocking new entries.")
            return False

        has_acct_lv = "acctLv" in cfg_row
        raw_acct_lv = cfg_row.get("acctLv")
        acct_lv = "" if (raw_acct_lv is None or isinstance(raw_acct_lv, bool)) else str(raw_acct_lv).strip()
        if self.is_live or has_acct_lv:
            if acct_lv not in ("2", "3", "4"):
                self._startup_reconciled = False
                if self.is_live:
                    logger.error(
                        f"[Execution.{mode_tag}] Unsupported OKX acctLv={raw_acct_lv!r}; LIVE requires margin mode ('2','3','4')."
                    )
                else:
                    logger.warning(
                        f"[Execution.{mode_tag}] Unsupported OKX acctLv={raw_acct_lv!r}; blocking new entries."
                    )
                return False

        self._pos_mode = pos_mode
        self._acct_lv = acct_lv or None
        self._configured_leverage.clear()
        sync_ok = await self._reconcile_exchange_locked(summary=summary)
        self._startup_reconciled = bool(sync_ok)
        if not sync_ok:
            logger.warning(f"[Execution.{mode_tag}] Startup exchange reconciliation incomplete; waiting for retry.")
        else:
            logger.info(
                f"[Execution.{mode_tag}] Startup reconciliation succeeded (posMode={pos_mode}, acctLv={self._acct_lv}, halted_assets={sorted(self._reconcile_halted_assets)})."
            )
        return self._startup_reconciled

    async def _reconcile_exchange_locked(self, summary: Optional[dict[str, Any]] = None) -> bool:
        assert self.store is not None
        if not self._ensure_db_owner_claimed():
            return False
        if self.private_client is None or not self.private_client.has_credentials:
            return False

        all_verified = True

        # Step 1: Process pending cancellations (never blocked by kill-switch)
        cancel_intents = self.store.list_intents_by_statuses((IntentStatus.CANCEL_PENDING.value,))
        for intent in cancel_intents:
            outcome = await self._process_single_cancellation_locked(intent)
            if outcome == _RECON_UPDATED and summary is not None:
                summary["cancellations_processed"] += 1
            elif outcome == _RECON_UNVERIFIED:
                all_verified = False

        # Step 2: Query exchange state for unresolved / working entry orders
        active_order_intents = self.store.list_intents_by_statuses(
            (
                IntentStatus.SUBMITTING.value,
                IntentStatus.ORDER_UNKNOWN.value,
                IntentStatus.OPEN_ORDER.value,
                IntentStatus.PARTIALLY_FILLED.value,
            )
        )
        for intent in active_order_intents:
            outcome = await self._sync_active_order_intent_locked(intent)
            if outcome == _RECON_UPDATED and summary is not None:
                summary["orders_updated"] += 1
            elif outcome == _RECON_UNVERIFIED:
                all_verified = False

        # Step 3: Reconcile FILLED positions (X5-DCA TP/DCA/BE SL/cleanup) + detect untracked drift
        pos_resp = await self.private_client.get_positions(inst_type="SWAP")
        pend_resp = await self.private_client.get_pending_orders(inst_type="SWAP")
        algo_resp = await self.private_client.get_pending_algo_orders(ord_type="conditional", inst_type="SWAP")
        if not pos_resp.ok or not pend_resp.ok or not algo_resp.ok:
            return False

        pending_cl_ids = {
            str(r.get("clOrdId", "") or "").strip()
            for r in pend_resp.data
            if str(r.get("clOrdId", "") or "").strip()
        }
        pending_algo_cl_ids = {
            str(r.get("algoClOrdId", "") or "").strip()
            for r in algo_resp.data
            if str(r.get("algoClOrdId", "") or "").strip()
        }

        any_pos_mutated = False
        for intent in self.store.list_intents_by_statuses((IntentStatus.FILLED.value,)):
            if self.position_manager is not None:
                # Sync config reference in case kill_switch or runtime flags changed
                self.position_manager.config = self.config
                outcome, closed_now, mutated = await self.position_manager.sync_and_manage_filled_intent(
                    intent=intent,
                    positions_data=pos_resp.data,
                    pending_cl_ids=pending_cl_ids,
                    pending_algo_cl_ids=pending_algo_cl_ids,
                )
                if outcome == _RECON_UNVERIFIED:
                    all_verified = False
                if closed_now and summary is not None:
                    summary["closed_positions"] += 1
                if mutated:
                    any_pos_mutated = True

        # Re-read exchange snapshots if Step 3 placed DCA/TP/emergency or closed positions before Drift Guard
        if any_pos_mutated:
            pos_resp = await self.private_client.get_positions(inst_type="SWAP")
            pend_resp = await self.private_client.get_pending_orders(inst_type="SWAP")
            algo_resp = await self.private_client.get_pending_algo_orders(ord_type="conditional", inst_type="SWAP")
            if not pos_resp.ok or not pend_resp.ok or not algo_resp.ok:
                return False

        # Drift guard across all enabled TESTNET assets
        # Pending orders & conditional algos match strictly by tracked client IDs;
        # open exchange positions match net tracked filled exposure: sum(ENTRY+DCA) - sum(TP+EMERGENCY).
        held_testnet = self.store.list_intents_by_statuses(_TESTNET_SLOT_STATUSES)
        tracked_cl_ids: set[str] = set()
        tracked_algo_cl_ids: set[str] = set()
        tracked_filled_by_inst: dict[str, list[tuple[str, Optional[str], str, Decimal]]] = {}
        for h_intent in held_testnet:
            h_orders = self.store.list_orders(h_intent.signal_key)
            entry_ord = next((o for o in h_orders if o.role == "ENTRY"), None)
            if entry_ord is None:
                continue
            add_sz = Decimal("0")
            sub_sz = Decimal("0")
            for o in h_orders:
                if o.ord_type == "conditional":
                    if o.exchange_state not in _TERMINAL_ALGO_STATES:
                        tracked_algo_cl_ids.add(o.cl_ord_id)
                    continue
                if o.exchange_state not in _TERMINAL_REGULAR_STATES:
                    tracked_cl_ids.add(o.cl_ord_id)
                f_dec = _parse_non_negative_decimal(o.filled_sz) or Decimal("0")
                if o.role == "ENTRY" or o.role.startswith("DCA_"):
                    add_sz += f_dec
                elif o.role.startswith("TP") or o.role == "BE_SL_EMERGENCY":
                    sub_sz += f_dec
            net_filled = max(Decimal("0"), add_sz - sub_sz)
            if (
                net_filled > Decimal("0")
                and h_intent.status in (
                    IntentStatus.FILLED.value,
                    IntentStatus.PARTIALLY_FILLED.value,
                    IntentStatus.CANCEL_PENDING.value,
                )
            ):
                tracked_filled_by_inst.setdefault(entry_ord.inst_id, []).append(
                    (entry_ord.side.lower(), entry_ord.pos_side, entry_ord.td_mode.lower(), net_filled)
                )

        enabled_assets = {a for a in self.config.assets if a in OKX_SWAP_SYMBOLS}
        halted: set[str] = set()

        for p_row in pos_resp.data:
            inst_id = str(p_row.get("instId", "") or "").strip()
            asset = _OKX_SWAP_TO_ASSET.get(inst_id)
            if asset is None or asset not in enabled_assets:
                continue
            pos_dec = _parse_finite_decimal(p_row.get("pos"))
            if pos_dec is None:
                halted.add(asset)
                all_verified = False
                continue
            if abs(pos_dec) <= Decimal("0"):
                continue
            row_ps = str(p_row.get("posSide", "") or "").strip().lower()
            row_mgn = str(p_row.get("mgnMode", "") or "").strip().lower()
            matched_filled_sz = Decimal("0")
            for t_side, t_pos_side, t_mgn, t_filled in tracked_filled_by_inst.get(inst_id, []):
                if row_mgn != t_mgn:
                    continue
                if t_pos_side in ("long", "short"):
                    if row_ps == t_pos_side:
                        matched_filled_sz += t_filled
                elif row_ps in ("", "net"):
                    if (t_side == "buy" and pos_dec > 0) or (t_side == "sell" and pos_dec < 0):
                        matched_filled_sz += t_filled
            if matched_filled_sz <= Decimal("0") or abs(pos_dec) > matched_filled_sz:
                halted.add(asset)

        for o_row in pend_resp.data:
            inst_id = str(o_row.get("instId", "") or "").strip()
            asset = _OKX_SWAP_TO_ASSET.get(inst_id)
            if asset is None or asset not in enabled_assets:
                continue
            cl_id = str(o_row.get("clOrdId", "") or "").strip()
            if not cl_id or cl_id not in tracked_cl_ids:
                halted.add(asset)

        for a_row in algo_resp.data:
            inst_id = str(a_row.get("instId", "") or "").strip()
            asset = _OKX_SWAP_TO_ASSET.get(inst_id)
            if asset is None or asset not in enabled_assets:
                continue
            algo_cl_id = str(a_row.get("algoClOrdId", "") or "").strip()
            if not algo_cl_id or algo_cl_id not in tracked_algo_cl_ids:
                halted.add(asset)

        newly_halted = halted - self._reconcile_halted_assets
        cleared = self._reconcile_halted_assets - halted
        mode_tag = self.config.mode.value
        for a in sorted(newly_halted):
            logger.error(f"[Execution.{mode_tag}] Untracked exchange position/order detected for {a}; halting new entries.")
        for a in sorted(cleared):
            logger.info(f"[Execution.{mode_tag}] Untracked exchange drift cleared for {a}; resuming entries.")
        self._reconcile_halted_assets = halted

        # Step 4 (after cancel/TP/BE_SL/cleanup): refresh USDT balance & equity floor telemetry for all exchange modes
        if self.is_exchange_mode:
            bal_resp = await self.private_client.get_balance("USDT")
            bal_snap = extract_usdt_balance_snapshot(bal_resp)
            if bal_snap is None:
                if self.is_live or self.config.min_equity_usdt > Decimal("0"):
                    all_verified = False
                logger.warning(
                    f"[Execution.{mode_tag}] Balance snapshot unavailable during reconcile: code={bal_resp.code} msg={self._safe_error_msg(bal_resp.msg)}"
                )
            else:
                avail_usdt, equity_usdt = bal_snap
                self._last_avail_usdt = avail_usdt
                self._last_equity_usdt = equity_usdt
                was_breached = self._equity_floor_breached
                now_breached = is_equity_floor_breached(equity_usdt, self.config.min_equity_usdt)
                self._equity_floor_breached = now_breached
                if now_breached and not was_breached:
                    logger.warning(
                        f"[Execution.{mode_tag}] EQUITY FLOOR TRIPPED: equity={format_decimal_plain(equity_usdt)} "
                        f"<= min_equity={format_decimal_plain(self.config.min_equity_usdt)}; blocking new entries & DCA."
                    )
                elif was_breached and not now_breached:
                    logger.info(
                        f"[Execution.{mode_tag}] Equity floor recovered: equity={format_decimal_plain(equity_usdt)} "
                        f"> min_equity={format_decimal_plain(self.config.min_equity_usdt)}."
                    )
        return all_verified

    async def _process_single_cancellation_locked(self, intent: ExecutionIntent) -> str:
        assert self.store is not None and self.private_client is not None
        order = self.store.get_entry_order(intent.signal_key)
        if order is None:
            return _RECON_UNVERIFIED

        now_ts = int(self._clock())
        target_reason = (
            "CANCELLED_INVALIDATED"
            if intent.reason_code == "CANCELLED_INVALIDATED"
            else "CANCELLED_EXPIRED"
        )
        target_status = (
            IntentStatus.CANCELLED_INVALIDATED.value
            if target_reason == "CANCELLED_INVALIDATED"
            else IntentStatus.CANCELLED_EXPIRED.value
        )
        terminal_event = (
            "CANCEL_INVALIDATED"
            if target_reason == "CANCELLED_INVALIDATED"
            else "CANCEL_EXPIRED"
        )

        cancel_resp = await self.private_client.cancel_order(
            inst_id=order.inst_id,
            cl_ord_id=order.cl_ord_id,
            ord_id=order.ord_id,
        )
        # Invariant [R5]: Always query authoritative order state after cancel attempt
        q_resp = await self.private_client.get_order(
            inst_id=order.inst_id,
            cl_ord_id=order.cl_ord_id,
            ord_id=order.ord_id,
        )
        if _is_timeout_or_transport(q_resp):
            return _RECON_UNVERIFIED

        if _is_order_not_found(q_resp):
            pos_resp = await self.private_client.get_positions(inst_type="SWAP", inst_id=order.inst_id)
            if not pos_resp.ok:
                return _RECON_UNVERIFIED
            pos_sz = _find_matching_position_sz(
                pos_resp.data,
                order.inst_id,
                order.side,
                order.pos_side,
                td_mode=order.td_mode,
            )
            if pos_sz is None:
                return _RECON_UNVERIFIED
            if pos_sz > Decimal("0"):
                attributed_sz = _attribute_position_fill_sz(pos_sz, order.sz)
                attr_sz_str = format_decimal_plain(attributed_sz)
                self.store.transition_intent_and_order(
                    signal_key=intent.signal_key,
                    new_status=IntentStatus.FILLED.value,
                    reason_code="FILLED_BEFORE_CANCEL",
                    event_type="CANCEL_RACE_FILLED",
                    now_ts=now_ts,
                    details={"inst_id": order.inst_id, "pos_sz": format_decimal_plain(pos_sz), "attributed_sz": attr_sz_str, "cancel_code": cancel_resp.s_code or cancel_resp.code},
                    order_updates={
                        "exchange_state": "filled",
                        "filled_sz": attr_sz_str,
                        "last_error_code": None,
                        "last_error_msg": None,
                    },
                    allowed_from_statuses=(IntentStatus.CANCEL_PENDING.value,),
                )
                return _RECON_UPDATED
            self.store.transition_intent_and_order(
                signal_key=intent.signal_key,
                new_status=target_status,
                reason_code=target_reason,
                event_type=terminal_event,
                now_ts=now_ts,
                details={"via": "51603_zero_position", "cancel_code": cancel_resp.s_code or cancel_resp.code},
                order_updates={
                    "exchange_state": "canceled",
                    "last_error_code": None,
                    "last_error_msg": None,
                },
                allowed_from_statuses=(IntentStatus.CANCEL_PENDING.value,),
            )
            return _RECON_UPDATED

        if not q_resp.ok or not q_resp.data:
            return _RECON_UNVERIFIED

        snap = _extract_order_snapshot(q_resp.data[0])
        if snap is None:
            return _RECON_UNVERIFIED

        state = snap["state"]
        acc_fill = snap["acc_fill_sz"]
        order_patch = {
            "ord_id": snap["ord_id"] or order.ord_id,
            "filled_sz": snap["filled_sz_str"],
            "avg_px": snap["avg_px"],
            "exchange_state": state,
            "last_error_code": None,
            "last_error_msg": None,
        }

        if state == "filled":
            self.store.transition_intent_and_order(
                signal_key=intent.signal_key,
                new_status=IntentStatus.FILLED.value,
                reason_code="FILLED_BEFORE_CANCEL",
                event_type="CANCEL_RACE_FILLED",
                now_ts=now_ts,
                details={"filled_sz": snap["filled_sz_str"], "avg_px": snap["avg_px"], "cancel_code": cancel_resp.s_code or cancel_resp.code},
                order_updates=order_patch,
                allowed_from_statuses=(IntentStatus.CANCEL_PENDING.value,),
            )
            return _RECON_UPDATED

        if state == "canceled":
            if acc_fill > Decimal("0"):
                self.store.transition_intent_and_order(
                    signal_key=intent.signal_key,
                    new_status=IntentStatus.FILLED.value,
                    reason_code="PARTIALLY_FILLED_REMAINDER_CANCELLED",
                    event_type="CANCEL_RACE_PARTIAL_FILL",
                    now_ts=now_ts,
                    details={"filled_sz": snap["filled_sz_str"], "avg_px": snap["avg_px"]},
                    order_updates=order_patch,
                    allowed_from_statuses=(IntentStatus.CANCEL_PENDING.value,),
                )
                return _RECON_UPDATED
            self.store.transition_intent_and_order(
                signal_key=intent.signal_key,
                new_status=target_status,
                reason_code=target_reason,
                event_type=terminal_event,
                now_ts=now_ts,
                details={"filled_sz": "0"},
                order_updates=order_patch,
                allowed_from_statuses=(IntentStatus.CANCEL_PENDING.value,),
            )
            return _RECON_UPDATED

        # Still live or partially_filled on exchange; update observed snapshot and keep CANCEL_PENDING
        self.store.transition_intent_and_order(
            signal_key=intent.signal_key,
            new_status=IntentStatus.CANCEL_PENDING.value,
            reason_code=target_reason,
            event_type="",
            now_ts=now_ts,
            order_updates=order_patch,
            allowed_from_statuses=(IntentStatus.CANCEL_PENDING.value,),
        )
        return _RECON_VERIFIED if cancel_resp.ok else _RECON_UNVERIFIED

    async def _sync_active_order_intent_locked(self, intent: ExecutionIntent) -> str:
        assert self.store is not None and self.private_client is not None
        order = self.store.get_entry_order(intent.signal_key)
        if order is None:
            return _RECON_UNVERIFIED

        now_ts = int(self._clock())
        q_resp = await self.private_client.get_order(
            inst_id=order.inst_id,
            cl_ord_id=order.cl_ord_id,
            ord_id=order.ord_id,
        )
        if _is_timeout_or_transport(q_resp):
            return _RECON_UNVERIFIED

        if _is_order_not_found(q_resp):
            if intent.status in (IntentStatus.SUBMITTING.value, IntentStatus.ORDER_UNKNOWN.value):
                safe_51603_msg = self._safe_error_msg(q_resp.s_msg or q_resp.msg)
                self.store.transition_intent_and_order(
                    signal_key=intent.signal_key,
                    new_status=IntentStatus.REJECTED_EXCHANGE.value,
                    reason_code="ORDER_NOT_FOUND_ON_EXCHANGE",
                    event_type="RECONCILE_ORDER_NOT_FOUND",
                    now_ts=now_ts,
                    details={"prior_status": intent.status, "cl_ord_id": order.cl_ord_id, "okx_code": "51603", "okx_msg": safe_51603_msg},
                    order_updates={
                        "exchange_state": "not_found",
                        "last_error_code": "51603",
                        "last_error_msg": safe_51603_msg,
                    },
                    allowed_from_statuses=(IntentStatus.SUBMITTING.value, IntentStatus.ORDER_UNKNOWN.value),
                )
                logger.error(
                    f"[Execution.{self.config.mode.value}] REJECTED_EXCHANGE [{intent.signal_key}] "
                    f"reason=ORDER_NOT_FOUND_ON_EXCHANGE cl_ord_id={order.cl_ord_id} code=51603 msg={safe_51603_msg}"
                )
                return _RECON_UPDATED

            pos_resp = await self.private_client.get_positions(inst_type="SWAP", inst_id=order.inst_id)
            if not pos_resp.ok:
                return _RECON_UNVERIFIED
            pos_sz = _find_matching_position_sz(
                pos_resp.data,
                order.inst_id,
                order.side,
                order.pos_side,
                td_mode=order.td_mode,
            )
            if pos_sz is None:
                return _RECON_UNVERIFIED
            if pos_sz > Decimal("0"):
                attributed_sz = _attribute_position_fill_sz(pos_sz, order.sz)
                attr_sz_str = format_decimal_plain(attributed_sz)
                self.store.transition_intent_and_order(
                    signal_key=intent.signal_key,
                    new_status=IntentStatus.FILLED.value,
                    reason_code=None,
                    event_type="RECONCILE_ORDER_FILLED",
                    now_ts=now_ts,
                    details={"via": "51603_with_position", "pos_sz": format_decimal_plain(pos_sz), "attributed_sz": attr_sz_str},
                    order_updates={"exchange_state": "filled", "filled_sz": attr_sz_str},
                    allowed_from_statuses=(IntentStatus.OPEN_ORDER.value, IntentStatus.PARTIALLY_FILLED.value),
                )
            else:
                self.store.transition_intent_and_order(
                    signal_key=intent.signal_key,
                    new_status=IntentStatus.CLOSED_EXCHANGE.value,
                    reason_code="ORDER_NOT_FOUND_ON_EXCHANGE",
                    event_type="RECONCILE_ORDER_MISSING_CLOSED",
                    now_ts=now_ts,
                    details={"via": "51603_zero_position"},
                    order_updates={"exchange_state": "not_found"},
                    allowed_from_statuses=(IntentStatus.OPEN_ORDER.value, IntentStatus.PARTIALLY_FILLED.value),
                )
            return _RECON_UPDATED

        if not q_resp.ok or not q_resp.data:
            return _RECON_UNVERIFIED

        snap = _extract_order_snapshot(q_resp.data[0])
        if snap is None:
            return _RECON_UNVERIFIED

        state = snap["state"]
        acc_fill = snap["acc_fill_sz"]
        order_patch = {
            "ord_id": snap["ord_id"] or order.ord_id,
            "filled_sz": snap["filled_sz_str"],
            "avg_px": snap["avg_px"],
            "exchange_state": state,
            "last_error_code": None,
            "last_error_msg": None,
        }

        if state == "live":
            if intent.status == IntentStatus.OPEN_ORDER.value and order.ord_id == order_patch["ord_id"]:
                return _RECON_VERIFIED
            self.store.transition_intent_and_order(
                signal_key=intent.signal_key,
                new_status=IntentStatus.OPEN_ORDER.value,
                reason_code=None,
                event_type="RECONCILE_ORDER_LIVE",
                now_ts=now_ts,
                details={"ord_id": order_patch["ord_id"]},
                order_updates=order_patch,
                allowed_from_statuses=(
                    IntentStatus.SUBMITTING.value,
                    IntentStatus.ORDER_UNKNOWN.value,
                    IntentStatus.OPEN_ORDER.value,
                ),
            )
            return _RECON_UPDATED

        if state == "partially_filled":
            if intent.status == IntentStatus.PARTIALLY_FILLED.value and order.filled_sz == order_patch["filled_sz"]:
                return _RECON_VERIFIED
            self.store.transition_intent_and_order(
                signal_key=intent.signal_key,
                new_status=IntentStatus.PARTIALLY_FILLED.value,
                reason_code=None,
                event_type="RECONCILE_ORDER_PARTIALLY_FILLED",
                now_ts=now_ts,
                details={"filled_sz": snap["filled_sz_str"], "avg_px": snap["avg_px"]},
                order_updates=order_patch,
                allowed_from_statuses=(
                    IntentStatus.SUBMITTING.value,
                    IntentStatus.ORDER_UNKNOWN.value,
                    IntentStatus.OPEN_ORDER.value,
                    IntentStatus.PARTIALLY_FILLED.value,
                ),
            )
            return _RECON_UPDATED

        if state == "filled":
            self.store.transition_intent_and_order(
                signal_key=intent.signal_key,
                new_status=IntentStatus.FILLED.value,
                reason_code=None,
                event_type="RECONCILE_ORDER_FILLED",
                now_ts=now_ts,
                details={"filled_sz": snap["filled_sz_str"], "avg_px": snap["avg_px"]},
                order_updates=order_patch,
                allowed_from_statuses=(
                    IntentStatus.SUBMITTING.value,
                    IntentStatus.ORDER_UNKNOWN.value,
                    IntentStatus.OPEN_ORDER.value,
                    IntentStatus.PARTIALLY_FILLED.value,
                ),
            )
            return _RECON_UPDATED

        if state == "canceled":
            if acc_fill > Decimal("0"):
                self.store.transition_intent_and_order(
                    signal_key=intent.signal_key,
                    new_status=IntentStatus.FILLED.value,
                    reason_code="PARTIALLY_FILLED_REMAINDER_CANCELLED",
                    event_type="RECONCILE_PARTIAL_FILL_CANCELED",
                    now_ts=now_ts,
                    details={"filled_sz": snap["filled_sz_str"], "avg_px": snap["avg_px"]},
                    order_updates=order_patch,
                    allowed_from_statuses=(
                        IntentStatus.SUBMITTING.value,
                        IntentStatus.ORDER_UNKNOWN.value,
                        IntentStatus.OPEN_ORDER.value,
                        IntentStatus.PARTIALLY_FILLED.value,
                    ),
                )
                return _RECON_UPDATED
            self.store.transition_intent_and_order(
                signal_key=intent.signal_key,
                new_status=IntentStatus.CLOSED_EXCHANGE.value,
                reason_code="EXCHANGE_CANCELED_EXTERNALLY",
                event_type="RECONCILE_ORDER_CANCELED",
                now_ts=now_ts,
                details={"filled_sz": "0"},
                order_updates=order_patch,
                allowed_from_statuses=(
                    IntentStatus.SUBMITTING.value,
                    IntentStatus.ORDER_UNKNOWN.value,
                    IntentStatus.OPEN_ORDER.value,
                    IntentStatus.PARTIALLY_FILLED.value,
                ),
            )
            return _RECON_UPDATED

        return _RECON_UNVERIFIED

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
        tf_norm = str(request.timeframe or "").strip().lower()

        # Fail-closed when LIVE is unarmed or INVALID mode is configured (never claim or mutate DB)
        if not self._is_valid_active_mode:
            logger.warning(
                f"[Execution.{self.config.mode.value}] SHADOW_REJECTED [{signal_key}] "
                f"reason=REJECTED_MODE_NOT_ENABLED configured_mode={self.config.raw_mode!r} live_armed={bool(self.config.live_armed)}"
            )
            return ExecutionIntent(
                signal_key=signal_key,
                asset=str(request.asset).strip().upper(),
                timeframe=tf_norm,
                direction=str(request.direction).strip().upper(),
                entry_type=str(request.entry_type).strip().lower(),
                signal_candle_ts=int(request.signal_candle_ts),
                planned_entry=str(request.planned_entry),
                status=IntentStatus.SHADOW_REJECTED.value,
                reason_code="REJECTED_MODE_NOT_ENABLED",
                created_at_ts=now_ts,
                updated_at_ts=now_ts,
            )

        # Fail-closed when DB belongs to another mode (never mutate foreign DB)
        if not self._db_owner_ok:
            logger.error(
                f"[Execution.{self.config.mode.value}] Rejecting [{signal_key}] due to DB mode mismatch: {self._db_owner_error}"
            )
            return ExecutionIntent(
                signal_key=signal_key,
                asset=str(request.asset).strip().upper(),
                timeframe=tf_norm,
                direction=str(request.direction).strip().upper(),
                entry_type=str(request.entry_type).strip().lower(),
                signal_candle_ts=int(request.signal_candle_ts),
                planned_entry=str(request.planned_entry),
                status=IntentStatus.REJECTED_PREFLIGHT.value,
                reason_code="REJECTED_DB_MODE_MISMATCH",
                created_at_ts=now_ts,
                updated_at_ts=now_ts,
            )

        # Fail-closed if DB became owned by another mode (or transient SQLite lock) before reading existing intent
        if not self._verify_db_owner_for_hook():
            rej_code = (
                "REJECTED_DB_MODE_MISMATCH"
                if self._db_owner_confirmed_mismatch
                else "REJECTED_DB_UNAVAILABLE"
            )
            return ExecutionIntent(
                signal_key=signal_key,
                asset=str(request.asset).strip().upper(),
                timeframe=tf_norm,
                direction=str(request.direction).strip().upper(),
                entry_type=str(request.entry_type).strip().lower(),
                signal_candle_ts=int(request.signal_candle_ts),
                planned_entry=str(request.planned_entry),
                status=IntentStatus.REJECTED_PREFLIGHT.value,
                reason_code=rej_code,
                created_at_ts=now_ts,
                updated_at_ts=now_ts,
            )

        # [R2/R3] Fast idempotency check: duplicate replay/restart returns existing intent without HTTP or DB writes
        existing = self.store.get_intent_by_signal_key(signal_key)
        if existing is not None:
            return existing

        if not self._ensure_db_owner_claimed():
            rej_code = (
                "REJECTED_DB_MODE_MISMATCH"
                if self._db_owner_confirmed_mismatch
                else "REJECTED_DB_UNAVAILABLE"
            )
            return ExecutionIntent(
                signal_key=signal_key,
                asset=str(request.asset).strip().upper(),
                timeframe=tf_norm,
                direction=str(request.direction).strip().upper(),
                entry_type=str(request.entry_type).strip().lower(),
                signal_candle_ts=int(request.signal_candle_ts),
                planned_entry=str(request.planned_entry),
                status=IntentStatus.REJECTED_PREFLIGHT.value,
                reason_code=rej_code,
                created_at_ts=now_ts,
                updated_at_ts=now_ts,
            )

        effective_bar_limit = max(
            1,
            int(
                request.pending_bar_limit
                if request.pending_bar_limit is not None
                else self.config.pending_expiry_candles.get(tf_norm, 5)
            ),
        )
        reject_status = (
            IntentStatus.REJECTED_PREFLIGHT.value
            if self.is_exchange_mode
            else IntentStatus.SHADOW_REJECTED.value
        )

        def _reject(
            reason_code: str,
            details: Optional[dict[str, Any]] = None,
            decision_ts: Optional[int] = None,
            status_override: Optional[str] = None,
        ) -> ExecutionIntent:
            target_rej_status = status_override or reject_status
            intent, created_rej = self.store.record_intent_with_slot_check(
                request=request,
                proposed_status=target_rej_status,
                reason_code=reason_code,
                order_plan=None,
                details=details,
                max_active_positions=self.config.max_active_positions,
                now_ts=now_ts if decision_ts is None else int(decision_ts),
                pending_bar_limit=effective_bar_limit,
                reject_status=target_rej_status,
            )
            if created_rej:
                logger.warning(
                    f"[Execution.{self.config.mode.value}] {intent.status} [{signal_key}] "
                    f"reason={reason_code} details={self._safe_error_msg(details)}"
                )
            return intent

        # Fail-closed when LIVE is unarmed or INVALID mode is configured
        if self.config.mode != ExecutionMode.SHADOW and not self.is_exchange_mode:
            return _reject(
                "REJECTED_MODE_NOT_ENABLED",
                {
                    "configured_mode": self.config.raw_mode,
                    "live_armed": bool(self.config.live_armed),
                    "phase": 4,
                },
                status_override=IntentStatus.SHADOW_REJECTED.value,
            )

        # [R7] Kill-switch blocks all new intents immediately before hitting OKX or slots
        if self.config.kill_switch:
            return _reject("REJECTED_KILL_SWITCH", {"kill_switch": True})

        asset_norm = str(request.asset or "").strip().upper()
        if asset_norm not in self.config.assets or asset_norm not in OKX_SWAP_SYMBOLS:
            return _reject("REJECTED_ASSET_NOT_ENABLED", {"asset": asset_norm})

        if self.is_exchange_mode:
            if self.is_live and self.config.min_equity_usdt <= Decimal("0"):
                return _reject(
                    "REJECTED_LIVE_CONFIG_INVALID",
                    {"min_equity_usdt": format_decimal_plain(self.config.min_equity_usdt)},
                )
            if self.private_client is None or not self.private_client.has_credentials:
                return _reject("REJECTED_MISSING_CREDENTIALS", {"mode": self.config.mode.value})
            if not self._startup_reconciled:
                return _reject("REJECTED_RECONCILE_REQUIRED", {"startup_reconciled": False})
            if asset_norm in self._reconcile_halted_assets:
                return _reject("REJECTED_EXCHANGE_DRIFT", {"asset": asset_norm})

        # Stale signal check: engine.py stores signal_candle_ts strictly as close_ts_utc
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
            return _reject("REJECTED_INVALID_SPEC", {"reason": "non_positive_planned_entry", "planned_entry": format_decimal_plain(planned_dec)})

        basis_ref_dec = planned_dec
        if request.reference_price is not None:
            try:
                ref_dec = (
                    request.reference_price
                    if isinstance(request.reference_price, Decimal)
                    else Decimal(str(request.reference_price))
                )
            except (InvalidOperation, ValueError, TypeError):
                return _reject(
                    "REJECTED_INVALID_SPEC",
                    {"reason": "invalid_reference_price", "reference_price": str(request.reference_price)},
                )
            if not ref_dec.is_finite() or ref_dec <= Decimal("0"):
                return _reject(
                    "REJECTED_INVALID_SPEC",
                    {"reason": "non_positive_reference_price", "reference_price": format_decimal_plain(ref_dec)},
                )
            basis_ref_dec = ref_dec

        if self.okx_client is None:
            return _reject("REJECTED_MARKET_DATA_UNAVAILABLE", {"reason": "missing_okx_client"})

        # [R5] Pre-HTTP read-only slot conflict check in exchange modes (LIVE/TESTNET) so queued 1h signals
        # don't waste ticker/balance calls when a higher-priority 4h signal already filled the slot in the same batch.
        if self.is_exchange_mode:
            try:
                slot_conflict = self.store.check_slot_conflict(
                    asset=asset_norm,
                    max_active_positions=self.config.max_active_positions,
                    active_statuses=self._active_mode_slot_statuses(),
                )
            except Exception as exc:
                return _reject("REJECTED_DB_UNAVAILABLE", {"error": self._safe_error_msg(exc)})
            if slot_conflict is not None:
                return _reject(slot_conflict, {"asset": asset_norm, "pre_http": True})

        spec = await self.okx_client.get_spec(asset_norm)
        ticker = await self.okx_client.get_ticker(asset_norm)
        if spec is None or ticker is None:
            return _reject(
                "REJECTED_MARKET_DATA_UNAVAILABLE",
                {"has_spec": spec is not None, "has_ticker": ticker is not None},
            )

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

        okx_mid = (ticker.bid + ticker.ask) / Decimal("2")
        if okx_mid <= Decimal("0"):
            return _reject("REJECTED_MARKET_DATA_UNAVAILABLE", {"reason": "non_positive_okx_mid"}, decision_ts=decision_now_ts)

        basis_pct = abs(basis_ref_dec - okx_mid) / okx_mid
        if basis_pct > self.config.max_basis_pct:
            return _reject(
                "REJECTED_BASIS_EXCEEDED",
                {
                    "signal_price": format_decimal_plain(planned_dec),
                    "basis_ref_price": format_decimal_plain(basis_ref_dec),
                    "okx_mid": format_decimal_plain(okx_mid),
                    "bid": format_decimal_plain(ticker.bid),
                    "ask": format_decimal_plain(ticker.ask),
                    "basis_pct": format_decimal_plain(basis_pct),
                    "max_basis_pct": format_decimal_plain(self.config.max_basis_pct),
                },
                decision_ts=decision_now_ts,
            )

        entry_norm = str(request.entry_type).strip().lower()
        if entry_norm == "wait_pullback" and request.reference_price is not None:
            pullback_pct = abs(planned_dec - okx_mid) / okx_mid
            if pullback_pct > self.config.max_pullback_pct:
                return _reject(
                    "REJECTED_PULLBACK_OUT_OF_RANGE",
                    {
                        "signal_price": format_decimal_plain(planned_dec),
                        "basis_ref_price": format_decimal_plain(basis_ref_dec),
                        "okx_mid": format_decimal_plain(okx_mid),
                        "pullback_pct": format_decimal_plain(pullback_pct),
                        "max_pullback_pct": format_decimal_plain(self.config.max_pullback_pct),
                    },
                    decision_ts=decision_now_ts,
                )

        sizing_equity = self.config.equity_usdt
        equity_source = "config_fixed"
        prefetched_balance: Optional[tuple[Decimal, Decimal]] = None
        if self.is_exchange_mode:
            assert self.private_client is not None
            bal_resp = await self.private_client.get_balance("USDT")
            bal_snap = extract_usdt_balance_snapshot(bal_resp)
            bal_now_ts_float = float(self._clock())
            bal_now_ts = int(bal_now_ts_float)
            if bal_snap is None:
                safe_bal_msg = self._safe_error_msg(bal_resp.s_msg or bal_resp.msg)
                return _reject(
                    "REJECTED_BALANCE_UNAVAILABLE",
                    {
                        "inst_id": spec.inst_id,
                        "okx_code": bal_resp.s_code or bal_resp.code or "INVALID_BALANCE",
                        "okx_msg": safe_bal_msg,
                    },
                    decision_ts=bal_now_ts,
                )

            avail_usdt, equity_usdt = bal_snap
            self._last_avail_usdt = avail_usdt
            self._last_equity_usdt = equity_usdt
            if is_equity_floor_breached(equity_usdt, self.config.min_equity_usdt):
                self._equity_floor_breached = True
                return _reject(
                    "REJECTED_EQUITY_FLOOR",
                    {
                        "inst_id": spec.inst_id,
                        "equity_usdt": format_decimal_plain(equity_usdt),
                        "min_equity_usdt": format_decimal_plain(self.config.min_equity_usdt),
                        "avail_usdt": format_decimal_plain(avail_usdt),
                    },
                    decision_ts=bal_now_ts,
                )

            self._equity_floor_breached = False
            post_bal_age_sec = bal_now_ts_float - float(candle_close_ts)
            if post_bal_age_sec > float(self.config.stale_sec):
                return _reject(
                    "REJECTED_STALE_SIGNAL",
                    {
                        "signal_candle_ts": int(request.signal_candle_ts),
                        "candle_close_ts": candle_close_ts,
                        "now_ts": bal_now_ts,
                        "age_sec": round(post_bal_age_sec, 3),
                        "stale_sec": self.config.stale_sec,
                    },
                    decision_ts=bal_now_ts,
                )

            if equity_usdt <= Decimal("0"):
                return _reject(
                    "REJECTED_INSUFFICIENT_BALANCE",
                    {
                        "inst_id": spec.inst_id,
                        "avail_usdt": format_decimal_plain(avail_usdt),
                        "equity_usdt": format_decimal_plain(equity_usdt),
                        "reason": "non_positive_live_equity",
                    },
                    decision_ts=bal_now_ts,
                )

            if self.config.dynamic_equity:
                sizing_equity = equity_usdt
                equity_source = "exchange_live"

            prefetched_balance = (avail_usdt, equity_usdt)
            decision_now_ts = bal_now_ts

        plan, size_err, size_details = build_order_plan(
            spec=spec,
            direction=request.direction,
            entry_type=request.entry_type,
            planned_entry=planned_dec,
            equity_usdt=sizing_equity,
            initial_margin_pct=self.config.initial_margin_pct,
            leverage=self.config.leverage,
            tp_tiers=self.config.tp_tiers,
            tp_pcts=self.config.tp_pcts,
            dca_margin_loss_trigger=self.config.dca_margin_loss_trigger,
            dca_notional_pct=self.config.dca_notional_pct,
        )
        if size_err is not None or plan is None:
            return _reject(
                size_err or "REJECTED_INVALID_SPEC",
                {**(size_details or {}), "equity_source": equity_source},
                decision_ts=decision_now_ts,
            )

        if prefetched_balance is not None:
            avail_usdt, equity_usdt = prefetched_balance
            required_margin = (plan.entry_notional_usdt / plan.leverage) * self.config.entry_margin_buffer_mult
            if avail_usdt < required_margin:
                return _reject(
                    "REJECTED_INSUFFICIENT_BALANCE",
                    {
                        **size_details,
                        "inst_id": plan.inst_id,
                        "equity_source": equity_source,
                        "avail_usdt": format_decimal_plain(avail_usdt),
                        "required_margin_usdt": format_decimal_plain(required_margin),
                        "equity_usdt": format_decimal_plain(equity_usdt),
                    },
                    decision_ts=decision_now_ts,
                )

        decision_details = {
            **size_details,
            "equity_source": equity_source,
            "signal_price": format_decimal_plain(planned_dec),
            "basis_ref_price": format_decimal_plain(basis_ref_dec),
            "okx_mid": format_decimal_plain(okx_mid),
            "basis_pct": format_decimal_plain(basis_pct),
        }
        if prefetched_balance is not None:
            decision_details["avail_usdt"] = format_decimal_plain(prefetched_balance[0])
            decision_details["live_equity_usdt"] = format_decimal_plain(prefetched_balance[1])

        if self.config.mode == ExecutionMode.SHADOW:
            proposed_status = (
                IntentStatus.SHADOW_PENDING.value
                if entry_norm == "wait_pullback"
                else IntentStatus.SHADOW_APPROVED.value
            )
            intent, created_new = self.store.record_intent_with_slot_check(
                request=request,
                proposed_status=proposed_status,
                reason_code=None,
                order_plan=plan.to_json_dict(),
                details=decision_details,
                max_active_positions=self.config.max_active_positions,
                now_ts=decision_now_ts,
                pending_bar_limit=effective_bar_limit,
                reject_status=IntentStatus.SHADOW_REJECTED.value,
            )
            if created_new and intent.status == IntentStatus.SHADOW_REJECTED.value:
                logger.warning(
                    f"[Execution.SHADOW] {intent.status} [{signal_key}] "
                    f"reason={intent.reason_code or 'SLOT_REJECTED'}"
                )
            return intent

        return await self._submit_exchange_entry_locked(
            request=request,
            plan=plan,
            entry_norm=entry_norm,
            candle_close_ts=candle_close_ts,
            effective_bar_limit=effective_bar_limit,
            decision_details=decision_details,
            decision_now_ts=decision_now_ts,
        )

    async def _submit_exchange_entry_locked(
        self,
        request: SignalIntentRequest,
        plan: OrderPlan,
        entry_norm: str,
        candle_close_ts: int,
        effective_bar_limit: int,
        decision_details: dict[str, Any],
        decision_now_ts: int,
    ) -> ExecutionIntent:
        assert self.store is not None and self.private_client is not None
        signal_key = request.signal_key
        mode_tag = self.config.mode.value

        pos_side = _resolve_pos_side(self._pos_mode, request.direction)
        lev_str = format_decimal_plain(plan.leverage)
        lev_key = (plan.inst_id, pos_side, lev_str)

        if lev_key not in self._configured_leverage:
            lev_resp = await self.private_client.set_leverage(
                inst_id=plan.inst_id,
                leverage=lev_str,
                mgn_mode="isolated",
                pos_side=pos_side,
            )
            lev_now_ts = int(self._clock())
            if not lev_resp.ok:
                err_code = lev_resp.s_code or lev_resp.code or "HTTP_ERROR"
                safe_lev_msg = self._safe_error_msg(lev_resp.s_msg or lev_resp.msg)
                intent, _ = self.store.record_intent_with_slot_check(
                    request=request,
                    proposed_status=IntentStatus.REJECTED_EXCHANGE.value,
                    reason_code="REJECTED_SET_LEVERAGE_FAILED",
                    order_plan=None,
                    details={
                        **decision_details,
                        "inst_id": plan.inst_id,
                        "pos_side": pos_side,
                        "okx_code": err_code,
                        "okx_msg": safe_lev_msg,
                    },
                    max_active_positions=self.config.max_active_positions,
                    now_ts=lev_now_ts,
                    pending_bar_limit=effective_bar_limit,
                    reject_status=IntentStatus.REJECTED_PREFLIGHT.value,
                )
                logger.error(
                    f"[Execution.{mode_tag}] {intent.status} [{signal_key}] "
                    f"reason=REJECTED_SET_LEVERAGE_FAILED inst={plan.inst_id} code={err_code} msg={safe_lev_msg}"
                )
                return intent
            self._configured_leverage.add(lev_key)

        post_lev_float = float(self._clock())
        post_lev_ts = int(post_lev_float)
        if (post_lev_float - float(candle_close_ts)) > float(self.config.stale_sec):
            age_sec_val = round(post_lev_float - float(candle_close_ts), 3)
            intent, _ = self.store.record_intent_with_slot_check(
                request=request,
                proposed_status=IntentStatus.REJECTED_PREFLIGHT.value,
                reason_code="REJECTED_STALE_SIGNAL",
                order_plan=None,
                details={
                    "signal_candle_ts": int(request.signal_candle_ts),
                    "candle_close_ts": candle_close_ts,
                    "now_ts": post_lev_ts,
                    "age_sec": age_sec_val,
                    "stale_sec": self.config.stale_sec,
                },
                max_active_positions=self.config.max_active_positions,
                now_ts=post_lev_ts,
                pending_bar_limit=effective_bar_limit,
                reject_status=IntentStatus.REJECTED_PREFLIGHT.value,
            )
            logger.warning(
                f"[Execution.{mode_tag}] {intent.status} [{signal_key}] "
                f"reason=REJECTED_STALE_SIGNAL age_sec={age_sec_val} stale_sec={self.config.stale_sec}"
            )
            return intent

        side = "buy" if str(request.direction).strip().upper() == "BUY" else "sell"
        ord_type = "limit" if entry_norm == "wait_pullback" else "market"
        px_str = format_decimal_plain(plan.entry_price) if ord_type == "limit" else None
        sz_str = format_decimal_plain(plan.entry_contracts)
        cl_ord_id = make_client_order_id(signal_key, role="ENTRY")

        # [R3/Invariant 4] Commit-Before-Submit atomically with slot lock
        intent, created_new = self.store.record_intent_with_slot_check(
            request=request,
            proposed_status=IntentStatus.SUBMITTING.value,
            reason_code=None,
            order_plan=plan.to_json_dict(),
            details={**decision_details, "cl_ord_id": cl_ord_id, "ord_type": ord_type},
            max_active_positions=self.config.max_active_positions,
            now_ts=post_lev_ts,
            pending_bar_limit=effective_bar_limit,
            reject_status=IntentStatus.REJECTED_PREFLIGHT.value,
            initial_order={
                "role": "ENTRY",
                "inst_id": plan.inst_id,
                "cl_ord_id": cl_ord_id,
                "side": side,
                "pos_side": pos_side,
                "ord_type": ord_type,
                "td_mode": "isolated",
                "px": px_str,
                "sz": sz_str,
                "exchange_state": "submitting",
            },
        )
        if not created_new or intent.status != IntentStatus.SUBMITTING.value:
            if created_new:
                logger.warning(
                    f"[Execution.{mode_tag}] {intent.status} [{signal_key}] reason={intent.reason_code or 'SLOT_REJECTED'}"
                )
            return intent

        place_resp = await self.private_client.place_order(
            inst_id=plan.inst_id,
            td_mode="isolated",
            side=side,
            ord_type=ord_type,
            sz=sz_str,
            cl_ord_id=cl_ord_id,
            px=px_str,
            pos_side=pos_side,
        )
        after_ts = int(self._clock())

        if _is_ambiguous_place_error(place_resp):
            err_code = place_resp.s_code or place_resp.code or "TRANSPORT"
            safe_msg = self._safe_error_msg(place_resp.s_msg or place_resp.msg)
            logger.warning(
                f"[Execution.{mode_tag}] ORDER_UNKNOWN [{signal_key}] inst={plan.inst_id} "
                f"cl_ord_id={cl_ord_id} code={err_code} msg={safe_msg}"
            )
            updated = self.store.transition_intent_and_order(
                signal_key=signal_key,
                new_status=IntentStatus.ORDER_UNKNOWN.value,
                reason_code="EXCHANGE_ORDER_UNKNOWN",
                event_type="ORDER_SUBMIT_UNKNOWN",
                now_ts=after_ts,
                details={"cl_ord_id": cl_ord_id, "err_code": err_code, "msg": safe_msg},
                order_updates={
                    "exchange_state": "unknown",
                    "last_error_code": err_code,
                    "last_error_msg": safe_msg,
                },
            )
            return updated or intent

        if not place_resp.ok:
            raw_code = place_resp.s_code or place_resp.code or "REJECTED"
            safe_msg = self._safe_error_msg(place_resp.s_msg or place_resp.msg)
            logger.error(
                f"[Execution.{mode_tag}] REJECTED_EXCHANGE [{signal_key}] inst={plan.inst_id} "
                f"side={side} ord_type={ord_type} sz={sz_str} px={px_str} code={raw_code} msg={safe_msg}"
            )
            updated = self.store.transition_intent_and_order(
                signal_key=signal_key,
                new_status=IntentStatus.REJECTED_EXCHANGE.value,
                reason_code=f"OKX_{raw_code}",
                event_type="ORDER_REJECTED_EXCHANGE",
                now_ts=after_ts,
                details={"cl_ord_id": cl_ord_id, "okx_code": raw_code, "okx_msg": safe_msg},
                order_updates={
                    "exchange_state": "rejected",
                    "last_error_code": raw_code,
                    "last_error_msg": safe_msg,
                },
            )
            return updated or intent

        ord_id = str(place_resp.data[0].get("ordId", "") or "").strip() if place_resp.data else ""
        ord_id_val = ord_id or None

        if ord_type == "limit":
            updated = self.store.transition_intent_and_order(
                signal_key=signal_key,
                new_status=IntentStatus.OPEN_ORDER.value,
                reason_code=None,
                event_type="ORDER_PLACED_LIMIT",
                now_ts=after_ts,
                details={"cl_ord_id": cl_ord_id, "ord_id": ord_id_val, "px": px_str, "sz": sz_str},
                order_updates={"ord_id": ord_id_val, "exchange_state": "live"},
            )
            logger.info(
                f"[Execution.{mode_tag}] ORDER_PLACED_LIMIT [{signal_key}] inst={plan.inst_id} "
                f"side={side} ord_type={ord_type} px={px_str} sz={sz_str} ord_id={ord_id_val} state=live"
            )
            return updated or intent

        # Market entry (`now`): immediately verify actual fill state via get_order
        q_resp = await self.private_client.get_order(
            inst_id=plan.inst_id,
            cl_ord_id=cl_ord_id,
            ord_id=ord_id_val,
        )
        q_ts = int(self._clock())
        snap = _extract_order_snapshot(q_resp.data[0]) if (q_resp.ok and q_resp.data) else None
        if _is_timeout_or_transport(q_resp) or not q_resp.ok or snap is None:
            err_code = q_resp.s_code or q_resp.code or "QUERY_ERROR"
            safe_q_msg = self._safe_error_msg(q_resp.s_msg or q_resp.msg)
            logger.warning(
                f"[Execution.{mode_tag}] ORDER_QUERY_UNKNOWN [{signal_key}] inst={plan.inst_id} "
                f"cl_ord_id={cl_ord_id} ord_id={ord_id_val} code={err_code} msg={safe_q_msg}"
            )
            updated = self.store.transition_intent_and_order(
                signal_key=signal_key,
                new_status=IntentStatus.ORDER_UNKNOWN.value,
                reason_code="EXCHANGE_MARKET_QUERY_UNKNOWN",
                event_type="ORDER_QUERY_UNKNOWN",
                now_ts=q_ts,
                details={"cl_ord_id": cl_ord_id, "ord_id": ord_id_val, "err_code": err_code},
                order_updates={
                    "ord_id": ord_id_val,
                    "exchange_state": "unknown",
                    "last_error_code": err_code,
                    "last_error_msg": safe_q_msg,
                },
            )
            return updated or intent

        state = snap["state"]
        acc_fill = snap["acc_fill_sz"]
        order_patch = {
            "ord_id": snap["ord_id"] or ord_id_val,
            "filled_sz": snap["filled_sz_str"],
            "avg_px": snap["avg_px"],
            "exchange_state": state,
            "last_error_code": None,
            "last_error_msg": None,
        }
        if state == "filled":
            new_st, r_code, ev_type = IntentStatus.FILLED.value, None, "ORDER_FILLED_MARKET"
        elif state == "partially_filled":
            new_st, r_code, ev_type = IntentStatus.PARTIALLY_FILLED.value, None, "ORDER_PARTIALLY_FILLED_MARKET"
        elif state == "canceled":
            if acc_fill > Decimal("0"):
                new_st, r_code, ev_type = (
                    IntentStatus.FILLED.value,
                    "PARTIALLY_FILLED_REMAINDER_CANCELLED",
                    "ORDER_PARTIAL_FILL_MARKET",
                )
            else:
                new_st, r_code, ev_type = (
                    IntentStatus.REJECTED_EXCHANGE.value,
                    "MARKET_UNFILLED_CANCELED",
                    "ORDER_REJECTED_EXCHANGE",
                )
        else:
            new_st, r_code, ev_type = IntentStatus.OPEN_ORDER.value, None, "ORDER_PLACED_MARKET_LIVE"

        updated = self.store.transition_intent_and_order(
            signal_key=signal_key,
            new_status=new_st,
            reason_code=r_code,
            event_type=ev_type,
            now_ts=q_ts,
            details={"cl_ord_id": cl_ord_id, "ord_id": order_patch["ord_id"], "filled_sz": snap["filled_sz_str"], "avg_px": snap["avg_px"]},
            order_updates=order_patch,
        )
        if new_st == IntentStatus.REJECTED_EXCHANGE.value:
            logger.error(
                f"[Execution.{mode_tag}] {ev_type} [{signal_key}] inst={plan.inst_id} "
                f"side={side} ord_type={ord_type} sz={sz_str} px={px_str} "
                f"reason={r_code} ord_id={order_patch['ord_id']} state={state}"
            )
        else:
            logger.info(
                f"[Execution.{mode_tag}] {ev_type} [{signal_key}] inst={plan.inst_id} "
                f"side={side} ord_type={ord_type} sz={sz_str} px={px_str} "
                f"filled_sz={snap['filled_sz_str']} avg_px={snap['avg_px']} "
                f"ord_id={order_patch['ord_id']} state={state}"
            )
        if (
            updated is not None
            and updated.status == IntentStatus.FILLED.value
            and self.position_manager is not None
        ):
            self.position_manager.config = self.config
            pos_resp = await self.private_client.get_positions(inst_type="SWAP", inst_id=plan.inst_id)
            pend_resp = await self.private_client.get_pending_orders(inst_type="SWAP", inst_id=plan.inst_id)
            algo_resp = await self.private_client.get_pending_algo_orders(ord_type="conditional", inst_type="SWAP", inst_id=plan.inst_id)
            if pos_resp.ok and pend_resp.ok and algo_resp.ok:
                p_cl = {str(r.get("clOrdId", "") or "").strip() for r in pend_resp.data if str(r.get("clOrdId", "") or "").strip()}
                a_cl = {str(r.get("algoClOrdId", "") or "").strip() for r in algo_resp.data if str(r.get("algoClOrdId", "") or "").strip()}
                await self.position_manager.sync_and_manage_filled_intent(updated, pos_resp.data, p_cl, a_cl)
        return updated or intent

    def on_closed_candle(
        self,
        asset: str,
        timeframe: str,
        candle_ts: int,
        latest_advice_validity_status: Optional[str] = None,
        candle_ohlc: Optional[tuple[float, float, float, float]] = None,
    ) -> list[ExecutionIntent]:
        """
        Update active SHADOW/TESTNET intents on a closed candle (strictly mode-scoped):
        - SHADOW: SHADOW_PENDING / SHADOW_APPROVED only.
        - TESTNET: OPEN_ORDER / PARTIALLY_FILLED (`wait_pullback`) + FILLED (DCA candle snapshot).
        Kill-switch MUST NOT block pending order cancellations or open-position exits.
        """
        if not self.is_enabled or self.store is None:
            return []
        if not self._verify_db_owner_for_hook():
            return []
        if self.config.mode == ExecutionMode.SHADOW:
            return self.store.evaluate_closed_candle(
                asset=asset,
                timeframe=timeframe,
                candle_ts=int(candle_ts),
                validity_status=latest_advice_validity_status,
                now_ts=int(self._clock()),
                candle_ohlc=candle_ohlc,
                sim_cfg=self._sim_cfg,
                allowed_statuses=_SHADOW_CANDLE_STATUSES,
            )
        if self.is_exchange_mode:
            return self.store.evaluate_closed_candle(
                asset=asset,
                timeframe=timeframe,
                candle_ts=int(candle_ts),
                validity_status=latest_advice_validity_status,
                now_ts=int(self._clock()),
                candle_ohlc=candle_ohlc,
                sim_cfg=None,
                allowed_statuses=_TESTNET_CANDLE_WITH_FILLED_STATUSES,
            )
        return []

    def on_shadow_track_closed(
        self,
        signal_key: str,
        reason: str = "paper_track_closed",
    ) -> Optional[ExecutionIntent]:
        """
        SHADOW-only cleanup hook releasing the held slot when the paper track completes.
        Strictly no-op in TESTNET/LIVE where exchange fills and reconciliation govern slots.
        """
        if self.config.mode != ExecutionMode.SHADOW or self.store is None:
            return None
        if not self._verify_db_owner_for_hook():
            return None
        return self.store.close_shadow_intent(
            signal_key=signal_key,
            reason=reason,
            now_ts=int(self._clock()),
        )

    def get_pending_intent(self, asset: str, timeframe: str) -> Optional[ExecutionIntent]:
        if not self.is_enabled or self.store is None:
            return None
        if not self._verify_db_owner_for_hook():
            return None
        if self.config.mode == ExecutionMode.SHADOW:
            allowed: Optional[tuple[str, ...]] = (IntentStatus.SHADOW_PENDING.value,)
        elif self.is_exchange_mode:
            allowed = _TESTNET_CANDLE_STATUSES
        else:
            return None
        return self.store.get_pending_intent(asset, timeframe, allowed_statuses=allowed)

    def get_active_candle_intent(self, asset: str, timeframe: str) -> Optional[ExecutionIntent]:
        """Return active intent needing closed-candle OHLC updates (includes `FILLED` `now` intents in TESTNET/LIVE)."""
        if not self.is_enabled or self.store is None:
            return None
        if not self._verify_db_owner_for_hook():
            return None
        if self.config.mode == ExecutionMode.SHADOW:
            allowed: Optional[tuple[str, ...]] = _SHADOW_CANDLE_STATUSES
        elif self.is_exchange_mode:
            allowed = _TESTNET_CANDLE_WITH_FILLED_STATUSES
        else:
            return None
        return self.store.get_pending_intent(asset, timeframe, allowed_statuses=allowed, entry_type_filter=None)

    def build_signal_key(self, asset: str, timeframe: str, signal_candle_ts: int, direction: str) -> str:
        return make_signal_key(asset, timeframe, signal_candle_ts, direction)

    def has_active_asset_slot(self, asset: str) -> bool:
        """Return True if `asset` holds an active mode-scoped slot (fail-closed True on DB error or mode mismatch)."""
        if not self.is_enabled or self.store is None:
            return False
        if not self._verify_db_owner_for_hook():
            return True
        try:
            return self.store.has_active_asset_slot(
                asset,
                active_statuses=self._active_mode_slot_statuses(),
            )
        except Exception as exc:
            logger.warning(
                f"[Execution.{self.config.mode.value}] Failed to check active slot for {asset}: {self._safe_error_msg(exc)}"
            )
            return True

    def get_status_summary(self) -> dict[str, Any]:
        """Read-only execution health/error summary for Web UI snapshot exposure."""
        if not self.is_enabled or self.store is None:
            return {"mode": self.config.mode.value, "enabled": False}
        summary: dict[str, Any] = {
            "mode": self.config.mode.value,
            "enabled": True,
            "live_armed": bool(self.config.live_armed),
            "dynamic_equity": bool(self.config.dynamic_equity),
            "kill_switch": bool(self.config.kill_switch),
            "startup_reconciled": bool(self._startup_reconciled),
            "db_owner_ok": bool(self._db_owner_ok),
            "db_owner_error": self._db_owner_error,
            "pos_mode": self._pos_mode,
            "acct_lv": self._acct_lv,
            "min_equity_usdt": format_decimal_plain(self.config.min_equity_usdt),
            "last_equity_usdt": (
                format_decimal_plain(self._last_equity_usdt)
                if self._last_equity_usdt is not None
                else None
            ),
            "last_avail_usdt": (
                format_decimal_plain(self._last_avail_usdt)
                if self._last_avail_usdt is not None
                else None
            ),
            "equity_floor_breached": bool(self._equity_floor_breached),
            "halted_assets": sorted(self._reconcile_halted_assets),
            "summary_available": True,
            "summary_error": None,
            "active_slot_count": 0,
            "status_counts": {},
            "last_error": None,
        }
        if not self._verify_db_owner_for_hook():
            summary["db_owner_ok"] = bool(self._db_owner_ok)
            summary["db_owner_error"] = self._db_owner_error
            summary["summary_available"] = False
            summary["summary_error"] = self._db_owner_error or "DB ownership unverified"
            summary["active_slot_count"] = None
            summary["status_counts"] = None
            summary["last_error"] = None
            return summary
        try:
            store_summary = self.store.get_status_summary(active_statuses=tuple(SLOT_HOLDING_STATUSES))
            last_err = store_summary.get("last_error")
            if isinstance(last_err, dict) and last_err.get("okx_msg"):
                last_err = {**last_err, "okx_msg": self._safe_error_msg(last_err.get("okx_msg"))}
            summary["active_slot_count"] = int(store_summary.get("active_slot_count", 0))
            summary["status_counts"] = dict(store_summary.get("status_counts") or {})
            summary["last_error"] = last_err
        except Exception as exc:
            err_text = self._safe_error_msg(exc)
            logger.warning(f"[Execution.{self.config.mode.value}] Failed to read status summary: {err_text}")
            summary["summary_available"] = False
            summary["summary_error"] = err_text
            summary["active_slot_count"] = None
            summary["status_counts"] = None
            summary["last_error"] = None
        return summary
