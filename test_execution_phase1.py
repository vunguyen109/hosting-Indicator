"""Comprehensive deterministic tests for Phase 1 Execution Gateway (OFF -> SHADOW · OKX SWAP)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import engine
from execution import (
    OKX_INSTRUMENTS_URL,
    OKX_SWAP_SYMBOLS,
    OKX_TICKER_URL,
    ExecutionConfig,
    ExecutionManager,
    InstrumentSpec,
    IntentStatus,
    OKXPublicClient,
    SignalIntentRequest,
    build_order_plan,
    make_signal_key,
)

# Live OKX SWAP specs sampled from /api/v5/public/instruments?instType=SWAP
LIVE_OKX_SPECS: dict[str, dict] = {
    "BTC": {
        "instId": "BTC-USDT-SWAP",
        "state": "live",
        "ctVal": "0.01",
        "ctValCcy": "BTC",
        "minSz": "0.01",
        "lotSz": "0.01",
        "tickSz": "0.1",
        "lever": "100",
        "last": "44642.3",
        "bidPx": "44642.0",
        "askPx": "44642.6",
    },
    "ETH": {
        "instId": "ETH-USDT-SWAP",
        "state": "live",
        "ctVal": "0.1",
        "ctValCcy": "ETH",
        "minSz": "0.01",
        "lotSz": "0.01",
        "tickSz": "0.01",
        "lever": "100",
        "last": "1413.66",
        "bidPx": "1413.60",
        "askPx": "1413.70",
    },
    "XAU": {
        "instId": "XAU-USDT-SWAP",
        "state": "live",
        "ctVal": "0.001",
        "ctValCcy": "XAU",
        "minSz": "1",
        "lotSz": "1",
        "tickSz": "0.1",
        "lever": "100",
        "last": "3795.9",
        "bidPx": "3795.8",
        "askPx": "3796.0",
    },
    "XAG": {
        "instId": "XAG-USDT-SWAP",
        "state": "live",
        "ctVal": "0.01",
        "ctValCcy": "XAG",
        "minSz": "1",
        "lotSz": "1",
        "tickSz": "0.01",
        "lever": "100",
        "last": "46.32",
        "bidPx": "46.31",
        "askPx": "46.33",
    },
    "WTI": {
        "instId": "CL-USDT-SWAP",
        "state": "live",
        "ctVal": "0.1",
        "ctValCcy": "CL",
        "minSz": "1",
        "lotSz": "1",
        "tickSz": "0.01",
        "lever": "100",
        "last": "83.35",
        "bidPx": "83.34",
        "askPx": "83.36",
    },
    "BRENT": {
        "instId": "BZ-USDT-SWAP",
        "state": "live",
        "ctVal": "0.01",
        "ctValCcy": "BZ",
        "minSz": "1",
        "lotSz": "1",
        "tickSz": "0.01",
        "lever": "100",
        "last": "91.67",
        "bidPx": "91.66",
        "askPx": "91.68",
    },
}


class FakeClock:
    def __init__(self, now_ts: float = 1_700_003_700.0) -> None:
        self.now = float(now_ts)

    def __call__(self) -> float:
        return self.now


def _make_offline_okx_client(clock: FakeClock, overrides: dict | None = None):
    calls: list[tuple[str, dict | None]] = []
    specs_by_asset = {k: dict(v) for k, v in LIVE_OKX_SPECS.items()}
    if overrides:
        for asset, upd in overrides.items():
            specs_by_asset[asset].update(upd)
    by_inst = {v["instId"]: v for v in specs_by_asset.values()}

    async def fetcher(url: str, params: dict | None):
        calls.append((url, dict(params) if params else None))
        if url == OKX_INSTRUMENTS_URL:
            return {"code": "0", "data": list(by_inst.values())}
        if url == OKX_TICKER_URL and params and "instId" in params:
            row = by_inst.get(params["instId"])
            if row is None:
                return {"code": "0", "data": []}
            return {
                "code": "0",
                "data": [
                    {
                        "instId": row["instId"],
                        "bidPx": row["bidPx"],
                        "askPx": row["askPx"],
                        "last": row["last"],
                        "ts": str(int(clock() * 1000)),
                    }
                ],
            }
        return None

    client = OKXPublicClient(fetcher=fetcher, clock=clock, spec_ttl_seconds=3600.0)
    return client, calls


def _make_shadow_config(db_path: str, **kwargs) -> ExecutionConfig:
    env = {
        "EXECUTION_MODE": str(kwargs.pop("mode", "SHADOW")),
        "EXECUTION_LIVE_ARMED": "1" if kwargs.pop("live_armed", False) else "0",
        "EXECUTION_MAX_ACTIVE_POSITIONS": str(kwargs.pop("max_active_positions", 5)),
        "EXECUTION_MIN_EQUITY_USDT": str(kwargs.pop("min_equity_usdt", "0")),
        "EXECUTION_DB_PATH": db_path,
        "EXECUTION_EQUITY_USDT": str(kwargs.pop("equity", "100.0")),
        "EXECUTION_MAX_BASIS_PCT": str(kwargs.pop("max_basis_pct", "0.015")),
        "EXECUTION_STALE_SEC": str(kwargs.pop("stale_sec", 900)),
        "EXECUTION_KILL_SWITCH": "1" if kwargs.pop("kill_switch", False) else "0",
    }
    return ExecutionConfig.from_config_and_env(engine.CONFIG, env=env)


class TestExecutionPhase1(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "phase1_exec.db")
        self.clock = FakeClock(1_700_000_100.0)  # 100s past close_ts_utc=1_700_000_000

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_r1_off_mode_has_zero_db_or_http_side_effects(self) -> None:
        cfg = ExecutionConfig.from_config_and_env(
            engine.CONFIG,
            env={"EXECUTION_MODE": "OFF", "EXECUTION_DB_PATH": self.db_path},
        )
        okx_client, calls = _make_offline_okx_client(self.clock)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        self.assertFalse(mgr.is_enabled)
        self.assertIsNone(mgr.store)
        self.assertIsNone(mgr.okx_client)

        req = SignalIntentRequest(
            asset="BTC",
            timeframe="1h",
            direction="BUY",
            entry_type="now",
            signal_candle_ts=1_700_000_000,
            planned_entry=Decimal("44642.3"),
        )
        self.assertIsNone(await mgr.on_signal_intent(req))
        self.assertEqual([], mgr.on_closed_candle("BTC", "1h", 1_700_003_600, "fresh"))
        self.assertEqual([], calls)
        self.assertFalse(Path(self.db_path).exists())

    async def test_r1_testnet_and_live_fail_closed_in_phase1(self) -> None:
        """LIVE and unknown modes remain strictly fail-closed (TESTNET moved to Phase 2)."""
        for blocked_mode in ("LIVE", "UNKNOWN_MODE"):
            db_file = str(Path(self._tmp.name) / f"{blocked_mode.lower()}.db")
            cfg = _make_shadow_config(db_file, mode=blocked_mode)
            okx_client, calls = _make_offline_okx_client(self.clock)
            mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
            self.assertTrue(mgr.is_enabled)

            req = SignalIntentRequest(
                asset="BTC",
                timeframe="1h",
                direction="BUY",
                entry_type="now",
                signal_candle_ts=1_700_000_000,
                planned_entry=Decimal("44642.3"),
            )
            intent = await mgr.on_signal_intent(req)
            self.assertIsNotNone(intent)
            self.assertEqual(intent.status, IntentStatus.SHADOW_REJECTED.value)
            self.assertEqual(intent.reason_code, "REJECTED_MODE_NOT_ENABLED")
            self.assertEqual([], calls)

    async def test_r2_sqlite_schema_and_replay_idempotency(self) -> None:
        cfg = _make_shadow_config(self.db_path)
        okx_client, calls = _make_offline_okx_client(self.clock)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)

        req = SignalIntentRequest(
            asset="BTC",
            timeframe="1h",
            direction="BUY",
            entry_type="wait_pullback",
            signal_candle_ts=1_700_000_000,
            planned_entry=Decimal("44642.3"),
        )
        first = await mgr.on_signal_intent(req)
        self.assertIsNotNone(first)
        self.assertEqual(first.status, IntentStatus.SHADOW_PENDING.value)
        self.assertEqual(first.signal_key, make_signal_key("BTC", "1h", 1_700_000_000, "BUY"))

        # Simulate process restart with new ExecutionManager pointing to same SQLite DB
        calls_before = len(calls)
        mgr_restarted = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        second = await mgr_restarted.on_signal_intent(req)
        self.assertIsNotNone(second)
        self.assertEqual(second.intent_id, first.intent_id)
        self.assertEqual(second.status, IntentStatus.SHADOW_PENDING.value)
        # Replay returned cached intent without extra OKX HTTP calls or duplicate decision rows
        self.assertEqual(len(calls), calls_before)
        decisions = mgr_restarted.store.list_decisions(first.signal_key)
        self.assertEqual(len(decisions), 1)

        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
            }
            self.assertTrue({"execution_intents", "execution_decisions", "execution_meta"}.issubset(tables))
            cnt = conn.execute("SELECT COUNT(*) FROM execution_intents;").fetchone()[0]
            self.assertEqual(cnt, 1)

    async def test_r3_atomic_slot_cross_tf_and_4h_priority(self) -> None:
        # 1) Same asset across 4h and 1h (and BUY vs SELL) at same close: 4h MUST win over 1h
        cfg = _make_shadow_config(self.db_path)
        okx_client, _ = _make_offline_okx_client(self.clock)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        # 4h bar closed at 1_700_003_600 -> signal_candle_ts = 1700003600 - 14400 = 1699989200
        # Test shared close batch where both 1h and 4h pass stale check with identical signal_candle_ts
        req_1h = SignalIntentRequest("BTC", "1h", "SELL", "now", 1_700_000_000, Decimal("44642.3"))
        req_4h = SignalIntentRequest("BTC", "4h", "BUY", "now", 1_700_000_000, Decimal("44642.3"))

        # Pass 1h first in unsorted list; process_signal_batch MUST sort 4h before 1h
        res = await mgr.process_signal_batch([req_1h, req_4h])
        by_tf = {r.timeframe: r for r in res}
        self.assertEqual(by_tf["4h"].status, IntentStatus.SHADOW_APPROVED.value)
        self.assertEqual(by_tf["1h"].status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(by_tf["1h"].reason_code, "REJECTED_CONCURRENT_SAME_ASSET")

        # 2) Portfolio cap max 5 slots: fill 4 more distinct assets (ETH, XAU, XAG, WTI), then 6th asset (BRENT) rejected;
        # also verify 4h wins last open slot over 1h from a different asset!
        for asset in ("ETH", "XAU", "XAG"):
            px = Decimal(LIVE_OKX_SPECS[asset]["last"])
            out = await mgr.on_signal_intent(
                SignalIntentRequest(asset, "1h", "BUY", "now", 1_700_000_000, px)
            )
            self.assertEqual(out.status, IntentStatus.SHADOW_APPROVED.value)

        # Now 4/5 slots occupied (BTC, ETH, XAU, XAG). Compete WTI 1h vs BRENT 4h on last slot: BRENT 4h must win!
        wti_1h = SignalIntentRequest("WTI", "1h", "BUY", "now", 1_700_000_000, Decimal(LIVE_OKX_SPECS["WTI"]["last"]))
        brent_4h = SignalIntentRequest("BRENT", "4h", "BUY", "now", 1_700_000_000, Decimal(LIVE_OKX_SPECS["BRENT"]["last"]))
        res_last = await mgr.process_signal_batch([wti_1h, brent_4h])
        by_asset = {r.asset: r for r in res_last}
        self.assertEqual(by_asset["BRENT"].status, IntentStatus.SHADOW_APPROVED.value)
        self.assertEqual(by_asset["WTI"].status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(by_asset["WTI"].reason_code, "REJECTED_MAX_SLOTS")

    def test_r4_decimal_sizing_all_6_okx_assets_and_rejections(self) -> None:
        for asset, raw in LIVE_OKX_SPECS.items():
            spec = OKXPublicClient.parse_instrument(raw)
            self.assertIsNotNone(spec)
            self.assertEqual(spec.inst_id, OKX_SWAP_SYMBOLS[asset])
            for direction in ("BUY", "SELL"):
                plan, err, _ = build_order_plan(
                    spec=spec,
                    direction=direction,
                    entry_type="wait_pullback",
                    planned_entry=Decimal(raw["last"]),
                    equity_usdt=Decimal("100.0"),
                )
                self.assertIsNone(err, f"{asset} {direction} unexpectedly failed: {err}")
                self.assertIsNotNone(plan)
                self.assertGreaterEqual(plan.entry_contracts, spec.min_sz)
                self.assertEqual(sum(plan.tp_contracts), plan.entry_contracts)
                for tp_sz in plan.tp_contracts:
                    self.assertGreaterEqual(tp_sz, spec.min_sz)
                    self.assertEqual(tp_sz % spec.lot_sz, Decimal("0"))
                self.assertGreaterEqual(plan.dca_contracts, spec.min_sz)
                self.assertEqual(plan.dca_contracts % spec.lot_sz, Decimal("0"))
                self.assertEqual(plan.entry_price % spec.tick_sz, Decimal("0"))
                self.assertEqual(plan.dca_trigger_price % spec.tick_sz, Decimal("0"))
                for tp_px in plan.tp_prices:
                    self.assertEqual(tp_px % spec.tick_sz, Decimal("0"))

        # Tiny equity below minSz -> REJECTED_MIN_SIZE
        btc_spec = OKXPublicClient.parse_instrument(LIVE_OKX_SPECS["BTC"])
        plan_small, err_small, _ = build_order_plan(
            spec=btc_spec,
            direction="BUY",
            entry_type="now",
            planned_entry=Decimal("44642.3"),
            equity_usdt=Decimal("4.0"),
        )
        self.assertIsNone(plan_small)
        self.assertEqual(err_small, "REJECTED_MIN_SIZE")

        # Entry meets minSz (2 contracts), but cannot split into 3 TPs >= minSz -> REJECTED_LADDER_UNSPLITTABLE
        cl_spec = OKXPublicClient.parse_instrument(LIVE_OKX_SPECS["WTI"])
        plan_unsplit, err_unsplit, _ = build_order_plan(
            spec=cl_spec,
            direction="BUY",
            entry_type="now",
            planned_entry=Decimal("83.35"),
            equity_usdt=Decimal("25.0"),  # target notional $18.75 -> 2 contracts -> tp1=0 < 1
        )
        self.assertIsNone(plan_unsplit)
        self.assertEqual(err_unsplit, "REJECTED_LADDER_UNSPLITTABLE")

        # SELL DCA trigger price +16% makes DCA contract < minSz when equity borderline ($40 on CL: 3 contracts -> TP=1,1,1 passes, DCA $22.5*0.25/$9.67=0 < 1)
        plan_dca_fail, err_dca_fail, details_dca = build_order_plan(
            spec=cl_spec,
            direction="SELL",
            entry_type="now",
            planned_entry=Decimal("83.35"),
            equity_usdt=Decimal("40.0"),  # 3 contracts -> TP=(1,1,1) passes, SELL DCA at 96.69 requires $9.67 > $6.25 -> 0
        )
        self.assertIsNone(plan_dca_fail)
        self.assertEqual(err_dca_fail, "REJECTED_LADDER_UNSPLITTABLE")
        self.assertEqual(details_dca.get("leg"), "dca")

        # Leverage exceeding max_lev -> REJECTED_INVALID_SPEC
        low_lev_spec = InstrumentSpec("XAU-USDT-SWAP", Decimal("0.001"), Decimal("1"), Decimal("1"), Decimal("0.1"), Decimal("3"))
        plan_inv, err_inv, _ = build_order_plan(
            spec=low_lev_spec,
            direction="BUY",
            entry_type="now",
            planned_entry=Decimal("3795.9"),
            equity_usdt=Decimal("100.0"),
            leverage=Decimal("5"),
        )
        self.assertIsNone(plan_inv)
        self.assertEqual(err_inv, "REJECTED_INVALID_SPEC")

    async def test_r5_okx_ttl_cache_stale_guard_and_basis_guard(self) -> None:
        cfg = _make_shadow_config(self.db_path, max_basis_pct="0.015", stale_sec=900)
        okx_client, calls = _make_offline_okx_client(self.clock)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)

        # 1) Stale signal (> 900s past close_ts_utc) for both 1h and 4h
        stale_req = SignalIntentRequest(
            asset="BTC",
            timeframe="1h",
            direction="BUY",
            entry_type="now",
            signal_candle_ts=1_700_000_000 - 3600,  # close_ts_utc=1699996400, now=1700000100 -> 3700s stale
            planned_entry=Decimal("44642.3"),
        )
        stale_res = await mgr.on_signal_intent(stale_req)
        self.assertEqual(stale_res.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(stale_res.reason_code, "REJECTED_STALE_SIGNAL")

        stale_4h_req = SignalIntentRequest(
            asset="ETH",
            timeframe="4h",
            direction="BUY",
            entry_type="now",
            signal_candle_ts=1_700_000_000 - 3600,  # close_ts_utc=1699996400 -> still 3700s stale even on 4h
            planned_entry=Decimal("1413.66"),
        )
        stale_4h_res = await mgr.on_signal_intent(stale_4h_req)
        self.assertEqual(stale_4h_res.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(stale_4h_res.reason_code, "REJECTED_STALE_SIGNAL")
        self.assertEqual([], calls)  # Rejected before hitting OKX

        # 2) Basis exceeded (> 1.5% difference from OKX mid) -> logged in execution_decisions
        basis_req = SignalIntentRequest(
            asset="XAU",
            timeframe="1h",
            direction="BUY",
            entry_type="wait_pullback",
            signal_candle_ts=1_700_000_000,
            planned_entry=Decimal("3900.0"),  # >2.7% away from 3795.9
        )
        basis_res = await mgr.on_signal_intent(basis_req)
        self.assertEqual(basis_res.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(basis_res.reason_code, "REJECTED_BASIS_EXCEEDED")
        decisions = mgr.store.list_decisions(basis_res.signal_key)
        self.assertEqual(len(decisions), 1)
        self.assertIn("signal_price", decisions[0].details)
        self.assertIn("okx_mid", decisions[0].details)
        self.assertIn("basis_pct", decisions[0].details)

        # 3) Verify TTL cache prevented duplicate instruments call when evaluating another symbol
        inst_calls_before = sum(1 for u, _ in calls if u == OKX_INSTRUMENTS_URL)
        eth_res = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_000_000, Decimal("1413.66"))
        )
        self.assertEqual(eth_res.status, IntentStatus.SHADOW_APPROVED.value)
        inst_calls_after = sum(1 for u, _ in calls if u == OKX_INSTRUMENTS_URL)
        self.assertEqual(inst_calls_before, inst_calls_after)

        # 4) Unavailable ticker/spec rejects cleanly
        async def broken_fetcher(_url, _params):
            return None

        broken_mgr = ExecutionManager(
            cfg,
            okx_client=OKXPublicClient(fetcher=broken_fetcher, clock=self.clock),
            clock=self.clock,
        )
        unavail = await broken_mgr.on_signal_intent(
            SignalIntentRequest("WTI", "1h", "BUY", "now", 1_700_000_000, Decimal("83.35"))
        )
        self.assertEqual(unavail.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(unavail.reason_code, "REJECTED_MARKET_DATA_UNAVAILABLE")

    async def test_r6_pending_expiry_invalidation_and_slot_release(self) -> None:
        cfg = _make_shadow_config(self.db_path)
        okx_client, _ = _make_offline_okx_client(self.clock)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)

        sig_ts = 1_700_000_000
        req = SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", sig_ts, Decimal("44642.3"), pending_bar_limit=5)
        pending = await mgr.on_signal_intent(req)
        self.assertEqual(pending.status, IntentStatus.SHADOW_PENDING.value)

        # Duplicate closed candle for same candle_ts must not double-increment
        bar1 = sig_ts + 3600
        mgr.on_closed_candle("BTC", "1h", bar1, "fresh")
        mgr.on_closed_candle("BTC", "1h", bar1, "fresh")
        cur = mgr.store.get_intent_by_signal_key(req.signal_key)
        self.assertEqual(cur.pending_bars_elapsed, 1)
        self.assertEqual(cur.status, IntentStatus.SHADOW_PENDING.value)

        for i in range(2, 5):
            mgr.on_closed_candle("BTC", "1h", sig_ts + i * 3600, "fresh")
        cur4 = mgr.store.get_intent_by_signal_key(req.signal_key)
        self.assertEqual(cur4.pending_bars_elapsed, 4)
        self.assertEqual(cur4.status, IntentStatus.SHADOW_PENDING.value)

        # Bar 5 expires pending intent and releases slot
        mgr.on_closed_candle("BTC", "1h", sig_ts + 5 * 3600, "fresh")
        cur5 = mgr.store.get_intent_by_signal_key(req.signal_key)
        self.assertEqual(cur5.status, IntentStatus.CANCELLED_EXPIRED.value)
        self.assertEqual([], mgr.store.list_slot_holding_intents())

        # New BTC intent (say XAG or BTC later) can immediately take slot; test INVALIDATED separately
        self.clock.now = float(sig_ts + 5 * 3600 + 50)
        req2 = SignalIntentRequest("BTC", "1h", "SELL", "wait_pullback", sig_ts + 5 * 3600, Decimal("44642.3"), pending_bar_limit=5)
        pending2 = await mgr.on_signal_intent(req2)
        self.assertEqual(pending2.status, IntentStatus.SHADOW_PENDING.value)

        mgr.on_closed_candle("BTC", "1h", sig_ts + 6 * 3600, "invalidated")
        inv = mgr.store.get_intent_by_signal_key(req2.signal_key)
        self.assertEqual(inv.status, IntentStatus.CANCELLED_INVALIDATED.value)
        self.assertNotEqual(inv.status, IntentStatus.CANCELLED_EXPIRED.value)
        self.assertEqual([], mgr.store.list_slot_holding_intents())

        # Approved `now` intent released cleanly via on_shadow_track_closed
        self.clock.now = float(sig_ts + 6 * 3600 + 50)
        req3 = SignalIntentRequest("ETH", "1h", "BUY", "now", sig_ts + 6 * 3600, Decimal("1413.66"))
        app3 = await mgr.on_signal_intent(req3)
        self.assertEqual(app3.status, IntentStatus.SHADOW_APPROVED.value)
        closed3 = mgr.on_shadow_track_closed(req3.signal_key, reason="CLOSED_TP3")
        self.assertEqual(closed3.status, IntentStatus.SHADOW_CLOSED.value)
        self.assertEqual([], mgr.store.list_slot_holding_intents())

    async def test_r7_kill_switch_blocks_new_but_allows_pending_cancellations(self) -> None:
        # First create a pending intent with kill switch OFF
        cfg_open = _make_shadow_config(self.db_path, kill_switch=False)
        okx_client, _ = _make_offline_okx_client(self.clock)
        mgr_open = ExecutionManager(cfg_open, okx_client=okx_client, clock=self.clock)
        pending = await mgr_open.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", 1_700_000_000, Decimal("44642.3"), pending_bar_limit=5)
        )
        self.assertEqual(pending.status, IntentStatus.SHADOW_PENDING.value)

        # Turn Kill-Switch ON
        cfg_killed = _make_shadow_config(self.db_path, kill_switch=True)
        mgr_killed = ExecutionManager(cfg_killed, okx_client=okx_client, clock=self.clock)

        # New intent must be rejected immediately
        blocked = await mgr_killed.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_000_000, Decimal("1413.66"))
        )
        self.assertEqual(blocked.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(blocked.reason_code, "REJECTED_KILL_SWITCH")

        # Existing pending intent MUST still cancel cleanly on INVALIDATED under kill-switch
        mgr_killed.on_closed_candle("BTC", "1h", 1_700_003_600, "INVALIDATED")
        refreshed = mgr_killed.store.get_intent_by_signal_key(pending.signal_key)
        self.assertEqual(refreshed.status, IntentStatus.CANCELLED_INVALIDATED.value)
        self.assertEqual([], mgr_killed.store.list_slot_holding_intents())

    async def test_r6_orchestrator_replay_cutoff_and_live_hook(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "tracker_integ.db")
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)

        # Verify OFF mode on IndicatorOrchestrator creates zero execution tables
        off_db = str(Path(self._tmp.name) / "off_integ.db")
        with patch.dict(os.environ, {"EXECUTION_MODE": "OFF"}, clear=False), \
             patch.dict(engine.CONFIG, {"EXECUTION_MODE": "OFF"}, clear=False):
            orch_off = engine.IndicatorOrchestrator(tracker_db_path=off_db)
        self.assertFalse(orch_off.execution_manager.is_enabled)
        if Path(off_db).exists():
            with contextlib.closing(sqlite3.connect(off_db)) as conn:
                off_tables = {
                    r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
                }
            self.assertFalse(any(t.startswith("execution_") for t in off_tables))

        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)
        orch._startup_history_cutoff_ts[("BTC", "1h")] = 1_700_000_000

        advice = engine.TradeAdvice(
            action="BUY",
            confidence="Cao",
            confidence_score=4,
            entry_type="wait_pullback",
            entry_price=44642.3,
            entry_zone=44642.3,
            stop_loss=None,
            tp_levels=[
                {"label": "TP1", "price": 45088.7, "close_pct": 0.40, "margin_profit_pct": 5.0},
                {"label": "TP2", "price": 45311.9, "close_pct": 0.35, "margin_profit_pct": 7.5},
                {"label": "TP3", "price": 45535.1, "close_pct": 0.25, "margin_profit_pct": 10.0},
            ],
            reasoning=["test"],
            validity={"status": "fresh"},
        )

        # 1) Historical candle <= cutoff MUST NOT create execution intent
        orch._create_track_and_dispatch_advice("BTC", "1h", advice, candle_ts=1_700_000_000)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))
        self.assertEqual([], mgr.store.list_slot_holding_intents())

        # 2) Live candle > cutoff creates SHADOW_PENDING intent
        orch._startup_history_cutoff_ts[("ETH", "1h")] = 1_699_996_400
        eth_advice = engine.TradeAdvice(
            action="BUY",
            confidence="Cao",
            confidence_score=4,
            entry_type="wait_pullback",
            entry_price=1413.66,
            entry_zone=1413.66,
            stop_loss=None,
            tp_levels=[
                {"label": "TP1", "price": 1427.80, "close_pct": 0.40, "margin_profit_pct": 5.0},
                {"label": "TP2", "price": 1434.86, "close_pct": 0.35, "margin_profit_pct": 7.5},
                {"label": "TP3", "price": 1441.93, "close_pct": 0.25, "margin_profit_pct": 10.0},
            ],
            reasoning=["test"],
            validity={"status": "fresh"},
        )
        orch._create_track_and_dispatch_advice("ETH", "1h", eth_advice, candle_ts=1_700_000_000)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))
        eth_intent = mgr.store.get_intent_by_signal_key(make_signal_key("ETH", "1h", 1_700_000_000, "BUY"))
        self.assertIsNotNone(eth_intent)
        self.assertEqual(eth_intent.status, IntentStatus.SHADOW_PENDING.value)

        # Live closed candle invalidation cancels ETH SHADOW_PENDING
        orch._sync_execution_after_closed_candle(
            "ETH",
            "1h",
            1_700_003_600,
            engine.TradeAdvice(action="WAIT", validity={"status": "invalidated"}),
            pre_track=None,
        )
        eth_after = mgr.store.get_intent_by_signal_key(make_signal_key("ETH", "1h", 1_700_000_000, "BUY"))
        self.assertEqual(eth_after.status, IntentStatus.CANCELLED_INVALIDATED.value)
        await mgr.close()

    def test_blocker_import_engine_empty_stale_sec_off_mode(self) -> None:
        env = dict(os.environ)
        env["EXECUTION_MODE"] = "OFF"
        env["EXECUTION_STALE_SEC"] = ""
        env["DOTENV_PATH"] = str(Path(self._tmp.name) / "nonexistent.env")
        env["TRACKER_DB_PATH"] = str(Path(self._tmp.name) / "subproc_tracker.db")
        env["LOG_FILE"] = str(Path(self._tmp.name) / "subproc.log")
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        snippet = "\n".join([
            "import builtins, os",
            f"blocked = {{os.path.normcase(os.path.abspath('.env')), os.path.normcase(os.path.abspath(os.path.join({repo_dir!r}, '.env')))}}",
            "orig_exists = os.path.exists",
            "orig_open = builtins.open",
            "def _chk_exists(p):",
            "    if isinstance(p, (str, bytes, os.PathLike)) and os.path.normcase(os.path.abspath(os.fspath(p))) in blocked:",
            "        return False",
            "    return orig_exists(p)",
            "def _chk_open(file, *a, **kw):",
            "    if isinstance(file, (str, bytes, os.PathLike)) and os.path.normcase(os.path.abspath(os.fspath(file))) in blocked:",
            "        raise AssertionError(f'Attempted to open real dotenv: {file!r}')",
            "    return orig_open(file, *a, **kw)",
            "os.path.exists = _chk_exists",
            "builtins.open = _chk_open",
            "import engine",
            "assert engine.IndicatorOrchestrator.__name__ == 'IndicatorOrchestrator'",
        ])
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}")

    def test_major7_execution_db_path_precedence_and_injected_tracker(self) -> None:
        chosen_db = str(Path(self._tmp.name) / "chosen_exec.db")
        tracker_db = str(Path(self._tmp.name) / "tracker_only.db")
        injected_tracker = engine.SignalOutcomeTracker(db_path=tracker_db, config=engine.CONFIG)

        with patch.dict(os.environ, {"EXECUTION_MODE": "SHADOW", "EXECUTION_DB_PATH": chosen_db}, clear=False):
            orch_env = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, outcome_tracker=injected_tracker)
            self.assertEqual(os.path.abspath(orch_env.execution_manager.config.db_path), os.path.abspath(chosen_db))

        clean_env = dict(os.environ)
        clean_env["EXECUTION_MODE"] = "SHADOW"
        clean_env.pop("EXECUTION_DB_PATH", None)
        with (
            patch.dict(os.environ, clean_env, clear=True),
            patch.dict(engine.CONFIG, {"EXECUTION_DB_PATH": ""}, clear=False),
        ):
            orch_fallback = engine.IndicatorOrchestrator(outcome_tracker=injected_tracker)
            self.assertEqual(
                os.path.abspath(orch_fallback.execution_manager.config.db_path),
                os.path.abspath(tracker_db),
            )

    def test_major9_sizing_nan_inf_and_invalid_entry_type(self) -> None:
        btc_spec = OKXPublicClient.parse_instrument(LIVE_OKX_SPECS["BTC"])
        for bad_px in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
            plan, err, _ = build_order_plan(
                spec=btc_spec,
                direction="BUY",
                entry_type="now",
                planned_entry=bad_px,
                equity_usdt=Decimal("100.0"),
            )
            self.assertIsNone(plan)
            self.assertEqual(err, "REJECTED_INVALID_SPEC")

        nan_spec = InstrumentSpec("BTC-USDT-SWAP", Decimal("NaN"), Decimal("0.01"), Decimal("0.01"), Decimal("0.1"), Decimal("100"))
        plan2, err2, _ = build_order_plan(
            spec=nan_spec,
            direction="BUY",
            entry_type="now",
            planned_entry=Decimal("44642.3"),
            equity_usdt=Decimal("100.0"),
        )
        self.assertIsNone(plan2)
        self.assertEqual(err2, "REJECTED_INVALID_SPEC")

        plan3, err3, _ = build_order_plan(
            spec=btc_spec,
            direction="BUY",
            entry_type="none",
            planned_entry=Decimal("44642.3"),
            equity_usdt=Decimal("100.0"),
        )
        self.assertIsNone(plan3)
        self.assertEqual(err3, "REJECTED_INVALID_SPEC")

    async def test_major8_invalid_entry_type_rejected_without_persisting(self) -> None:
        cfg = _make_shadow_config(self.db_path)
        okx_client, calls = _make_offline_okx_client(self.clock)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)

        bad_req = SignalIntentRequest("BTC", "1h", "BUY", "none", 1_700_000_000, Decimal("44642.3"))
        with self.assertRaises(ValueError):
            await mgr.on_signal_intent(bad_req)
        self.assertEqual([], calls)
        self.assertEqual([], mgr.store.list_slot_holding_intents())
        self.assertIsNone(mgr.store.get_intent_by_signal_key(bad_req.signal_key))

    async def test_major5_okx_ttl_expiry_empty_or_error_clears_stale_cache(self) -> None:
        cfg = _make_shadow_config(self.db_path)
        mode_flag = {"step": "ok"}

        async def switching_fetcher(url: str, params: dict | None):
            if mode_flag["step"] == "ok":
                if url == OKX_INSTRUMENTS_URL:
                    return {"code": "0", "data": [LIVE_OKX_SPECS["BTC"]]}
                return {
                    "code": "0",
                    "data": [{
                        "instId": "BTC-USDT-SWAP",
                        "bidPx": "44642.0",
                        "askPx": "44642.6",
                        "last": "44642.3",
                        "ts": str(int(self.clock() * 1000)),
                    }],
                }
            if mode_flag["step"] == "empty" and url == OKX_INSTRUMENTS_URL:
                return {"code": "0", "data": []}
            if mode_flag["step"] == "err" and url == OKX_INSTRUMENTS_URL:
                return None
            return {
                "code": "0",
                "data": [{
                    "instId": "BTC-USDT-SWAP",
                    "bidPx": "44642.0",
                    "askPx": "44642.6",
                    "last": "44642.3",
                    "ts": str(int(self.clock() * 1000)),
                }],
            }

        client = OKXPublicClient(fetcher=switching_fetcher, clock=self.clock, spec_ttl_seconds=3600.0)
        mgr = ExecutionManager(cfg, okx_client=client, clock=self.clock)

        ok_res = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_000_000, Decimal("44642.3"))
        )
        self.assertEqual(ok_res.status, IntentStatus.SHADOW_APPROVED.value)

        # Advance past TTL (3601s) and return empty data=[] -> MUST NOT reuse stale cache
        self.clock.now += 3601.0
        mode_flag["step"] = "empty"
        self.assertIsNone(await client.get_spec("BTC"))
        empty_res = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "SELL", "now", int(self.clock.now), Decimal("44642.3"))
        )
        self.assertEqual(empty_res.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(empty_res.reason_code, "REJECTED_MARKET_DATA_UNAVAILABLE")

        # Also test refresh error after TTL (populate fresh cache first, then advance > TTL & fail)
        mode_flag["step"] = "ok"
        self.assertIsNotNone(await client.get_spec("BTC"))
        self.clock.now += 3601.0
        mode_flag["step"] = "err"
        self.assertIsNone(await client.get_spec("BTC"))

    async def test_major6_post_await_clock_recheck_enforces_stale_limit(self) -> None:
        # Start 899s past candle close (stale_sec=900); advance clock +3s inside ticker await -> 902s stale!
        sig_ts = 1_700_000_000
        self.clock.now = float(sig_ts + 899)
        cfg = _make_shadow_config(self.db_path, stale_sec=900)

        async def slow_fetcher(url: str, params: dict | None):
            if url == OKX_INSTRUMENTS_URL:
                return {"code": "0", "data": [LIVE_OKX_SPECS["BTC"]]}
            self.clock.now += 3.0  # Now 902s past candle close
            return {
                "code": "0",
                "data": [{
                    "instId": "BTC-USDT-SWAP",
                    "bidPx": "44642.0",
                    "askPx": "44642.6",
                    "last": "44642.3",
                    "ts": str(int(self.clock() * 1000)),
                }],
            }

        client = OKXPublicClient(fetcher=slow_fetcher, clock=self.clock)
        mgr = ExecutionManager(cfg, okx_client=client, clock=self.clock)
        res = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "now", sig_ts, Decimal("44642.3"))
        )
        self.assertEqual(res.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(res.reason_code, "REJECTED_STALE_SIGNAL")
        self.assertEqual(res.created_at_ts, sig_ts + 902)

    async def test_major10_invalidation_preserves_pending_bars_elapsed(self) -> None:
        cfg = _make_shadow_config(self.db_path)
        okx_client, _ = _make_offline_okx_client(self.clock)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)

        sig_ts = 1_700_000_000
        req = SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", sig_ts, Decimal("44642.3"), pending_bar_limit=5)
        await mgr.on_signal_intent(req)

        mgr.on_closed_candle("BTC", "1h", sig_ts + 3600, "fresh")
        after1 = mgr.store.get_intent_by_signal_key(req.signal_key)
        self.assertEqual(after1.pending_bars_elapsed, 1)

        mgr.on_closed_candle("BTC", "1h", sig_ts + 7200, "invalidated")
        after2 = mgr.store.get_intent_by_signal_key(req.signal_key)
        self.assertEqual(after2.status, IntentStatus.CANCELLED_INVALIDATED.value)
        self.assertEqual(after2.pending_bars_elapsed, 1)
        dec = mgr.store.list_decisions(req.signal_key)[-1]
        self.assertEqual(dec.details.get("pending_bars_elapsed"), 1)

    async def test_major4_live_closed_candle_uses_check_advice_validity(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "major4.db")
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)

        sig_ts = 1_700_000_000
        orch._startup_history_cutoff_ts[("BTC", "1h")] = sig_ts - 3600
        advice = engine.TradeAdvice(
            action="BUY",
            confidence="Cao",
            confidence_score=4,
            entry_type="wait_pullback",
            entry_price=44642.3,
            entry_zone=44642.3,
            stop_loss=None,
            tp_levels=[
                {"label": "TP1", "price": 45088.7, "close_pct": 0.40, "margin_profit_pct": 5.0},
                {"label": "TP2", "price": 45311.9, "close_pct": 0.35, "margin_profit_pct": 7.5},
                {"label": "TP3", "price": 45535.1, "close_pct": 0.25, "margin_profit_pct": 10.0},
            ],
            reasoning=["test"],
        )
        orch._create_track_and_dispatch_advice("BTC", "1h", advice, candle_ts=sig_ts)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))

        # New closed bar advice from decide() defaults to validity="fresh", while close breaches BUY liquidation proxy (~35937)
        tr = orch.outcome_tracker._active_tracks.get("BTC_1h")
        self.assertIsNotNone(tr)
        orch._sync_execution_after_closed_candle(
            "BTC",
            "1h",
            sig_ts + 3600,
            engine.TradeAdvice(action="WAIT"),  # defaults to validity={"status": "fresh"}
            pre_track=tr,
            candle_close=34000.0,
        )
        intent = mgr.store.get_intent_by_signal_key(make_signal_key("BTC", "1h", sig_ts, "BUY"))
        self.assertEqual(intent.status, IntentStatus.CANCELLED_INVALIDATED.value)
        await mgr.close()

    async def test_major1_orchestrator_portfolio_close_4h_wins_last_slot(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "major1.db")
        sig_ts = 1_700_000_000
        self.clock.now = float(sig_ts + 100)
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db, stale_sec=14400)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)

        # Pre-seed 4 open/approved positions in BOTH paper tracker and execution store (XAU, XAG, WTI, BRENT)
        base_seed_ts = sig_ts - 7200
        for asset in ("XAU", "XAG", "WTI", "BRENT"):
            px = float(LIVE_OKX_SPECS[asset]["last"])
            orch._startup_history_cutoff_ts[(asset, "1h")] = base_seed_ts - 3600
            seed_adv = engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=px,
                tp_levels=[
                    {"label": "TP1", "price": px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                reasoning=["seed"],
            )
            orch._create_track_and_dispatch_advice(asset, "1h", seed_adv, candle_ts=base_seed_ts)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))
        self.assertEqual(len(mgr.store.list_slot_holding_intents()), 4)

        # Seed history buffers for BTC 1h and ETH 4h up to sig_ts - tf_sec
        for asset, tf, tf_sec in (("BTC", "1h", 3600), ("ETH", "4h", 14400)):
            buf = engine.CircularBuffer(300, asset, tf)
            px = float(LIVE_OKX_SPECS[asset]["last"])
            for k in range(30):
                ts_k = sig_ts - (30 - k) * tf_sec
                buf.push(engine.Candle(ts=ts_k, open=px, high=px * 1.001, low=px * 0.999, close=px, volume=100.0))
            orch._bufs.setdefault(asset, {})[tf] = buf
            orch._startup_history_cutoff_ts[(asset, tf)] = sig_ts - tf_sec
            orch._last_processed_close_ts[(asset, tf)] = sig_ts - tf_sec

        btc_px = float(LIVE_OKX_SPECS["BTC"]["last"])
        eth_px = float(LIVE_OKX_SPECS["ETH"]["last"])
        prefetched = {
            "BTC": {"1h": [engine.Candle(ts=sig_ts, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0)]},
            "ETH": {"4h": [engine.Candle(ts=sig_ts, open=eth_px, high=eth_px * 1.001, low=eth_px * 0.999, close=eth_px, volume=100.0)]},
        }

        def fake_compute_advice(asset: str, tf: str, ind: dict, decision_ts_utc=None):
            px = btc_px if asset == "BTC" else eth_px
            return engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=px,
                tp_levels=[
                    {"label": "TP1", "price": px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                reasoning=["signal"],
            )

        with patch.object(orch, "_compute_advice_for_asset", side_effect=fake_compute_advice), \
             patch.object(orch, "_expected_co_closing_tfs", return_value=[]):
            await orch._process_portfolio_close({"BTC": ["1h"], "ETH": ["4h"]}, _prefetched=prefetched)

        eth_intent = mgr.store.get_intent_by_signal_key(make_signal_key("ETH", "4h", sig_ts, "BUY"))
        btc_intent = mgr.store.get_intent_by_signal_key(make_signal_key("BTC", "1h", sig_ts, "BUY"))
        self.assertIsNotNone(eth_intent)
        self.assertIsNotNone(btc_intent)
        self.assertEqual(eth_intent.status, IntentStatus.SHADOW_APPROVED.value)
        self.assertEqual(btc_intent.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(btc_intent.reason_code, "REJECTED_MAX_SLOTS")
        await mgr.close()

    async def test_major2_consecutive_bars_flush_intent_before_tp3_close(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "major2.db")
        t1 = 1_700_000_000
        t2 = t1 + 3600
        t3 = t1 + 7200
        self.clock.now = float(t3 + 100)  # stale_sec=14400 keeps t1 fresh across 3-bar catch-up
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db, stale_sec=14400)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)

        btc_px = float(LIVE_OKX_SPECS["BTC"]["last"])
        buf = engine.CircularBuffer(300, "BTC", "1h")
        for k in range(30):
            ts_k = t1 - (30 - k) * 3600
            buf.push(engine.Candle(ts=ts_k, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0))
        orch._bufs["BTC"] = {"1h": buf}
        orch._startup_history_cutoff_ts[("BTC", "1h")] = t1 - 3600
        orch._last_processed_close_ts[("BTC", "1h")] = t1 - 3600

        # t1: emit BUY `now` -> t2: fill at open=btc_px -> t3: hit TP3 (>= +2.5%) closing track
        candles_3 = [
            engine.Candle(ts=t1, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0),
            engine.Candle(ts=t2, open=btc_px, high=btc_px * 1.002, low=btc_px * 0.999, close=btc_px, volume=100.0),
            engine.Candle(ts=t3, open=btc_px, high=btc_px * 1.030, low=btc_px * 1.000, close=btc_px * 1.025, volume=100.0),
        ]

        def fake_compute_advice(_asset: str, _tf: str, _ind: dict, decision_ts_utc=None):
            if int(decision_ts_utc or 0) == t1:
                return engine.TradeAdvice(
                    action="BUY",
                    confidence="Cao",
                    confidence_score=4,
                    entry_type="now",
                    entry_price=btc_px,
                    tp_levels=[
                        {"label": "TP1", "price": btc_px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                        {"label": "TP2", "price": btc_px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                        {"label": "TP3", "price": btc_px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                    ],
                    reasoning=["signal"],
                )
            return engine.TradeAdvice(action="WAIT")

        with patch.object(orch, "_compute_advice_for_asset", side_effect=fake_compute_advice), \
             patch.object(orch, "_expected_co_closing_tfs", return_value=[]):
            await orch._process_portfolio_close({"BTC": ["1h"]}, _prefetched={"BTC": {"1h": candles_3}})

        intent = mgr.store.get_intent_by_signal_key(make_signal_key("BTC", "1h", t1, "BUY"))
        self.assertIsNotNone(intent)
        self.assertEqual(intent.status, IntentStatus.SHADOW_CLOSED.value)
        self.assertEqual([], mgr.store.list_slot_holding_intents())
        await mgr.close()

    async def test_major3_startup_replay_closes_restored_open_track_and_releases_slot(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "major3.db")
        t1 = 1_700_000_000
        t2 = t1 + 3600
        t3 = t1 + 7200
        self.clock.now = float(t1 + 100)
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db, stale_sec=14400)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch1 = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)

        btc_px = float(LIVE_OKX_SPECS["BTC"]["last"])
        orch1._startup_history_cutoff_ts[("BTC", "1h")] = t1 - 3600
        adv = engine.TradeAdvice(
            action="BUY",
            confidence="Cao",
            confidence_score=4,
            entry_type="now",
            entry_price=btc_px,
            tp_levels=[
                {"label": "TP1", "price": btc_px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                {"label": "TP2", "price": btc_px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                {"label": "TP3", "price": btc_px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
            ],
            reasoning=["seed"],
        )
        orch1._create_track_and_dispatch_advice("BTC", "1h", adv, candle_ts=t1)
        if orch1._active_execution_tasks:
            await asyncio.gather(*list(orch1._active_execution_tasks))
        # Fill at t2 so persisted paper track is OPEN
        orch1.outcome_tracker.process_closed_candle(
            "BTC", "1h",
            engine.Candle(ts=t2, open=btc_px, high=btc_px * 1.002, low=btc_px * 0.999, close=btc_px, volume=100.0),
        )
        self.assertEqual(len(mgr.store.list_slot_holding_intents()), 1)

        # Simulate process restart: new ExecutionManager + Orchestrator loading OPEN track from SQLite
        self.clock.now = float(t3 + 100)
        mgr2 = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch2 = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr2)
        self.assertIn("BTC_1h", orch2.outcome_tracker._active_tracks)

        orig_buf = engine.CircularBuffer(300, "BTC", "1h")
        synced_bars: list[engine.Candle] = []
        for k in range(30):
            ts_k = t2 - (29 - k) * 3600
            c_k = engine.Candle(ts=ts_k, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0)
            orig_buf.push(c_k)
            synced_bars.append(c_k)
        bar_tp3 = engine.Candle(ts=t3, open=btc_px, high=btc_px * 1.030, low=btc_px * 1.000, close=btc_px * 1.025, volume=100.0)
        orig_buf.push(bar_tp3)
        synced_bars.append(bar_tp3)

        orch2._bufs["BTC"] = {"1h": orig_buf}
        orch2._replay_synced_and_backfill_portfolio([
            ("BTC", ["1h"], {"1h": synced_bars}, {"1h": []}, {"1h": t2}),
        ])
        sig_key = make_signal_key("BTC", "1h", t1, "BUY")
        intent_after = mgr2.store.get_intent_by_signal_key(sig_key)
        self.assertNotIn("BTC_1h", orch2.outcome_tracker._active_tracks)
        self.assertEqual(intent_after.status, IntentStatus.SHADOW_CLOSED.value)
        self.assertEqual([], mgr2.store.list_slot_holding_intents())
        await mgr.close()
        await mgr2.close()

    async def test_round2_major1_orphan_shadow_approved_4h_closes_and_frees_slot(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "r2_major1.db")
        sig_ts = 1_700_000_000
        self.clock.now = float(sig_ts + 100)
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db, stale_sec=100000)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)

        # Pre-seed 4 slots in BOTH paper tracker and execution store
        base_seed_ts = sig_ts - 7200
        for asset in ("XAU", "XAG", "WTI", "BRENT"):
            px = float(LIVE_OKX_SPECS[asset]["last"])
            orch._startup_history_cutoff_ts[(asset, "1h")] = base_seed_ts - 3600
            seed_adv = engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=px,
                tp_levels=[
                    {"label": "TP1", "price": px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                reasoning=["seed"],
            )
            orch._create_track_and_dispatch_advice(asset, "1h", seed_adv, candle_ts=base_seed_ts)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))

        for asset, tf, tf_sec in (("BTC", "1h", 3600), ("ETH", "4h", 14400)):
            buf = engine.CircularBuffer(300, asset, tf)
            px = float(LIVE_OKX_SPECS[asset]["last"])
            for k in range(30):
                ts_k = sig_ts - (30 - k) * tf_sec
                buf.push(engine.Candle(ts=ts_k, open=px, high=px * 1.001, low=px * 0.999, close=px, volume=100.0))
            orch._bufs.setdefault(asset, {})[tf] = buf
            orch._startup_history_cutoff_ts[(asset, tf)] = sig_ts - tf_sec
            orch._last_processed_close_ts[(asset, tf)] = sig_ts - tf_sec

        btc_px = float(LIVE_OKX_SPECS["BTC"]["last"])
        eth_px = float(LIVE_OKX_SPECS["ETH"]["last"])

        def make_adv(px: float) -> engine.TradeAdvice:
            return engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=px,
                tp_levels=[
                    {"label": "TP1", "price": px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                reasoning=["signal"],
            )

        with patch.object(orch, "_compute_advice_for_asset", side_effect=lambda a, _t, _i, decision_ts_utc=None: make_adv(btc_px if a == "BTC" else eth_px)), \
             patch.object(orch, "_expected_co_closing_tfs", return_value=[]):
            await orch._process_portfolio_close(
                {"BTC": ["1h"], "ETH": ["4h"]},
                _prefetched={
                    "BTC": {"1h": [engine.Candle(ts=sig_ts, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0)]},
                    "ETH": {"4h": [engine.Candle(ts=sig_ts, open=eth_px, high=eth_px * 1.001, low=eth_px * 0.999, close=eth_px, volume=100.0)]},
                },
            )

        # Paper chose BTC 1h, execution chose ETH 4h (so outcome_tracker has NO ETH_4h track!)
        self.assertIsNone(orch.outcome_tracker._active_tracks.get("ETH_4h"))
        eth_key_1 = make_signal_key("ETH", "4h", sig_ts, "BUY")
        self.assertEqual(mgr.store.get_intent_by_signal_key(eth_key_1).status, IntentStatus.SHADOW_APPROVED.value)

        # Feed 6 subsequent closed ETH 4h candles: bar 1 fills at open, bars 2-5 flat, bar 6 hits TP3 (+2.5%), plus a new ETH signal at bar 6
        eth_6_bars = [
            engine.Candle(ts=sig_ts + 14400 * 1, open=eth_px, high=eth_px * 1.002, low=eth_px * 0.998, close=eth_px, volume=100.0),
            engine.Candle(ts=sig_ts + 14400 * 2, open=eth_px, high=eth_px * 1.003, low=eth_px * 0.998, close=eth_px, volume=100.0),
            engine.Candle(ts=sig_ts + 14400 * 3, open=eth_px, high=eth_px * 1.003, low=eth_px * 0.998, close=eth_px, volume=100.0),
            engine.Candle(ts=sig_ts + 14400 * 4, open=eth_px, high=eth_px * 1.003, low=eth_px * 0.998, close=eth_px, volume=100.0),
            engine.Candle(ts=sig_ts + 14400 * 5, open=eth_px, high=eth_px * 1.003, low=eth_px * 0.998, close=eth_px, volume=100.0),
            engine.Candle(ts=sig_ts + 14400 * 6, open=eth_px, high=eth_px * 1.030, low=eth_px * 1.000, close=eth_px * 1.010, volume=100.0),
        ]
        bar6_ts = sig_ts + 14400 * 6
        self.clock.now = float(bar6_ts + 100)

        def adv_after(_a: str, _t: str, _i: dict, decision_ts_utc=None):
            if int(decision_ts_utc or 0) == bar6_ts:
                return make_adv(eth_px)
            return engine.TradeAdvice(action="WAIT")

        with patch.object(orch, "_compute_advice_for_asset", side_effect=adv_after), \
             patch.object(orch, "_expected_co_closing_tfs", return_value=[]):
            await orch._process_portfolio_close({"ETH": ["4h"]}, _prefetched={"ETH": {"4h": eth_6_bars}})

        self.assertEqual(mgr.store.get_intent_by_signal_key(eth_key_1).status, IntentStatus.SHADOW_CLOSED.value)
        eth_key_2 = make_signal_key("ETH", "4h", bar6_ts, "BUY")
        intent2 = mgr.store.get_intent_by_signal_key(eth_key_2)
        self.assertIsNotNone(intent2)
        self.assertEqual(intent2.status, IntentStatus.SHADOW_APPROVED.value)
        await mgr.close()

    async def test_round2_major2_late_yahoo_4h_wins_last_slot_over_btc_1h(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "r2_major2.db")
        sig_ts = 1_700_000_000
        base_seed_ts = sig_ts - 7200
        self.clock.now = float(base_seed_ts + 100)
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db, stale_sec=900)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)
        orch._portfolio_yahoo_grace_seconds = 0.01

        # Pre-seed 4 slots in BOTH paper & execution: XAU, ETH, XAG, BRENT (leaving BTC & WTI free)
        for asset in ("XAU", "ETH", "XAG", "BRENT"):
            px = float(LIVE_OKX_SPECS[asset]["last"])
            orch._startup_history_cutoff_ts[(asset, "1h")] = base_seed_ts - 3600
            seed_adv = engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=px,
                tp_levels=[
                    {"label": "TP1", "price": px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                reasoning=["seed"],
            )
            orch._create_track_and_dispatch_advice(asset, "1h", seed_adv, candle_ts=base_seed_ts)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))
        self.assertEqual(len(mgr.store.list_slot_holding_intents()), 4)
        self.clock.now = float(sig_ts + 100)

        btc_px = float(LIVE_OKX_SPECS["BTC"]["last"])
        wti_px = float(LIVE_OKX_SPECS["WTI"]["last"])
        for asset, tf, tf_sec, px in (("BTC", "1h", 3600, btc_px), ("WTI", "4h", 14400, wti_px)):
            buf = engine.CircularBuffer(300, asset, tf)
            for k in range(30):
                ts_k = sig_ts - (30 - k) * tf_sec
                buf.push(engine.Candle(ts=ts_k, open=px, high=px * 1.001, low=px * 0.999, close=px, volume=100.0))
            orch._bufs.setdefault(asset, {})[tf] = buf
            orch._startup_history_cutoff_ts[(asset, tf)] = sig_ts - tf_sec
            orch._last_processed_close_ts[(asset, tf)] = sig_ts - tf_sec

        wti_release = asyncio.Event()

        async def slow_fetch_checkpoint(asset: str, _cfg: dict, tf: str, obs_ts: int, min_limit: int = 5):
            if asset == "WTI":
                await wti_release.wait()
                return [engine.Candle(ts=sig_ts, open=wti_px, high=wti_px * 1.001, low=wti_px * 0.999, close=wti_px, volume=100.0)]
            return [engine.Candle(ts=sig_ts, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0)]

        def fake_adv(asset: str, _tf: str, _ind: dict, decision_ts_utc=None):
            px = btc_px if asset == "BTC" else wti_px
            return engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=px,
                tp_levels=[
                    {"label": "TP1", "price": px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                reasoning=["signal"],
            )

        with patch.object(orch, "_fetch_from_checkpoint", side_effect=slow_fetch_checkpoint), \
             patch.object(orch, "_compute_advice_for_asset", side_effect=fake_adv), \
             patch.object(orch, "_expected_co_closing_tfs", return_value=[]):
            await orch._process_portfolio_close({"BTC": ["1h"], "WTI": ["4h"]}, target_close_ts=sig_ts)

            # While delayed Yahoo WTI 4h is still in flight, BTC 1h MUST NOT steal slot #5
            btc_key = make_signal_key("BTC", "1h", sig_ts, "BUY")
            wti_key = make_signal_key("WTI", "4h", sig_ts, "BUY")
            self.assertIsNone(mgr.store.get_intent_by_signal_key(btc_key))
            self.assertEqual(len(mgr.store.list_slot_holding_intents()), 4)

            # Release slow Yahoo WTI 4h fetch callback -> WTI 4h wins slot #5 and BTC 1h is REJECTED_MAX_SLOTS!
            wti_release.set()
            if orch._background_yahoo_tasks:
                await asyncio.gather(*list(orch._background_yahoo_tasks))

        wti_intent = mgr.store.get_intent_by_signal_key(wti_key)
        btc_intent = mgr.store.get_intent_by_signal_key(btc_key)
        self.assertIsNotNone(wti_intent)
        self.assertIsNotNone(btc_intent)
        self.assertEqual(wti_intent.status, IntentStatus.SHADOW_APPROVED.value)
        self.assertEqual(btc_intent.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(btc_intent.reason_code, "REJECTED_MAX_SLOTS")
        await mgr.close()

    async def test_round2_major3_deferred_capital_flushes_before_tp3_close(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "r2_major3.db")
        t1 = 1_700_000_000
        t2 = t1 + 3600
        t3 = t1 + 7200
        self.clock.now = float(t3 + 100)
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db, stale_sec=14400)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)

        btc_px = float(LIVE_OKX_SPECS["BTC"]["last"])
        buf = engine.CircularBuffer(300, "BTC", "1h")
        for k in range(30):
            ts_k = t1 - (29 - k) * 3600
            buf.push(engine.Candle(ts=ts_k, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0))
        orch._bufs["BTC"] = {"1h": buf}
        orch._startup_history_cutoff_ts[("BTC", "1h")] = t1 - 3600
        orch._last_processed_close_ts[("BTC", "1h")] = t1

        # Park deferred BTC `now` at t1 in _deferred_capital_entries_by_ts
        deferred_adv = engine.TradeAdvice(
            action="BUY",
            confidence="Cao",
            confidence_score=4,
            entry_type="now",
            entry_price=btc_px,
            tp_levels=[
                {"label": "TP1", "price": btc_px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                {"label": "TP2", "price": btc_px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                {"label": "TP3", "price": btc_px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
            ],
            reasoning=["deferred"],
        )
        c1 = engine.Candle(ts=t1, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0)
        orch._deferred_capital_entries_by_ts[t1] = [("BTC", "1h", c1, deferred_adv)]

        # Catch up 2 candles: t2 fills at open, t3 hits TP3 closing paper track
        bars_catchup = [
            engine.Candle(ts=t2, open=btc_px, high=btc_px * 1.002, low=btc_px * 0.999, close=btc_px, volume=100.0),
            engine.Candle(ts=t3, open=btc_px, high=btc_px * 1.030, low=btc_px * 1.000, close=btc_px * 1.025, volume=100.0),
        ]
        with patch.object(orch, "_compute_advice_for_asset", return_value=engine.TradeAdvice(action="WAIT")), \
             patch.object(orch, "_expected_co_closing_tfs", return_value=[]):
            await orch._process_portfolio_close({"BTC": ["1h"]}, _prefetched={"BTC": {"1h": bars_catchup}})

        intent = mgr.store.get_intent_by_signal_key(make_signal_key("BTC", "1h", t1, "BUY"))
        self.assertIsNotNone(intent)
        self.assertEqual(intent.status, IntentStatus.SHADOW_CLOSED.value)
        self.assertEqual([], mgr.store.list_slot_holding_intents())
        await mgr.close()

    async def test_round2_major4_pending_buy_invalidated_after_paper_fill_mutates_track(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "r2_major4.db")
        sig_ts = 1_700_000_000
        self.clock.now = float(sig_ts + 100)
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)

        orch._startup_history_cutoff_ts[("BTC", "1h")] = sig_ts - 3600
        adv = engine.TradeAdvice(
            action="BUY",
            confidence="Cao",
            confidence_score=4,
            entry_type="wait_pullback",
            entry_price=44642.3,
            entry_zone=44642.3,
            tp_levels=[
                {"label": "TP1", "price": 45088.7, "close_pct": 0.40, "margin_profit_pct": 5.0},
                {"label": "TP2", "price": 45311.9, "close_pct": 0.35, "margin_profit_pct": 7.5},
                {"label": "TP3", "price": 45535.1, "close_pct": 0.25, "margin_profit_pct": 10.0},
            ],
            reasoning=["test"],
        )
        orch._create_track_and_dispatch_advice("BTC", "1h", adv, candle_ts=sig_ts)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))

        # Gap-down candle: open & close at 33928.148 (< initial liq_proxy ~35937.0515).
        # Paper fills at open and mutates pre_track.liquidation_proxy_price down to ~27312!
        gap_bar = engine.Candle(ts=sig_ts + 3600, open=33928.148, high=33928.148, low=33928.148, close=33928.148, volume=100.0)
        pre_tr = orch.outcome_tracker._active_tracks.get("BTC_1h")
        orch.outcome_tracker.process_closed_candle("BTC", "1h", gap_bar, latest_advice=engine.TradeAdvice(action="WAIT"))
        self.assertLess(pre_tr.liquidation_proxy_price, 30000.0)

        orch._sync_execution_after_closed_candle(
            "BTC",
            "1h",
            int(gap_bar.ts),
            engine.TradeAdvice(action="WAIT"),
            pre_track=pre_tr,
            candle_ohlc=(gap_bar.open, gap_bar.high, gap_bar.low, gap_bar.close),
        )
        intent = mgr.store.get_intent_by_signal_key(make_signal_key("BTC", "1h", sig_ts, "BUY"))
        self.assertEqual(intent.status, IntentStatus.CANCELLED_INVALIDATED.value)
        await mgr.close()

    async def test_round2_major5_unsynced_backfill_advances_all_5_bars_idempotently(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "r2_major5.db")
        sig_ts = 1_700_000_000
        self.clock.now = float(sig_ts + 100)
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)

        orch._startup_history_cutoff_ts[("BTC", "1h")] = sig_ts - 3600
        adv = engine.TradeAdvice(
            action="BUY",
            confidence="Cao",
            confidence_score=4,
            entry_type="wait_pullback",
            entry_price=44642.3,
            entry_zone=44642.3,
            tp_levels=[
                {"label": "TP1", "price": 45088.7, "close_pct": 0.40, "margin_profit_pct": 5.0},
                {"label": "TP2", "price": 45311.9, "close_pct": 0.35, "margin_profit_pct": 7.5},
                {"label": "TP3", "price": 45535.1, "close_pct": 0.25, "margin_profit_pct": 10.0},
            ],
            reasoning=["test"],
        )
        orch._create_track_and_dispatch_advice("BTC", "1h", adv, candle_ts=sig_ts)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))

        # 5 consecutive closed bars strictly ABOVE planned_entry=44642.3 -> paper stops on bar 1 due to unsynced limit deferral,
        # while ExecutionManager MUST still evaluate all 5 closed bars and cancel on bar 5!
        bars_5 = [
            engine.Candle(ts=sig_ts + i * 3600, open=44900.0, high=45000.0, low=44800.0, close=44950.0, volume=100.0)
            for i in range(1, 6)
        ]
        ok = orch._run_backfill_and_sync_execution("BTC", "1h", bars_5, stop_on_unsynced_unfilled_limit=True)
        self.assertTrue(ok)
        sig_key = make_signal_key("BTC", "1h", sig_ts, "BUY")
        intent = mgr.store.get_intent_by_signal_key(sig_key)
        self.assertEqual(intent.pending_bars_elapsed, 5)
        self.assertEqual(intent.status, IntentStatus.CANCELLED_EXPIRED.value)
        self.assertEqual([], mgr.store.list_slot_holding_intents())
        decisions_count = len(mgr.store.list_decisions(sig_key))

        # Re-running the same 5 candles MUST be idempotent (zero duplicate decisions)
        orch._run_backfill_and_sync_execution("BTC", "1h", bars_5, stop_on_unsynced_unfilled_limit=True)
        self.assertEqual(len(mgr.store.list_decisions(sig_key)), decisions_count)
        await mgr.close()

    async def test_round2_major6_config_pending_expiry_candles_respected_by_default(self) -> None:
        custom_cfg = dict(engine.CONFIG)
        custom_cfg["TRACK_PENDING_EXPIRY_CANDLES"] = {"1h": 2, "4h": 5}
        cfg = ExecutionConfig.from_config_and_env(
            custom_cfg,
            env={"EXECUTION_MODE": "SHADOW", "EXECUTION_DB_PATH": self.db_path},
        )
        okx_client, _ = _make_offline_okx_client(self.clock)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)

        sig_ts = 1_700_000_000
        req = SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", sig_ts, Decimal("44642.3"))
        self.assertIsNone(req.pending_bar_limit)
        intent = await mgr.on_signal_intent(req)
        self.assertEqual(intent.status, IntentStatus.SHADOW_PENDING.value)
        self.assertEqual(intent.pending_bar_limit, 2)

        mgr.on_closed_candle("BTC", "1h", sig_ts + 3600, "fresh")
        self.assertEqual(mgr.store.get_intent_by_signal_key(req.signal_key).status, IntentStatus.SHADOW_PENDING.value)

        mgr.on_closed_candle("BTC", "1h", sig_ts + 7200, "fresh")
        self.assertEqual(mgr.store.get_intent_by_signal_key(req.signal_key).status, IntentStatus.CANCELLED_EXPIRED.value)
        self.assertEqual([], mgr.store.list_slot_holding_intents())

    async def test_round3_major2_late_yahoo_two_bars_still_prefers_4h(self) -> None:
        tracker_db = str(Path(self._tmp.name) / "r3_major2.db")
        sig_ts = 1_700_000_000
        old_wti_ts = sig_ts - 14400  # 1699985600
        base_seed_ts = sig_ts - 7200
        self.clock.now = float(base_seed_ts + 100)
        okx_client, _ = _make_offline_okx_client(self.clock)
        cfg = _make_shadow_config(tracker_db, stale_sec=900)
        mgr = ExecutionManager(cfg, okx_client=okx_client, clock=self.clock)
        orch = engine.IndicatorOrchestrator(tracker_db_path=tracker_db, execution_manager=mgr)
        orch._portfolio_yahoo_grace_seconds = 0.01

        for asset in ("XAU", "ETH", "XAG", "BRENT"):
            px = float(LIVE_OKX_SPECS[asset]["last"])
            orch._startup_history_cutoff_ts[(asset, "1h")] = base_seed_ts - 3600
            seed_adv = engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=px,
                tp_levels=[
                    {"label": "TP1", "price": px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                reasoning=["seed"],
            )
            orch._create_track_and_dispatch_advice(asset, "1h", seed_adv, candle_ts=base_seed_ts)
        if orch._active_execution_tasks:
            await asyncio.gather(*list(orch._active_execution_tasks))
        self.assertEqual(len(mgr.store.list_slot_holding_intents()), 4)
        self.clock.now = float(sig_ts + 100)

        btc_px = float(LIVE_OKX_SPECS["BTC"]["last"])
        wti_px = float(LIVE_OKX_SPECS["WTI"]["last"])

        btc_buf = engine.CircularBuffer(300, "BTC", "1h")
        for k in range(30):
            ts_k = sig_ts - (30 - k) * 3600
            btc_buf.push(engine.Candle(ts=ts_k, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0))
        orch._bufs["BTC"] = {"1h": btc_buf}
        orch._startup_history_cutoff_ts[("BTC", "1h")] = sig_ts - 3600
        orch._last_processed_close_ts[("BTC", "1h")] = sig_ts - 3600

        # Set WTI 4h checkpoint back 1 extra bar so callback fetches TWO consecutive bars: old_wti_ts and sig_ts
        wti_buf = engine.CircularBuffer(300, "WTI", "4h")
        for k in range(30):
            ts_k = old_wti_ts - (30 - k) * 14400
            wti_buf.push(engine.Candle(ts=ts_k, open=wti_px, high=wti_px * 1.001, low=wti_px * 0.999, close=wti_px, volume=100.0))
        orch._bufs["WTI"] = {"4h": wti_buf}
        orch._startup_history_cutoff_ts[("WTI", "4h")] = old_wti_ts - 14400
        orch._last_processed_close_ts[("WTI", "4h")] = old_wti_ts - 14400

        wti_release = asyncio.Event()

        async def slow_fetch_two_bars(asset: str, _cfg: dict, tf: str, obs_ts: int, min_limit: int = 5):
            if asset == "WTI":
                await wti_release.wait()
                return [
                    engine.Candle(ts=old_wti_ts, open=wti_px, high=wti_px * 1.001, low=wti_px * 0.999, close=wti_px, volume=100.0),
                    engine.Candle(ts=sig_ts, open=wti_px, high=wti_px * 1.001, low=wti_px * 0.999, close=wti_px, volume=100.0),
                ]
            return [engine.Candle(ts=sig_ts, open=btc_px, high=btc_px * 1.001, low=btc_px * 0.999, close=btc_px, volume=100.0)]

        def fake_adv(asset: str, _tf: str, _ind: dict, decision_ts_utc=None):
            px = btc_px if asset == "BTC" else wti_px
            return engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=px,
                tp_levels=[
                    {"label": "TP1", "price": px * 1.01, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": px * 1.015, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": px * 1.02, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                reasoning=["signal"],
            )

        with patch.object(orch, "_fetch_from_checkpoint", side_effect=slow_fetch_two_bars), \
             patch.object(orch, "_compute_advice_for_asset", side_effect=fake_adv), \
             patch.object(orch, "_expected_co_closing_tfs", return_value=[]):
            await orch._process_portfolio_close({"BTC": ["1h"], "WTI": ["4h"]}, target_close_ts=sig_ts)
            wti_release.set()
            if orch._background_yahoo_tasks:
                await asyncio.gather(*list(orch._background_yahoo_tasks))

        wti_old_intent = mgr.store.get_intent_by_signal_key(make_signal_key("WTI", "4h", old_wti_ts, "BUY"))
        wti_target_intent = mgr.store.get_intent_by_signal_key(make_signal_key("WTI", "4h", sig_ts, "BUY"))
        btc_target_intent = mgr.store.get_intent_by_signal_key(make_signal_key("BTC", "1h", sig_ts, "BUY"))
        self.assertEqual(wti_old_intent.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(wti_old_intent.reason_code, "REJECTED_STALE_SIGNAL")
        self.assertEqual(wti_target_intent.status, IntentStatus.SHADOW_APPROVED.value)
        self.assertEqual(btc_target_intent.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(btc_target_intent.reason_code, "REJECTED_MAX_SLOTS")
        await mgr.close()


if __name__ == "__main__":
    unittest.main()
