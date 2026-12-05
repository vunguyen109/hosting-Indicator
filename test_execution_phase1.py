"""Comprehensive deterministic tests for Phase 1 Execution Gateway (OFF -> SHADOW · OKX SWAP)."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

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
        for blocked_mode in ("TESTNET", "LIVE", "UNKNOWN_MODE"):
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


if __name__ == "__main__":
    unittest.main()
