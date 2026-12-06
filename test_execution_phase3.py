"""Comprehensive offline deterministic tests for Phase 3 Execution Gateway (X5-DCA Position Lifecycle)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from execution import (
    ExecutionConfig,
    ExecutionManager,
    ExecutionStore,
    IntentStatus,
    OKXCredentials,
    OKXPrivateClient,
    SignalIntentRequest,
    TickerSnapshot,
    build_tp_ladder_for_position,
    compute_dca_order_qty,
    make_client_order_id,
)
from test_execution_phase1 import FakeClock, _make_offline_okx_client
from test_execution_phase2 import FakeOKXDemoExchange, _make_demo_credentials, _make_testnet_config


def _make_phase3_config(
    db_path: str,
    mode: str = "TESTNET",
    equity_usdt: str = "1000.0",
    kill_switch: bool = False,
    max_active: int = 3,
    max_dca: int = 2,
    sl_trigger_px_type: str = "mark",
) -> ExecutionConfig:
    base = _make_testnet_config(
        db_path=db_path,
        mode=mode,
        equity_usdt=equity_usdt,
        kill_switch=kill_switch,
    )
    return replace(
        base,
        max_active_positions=max_active,
        max_dca_per_position=max_dca,
        sl_trigger_px_type=sl_trigger_px_type,
    )


class TestExecutionPhase3Lifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "phase3.db")
        self.clock = FakeClock(1_700_003_700.0)
        self.creds = _make_demo_credentials()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_manager(
        self,
        mode: str = "TESTNET",
        pos_mode: str = "net_mode",
        kill_switch: bool = False,
        equity_usdt: str = "1000.0",
        max_active: int = 3,
        max_dca: int = 2,
        sl_trigger_px_type: str = "mark",
        credentials: Optional[OKXCredentials] = None,
    ) -> tuple[ExecutionManager, FakeOKXDemoExchange, list]:
        cfg = _make_phase3_config(
            self.db_path,
            mode=mode,
            equity_usdt=equity_usdt,
            kill_switch=kill_switch,
            max_active=max_active,
            max_dca=max_dca,
            sl_trigger_px_type=sl_trigger_px_type,
        )
        public_client, pub_calls = _make_offline_okx_client(self.clock)
        exchange = FakeOKXDemoExchange(self.creds, pos_mode=pos_mode)
        priv_client = OKXPrivateClient(
            credentials=credentials if credentials is not None else self.creds,
            simulated=True,
            requester=exchange,
            clock=self.clock,
        )
        mgr = ExecutionManager(
            cfg,
            okx_client=public_client,
            clock=self.clock,
            private_client=priv_client,
        )
        return mgr, exchange, pub_calls

    async def test_r1_config_algo_balance_pagination_and_redaction(self) -> None:
        # Config env parsing defaults and fallbacks
        cfg_default = ExecutionConfig.from_config_and_env(env={})
        self.assertEqual(cfg_default.max_dca_per_position, 2)
        self.assertEqual(cfg_default.sl_trigger_px_type, "mark")

        cfg_custom = ExecutionConfig.from_config_and_env(
            env={
                "EXECUTION_MAX_DCA_PER_POSITION": "4",
                "EXECUTION_SL_TRIGGER_PX_TYPE": "last",
            }
        )
        self.assertEqual(cfg_custom.max_dca_per_position, 4)
        self.assertEqual(cfg_custom.sl_trigger_px_type, "last")

        cfg_invalid = ExecutionConfig.from_config_and_env(
            env={
                "EXECUTION_MAX_DCA_PER_POSITION": "abc",
                "EXECUTION_SL_TRIGGER_PX_TYPE": "bad_type",
            }
        )
        self.assertEqual(cfg_invalid.max_dca_per_position, 2)
        self.assertEqual(cfg_invalid.sl_trigger_px_type, "mark")

        # Private client algo order, chunked cancel (>10), after-cursor pagination, balance & redaction
        exchange = FakeOKXDemoExchange(self.creds, pos_mode="net_mode")
        client = OKXPrivateClient(self.creds, simulated=True, requester=exchange, clock=self.clock)

        for i in range(15):
            algo_cl = f"algotest_{i:02d}"
            r = await client.place_algo_order(
                inst_id="BTC-USDT-SWAP",
                td_mode="isolated",
                side="sell",
                sz="1",
                sl_trigger_px="44000",
                algo_cl_ord_id=algo_cl,
                sl_ord_px="-1",
                sl_trigger_px_type="mark",
                reduce_only=True,
            )
            self.assertTrue(r.ok)

        # Multi-page after-cursor pagination with page_limit=4 across 15 pending algo orders
        page_resp = await client.get_pending_algo_orders(ord_type="conditional", inst_type="SWAP", page_limit=4)
        self.assertTrue(page_resp.ok)
        self.assertEqual(len(page_resp.data), 15)
        pending_reqs = [req for req in exchange.requests if req["path"] == "/api/v5/trade/orders-algo-pending"]
        self.assertEqual(len(pending_reqs), 4)  # 4 + 4 + 4 + 3 (< 4 terminates cleanly)

        # Single algo query
        q_one = await client.get_algo_order(algo_cl_ord_id="algotest_00")
        self.assertTrue(q_one.ok)
        self.assertEqual(q_one.data[0]["algoClOrdId"], "algotest_00")

        # Cancel 15 algo orders -> chunked into 10 + 5 batches with array JSON signing
        cancel_items = [{"instId": "BTC-USDT-SWAP", "algoClOrdId": f"algotest_{i:02d}"} for i in range(15)]
        c_resp = await client.cancel_algo_orders(cancel_items)
        self.assertTrue(c_resp.ok)
        self.assertEqual(len(c_resp.data), 15)
        cancel_reqs = [req for req in exchange.requests if req["path"] == "/api/v5/trade/cancel-algos"]
        self.assertEqual([len(req["body"]) for req in cancel_reqs], [10, 5])

        # Balance query + secret redaction across data[0].sMsg
        bal_resp = await client.get_balance("USDT")
        self.assertTrue(bal_resp.ok)
        self.assertEqual(bal_resp.data[0]["details"][0]["availBal"], "10000.0")

        exchange.queue_fault(
            "POST:/api/v5/trade/order-algo",
            (
                200,
                {
                    "code": "1",
                    "msg": f"bad key {self.creds.api_secret}",
                    "data": [{"sCode": "51277", "sMsg": f"breach pass={self.creds.passphrase}"}],
                },
            ),
        )
        err_resp = await client.place_algo_order(
            inst_id="BTC-USDT-SWAP",
            td_mode="isolated",
            side="sell",
            sz="1",
            sl_trigger_px="44000",
            algo_cl_ord_id="err_redacted",
        )
        self.assertFalse(err_resp.ok)
        self.assertNotIn(self.creds.api_secret, err_resp.msg)
        self.assertNotIn(self.creds.passphrase, err_resp.s_msg)

        # LIVE mode stays fail-closed
        live_mgr, _, _ = self._build_manager(mode="LIVE")
        rej = await live_mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
        )
        assert rej is not None
        self.assertEqual(rej.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(rej.reason_code, "REJECTED_MODE_NOT_ENABLED")

    async def test_r2_sqlite_v2_to_v3_migration_and_position_state_persistence(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("CREATE TABLE signal_tracks (track_id TEXT PRIMARY KEY, status TEXT);")
            conn.execute("INSERT INTO signal_tracks (track_id, status) VALUES ('trk_v2', 'OPEN');")
            conn.execute(
                """
                CREATE TABLE execution_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at_ts INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE execution_intents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_key TEXT NOT NULL UNIQUE,
                    asset TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    entry_type TEXT NOT NULL CHECK (entry_type IN ('now', 'wait_pullback')),
                    signal_candle_ts INTEGER NOT NULL,
                    planned_entry TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason_code TEXT,
                    pending_bars_elapsed INTEGER NOT NULL DEFAULT 0,
                    pending_bar_limit INTEGER NOT NULL DEFAULT 5,
                    last_evaluated_candle_ts INTEGER NOT NULL DEFAULT 0,
                    order_plan_json TEXT,
                    shadow_pos_json TEXT,
                    created_at_ts INTEGER NOT NULL,
                    updated_at_ts INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE execution_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    intent_id INTEGER NOT NULL,
                    signal_key TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason_code TEXT,
                    details_json TEXT,
                    ts INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE execution_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    intent_id INTEGER NOT NULL,
                    signal_key TEXT NOT NULL,
                    role TEXT NOT NULL,
                    inst_id TEXT NOT NULL,
                    cl_ord_id TEXT NOT NULL UNIQUE,
                    ord_id TEXT,
                    side TEXT NOT NULL,
                    pos_side TEXT,
                    ord_type TEXT NOT NULL,
                    td_mode TEXT NOT NULL DEFAULT 'isolated',
                    px TEXT,
                    sz TEXT NOT NULL,
                    filled_sz TEXT NOT NULL DEFAULT '0',
                    avg_px TEXT,
                    exchange_state TEXT NOT NULL,
                    last_error_code TEXT,
                    last_error_msg TEXT,
                    created_at_ts INTEGER NOT NULL,
                    updated_at_ts INTEGER NOT NULL
                );
                """
            )
            conn.execute("INSERT INTO execution_meta VALUES ('schema_version', '2', 1700000000);")
            conn.execute(
                """
                INSERT INTO execution_intents (
                    signal_key, asset, timeframe, direction, entry_type,
                    signal_candle_ts, planned_entry, status, created_at_ts, updated_at_ts
                ) VALUES ('BTC:4h:1700000000:BUY', 'BTC', '4h', 'BUY', 'now', 1700000000, '44642.3', 'FILLED', 1700000000, 1700000000);
                """
            )
            conn.commit()
        finally:
            conn.close()

        store = ExecutionStore(self.db_path)
        store.ensure_initialized()

        conn = sqlite3.connect(self.db_path)
        try:
            ver = conn.execute("SELECT value FROM execution_meta WHERE key = 'schema_version';").fetchone()[0]
            self.assertEqual(ver, "3")
            cols = {row[1] for row in conn.execute("PRAGMA table_info(execution_intents);").fetchall()}
            self.assertIn("position_state_json", cols)
            self.assertEqual(conn.execute("SELECT status FROM signal_tracks WHERE track_id='trk_v2';").fetchone()[0], "OPEN")
            self.assertEqual(conn.execute("SELECT status FROM execution_intents WHERE id=1;").fetchone()[0], "FILLED")
        finally:
            conn.close()

        # Persist position_state_json and test upsert_child_order idempotency
        store.update_position_state(
            "BTC:4h:1700000000:BUY",
            {"dca_count": 1, "dca_locked": False, "tp_generation": 1},
            now_ts=1700000100,
            event_type="STATE_SAVE",
        )
        loaded = store.get_intent_by_signal_key("BTC:4h:1700000000:BUY")
        assert loaded is not None and loaded.position_state is not None
        self.assertEqual(loaded.position_state["dca_count"], 1)

        cl_tp = make_client_order_id("BTC:4h:1700000000:BUY", "TP1_G0")
        ord1, created1 = store.upsert_child_order(
            intent_id=1,
            signal_key="BTC:4h:1700000000:BUY",
            role="TP1_G0",
            order_data={
                "inst_id": "BTC-USDT-SWAP",
                "cl_ord_id": cl_tp,
                "side": "sell",
                "pos_side": "net",
                "ord_type": "limit",
                "td_mode": "isolated",
                "px": "45088.7",
                "sz": "0.67",
                "exchange_state": "submitting",
            },
            now_ts=1700000100,
        )
        ord2, created2 = store.upsert_child_order(
            intent_id=1,
            signal_key="BTC:4h:1700000000:BUY",
            role="TP1_G0",
            order_data={
                "inst_id": "BTC-USDT-SWAP",
                "cl_ord_id": cl_tp,
                "side": "sell",
                "pos_side": "net",
                "ord_type": "limit",
                "td_mode": "isolated",
                "px": "99999.0",
                "sz": "9.99",
                "exchange_state": "live",
            },
            now_ts=1700000200,
        )
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(ord1.cl_ord_id, ord2.cl_ord_id)
        self.assertEqual(ord2.px, "45088.7")

    async def test_r3_tp_ladder_all_6_assets_partial_fallbacks_and_dca_qty(self) -> None:
        public_client, _ = _make_offline_okx_client(self.clock)
        test_entries = {
            "BTC": Decimal("44642.5"),
            "ETH": Decimal("1413.70"),
            "XAU": Decimal("3795.9"),
            "XAG": Decimal("46.32"),
            "WTI": Decimal("83.35"),
            "BRENT": Decimal("91.67"),
        }
        for asset, px in test_entries.items():
            spec = await public_client.get_spec(asset)
            assert spec is not None
            pos_sz = spec.min_sz * Decimal("10")
            for direction in ("BUY", "SELL"):
                legs = build_tp_ladder_for_position(spec, direction, px, pos_sz)
                self.assertEqual([l[0] for l in legs], ["TP1", "TP2", "TP3"])
                self.assertEqual(sum(l[2] for l in legs), pos_sz, msg=f"{asset} {direction} dust mismatch")
                if direction == "BUY":
                    self.assertTrue(legs[0][1] < legs[1][1] < legs[2][1])
                else:
                    self.assertTrue(legs[0][1] > legs[1][1] > legs[2][1])

            # 2-leg fallback (2 * min_sz) and 1-leg fallback (1 * min_sz)
            legs2 = build_tp_ladder_for_position(spec, "BUY", px, spec.min_sz * Decimal("2"))
            self.assertEqual([l[0] for l in legs2], ["TP1", "TP3"])
            self.assertEqual(sum(l[2] for l in legs2), spec.min_sz * Decimal("2"))

            legs1 = build_tp_ladder_for_position(spec, "BUY", px, spec.min_sz)
            self.assertEqual([l[0] for l in legs1], ["TP1"])
            self.assertEqual(legs1[0][2], spec.min_sz)

            # DCA contract sizing
            dca_sz = compute_dca_order_qty(spec, Decimal("1000"), Decimal("1.0"), px)
            assert dca_sz is not None
            self.assertGreaterEqual(dca_sz, spec.min_sz)
            self.assertEqual(dca_sz % spec.lot_sz, Decimal("0"))
            self.assertIsNone(compute_dca_order_qty(spec, Decimal("0.01"), Decimal("0.1"), px))

    async def test_r4_auto_tp_placement_all_6_assets_and_tp_timeout_self_healing(self) -> None:
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_active=6)
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None

        t0 = 1_700_003_600
        # Inject realistic fill price distinct from planned_entry (for BTC, set market fill px to 45000.0)
        assets_px = {
            "BTC": ("BUY", Decimal("44642.3")),
            "ETH": ("SELL", Decimal("1413.70")),
            "XAU": ("BUY", Decimal("3795.9")),
            "XAG": ("SELL", Decimal("46.32")),
            "WTI": ("BUY", Decimal("83.35")),
            "BRENT": ("SELL", Decimal("91.67")),
        }

        # Queue timeout fault for BTC TP2 placement to prove self-healing (no duplicate TPs)
        # Call #1 = BTC MARKET ENTRY, Call #2 = TP1 (ok), Call #3 = TP2 (TimeoutError!), Call #4 = TP3 (ok)
        exchange.queue_fault("POST:/api/v5/trade/order", None)
        exchange.queue_fault("POST:/api/v5/trade/order", None)
        exchange.queue_fault("POST:/api/v5/trade/order", asyncio.TimeoutError("tp2 timeout"))

        btc_intent = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3"))
        )
        assert btc_intent is not None and btc_intent.status == IntentStatus.FILLED.value
        tp2_mid = mgr.store.get_order_by_role(btc_intent.signal_key, "TP2_G0")
        assert tp2_mid is not None
        self.assertEqual(tp2_mid.exchange_state, "unknown")

        # Next reconcile heals TP2 without recreating TP1 or TP3
        tp_orders_before = len([o for o in exchange.orders.values() if o["clOrdId"] != mgr.store.get_entry_order(btc_intent.signal_key).cl_ord_id])
        self.assertEqual(tp_orders_before, 2)
        await mgr.reconcile_and_process_cancellations()
        tp2_healed = mgr.store.get_order_by_role(btc_intent.signal_key, "TP2_G0")
        assert tp2_healed is not None
        self.assertEqual(tp2_healed.exchange_state, "live")
        tp_orders_after = len([o for o in exchange.orders.values() if o["clOrdId"] != mgr.store.get_entry_order(btc_intent.signal_key).cl_ord_id])
        self.assertEqual(tp_orders_after, 3)

        # Place remaining 5 assets and assert every single asset receives 3 reduceOnly TP legs
        for asset, (direction, planned) in assets_px.items():
            if asset == "BTC":
                continue
            intent = await mgr.on_signal_intent(
                SignalIntentRequest(asset, "4h", direction, "now", t0, planned)
            )
            assert intent is not None and intent.status == IntentStatus.FILLED.value
            orders = mgr.store.list_orders(intent.signal_key)
            tps = [o for o in orders if o.role.endswith("_G0")]
            self.assertEqual({o.role for o in tps}, {"TP1_G0", "TP2_G0", "TP3_G0"}, msg=f"Missing TP legs for {asset}")
            for tp in tps:
                self.assertEqual(tp.exchange_state, "live")
                self.assertTrue(exchange.orders[tp.cl_ord_id]["reduceOnly"])

    async def test_r5_tp1_partial_and_full_fill_be_sl_and_emergency_fallback(self) -> None:
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0")
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None

        t0 = 1_700_003_600
        # Case A: TP1 PARTIAL fill permanently locks DCA & places conditional BE_SL (`mark`, slOrdPx="-1")
        btc = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3"))
        )
        assert btc is not None
        tp1 = mgr.store.get_order_by_role(btc.signal_key, "TP1_G0")
        assert tp1 is not None
        partial_sz = str((Decimal(tp1.sz) / Decimal("2")).quantize(Decimal("0.01")))
        exchange.simulate_order_fill(tp1.cl_ord_id, fill_sz=partial_sz)

        # Price has moved up near TP1 (~45090 > avgPx 44642.5) so BE_SL is placed normally
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot(
                inst_id="BTC-USDT-SWAP",
                bid=Decimal("45090.0"),
                ask=Decimal("45092.0"),
                last=Decimal("45091.0"),
                ts_sec=self.clock.now,
            ),
        ):
            await mgr.reconcile_and_process_cancellations()
        btc_state = mgr.store.get_intent_by_signal_key(btc.signal_key).position_state
        assert btc_state is not None
        self.assertTrue(btc_state["dca_locked"])
        self.assertTrue(btc_state["be_sl_active"])
        be_ord = mgr.store.get_order_by_role(btc.signal_key, "BE_SL")
        assert be_ord is not None and be_ord.ord_type == "conditional"
        ex_algo = exchange.algo_orders[be_ord.cl_ord_id]
        self.assertEqual(ex_algo["slTriggerPxType"], "mark")
        self.assertEqual(ex_algo["slOrdPx"], "-1")
        self.assertTrue(ex_algo["reduceOnly"])
        self.assertEqual(Decimal(ex_algo["slTriggerPx"]), Decimal("44642.5"))

        # Subsequent deep drop candle MUST NOT place DCA because TP1 locked DCA
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 14400, candle_ohlc=(44500.0, 44600.0, 35000.0, 36000.0))
        await mgr.reconcile_and_process_cancellations()
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "DCA_1"))

        # Case B1: OKX 51277 rejection ("would trigger immediately") triggers BE_SL_EMERGENCY
        t_eth = int(self.clock.now) - 10
        eth = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "4h", "SELL", "now", t_eth, Decimal("1413.70"))
        )
        assert eth is not None
        eth_tp1 = mgr.store.get_order_by_role(eth.signal_key, "TP1_G0")
        assert eth_tp1 is not None
        exchange.simulate_order_fill(eth_tp1.cl_ord_id)
        exchange.queue_fault(
            "POST:/api/v5/trade/order-algo",
            (200, {"code": "1", "msg": "", "data": [{"sCode": "51277", "sMsg": "SL trigger px would trigger immediately"}]}),
        )
        # Keep ticker safely below SELL avgPx (1413.70) so ticker precheck passes and 51277 fault fires emergency
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot(
                inst_id="ETH-USDT-SWAP",
                bid=Decimal("1398.0"),
                ask=Decimal("1399.0"),
                last=Decimal("1398.5"),
                ts_sec=self.clock.now,
            ),
        ):
            await mgr.reconcile_and_process_cancellations()
        emg = mgr.store.get_order_by_role(eth.signal_key, "BE_SL_EMERGENCY")
        assert emg is not None and emg.exchange_state == "filled"
        # Next reconcile sees pos==0, cleans up remaining TP2/TP3 limit orders, and closes intent cleanly
        await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_intent_by_signal_key(eth.signal_key).status, IntentStatus.CLOSED_EXCHANGE.value)
        self.assertEqual(mgr.store.get_intent_by_signal_key(eth.signal_key).reason_code, "CLOSED_BE_SL")

        # Case B2: Immediate breach via ticker check on a BUY signal (XAU bid <= avgPx after TP1)
        t_xau = int(self.clock.now) - 10
        xau = await mgr.on_signal_intent(
            SignalIntentRequest("XAU", "4h", "BUY", "now", t_xau, Decimal("3795.9"))
        )
        assert xau is not None
        xau_tp1 = mgr.store.get_order_by_role(xau.signal_key, "TP1_G0")
        assert xau_tp1 is not None
        exchange.simulate_order_fill(xau_tp1.cl_ord_id)
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot(
                inst_id="XAU-USDT-SWAP",
                bid=Decimal("3790.0"),
                ask=Decimal("3791.0"),
                last=Decimal("3790.5"),
                ts_sec=self.clock.now,
            ),
        ):
            await mgr.reconcile_and_process_cancellations()
        xau_emg = mgr.store.get_order_by_role(xau.signal_key, "BE_SL_EMERGENCY")
        assert xau_emg is not None and xau_emg.exchange_state == "filled"
        await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_intent_by_signal_key(xau.signal_key).status, IntentStatus.CLOSED_EXCHANGE.value)

    async def test_r6_dca_cap_hysteresis_balance_race_killswitch_and_tp_rollover(self) -> None:
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_dca=2)
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None

        t0 = 1_700_003_600
        btc = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3"))
        )
        assert btc is not None

        # 1) Insufficient USDT balance blocks DCA_1 cleanly (16% drop from 44642.5 is ~37499.7)
        exchange.usdt_avail = "0.5"
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 14400, candle_ohlc=(44000.0, 44100.0, 37000.0, 37200.0))
        await mgr.reconcile_and_process_cancellations()
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "DCA_1"))

        # Rebound candle resets hysteresis so next drop can evaluate DCA_1
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 28800, candle_ohlc=(37300.0, 41200.0, 37200.0, 41000.0))
        await mgr.reconcile_and_process_cancellations()

        # 2) Restore USDT balance -> DCA_1 market order fills -> G0 TPs cancelled -> G1 TPs placed at new avgPx
        exchange.usdt_avail = "10000.0"
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 43200, candle_ohlc=(40500.0, 40600.0, 37000.0, 37100.0))
        await mgr.reconcile_and_process_cancellations()

        dca1 = mgr.store.get_order_by_role(btc.signal_key, "DCA_1")
        assert dca1 is not None and dca1.exchange_state == "filled"
        st1 = mgr.store.get_intent_by_signal_key(btc.signal_key).position_state
        assert st1 is not None
        self.assertEqual(st1["dca_count"], 1)
        self.assertEqual(st1["tp_generation"], 1)
        self.assertFalse(st1["dca_trigger_reset"])
        self.assertEqual(mgr.store.get_order_by_role(btc.signal_key, "TP1_G0").exchange_state, "canceled")
        tp1_g1 = mgr.store.get_order_by_role(btc.signal_key, "TP1_G1")
        assert tp1_g1 is not None and tp1_g1.exchange_state == "live"

        # 3) Hysteresis check: price drops WITHOUT closing above reset threshold -> DCA_2 blocked!
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 57600, candle_ohlc=(36800.0, 36900.0, 34000.0, 34500.0))
        await mgr.reconcile_and_process_cancellations()
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "DCA_2"))

        # Candle closes above reset threshold -> hysteresis resets
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 72000, candle_ohlc=(35000.0, 41500.0, 34900.0, 41000.0))
        await mgr.reconcile_and_process_cancellations()
        self.assertTrue(mgr.store.get_intent_by_signal_key(btc.signal_key).position_state["dca_trigger_reset"])

        # Enable kill-switch momentarily: DCA_2 MUST be blocked even on drop!
        mgr.config = _make_phase3_config(self.db_path, mode="TESTNET", equity_usdt="1000.0", kill_switch=True, max_dca=2)
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 86400, candle_ohlc=(40000.0, 40100.0, 34000.0, 34500.0))
        await mgr.reconcile_and_process_cancellations()
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "DCA_2"))

        # Turn kill-switch back off, ensure hysteresis reset, and fill DCA_2 -> rollover G1 -> G2
        mgr.config = _make_phase3_config(self.db_path, mode="TESTNET", equity_usdt="1000.0", kill_switch=False, max_dca=2)
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 100800, candle_ohlc=(35000.0, 41500.0, 34900.0, 41000.0))
        await mgr.reconcile_and_process_cancellations()
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 115200, candle_ohlc=(40000.0, 40100.0, 34000.0, 34500.0))
        await mgr.reconcile_and_process_cancellations()
        dca2 = mgr.store.get_order_by_role(btc.signal_key, "DCA_2")
        assert dca2 is not None and dca2.exchange_state == "filled"

        st2 = mgr.store.get_intent_by_signal_key(btc.signal_key).position_state
        assert st2 is not None
        self.assertEqual(st2["dca_count"], 2)
        self.assertEqual(st2["tp_generation"], 2)
        self.assertEqual(mgr.store.get_order_by_role(btc.signal_key, "TP1_G1").exchange_state, "canceled")
        self.assertEqual(mgr.store.get_order_by_role(btc.signal_key, "TP1_G2").exchange_state, "live")

        # 3rd DCA drop blocked by max_dca=2
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 129600, candle_ohlc=(35000.0, 41500.0, 34900.0, 41000.0))
        await mgr.reconcile_and_process_cancellations()
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 144000, candle_ohlc=(40000.0, 40100.0, 28000.0, 29000.0))
        await mgr.reconcile_and_process_cancellations()
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "DCA_3"))

        # 4) TP1-vs-DCA race abort: TP1 fills right between Step A sync and pre-DCA live TP1 check
        t_eth = int(self.clock.now) - 10
        eth = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "4h", "BUY", "now", t_eth, Decimal("1413.70"))
        )
        assert eth is not None
        self.clock.now += 14400
        mgr.on_closed_candle("ETH", "4h", t_eth + 14400, candle_ohlc=(1400.0, 1405.0, 1150.0, 1160.0))
        eth_tp1 = mgr.store.get_order_by_role(eth.signal_key, "TP1_G0")
        assert eth_tp1 is not None

        def _race_flip_tp1(method: str, path: str, params: dict, body: dict):
            cl_q = params.get("clOrdId")
            if cl_q == eth_tp1.cl_ord_id:
                # Flip TP1 to filled right as pre-DCA re-query inspects it!
                if getattr(_race_flip_tp1, "seen", 0) >= 1:
                    filled_row = dict(exchange.orders[eth_tp1.cl_ord_id])
                    filled_row["accFillSz"] = eth_tp1.sz
                    filled_row["state"] = "filled"
                    exchange.orders[eth_tp1.cl_ord_id] = filled_row
                    return 200, {"code": "0", "msg": "", "data": [filled_row]}
                _race_flip_tp1.seen = getattr(_race_flip_tp1, "seen", 0) + 1
            return None

        # Install fault intercepting ETH TP1 get_order calls (calls to other BTC TP orders fall through returning None)
        for _ in range(10):
            exchange.queue_fault("GET:/api/v5/trade/order", _race_flip_tp1)
        await mgr.reconcile_and_process_cancellations()
        self.assertIsNone(mgr.store.get_order_by_role(eth.signal_key, "DCA_1"))
        self.assertTrue(mgr.store.get_intent_by_signal_key(eth.signal_key).position_state["dca_locked"])

    async def test_r7_cleanup_before_closed_algo_drift_and_crash_restart_recovery(self) -> None:
        mgr1, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_active=1)
        self.assertTrue(await mgr1.reconcile_on_startup())
        assert mgr1.store is not None

        t0 = 1_700_003_600
        btc = await mgr1.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3"))
        )
        assert btc is not None

        # Fill TP1 to place BE_SL (supply TP1-area ticker so bid > avgPx), then simulate full exchange close -> pos=0
        tp1 = mgr1.store.get_order_by_role(btc.signal_key, "TP1_G0")
        assert tp1 is not None
        exchange.simulate_order_fill(tp1.cl_ord_id)
        with patch.object(
            mgr1.okx_client,
            "get_ticker",
            return_value=TickerSnapshot(
                inst_id="BTC-USDT-SWAP",
                bid=Decimal("45090.0"),
                ask=Decimal("45092.0"),
                last=Decimal("45091.0"),
                ts_sec=self.clock.now,
            ),
        ):
            await mgr1.reconcile_and_process_cancellations()
        self.assertIsNotNone(mgr1.store.get_order_by_role(btc.signal_key, "BE_SL"))

        # Verify net filled exposure Drift Guard: remaining matching pos has NO drift
        self.assertEqual(mgr1._reconcile_halted_assets, set())

        # Now close position on exchange, but inject timeout fault on cancel-algos -> intent MUST stay FILLED!
        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        exchange.queue_fault("POST:/api/v5/trade/cancel-algos", asyncio.TimeoutError("algo cancel dropped"))
        exchange.queue_fault("GET:/api/v5/trade/order-algo", asyncio.TimeoutError("algo query dropped"))
        rec_fail = await mgr1.reconcile_and_process_cancellations()
        self.assertFalse(rec_fail["reconciled"])
        still_filled = mgr1.store.get_intent_by_signal_key(btc.signal_key)
        assert still_filled is not None
        self.assertEqual(still_filled.status, IntentStatus.FILLED.value)
        self.assertTrue(still_filled.position_state["cleanup_pending"])

        # Slot remains occupied (max_active=1) so new signal MUST be rejected while cleanup pending
        blocked = await mgr1.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "now", t0, Decimal("1413.70"))
        )
        assert blocked is not None
        self.assertEqual(blocked.status, IntentStatus.REJECTED_PREFLIGHT.value)
        self.assertEqual(blocked.reason_code, "REJECTED_MAX_SLOTS")

        # Retry reconcile: cancel-algos + cancel regular succeed -> CLOSED_EXCHANGE + slot released!
        rec_ok = await mgr1.reconcile_and_process_cancellations()
        self.assertTrue(rec_ok["reconciled"])
        self.assertEqual(mgr1.store.get_intent_by_signal_key(btc.signal_key).status, IntentStatus.CLOSED_EXCHANGE.value)
        be_after = mgr1.store.get_order_by_role(btc.signal_key, "BE_SL")
        assert be_after is not None and be_after.exchange_state == "canceled"

        # Untracked conditional algo Drift Guard halts entries for ETH until cleared
        exchange.algo_orders["external_sl_eth"] = {
            "instId": "ETH-USDT-SWAP",
            "algoId": "888888",
            "algoClOrdId": "external_sl_eth",
            "side": "sell",
            "posSide": "net",
            "ordType": "conditional",
            "sz": "1",
            "state": "live",
        }
        await mgr1.reconcile_and_process_cancellations()
        drift_rej = await mgr1.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "now", t0 + 3600, Decimal("1413.70"))
        )
        assert drift_rej is not None
        self.assertEqual(drift_rej.reason_code, "REJECTED_EXCHANGE_DRIFT")
        exchange.algo_orders.pop("external_sl_eth")
        await mgr1.reconcile_and_process_cancellations()

        # Crash/restart recovery with ORDER_UNKNOWN DCA_1 that actually filled on OKX + partial TP1
        eth = await mgr1.on_signal_intent(
            SignalIntentRequest("ETH", "4h", "BUY", "now", t0 + 14400, Decimal("1413.70"))
        )
        assert eth is not None
        eth_tp1 = mgr1.store.get_order_by_role(eth.signal_key, "TP1_G0")
        eth_tp2 = mgr1.store.get_order_by_role(eth.signal_key, "TP2_G0")
        assert eth_tp1 is not None and eth_tp2 is not None

        # Simulate ORDER_UNKNOWN DCA_1 submission dropped by network, yet filled on OKX
        dca1_cl = make_client_order_id(eth.signal_key, "DCA_1")
        mgr1.store.upsert_child_order(
            intent_id=eth.intent_id or 0,
            signal_key=eth.signal_key,
            role="DCA_1",
            order_data={
                "inst_id": "ETH-USDT-SWAP",
                "cl_ord_id": dca1_cl,
                "side": "buy",
                "pos_side": "net",
                "ord_type": "limit",
                "td_mode": "isolated",
                "px": "1340.00",
                "sz": "2",
                "exchange_state": "unknown",
            },
            now_ts=int(self.clock.now),
        )
        exchange.orders[dca1_cl] = {
            "instId": "ETH-USDT-SWAP",
            "clOrdId": dca1_cl,
            "ordId": "777001",
            "side": "buy",
            "posSide": "net",
            "ordType": "limit",
            "px": "1340.00",
            "sz": "2",
            "accFillSz": "2",
            "avgPx": "1340.00",
            "reduceOnly": False,
            "state": "filled",
        }
        cur_eth_pos = exchange.positions[("ETH-USDT-SWAP", "net")]
        exchange.set_position("ETH-USDT-SWAP", str(cur_eth_pos + Decimal("2")), "net", avg_px="1380.0")

        # Restart a fresh ExecutionManager on the same SQLite DB
        public_client2, _ = _make_offline_okx_client(self.clock)
        priv_client2 = OKXPrivateClient(self.creds, simulated=True, requester=exchange, clock=self.clock)
        mgr2 = ExecutionManager(
            _make_phase3_config(self.db_path, mode="TESTNET", equity_usdt="1000.0", max_active=1),
            okx_client=public_client2,
            clock=self.clock,
            private_client=priv_client2,
        )
        self.assertTrue(await mgr2.reconcile_on_startup())
        assert mgr2.store is not None
        eth_after = mgr2.store.get_intent_by_signal_key(eth.signal_key)
        assert eth_after is not None and eth_after.position_state is not None
        self.assertEqual(eth_after.position_state["dca_count"], 1)
        self.assertEqual(eth_after.position_state["tp_generation"], 1)
        self.assertEqual(mgr2.store.get_order_by_role(eth.signal_key, "DCA_1").exchange_state, "filled")
        self.assertEqual(mgr2.store.get_order_by_role(eth.signal_key, "TP1_G0").exchange_state, "canceled")
        self.assertEqual(mgr2.store.get_order_by_role(eth.signal_key, "TP1_G1").exchange_state, "live")

    async def test_round2_majors_1_4_5_9_10_tp1_balance_race_dca_retry_fifo_rounding_and_gen_avgpx(self) -> None:
        from execution.position_manager import _collect_pending_candles

        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_active=4)
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None

        # --- Major 9: Single rounding on TP ladder ---
        btc_spec = await mgr.okx_client.get_spec("BTC")
        assert btc_spec is not None
        legs_single = build_tp_ladder_for_position(btc_spec, "BUY", Decimal("44642.03"), Decimal("1.68"))
        self.assertEqual(legs_single[0][1], Decimal("45088.5"))  # 44642.03 * 1.01 = 45088.4503 -> 45088.5 (not 45088.4)

        # --- Major 1: TP1 fills DURING get_balance("USDT") wait -> final TP1 gate aborts DCA & places BE_SL immediately ---
        t0 = int(self.clock.now) - 10
        btc = await mgr.on_signal_intent(SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3")))
        assert btc is not None
        btc_tp1 = mgr.store.get_order_by_role(btc.signal_key, "TP1_G0")
        assert btc_tp1 is not None
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 14400, candle_ohlc=(44000.0, 44100.0, 37000.0, 37200.0))

        def _fill_tp1_during_balance(method: str, path: str, params: dict, body: dict):
            row = dict(exchange.orders[btc_tp1.cl_ord_id])
            row["accFillSz"] = btc_tp1.sz
            row["state"] = "filled"
            exchange.orders[btc_tp1.cl_ord_id] = row
            cur_sz = exchange.positions[("BTC-USDT-SWAP", "net")]
            exchange.set_position("BTC-USDT-SWAP", str(cur_sz - Decimal(btc_tp1.sz)), "net", avg_px="44642.5")
            return None

        exchange.queue_fault("GET:/api/v5/account/balance", _fill_tp1_during_balance)
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("45090.0"), Decimal("45092.0"), Decimal("45091.0"), self.clock.now),
        ):
            await mgr.reconcile_and_process_cancellations()
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "DCA_1"))
        btc_ps = mgr.store.get_intent_by_signal_key(btc.signal_key).position_state
        assert btc_ps is not None
        self.assertTrue(btc_ps["dca_locked"])
        self.assertTrue(btc_ps["be_sl_active"])
        self.assertIsNotNone(mgr.store.get_order_by_role(btc.signal_key, "BE_SL"))

        # Missing TP1_G0 or 51603 on TP1 query MUST defer DCA (never fire blindly)
        t_eth = int(self.clock.now) - 10
        eth = await mgr.on_signal_intent(SignalIntentRequest("ETH", "4h", "BUY", "now", t_eth, Decimal("1413.70")))
        assert eth is not None
        eth_tp1 = mgr.store.get_order_by_role(eth.signal_key, "TP1_G0")
        assert eth_tp1 is not None
        self.clock.now += 14400
        mgr.on_closed_candle("ETH", "4h", t_eth + 14400, candle_ohlc=(1400.0, 1405.0, 1150.0, 1160.0))

        def _eth_tp1_51603_on_second_check(method: str, path: str, params: dict, body: dict):
            if params.get("clOrdId") == eth_tp1.cl_ord_id:
                seen = getattr(_eth_tp1_51603_on_second_check, "seen", 0)
                _eth_tp1_51603_on_second_check.seen = seen + 1
                if seen >= 1:
                    return 200, {"code": "51603", "msg": "Order does not exist", "data": []}
            return None

        for _ in range(10):
            exchange.queue_fault("GET:/api/v5/trade/order", _eth_tp1_51603_on_second_check)
        res_defer = await mgr.reconcile_and_process_cancellations()
        self.assertFalse(res_defer["reconciled"])
        self.assertIsNone(mgr.store.get_order_by_role(eth.signal_key, "DCA_1"))
        exchange.faults.get("GET:/api/v5/trade/order", []).clear()
        # Drain ETH's deferred DCA cleanly before testing XAU isolation
        await mgr.reconcile_and_process_cancellations()

        # --- Major 4 & Major 5: DCA_1 timeout -> not_found -> retry on next bar + FIFO multi-candle & concurrent append ---
        t_xau = int(self.clock.now) - 10
        xau = await mgr.on_signal_intent(SignalIntentRequest("XAU", "4h", "BUY", "now", t_xau, Decimal("3795.9")))
        assert xau is not None

        # Queue two closed candles before poll + concurrent candle arrival DURING balance HTTP await
        self.clock.now += 14400
        mgr.on_closed_candle("XAU", "4h", t_xau + 14400, candle_ohlc=(3750.0, 3760.0, 3100.0, 3150.0))
        # Queue a timeout on DCA_1 market submit (call order: balance ok -> TP1 ok -> DCA_1 Timeout!)
        exchange.queue_fault("POST:/api/v5/trade/order", asyncio.TimeoutError("dca drop before match"))

        def _append_concurrent_candle(method: str, path: str, params: dict, body: dict):
            mgr.on_closed_candle("XAU", "4h", t_xau + 28800, candle_ohlc=(3200.0, 3600.0, 3190.0, 3550.0))
            return None

        # Reset ETH pending candle first or only trigger XAU; let ETH queue drain alongside safely
        exchange.queue_fault("GET:/api/v5/account/balance", _append_concurrent_candle)
        await mgr.reconcile_and_process_cancellations()
        dca_unk = mgr.store.get_order_by_role(xau.signal_key, "DCA_1")
        assert dca_unk is not None and dca_unk.exchange_state == "unknown"
        # Concurrent rebound candle (t_xau + 28800) MUST NOT be overwritten by reconcile updates!
        xau_ps_mid = mgr.store.get_intent_by_signal_key(xau.signal_key).position_state or {}
        self.assertIn(t_xau + 28800, [int(c["ts"]) for c in _collect_pending_candles(xau_ps_mid)])

        # Next reconcile resolves unknown DCA_1 -> 51603 (not_found), and processes concurrent rebound candle -> resets hysteresis
        await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_order_by_role(xau.signal_key, "DCA_1").exchange_state, "not_found")
        self.assertTrue(mgr.store.get_intent_by_signal_key(xau.signal_key).position_state["dca_trigger_reset"])

        # Subsequent dropped candle re-arms DCA_1 (not_found -> submitting -> filled)!
        self.clock.now += 14400
        mgr.on_closed_candle("XAU", "4h", t_xau + 43200, candle_ohlc=(3500.0, 3510.0, 3100.0, 3150.0))
        await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_order_by_role(xau.signal_key, "DCA_1").exchange_state, "filled")

        # --- Major 10: Concurrent DCA shifts pos avgPx right as G0 TP1 fills -> BE uses G0 avgPx, not post-DCA ---
        xag = await mgr.on_signal_intent(
            SignalIntentRequest("XAG", "4h", "BUY", "now", int(self.clock.now) - 10, Decimal("46.32"))
        )
        assert xag is not None
        self.assertEqual(mgr.store.get_intent_by_signal_key(xag.signal_key).position_state["tp_gen_avg_px"]["0"], "46.32")
        xag_tp1 = mgr.store.get_order_by_role(xag.signal_key, "TP1_G0")
        assert xag_tp1 is not None
        exchange.orders[xag_tp1.cl_ord_id]["accFillSz"] = xag_tp1.sz
        exchange.orders[xag_tp1.cl_ord_id]["state"] = "filled"
        # Simulate exchange position snapshot carrying lower avgPx (as if concurrent DCA averaged it down to 41.00)
        exchange.set_position("XAG-USDT-SWAP", "12", "net", avg_px="41.00")
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("XAG-USDT-SWAP", Decimal("47.0"), Decimal("47.1"), Decimal("47.05"), self.clock.now),
        ):
            await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_intent_by_signal_key(xag.signal_key).position_state["be_sl_price"], "46.32")

    async def test_round2_majors_2_3_7_8_14_emergency_retry_tp_recovery_dca_partial_avgpx_and_be_recovery(self) -> None:
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_active=4)
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None
        t0 = int(self.clock.now) - 10

        # --- Major 8: Missing avgPx on exchange position blocks TP placement (no stale planned_entry fallback) ---
        def _strip_avg_px_once(method: str, path: str, params: dict, body: dict):
            rows = []
            for (inst_id, pos_side), pos_sz in exchange.positions.items():
                if pos_sz == Decimal("0"):
                    continue
                rows.append({"instId": inst_id, "posSide": pos_side, "pos": str(pos_sz), "mgnMode": "isolated"})
            return 200, {"code": "0", "msg": "", "data": rows}

        # Strip avgPx on post-fill immediate TP check
        exchange.queue_fault("GET:/api/v5/account/positions", _strip_avg_px_once)
        btc = await mgr.on_signal_intent(SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3")))
        assert btc is not None
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "TP1_G0"))
        # Also verify reconcile with missing avgPx returns reconciled=False and waits cleanly
        exchange.queue_fault("GET:/api/v5/account/positions", _strip_avg_px_once)
        res_no_avg = await mgr.reconcile_and_process_cancellations()
        self.assertFalse(res_no_avg["reconciled"])
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "TP1_G0"))

        # --- Major 3: TP2 timeout -> TP1 partial fill -> TP2 recovers using remaining uncovered qty ---
        exchange.queue_fault("POST:/api/v5/trade/order", None)  # TP1 ok
        exchange.queue_fault("POST:/api/v5/trade/order", asyncio.TimeoutError("tp2 dropped"))
        await mgr.reconcile_and_process_cancellations()
        tp1 = mgr.store.get_order_by_role(btc.signal_key, "TP1_G0")
        tp2 = mgr.store.get_order_by_role(btc.signal_key, "TP2_G0")
        tp3 = mgr.store.get_order_by_role(btc.signal_key, "TP3_G0")
        assert tp1 is not None and tp2 is not None and tp3 is not None
        self.assertEqual(tp2.exchange_state, "unknown")

        # Partial fill TP1 (e.g. 0.30 of 0.67) + price above BE
        exchange.simulate_order_fill(tp1.cl_ord_id, fill_sz="0.30")
        pub2, _ = _make_offline_okx_client(self.clock)
        priv2 = OKXPrivateClient(self.creds, simulated=True, requester=exchange, clock=self.clock)
        mgr2 = ExecutionManager(
            _make_phase3_config(self.db_path, mode="TESTNET", equity_usdt="1000.0", max_active=4),
            okx_client=pub2,
            clock=self.clock,
            private_client=priv2,
        )
        with patch.object(
            mgr2.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("45090.0"), Decimal("45092.0"), Decimal("45091.0"), self.clock.now),
        ):
            self.assertTrue(await mgr2.reconcile_on_startup())
        tp2_healed = mgr2.store.get_order_by_role(btc.signal_key, "TP2_G0")
        assert tp2_healed is not None and tp2_healed.exchange_state == "live"
        # Remaining uncovered qty = (1.68 - 0.30 = 1.38) - ((0.67 - 0.30 = 0.37) + 0.43 = 0.80) = 0.58!
        self.assertEqual(Decimal(tp2_healed.sz), Decimal("0.58"))

        # --- Major 14: BE_SL becomes `order_failed` while pos > 0 -> detects & places fresh BE_SL retry ---
        be_row1 = mgr2.store.get_order_by_role(btc.signal_key, "BE_SL")
        assert be_row1 is not None
        exchange.algo_orders[be_row1.cl_ord_id]["state"] = "order_failed"
        with patch.object(
            mgr2.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("45090.0"), Decimal("45092.0"), Decimal("45091.0"), self.clock.now),
        ):
            await mgr2.reconcile_and_process_cancellations()
        be_row2 = mgr2.store.get_order_by_role(btc.signal_key, "BE_SL")
        assert be_row2 is not None
        self.assertNotEqual(be_row2.cl_ord_id, be_row1.cl_ord_id)
        self.assertEqual(be_row2.exchange_state, "live")

        # --- Major 2: BE_SL_EMERGENCY timeout -> resolved 51603 (`not_found`) while pos > 0 -> retries & closes ---
        exchange.algo_orders[be_row2.cl_ord_id]["state"] = "canceled"
        exchange.queue_fault("POST:/api/v5/trade/order", asyncio.TimeoutError("emergency timeout"))
        with patch.object(
            mgr2.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("44500.0"), Decimal("44501.0"), Decimal("44500.5"), self.clock.now),
        ):
            r_em1 = await mgr2.reconcile_and_process_cancellations()
            self.assertFalse(r_em1["reconciled"])
            self.assertEqual(mgr2.store.get_order_by_role(btc.signal_key, "BE_SL_EMERGENCY").exchange_state, "unknown")
            # Next reconcile resolves 51603 (`not_found`) AND immediately retries BE_SL_EMERGENCY cleanly!
            r_em2 = await mgr2.reconcile_and_process_cancellations()
            self.assertTrue(r_em2["reconciled"])
        self.assertEqual(mgr2.store.get_order_by_role(btc.signal_key, "BE_SL_EMERGENCY").exchange_state, "filled")
        await mgr2.reconcile_and_process_cancellations()
        self.assertEqual(mgr2.store.get_intent_by_signal_key(btc.signal_key).status, IntentStatus.CLOSED_EXCHANGE.value)

        # --- Major 7: Partial DCA fill (G0 -> G1), then remainder DCA fill -> rolls G1 -> G2 without bumping dca_count ---
        eth = await mgr2.on_signal_intent(
            SignalIntentRequest("ETH", "4h", "BUY", "now", int(self.clock.now) - 10, Decimal("1413.70"))
        )
        assert eth is not None
        dca1_cl = make_client_order_id(eth.signal_key, "DCA_1")
        mgr2.store.upsert_child_order(
            intent_id=eth.intent_id or 0,
            signal_key=eth.signal_key,
            role="DCA_1",
            order_data={
                "inst_id": "ETH-USDT-SWAP",
                "cl_ord_id": dca1_cl,
                "side": "buy",
                "pos_side": "net",
                "ord_type": "limit",
                "td_mode": "isolated",
                "px": "1180.00",
                "sz": "2.00",
                "exchange_state": "live",
            },
            now_ts=int(self.clock.now),
        )
        exchange.orders[dca1_cl] = {
            "instId": "ETH-USDT-SWAP",
            "clOrdId": dca1_cl,
            "ordId": "666001",
            "side": "buy",
            "posSide": "net",
            "ordType": "limit",
            "px": "1180.00",
            "sz": "2.00",
            "accFillSz": "0.50",
            "avgPx": "1180.00",
            "reduceOnly": False,
            "state": "partially_filled",
        }
        base_eth = exchange.positions[("ETH-USDT-SWAP", "net")]
        exchange.set_position("ETH-USDT-SWAP", str(base_eth + Decimal("0.50")), "net", avg_px="1360.0")
        await mgr2.reconcile_and_process_cancellations()
        st_part = mgr2.store.get_intent_by_signal_key(eth.signal_key).position_state
        assert st_part is not None
        self.assertEqual(st_part["dca_count"], 1)
        self.assertEqual(st_part["tp_generation"], 1)
        self.assertEqual(mgr2.store.get_order_by_role(eth.signal_key, "TP1_G1").exchange_state, "live")

        # Remainder 1.50 fills on DCA_1 -> tp_generation MUST advance G1 -> G2 while keeping dca_count == 1
        exchange.simulate_order_fill(dca1_cl, fill_sz="1.50", fill_px="1180.00")
        await mgr2.reconcile_and_process_cancellations()
        st_full = mgr2.store.get_intent_by_signal_key(eth.signal_key).position_state
        assert st_full is not None
        self.assertEqual(st_full["dca_count"], 1)
        self.assertEqual(st_full["tp_generation"], 2)
        self.assertEqual(mgr2.store.get_order_by_role(eth.signal_key, "TP1_G1").exchange_state, "canceled")
        tp1_g2 = mgr2.store.get_order_by_role(eth.signal_key, "TP1_G2")
        assert tp1_g2 is not None and tp1_g2.exchange_state == "live"
        self.assertEqual(
            sum(Decimal(mgr2.store.get_order_by_role(eth.signal_key, f"{p}_G2").sz) for p in ("TP1", "TP2", "TP3")),
            base_eth + Decimal("2.00"),
        )

    async def test_round2_majors_6_11_12_13_engine_tail_cleanup_conflict_unverified_and_pagination(self) -> None:
        from execution.position_manager import RECON_UNVERIFIED

        # --- Major 13: Pagination fails closed on missing IDs or duplicate non-advancing cursor ---
        exchange = FakeOKXDemoExchange(self.creds, pos_mode="net_mode")
        client = OKXPrivateClient(self.creds, simulated=True, requester=exchange, clock=self.clock)
        exchange.queue_fault(
            "GET:/api/v5/trade/orders-algo-pending",
            (200, {"code": "0", "msg": "", "data": [{"instId": "BTC-USDT-SWAP", "state": "live"}, {"instId": "BTC-USDT-SWAP", "state": "live"}]}),
        )
        res_missing_id = await client.get_pending_algo_orders(ord_type="conditional", inst_type="SWAP", page_limit=2)
        self.assertFalse(res_missing_id.ok)

        dup_page = (
            200,
            {
                "code": "0",
                "msg": "",
                "data": [
                    {"instId": "BTC-USDT-SWAP", "algoId": "101", "algoClOrdId": "a1", "state": "live"},
                    {"instId": "BTC-USDT-SWAP", "algoId": "102", "algoClOrdId": "a2", "state": "live"},
                ],
            },
        )
        exchange.queue_fault("GET:/api/v5/trade/orders-algo-pending", dup_page)
        exchange.queue_fault("GET:/api/v5/trade/orders-algo-pending", dup_page)
        res_dup_cursor = await client.get_pending_algo_orders(ord_type="conditional", inst_type="SWAP", page_limit=2)
        self.assertFalse(res_dup_cursor.ok)

        # --- Major 11 & Major 12: Cleanup 51603 conflict while TP1 pending + RECON_UNVERIFIED never masked ---
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_active=1)
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None
        t0 = int(self.clock.now) - 10
        btc = await mgr.on_signal_intent(SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3")))
        assert btc is not None
        tp1 = mgr.store.get_order_by_role(btc.signal_key, "TP1_G0")
        tp2 = mgr.store.get_order_by_role(btc.signal_key, "TP2_G0")
        assert tp1 is not None and tp2 is not None

        # Major 12: TP1 fills (any_updated=True) while TP2 query fails (all_verified=False) -> MUST return RECON_UNVERIFIED!
        exchange.simulate_order_fill(tp1.cl_ord_id, fill_sz="0.10")
        exchange.queue_fault("GET:/api/v5/trade/order", None)  # TP1 ok -> updated!
        exchange.queue_fault("GET:/api/v5/trade/order", asyncio.TimeoutError("tp2 query timeout"))
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("45090.0"), Decimal("45092.0"), Decimal("45091.0"), self.clock.now),
        ):
            outcome, _, _ = await mgr.position_manager.sync_and_manage_filled_intent(
                btc,
                (await mgr.private_client.get_positions(inst_type="SWAP")).data,
                {tp1.cl_ord_id, tp2.cl_ord_id},
                set(),
            )
            self.assertEqual(outcome, RECON_UNVERIFIED)

        # Major 11: pos==0 while TP1 still in pending, cancel_order times out & get_order falsely reports 51603 -> stay FILLED!
        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        exchange.queue_fault("POST:/api/v5/trade/cancel-order", asyncio.TimeoutError("cancel timeout"))
        exchange.queue_fault("GET:/api/v5/trade/order", (200, {"code": "51603", "msg": "transient", "data": []}))
        r_conflict = await mgr.reconcile_and_process_cancellations()
        self.assertFalse(r_conflict["reconciled"])
        still_open = mgr.store.get_intent_by_signal_key(btc.signal_key)
        assert still_open is not None
        self.assertEqual(still_open.status, IntentStatus.FILLED.value)
        self.assertTrue(still_open.position_state["cleanup_pending"])
        self.assertEqual(exchange.orders[tp1.cl_ord_id]["state"], "partially_filled")

        # Restore normal cancel -> clean close
        r_clean = await mgr.reconcile_and_process_cancellations()
        self.assertTrue(r_clean["reconciled"])
        self.assertEqual(mgr.store.get_intent_by_signal_key(btc.signal_key).status, IntentStatus.CLOSED_EXCHANGE.value)

        # --- Major 6: engine.py active candle forwarding for FILLED when paper track closed ---
        t1 = int(self.clock.now) - 10
        eth = await mgr.on_signal_intent(SignalIntentRequest("ETH", "4h", "BUY", "now", t1, Decimal("1413.70")))
        assert eth is not None
        self.assertIsNone(mgr.get_pending_intent("ETH", "4h"))
        active_filled = mgr.get_active_candle_intent("ETH", "4h")
        assert active_filled is not None and active_filled.signal_key == eth.signal_key

        # Call on_closed_candle directly via _TESTNET_CANDLE_WITH_FILLED_STATUSES and confirm pending_dca_candles populated
        self.clock.now += 14400
        mgr.on_closed_candle("ETH", "4h", t1 + 14400, candle_ohlc=(1400.0, 1410.0, 1150.0, 1160.0))
        eth_q = mgr.store.get_intent_by_signal_key(eth.signal_key).position_state.get("pending_dca_candles", [])
        self.assertEqual([int(c["ts"]) for c in eth_q], [t1 + 14400])

    async def test_round3_majors_1_to_5_cancel_tp1_late_dca_be_resize_2leg_recover_and_25candles(self) -> None:
        from execution.position_manager import _collect_pending_candles

        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_active=4)
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None
        t0 = int(self.clock.now) - 10

        # --- R2 Major 5: 25 consecutive closed candles before poll MUST preserve candle #1 (no 24-slice drop) ---
        btc = await mgr.on_signal_intent(SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3")))
        assert btc is not None
        # Bar 1 hits 16% DCA drop; bars 2..25 are flat above reset threshold -> all 25 must survive in FIFO!
        for i in range(1, 26):
            bar_ts = t0 + i * 14400
            self.clock.now = float(bar_ts + 5)
            ohlc = (44000.0, 44100.0, 37000.0, 37200.0) if i == 1 else (38000.0, 38500.0, 37900.0, 38200.0)
            mgr.on_closed_candle("BTC", "4h", bar_ts, candle_ohlc=ohlc)
        queued = _collect_pending_candles(mgr.store.get_intent_by_signal_key(btc.signal_key).position_state or {})
        self.assertEqual(len(queued), 25)
        self.assertEqual(int(queued[0]["ts"]), t0 + 14400)
        await mgr.reconcile_and_process_cancellations()
        # Bar 1 triggered DCA_1 cleanly instead of being dropped!
        self.assertEqual(mgr.store.get_order_by_role(btc.signal_key, "DCA_1").exchange_state, "filled")

        # --- R2 Major 1: TP1_G0 fills right as old-gen TP1_G0 is canceled during G1 rollover ---
        eth = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "4h", "BUY", "now", int(self.clock.now) - 10, Decimal("1413.70"))
        )
        assert eth is not None
        eth_tp1_g0 = mgr.store.get_order_by_role(eth.signal_key, "TP1_G0")
        assert eth_tp1_g0 is not None
        # Inject live DCA_1 partial/full fill + queue 2 candles (rebound + drop) while TP1_G0 fills DURING cancel!
        dca1_eth_cl = make_client_order_id(eth.signal_key, "DCA_1")
        mgr.store.upsert_child_order(
            intent_id=eth.intent_id or 0,
            signal_key=eth.signal_key,
            role="DCA_1",
            order_data={
                "inst_id": "ETH-USDT-SWAP",
                "cl_ord_id": dca1_eth_cl,
                "side": "buy",
                "pos_side": "net",
                "ord_type": "market",
                "td_mode": "isolated",
                "px": None,
                "sz": "0.50",
                "exchange_state": "live",
            },
            now_ts=int(self.clock.now),
        )
        exchange.orders[dca1_eth_cl] = {
            "instId": "ETH-USDT-SWAP",
            "clOrdId": dca1_eth_cl,
            "ordId": "811001",
            "side": "buy",
            "posSide": "net",
            "ordType": "market",
            "px": "1180.0",
            "sz": "0.50",
            "accFillSz": "0.50",
            "avgPx": "1180.0",
            "reduceOnly": False,
            "state": "filled",
        }
        cur_eth_sz = exchange.positions[("ETH-USDT-SWAP", "net")]
        exchange.set_position("ETH-USDT-SWAP", str(cur_eth_sz + Decimal("0.50")), "net", avg_px="1360.0")

        t_eth_c1 = int(self.clock.now) + 14400
        self.clock.now = float(t_eth_c1 + 5)
        mgr.on_closed_candle("ETH", "4h", t_eth_c1, candle_ohlc=(1300.0, 1410.0, 1290.0, 1405.0))
        t_eth_c2 = t_eth_c1 + 14400
        self.clock.now = float(t_eth_c2 + 5)
        mgr.on_closed_candle("ETH", "4h", t_eth_c2, candle_ohlc=(1400.0, 1405.0, 1000.0, 1050.0))

        def _tp1_fills_on_cancel(method: str, path: str, params: dict, body: dict):
            if body.get("clOrdId") == eth_tp1_g0.cl_ord_id:
                exchange.simulate_order_fill(eth_tp1_g0.cl_ord_id, fill_sz="0.10")
                return 200, {"code": "0", "msg": "", "data": [{"clOrdId": eth_tp1_g0.cl_ord_id, "ordId": eth_tp1_g0.ord_id, "sCode": "0", "sMsg": ""}]}
            return None

        exchange.queue_fault("POST:/api/v5/trade/cancel-order", _tp1_fills_on_cancel)
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("ETH-USDT-SWAP", Decimal("1450.0"), Decimal("1451.0"), Decimal("1450.5"), self.clock.now),
        ):
            await mgr.reconcile_and_process_cancellations()
        eth_ps = mgr.store.get_intent_by_signal_key(eth.signal_key).position_state
        assert eth_ps is not None
        self.assertTrue(eth_ps["dca_locked"])
        self.assertEqual(Decimal(eth_ps["be_sl_price"]), Decimal("1413.70"))
        self.assertIsNotNone(mgr.store.get_order_by_role(eth.signal_key, "BE_SL"))
        self.assertIsNone(mgr.store.get_order_by_role(eth.signal_key, "DCA_2"))

        # --- R2 Major 2 & Major 3: Child DCA fills DURING Step A GET order (after initial positions_data) ---
        xau = await mgr.on_signal_intent(
            SignalIntentRequest("XAU", "4h", "BUY", "now", int(self.clock.now) - 10, Decimal("3795.9"))
        )
        assert xau is not None
        xau_tp1 = mgr.store.get_order_by_role(xau.signal_key, "TP1_G0")
        assert xau_tp1 is not None
        exchange.simulate_order_fill(xau_tp1.cl_ord_id, fill_sz="1")
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("XAU-USDT-SWAP", Decimal("3840.0"), Decimal("3842.0"), Decimal("3841.0"), self.clock.now),
        ):
            await mgr.reconcile_and_process_cancellations()
        be_before_dca = mgr.store.get_order_by_role(xau.signal_key, "BE_SL")
        assert be_before_dca is not None
        sz_before = Decimal(be_before_dca.sz)

        # Register live pre-TP1 DCA_1 that fills right as Step A queries GET /api/v5/trade/order
        xau_dca1_cl = make_client_order_id(xau.signal_key, "DCA_1")
        mgr.store.upsert_child_order(
            intent_id=xau.intent_id or 0,
            signal_key=xau.signal_key,
            role="DCA_1",
            order_data={
                "inst_id": "XAU-USDT-SWAP",
                "cl_ord_id": xau_dca1_cl,
                "side": "buy",
                "pos_side": "net",
                "ord_type": "limit",
                "td_mode": "isolated",
                "px": "3188.6",
                "sz": "5",
                "exchange_state": "live",
            },
            now_ts=int(self.clock.now),
        )
        exchange.orders[xau_dca1_cl] = {
            "instId": "XAU-USDT-SWAP",
            "clOrdId": xau_dca1_cl,
            "ordId": "812001",
            "side": "buy",
            "posSide": "net",
            "ordType": "limit",
            "px": "3188.6",
            "sz": "5",
            "accFillSz": "0",
            "avgPx": "",
            "reduceOnly": False,
            "state": "live",
        }

        def _xau_dca_fills_during_step_a(method: str, path: str, params: dict, body: dict):
            if params.get("clOrdId") == xau_dca1_cl and exchange.orders[xau_dca1_cl]["state"] == "live":
                exchange.simulate_order_fill(xau_dca1_cl, fill_sz="5", fill_px="3188.6")
            return None

        for _ in range(15):
            exchange.queue_fault("GET:/api/v5/trade/order", _xau_dca_fills_during_step_a)
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("XAU-USDT-SWAP", Decimal("3840.0"), Decimal("3842.0"), Decimal("3841.0"), self.clock.now),
        ):
            await mgr.reconcile_and_process_cancellations()
        exchange.faults.get("GET:/api/v5/trade/order", []).clear()

        xau_ps = mgr.store.get_intent_by_signal_key(xau.signal_key).position_state or {}
        self.assertEqual(xau_ps["tp_generation"], 1)
        # TP G1 MUST cover full increased position AND BE_SL MUST resize to full pos_sz [Major 2 & Major 3]
        expected_xau_pos = sz_before + Decimal("5")
        tp_sum_g1 = sum(Decimal(mgr.store.get_order_by_role(xau.signal_key, f"{p}_G1").sz) for p in ("TP1", "TP2", "TP3"))
        self.assertEqual(tp_sum_g1, expected_xau_pos)
        be_after_dca = mgr.store.get_order_by_role(xau.signal_key, "BE_SL")
        assert be_after_dca is not None
        self.assertEqual(Decimal(be_after_dca.sz), expected_xau_pos)
        self.assertEqual(exchange.algo_orders[be_before_dca.cl_ord_id]["state"], "canceled")

        # --- R2 Major 4: Small position 0.03 -> 3 legs of 0.01; TP2 not_found + TP1 filled -> shrinks to 0.02 yet TP2 recovers ---
        xag = await mgr.on_signal_intent(
            SignalIntentRequest("XAG", "4h", "BUY", "now", int(self.clock.now) - 10, Decimal("46.32"))
        )
        assert xag is not None
        # Close BTC first to verify on fresh small-qty BTC entry (0.03) cleanly
        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        await mgr.reconcile_and_process_cancellations()
        btc_small = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "now", int(self.clock.now) - 5, Decimal("44642.3"))
        )
        assert btc_small is not None
        # Force 0.03 pos (3 legs of 0.01 each): TP1=filled (0.01), TP2=not_found (0.01), TP3=live (0.01) -> pos=0.02
        s_tp1 = mgr.store.get_order_by_role(btc_small.signal_key, "TP1_G0")
        s_tp2 = mgr.store.get_order_by_role(btc_small.signal_key, "TP2_G0")
        s_tp3 = mgr.store.get_order_by_role(btc_small.signal_key, "TP3_G0")
        assert s_tp1 is not None and s_tp2 is not None and s_tp3 is not None
        mgr.store.update_order_by_cl_ord_id(s_tp1.cl_ord_id, now_ts=int(self.clock.now), order_updates={"sz": "0.01", "filled_sz": "0.01", "exchange_state": "filled"})
        mgr.store.update_order_by_cl_ord_id(s_tp2.cl_ord_id, now_ts=int(self.clock.now), order_updates={"sz": "0.01", "exchange_state": "not_found"})
        mgr.store.update_order_by_cl_ord_id(s_tp3.cl_ord_id, now_ts=int(self.clock.now), order_updates={"sz": "0.01", "exchange_state": "live"})
        exchange.orders[s_tp1.cl_ord_id]["sz"] = "0.01"
        exchange.orders[s_tp1.cl_ord_id]["accFillSz"] = "0.01"
        exchange.orders[s_tp1.cl_ord_id]["state"] = "filled"
        exchange.orders.pop(s_tp2.cl_ord_id, None)
        exchange.orders[s_tp3.cl_ord_id]["sz"] = "0.01"
        exchange.set_position("BTC-USDT-SWAP", "0.02", "net", avg_px="44642.5")

        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("45090.0"), Decimal("45092.0"), Decimal("45091.0"), self.clock.now),
        ):
            await mgr.reconcile_and_process_cancellations()
        recovered_tp2 = mgr.store.get_order_by_role(btc_small.signal_key, "TP2_G0")
        assert recovered_tp2 is not None and recovered_tp2.exchange_state == "live"
        self.assertEqual(Decimal(recovered_tp2.sz), Decimal("0.01"))

    async def test_round3_majors_6_to_9_tp1_refresh_fail_dca_cancel_cursor_and_batch_cancel(self) -> None:
        exchange = FakeOKXDemoExchange(self.creds, pos_mode="net_mode")
        client = OKXPrivateClient(self.creds, simulated=True, requester=exchange, clock=self.clock)

        # --- R2 Major 8: Cursor oscillation [101, 102] -> [103, 102] fails closed ---
        exchange.queue_fault(
            "GET:/api/v5/trade/orders-algo-pending",
            (200, {"code": "0", "msg": "", "data": [
                {"instId": "BTC-USDT-SWAP", "algoId": "101", "algoClOrdId": "a1", "state": "live"},
                {"instId": "BTC-USDT-SWAP", "algoId": "102", "algoClOrdId": "a2", "state": "live"},
            ]}),
        )
        exchange.queue_fault(
            "GET:/api/v5/trade/orders-algo-pending",
            (200, {"code": "0", "msg": "", "data": [
                {"instId": "BTC-USDT-SWAP", "algoId": "103", "algoClOrdId": "a3", "state": "live"},
                {"instId": "BTC-USDT-SWAP", "algoId": "102", "algoClOrdId": "a2", "state": "live"},
            ]}),
        )
        r_cursor = await client.get_pending_algo_orders(ord_type="conditional", inst_type="SWAP", page_limit=2)
        self.assertFalse(r_cursor.ok)
        self.assertEqual(r_cursor.msg, "INVALID_PAGINATION_CURSOR")

        # --- R2 Major 9: cancel_algo_orders rejects empty / count-mismatched / unmatched ID payloads ---
        exchange.queue_fault(
            "POST:/api/v5/trade/cancel-algos",
            (200, {"code": "0", "msg": "", "data": [{}]}),
        )
        r_bad_batch = await client.cancel_algo_orders([
            {"instId": "BTC-USDT-SWAP", "algoClOrdId": "c1"},
            {"instId": "BTC-USDT-SWAP", "algoClOrdId": "c2"},
        ])
        self.assertFalse(r_bad_batch.ok)

        exchange.queue_fault(
            "POST:/api/v5/trade/cancel-algos",
            (200, {"code": "0", "msg": "", "data": [{"algoClOrdId": "c1", "sCode": ""}]}),
        )
        r_empty_scode = await client.cancel_algo_orders([{"instId": "BTC-USDT-SWAP", "algoClOrdId": "c1"}])
        self.assertFalse(r_empty_scode.ok)

        # --- R2 Major 6 & Major 7 ---
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_active=3)
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None
        t0 = int(self.clock.now) - 10

        # Major 6: Final TP1 gate detects TP1 filled, then post-gate get_positions times out -> MUST return reconciled=False!
        btc = await mgr.on_signal_intent(SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3")))
        assert btc is not None
        btc_tp1 = mgr.store.get_order_by_role(btc.signal_key, "TP1_G0")
        assert btc_tp1 is not None
        self.clock.now += 14400
        mgr.on_closed_candle("BTC", "4h", t0 + 14400, candle_ohlc=(44000.0, 44100.0, 37000.0, 37200.0))

        def _flip_tp1_during_bal(method: str, path: str, params: dict, body: dict):
            row = dict(exchange.orders[btc_tp1.cl_ord_id])
            row["accFillSz"] = btc_tp1.sz
            row["state"] = "filled"
            exchange.orders[btc_tp1.cl_ord_id] = row
            cur_sz = exchange.positions[("BTC-USDT-SWAP", "net")]
            exchange.set_position("BTC-USDT-SWAP", str(cur_sz - Decimal(btc_tp1.sz)), "net", avg_px="44642.5")
            return None

        exchange.queue_fault("GET:/api/v5/account/balance", _flip_tp1_during_bal)
        exchange.queue_fault("GET:/api/v5/account/positions", None)  # Step 3 initial snapshot ok
        exchange.queue_fault("GET:/api/v5/account/positions", asyncio.TimeoutError("pos refresh timeout after tp1"))
        res_pos_fail = await mgr.reconcile_and_process_cancellations()
        self.assertFalse(res_pos_fail["reconciled"])
        self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "BE_SL"))

        # Next cycle Step D1 detects dca_locked=True with missing BE_SL and protects normally
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("45090.0"), Decimal("45092.0"), Decimal("45091.0"), self.clock.now),
        ):
            res_recover = await mgr.reconcile_and_process_cancellations()
            self.assertTrue(res_recover["reconciled"])
        self.assertIsNotNone(mgr.store.get_order_by_role(btc.signal_key, "BE_SL"))

        # Major 7: Zero-fill canceled DCA_1 allows deterministic suffix retry on subsequent eligible candle
        eth = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "4h", "BUY", "now", int(self.clock.now) - 10, Decimal("1413.70"))
        )
        assert eth is not None
        dca1_cl = make_client_order_id(eth.signal_key, "DCA_1")
        mgr.store.upsert_child_order(
            intent_id=eth.intent_id or 0,
            signal_key=eth.signal_key,
            role="DCA_1",
            order_data={
                "inst_id": "ETH-USDT-SWAP",
                "cl_ord_id": dca1_cl,
                "side": "buy",
                "pos_side": "net",
                "ord_type": "limit",
                "td_mode": "isolated",
                "px": "1180.00",
                "sz": "2.00",
                "filled_sz": "0",
                "exchange_state": "canceled",
            },
            now_ts=int(self.clock.now),
        )
        exchange.orders[dca1_cl] = {
            "instId": "ETH-USDT-SWAP",
            "clOrdId": dca1_cl,
            "ordId": "815001",
            "side": "buy",
            "posSide": "net",
            "ordType": "limit",
            "px": "1180.00",
            "sz": "2.00",
            "accFillSz": "0",
            "avgPx": "",
            "reduceOnly": False,
            "state": "canceled",
        }
        bar_eth = int(self.clock.now) + 14400
        self.clock.now = float(bar_eth + 5)
        mgr.on_closed_candle("ETH", "4h", bar_eth, candle_ohlc=(1400.0, 1405.0, 1150.0, 1160.0))
        await mgr.reconcile_and_process_cancellations()
        dca1_retry = mgr.store.get_order_by_role(eth.signal_key, "DCA_1")
        assert dca1_retry is not None
        self.assertNotEqual(dca1_retry.cl_ord_id, dca1_cl)
        self.assertEqual(dca1_retry.exchange_state, "filled")
        self.assertEqual(mgr.store.get_intent_by_signal_key(eth.signal_key).position_state["dca_count"], 1)

    async def test_round4_blocker_two_tier_config_and_immediate_dca_tp1_cancel_lock(self) -> None:
        from dataclasses import replace

        # --- Blocker Regression: 2-tier X5DCA_TP_TIERS returns (False, False) instead of raising IndexError ---
        mgr_bad, exchange_bad, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0")
        self.assertTrue(await mgr_bad.reconcile_on_startup())
        assert mgr_bad.store is not None and mgr_bad.position_manager is not None
        t0 = int(self.clock.now) - 10
        btc_b = await mgr_bad.on_signal_intent(SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3")))
        assert btc_b is not None
        mgr_bad.config = replace(mgr_bad.config, tp_tiers=(Decimal("0.010"), Decimal("0.015")))
        mgr_bad.position_manager.config = mgr_bad.config
        res_2tier = await mgr_bad.position_manager._ensure_tp_ladder(
            btc_b,
            mgr_bad.store.get_entry_order(btc_b.signal_key),
            await mgr_bad.okx_client.get_spec("BTC"),
            Decimal("44642.5"),
            Decimal("1.68"),
            0,
        )
        self.assertEqual(res_2tier, (False, False))
        rec_2tier = await mgr_bad.reconcile_and_process_cancellations()
        self.assertFalse(rec_2tier["reconciled"])

        # --- Round 3 Major 1 Regression: Immediate FIFO DCA fill -> TP1_G0 fills during cancel for G1 rollover ---
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0", max_active=2)
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None
        t1 = int(self.clock.now) - 5
        btc = await mgr.on_signal_intent(SignalIntentRequest("BTC", "4h", "BUY", "now", t1, Decimal("44642.3")))
        assert btc is not None
        btc_tp1_g0 = mgr.store.get_order_by_role(btc.signal_key, "TP1_G0")
        assert btc_tp1_g0 is not None

        bar1 = t1 + 14400
        self.clock.now = float(bar1 + 5)
        mgr.on_closed_candle("BTC", "4h", bar1, candle_ohlc=(44000.0, 44100.0, 37000.0, 37200.0))

        def _tp1_partial_on_cancel(method: str, path: str, params: dict, body: dict):
            if body.get("clOrdId") == btc_tp1_g0.cl_ord_id:
                exchange.simulate_order_fill(btc_tp1_g0.cl_ord_id, fill_sz="0.10")
                exchange.orders[btc_tp1_g0.cl_ord_id]["state"] = "canceled"
                return 200, {"code": "0", "msg": "", "data": [{"clOrdId": btc_tp1_g0.cl_ord_id, "ordId": btc_tp1_g0.ord_id, "sCode": "0", "sMsg": ""}]}
            return None

        exchange.queue_fault("POST:/api/v5/trade/cancel-order", _tp1_partial_on_cancel)
        with patch.object(
            mgr.okx_client,
            "get_ticker",
            return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("45090.0"), Decimal("45092.0"), Decimal("45091.0"), self.clock.now),
        ):
            rec = await mgr.reconcile_and_process_cancellations()
        self.assertTrue(rec["reconciled"])
        ps = mgr.store.get_intent_by_signal_key(btc.signal_key).position_state or {}
        self.assertEqual(ps["tp_generation"], 1)
        self.assertTrue(ps["dca_locked"])
        self.assertEqual(Decimal(ps["be_sl_price"]), Decimal("44642.5"))
        be_sl = mgr.store.get_order_by_role(btc.signal_key, "BE_SL")
        assert be_sl is not None and be_sl.exchange_state == "live"
