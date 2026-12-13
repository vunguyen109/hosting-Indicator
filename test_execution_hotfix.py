"""Comprehensive regression tests for Execution Gateway Hotfix ([R1]..[R4])."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import engine
from engine import Candle, CircularBuffer, DashboardServer, IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice
from execution import (
    ExecutionConfig,
    ExecutionManager,
    ExecutionMode,
    IntentStatus,
    OKXPrivateClient,
    OKXPublicClient,
    SignalIntentRequest,
    build_order_plan,
    format_decimal_plain,
)
from execution.okx_private import OKXApiResponse
from test_execution_phase1 import FakeClock, LIVE_OKX_SPECS, _make_offline_okx_client
from test_execution_phase2 import FakeOKXDemoExchange, _make_demo_credentials, _make_testnet_config


def _has_sci_notation(obj) -> bool:
    if isinstance(obj, dict):
        return any(_has_sci_notation(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_sci_notation(v) for v in obj)
    if isinstance(obj, str):
        return ("e" in obj.lower()) and any(ch.isdigit() for ch in obj) and ("E+" in obj or "E-" in obj or "e+" in obj or "e-" in obj)
    return False


class ExecutionHotfixTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="exec_hotfix_")
        self.db_path = str(Path(self._tmp.name) / "hotfix.db")
        self.clock = FakeClock(1_700_003_700.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_r1_format_decimal_plain_and_order_plan_no_scientific_notation(self) -> None:
        self.assertEqual(format_decimal_plain(Decimal("2E+1")), "20")
        self.assertEqual(format_decimal_plain(Decimal("1.7E+2")), "170")
        self.assertEqual(format_decimal_plain(Decimal("4.66E+4")), "46600")
        self.assertEqual(format_decimal_plain(Decimal("6E+1")), "60")
        self.assertEqual(format_decimal_plain(Decimal("0.1500")), "0.15")
        self.assertEqual(format_decimal_plain(Decimal("-0.00")), "0")
        self.assertEqual(format_decimal_plain(Decimal("0.00")), "0")

        # Real-world specs that previously hit scientific notation at equity=100
        xau_spec = OKXPublicClient.parse_instrument(LIVE_OKX_SPECS["XAU"])
        plan_xau, err_xau, det_xau = build_order_plan(xau_spec, "BUY", "now", Decimal("3730"), Decimal("100"))
        self.assertIsNone(err_xau)
        assert plan_xau is not None
        xau_json = plan_xau.to_json_dict()
        self.assertEqual(xau_json["entry_contracts"], "20")
        self.assertEqual(xau_json["entry_price"], "3730")
        self.assertFalse(_has_sci_notation(xau_json))
        self.assertFalse(_has_sci_notation(det_xau))

        xag_spec = OKXPublicClient.parse_instrument(LIVE_OKX_SPECS["XAG"])
        plan_xag, err_xag, det_xag = build_order_plan(xag_spec, "BUY", "now", Decimal("43.92"), Decimal("100"))
        self.assertIsNone(err_xag)
        assert plan_xag is not None
        xag_json = plan_xag.to_json_dict()
        self.assertEqual(xag_json["entry_contracts"], "170")
        self.assertEqual(xag_json["dca_contracts"], "50")
        self.assertFalse(_has_sci_notation(xag_json))
        self.assertFalse(_has_sci_notation(det_xag))

        btc_spec = OKXPublicClient.parse_instrument(LIVE_OKX_SPECS["BTC"])
        plan_btc, err_btc, det_btc = build_order_plan(btc_spec, "SELL", "wait_pullback", Decimal("46600.00"), Decimal("100"))
        self.assertIsNone(err_btc)
        assert plan_btc is not None
        btc_json = plan_btc.to_json_dict()
        self.assertEqual(btc_json["entry_price"], "46600")
        self.assertFalse(_has_sci_notation(btc_json))
        self.assertFalse(_has_sci_notation(det_btc))

    def test_r1_okx_private_client_normalizes_scientific_payloads_and_keeps_minus_one(self) -> None:
        creds = _make_demo_credentials()
        captured: list[tuple[str, dict]] = []

        async def _fake_req(method: str, path: str, headers, body_str: str):
            captured.append((path, json.loads(body_str)))
            if "set-leverage" in path:
                return 200, {"code": "0", "msg": "", "data": [{"instId": "XAU-USDT-SWAP", "lever": "5"}]}
            if "order-algo" in path:
                return 200, {"code": "0", "msg": "", "data": [{"algoId": "a1", "algoClOrdId": "c1", "sCode": "0", "sMsg": ""}]}
            return 200, {"code": "0", "msg": "", "data": [{"ordId": "o1", "clOrdId": "c1", "sCode": "0", "sMsg": ""}]}

        async def _run():
            cli = OKXPrivateClient(creds, simulated=True, requester=_fake_req, clock=self.clock)
            await cli.set_leverage("XAU-USDT-SWAP", "5E+0", mgn_mode="isolated")
            await cli.place_order(
                inst_id="XAU-USDT-SWAP",
                td_mode="isolated",
                side="buy",
                ord_type="limit",
                sz="2E+1",
                cl_ord_id="indtest1",
                px="4.66E+4",
            )
            await cli.place_algo_order(
                inst_id="XAG-USDT-SWAP",
                td_mode="isolated",
                side="sell",
                sz="1.7E+2",
                sl_trigger_px="5E+1",
                algo_cl_ord_id="indalgo1",
                sl_ord_px="-1",
            )
            await cli.place_algo_order(
                inst_id="BTC-USDT-SWAP",
                td_mode="isolated",
                side="sell",
                sz="1E+1",
                sl_trigger_px="4.66E+4",
                algo_cl_ord_id="indalgo2",
                sl_ord_px="4.65E+4",
            )
            await cli.close()

        asyncio.run(_run())
        self.assertEqual(len(captured), 4)
        self.assertEqual(captured[0][1]["lever"], "5")
        self.assertEqual(captured[1][1]["sz"], "20")
        self.assertEqual(captured[1][1]["px"], "46600")
        self.assertEqual(captured[2][1]["sz"], "170")
        self.assertEqual(captured[2][1]["slTriggerPx"], "50")
        self.assertEqual(captured[2][1]["slOrdPx"], "-1")
        self.assertEqual(captured[3][1]["sz"], "10")
        self.assertEqual(captured[3][1]["slTriggerPx"], "46600")
        self.assertEqual(captured[3][1]["slOrdPx"], "46500")
        for _, body in captured:
            self.assertFalse(_has_sci_notation(body))

    def test_r2_logging_redaction_get_status_summary_and_snapshot_exposure(self) -> None:
        # 1) OFF mode must NEVER touch DB
        off_db = str(Path(self._tmp.name) / "must_not_exist.db")
        off_mgr = ExecutionManager(_make_testnet_config(off_db, mode="OFF"))
        self.assertEqual(off_mgr.get_status_summary(), {"mode": "OFF", "enabled": False})
        self.assertFalse(os.path.exists(off_db))

        # 2) TESTNET mode logs reconcile, preflight rejects, OKX errors (with secret redaction), and success
        creds = _make_demo_credentials()
        exchange = FakeOKXDemoExchange(creds=creds, pos_mode="net_mode")
        cfg = _make_testnet_config(self.db_path, mode="TESTNET", equity_usdt="100.0")

        async def _run_scenario():
            okx_pub, _ = _make_offline_okx_client(clock=self.clock)
            priv = OKXPrivateClient(creds, simulated=True, requester=exchange, clock=self.clock)
            mgr = ExecutionManager(cfg, okx_client=okx_pub, private_client=priv, clock=self.clock)

            with self.assertLogs("IndicatorEngine.Execution.Manager", level="INFO") as logs_reconcile:
                ok_sync = await mgr.reconcile_on_startup()
                self.assertTrue(ok_sync)
            self.assertTrue(any("Startup reconciliation succeeded" in m for m in logs_reconcile.output))

            # Preflight rejection -> WARNING
            req_bad_basis = SignalIntentRequest(
                asset="BTC",
                timeframe="1h",
                direction="BUY",
                entry_type="now",
                signal_candle_ts=1_700_003_600,
                planned_entry=Decimal("60000"),
            )
            with self.assertLogs("IndicatorEngine.Execution.Manager", level="WARNING") as logs_warn:
                rej_pre = await mgr.on_signal_intent(req_bad_basis)
            self.assertEqual(rej_pre.status, IntentStatus.REJECTED_PREFLIGHT.value)
            self.assertTrue(any("REJECTED_BASIS_EXCEEDED" in m for m in logs_warn.output))

            # Successful limit order -> INFO
            req_ok = SignalIntentRequest(
                asset="XAU",
                timeframe="1h",
                direction="BUY",
                entry_type="wait_pullback",
                signal_candle_ts=1_700_003_600,
                planned_entry=Decimal("3795.9"),
            )
            with self.assertLogs("IndicatorEngine.Execution.Manager", level="INFO") as logs_ok:
                placed = await mgr.on_signal_intent(req_ok)
            self.assertEqual(placed.status, IntentStatus.OPEN_ORDER.value)
            self.assertTrue(any("ORDER_PLACED_LIMIT" in m for m in logs_ok.output))

            # OKX 50123 error (even containing secret substring) -> ERROR & redacted
            orig_place = priv.place_order

            async def _reject_50123(*args, **kwargs):
                return OKXApiResponse(
                    ok=False,
                    code="50123",
                    msg=f"This API Key does not have trading permission {creds.api_secret}",
                    s_code="50123",
                    s_msg=f"This API Key does not have trading permission {creds.api_secret}",
                    data=[],
                )

            priv.place_order = _reject_50123
            req_50123 = SignalIntentRequest(
                asset="ETH",
                timeframe="1h",
                direction="SELL",
                entry_type="now",
                signal_candle_ts=1_700_003_600,
                planned_entry=Decimal("1413.65"),
            )
            with self.assertLogs("IndicatorEngine.Execution.Manager", level="ERROR") as logs_err:
                rej_ex = await mgr.on_signal_intent(req_50123)
            priv.place_order = orig_place
            self.assertEqual(rej_ex.status, IntentStatus.REJECTED_EXCHANGE.value)
            self.assertEqual(rej_ex.reason_code, "OKX_50123")
            joined_err = "\n".join(logs_err.output)
            self.assertIn("50123", joined_err)
            self.assertNotIn(creds.api_secret, joined_err)
            self.assertIn("[REDACTED]", joined_err)

            summary = mgr.get_status_summary()
            self.assertEqual(summary["mode"], "TESTNET")
            self.assertTrue(summary["enabled"])
            self.assertTrue(summary["startup_reconciled"])
            self.assertEqual(summary["active_slot_count"], 1)
            self.assertEqual(summary["status_counts"][IntentStatus.OPEN_ORDER.value], 1)
            self.assertEqual(summary["status_counts"][IntentStatus.REJECTED_EXCHANGE.value], 1)
            self.assertIsNotNone(summary["last_error"])
            self.assertEqual(summary["last_error"]["okx_code"], "50123")
            self.assertNotIn(creds.api_secret, summary["last_error"]["okx_msg"])

            # DashboardServer.handle_snapshot() exposes execution_summary
            tracker = SignalOutcomeTracker(db_path=str(Path(self._tmp.name) / "tr.db"), config=engine.CONFIG)
            orch = IndicatorOrchestrator(outcome_tracker=tracker, execution_manager=mgr)
            srv = DashboardServer(orch, "127.0.0.1", 0)
            resp = await srv.handle_snapshot(MagicMock())
            snap_payload = json.loads(resp.text)
            self.assertIn("execution_summary", snap_payload)
            self.assertEqual(snap_payload["execution_summary"], summary)
            await mgr.close()

        asyncio.run(_run_scenario())

    def test_r3_wait_pullback_basis_uses_reference_price_and_engine_wiring(self) -> None:
        cfg = ExecutionConfig.from_config_and_env(
            {
                "EXECUTION_MODE": "SHADOW",
                "EXECUTION_DB_PATH": self.db_path,
                "EXECUTION_EQUITY_USDT": "100.0",
                "EXECUTION_MAX_BASIS_PCT": "0.015",
                "EXECUTION_MAX_PULLBACK_PCT": "0.15",
                "EXECUTION_STALE_SEC": 900,
                "X5DCA_LEVERAGE": 5,
                "X5DCA_INITIAL_MARGIN_PCT": 0.15,
                "X5DCA_MAX_ACTIVE_POSITIONS": 5,
                "X5DCA_DCA_MARGIN_LOSS_TRIGGER": 0.80,
                "X5DCA_DCA_NOTIONAL_PCT": 0.25,
                "TRACK_PENDING_EXPIRY_CANDLES": {"1h": 5, "4h": 5},
            },
            env={},
        )
        # BTC mock okx_mid in LIVE_OKX_SPECS is 44642.3

        async def _run():
            okx_pub, _ = _make_offline_okx_client(clock=self.clock)
            mgr = ExecutionManager(cfg, okx_client=okx_pub, clock=self.clock)

            # 1) wait_pullback with reference_price near okx_mid (0.13% basis) and EMA20 3.04% away -> ALLOWED
            res_ok = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="BTC",
                    timeframe="4h",
                    direction="SELL",
                    entry_type="wait_pullback",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("46000"),  # +3.04% above okx_mid 44642.3
                    reference_price=Decimal("44700"),  # +0.13% basis <= 1.5%
                )
            )
            self.assertEqual(res_ok.status, IntentStatus.SHADOW_PENDING.value)
            import sqlite3
            conn_chk = sqlite3.connect(self.db_path)
            try:
                det_row = conn_chk.execute(
                    "SELECT details_json FROM execution_decisions WHERE signal_key = ? ORDER BY id DESC LIMIT 1;",
                    (res_ok.signal_key,),
                ).fetchone()
            finally:
                conn_chk.close()
            self.assertIsNotNone(det_row)
            self.assertEqual(json.loads(det_row[0])["basis_ref_price"], "44700")

            # 2) wait_pullback with reference_price > 1.5% away -> REJECTED_BASIS_EXCEEDED
            res_basis = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="ETH",
                    timeframe="1h",
                    direction="BUY",
                    entry_type="wait_pullback",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("1410"),
                    reference_price=Decimal("1450"),  # >1.5% from 1413.65
                )
            )
            self.assertEqual(res_basis.status, IntentStatus.SHADOW_REJECTED.value)
            self.assertEqual(res_basis.reason_code, "REJECTED_BASIS_EXCEEDED")

            # 3) wait_pullback with planned_entry > 15% away -> REJECTED_PULLBACK_OUT_OF_RANGE
            res_cap = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="ETH",
                    timeframe="4h",
                    direction="BUY",
                    entry_type="wait_pullback",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("1100"),  # ~22% below 1413.65 > 15%
                    reference_price=Decimal("1414"),
                )
            )
            self.assertEqual(res_cap.status, IntentStatus.SHADOW_REJECTED.value)
            self.assertEqual(res_cap.reason_code, "REJECTED_PULLBACK_OUT_OF_RANGE")

            # 4) Backward compatible reference_price=None -> uses planned_entry for basis check (rejects >1.5%)
            res_compat = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="XAU",
                    timeframe="1h",
                    direction="SELL",
                    entry_type="wait_pullback",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("3910"),  # ~3.0% above 3795.9
                )
            )
            self.assertEqual(res_compat.status, IntentStatus.SHADOW_REJECTED.value)
            self.assertEqual(res_compat.reason_code, "REJECTED_BASIS_EXCEEDED")
            await mgr.close()

        asyncio.run(_run())

        # 5) engine.py wiring: direct candle_close & buffer fallback pass reference_price
        with patch.object(engine.IndicatorOrchestrator, "_reconcile_execution_if_testnet"):
            tr = SignalOutcomeTracker(db_path=str(Path(self._tmp.name) / "wire.db"), config=engine.CONFIG)
            okx_wire, _ = _make_offline_okx_client(clock=self.clock)
            mgr_wire = ExecutionManager(cfg, okx_client=okx_wire, clock=self.clock)
            orch = IndicatorOrchestrator(outcome_tracker=tr, execution_manager=mgr_wire)
            orch._startup_history_cutoff_ts[("BTC", "1h")] = 1_700_000_000
            orch._bufs["BTC"] = {"1h": CircularBuffer(10, "BTC", "1h")}
            adv = TradeAdvice(
                action="SELL",
                confidence="Cao",
                confidence_score=4,
                entry_type="wait_pullback",
                entry_price=49440.0,
                take_profit_1=48945.6,
            )
            adv_now = TradeAdvice(
                action="SELL",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=48100.5,
                take_profit_1=47619.5,
            )
            with orch._capture_execution_batch() as batch:
                # Case A: direct candle_close on wait_pullback
                orch._schedule_execution_intent("BTC", "1h", adv, None, 1_700_003_600, candle_close=48100.5)
                # Case B: buffer fallback (flush pending advice insert without explicit candle_close)
                orch._bufs["BTC"]["1h"].push(Candle(ts=1_700_007_200, open=48000.0, high=48200.0, low=47950.0, close=48123.75))
                orch._schedule_execution_intent("BTC", "1h", adv, None, 1_700_007_200)
                # Case C: entry_type="now" leaves reference_price=None (uses planned_entry directly)
                orch._schedule_execution_intent("BTC", "1h", adv_now, None, 1_700_010_800, candle_close=48500.0)
            self.assertEqual(len(batch), 3)
            self.assertEqual(batch[0].reference_price, Decimal("48100.5"))
            self.assertEqual(batch[1].reference_price, Decimal("48123.75"))
            self.assertIsNone(batch[2].reference_price)
            asyncio.run(mgr_wire.close())

    def test_r1_position_manager_no_scientific_notation_on_round_ten_contracts(self) -> None:
        creds = _make_demo_credentials()
        exchange = FakeOKXDemoExchange(creds=creds, pos_mode="net_mode")
        cfg = _make_testnet_config(self.db_path, mode="TESTNET", equity_usdt="100.0")

        async def _run():
            okx_pub, _ = _make_offline_okx_client(clock=self.clock)
            priv = OKXPrivateClient(creds, simulated=True, requester=exchange, clock=self.clock)
            mgr = ExecutionManager(cfg, okx_client=okx_pub, private_client=priv, clock=self.clock)
            await mgr.reconcile_on_startup()
            # XAU entry at equity=100 gives 20 contracts -> serialized as "20", not "2E+1"
            placed = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="XAU",
                    timeframe="1h",
                    direction="BUY",
                    entry_type="now",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("3795.9"),
                )
            )
            self.assertEqual(placed.status, IntentStatus.FILLED.value)
            orders = mgr.store.list_orders(placed.signal_key)
            self.assertTrue(any(o.role == "TP1_G0" for o in orders))
            for o in orders:
                self.assertFalse(_has_sci_notation(o.sz), msg=f"role={o.role} sz={o.sz}")
                self.assertFalse(_has_sci_notation(o.px), msg=f"role={o.role} px={o.px}")
            for req in exchange.requests:
                if req.get("body"):
                    self.assertFalse(_has_sci_notation(req["body"]), msg=f"path={req['path']} body={req['body']}")
            await mgr.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
