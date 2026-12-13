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
from execution.position_manager import extract_algo_snapshot, extract_order_snapshot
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

        # WTI at equity=1000, price=83.30 gives 90 contracts ("90", not "9E+1")
        wti_spec = OKXPublicClient.parse_instrument(LIVE_OKX_SPECS["WTI"])
        plan_wti, err_wti, det_wti = build_order_plan(wti_spec, "BUY", "now", Decimal("83.30"), Decimal("1000"))
        self.assertIsNone(err_wti)
        assert plan_wti is not None
        wti_json = plan_wti.to_json_dict()
        self.assertEqual(wti_json["entry_contracts"], "90")
        self.assertFalse(_has_sci_notation(wti_json))
        self.assertFalse(_has_sci_notation(det_wti))

        # Snapshot parsers normalize scientific avgPx/actualPx and ExecutionConfig keeps positional args
        ord_snap = extract_order_snapshot({"ordId": "o1", "state": "filled", "accFillSz": "2E+1", "avgPx": "4.66E+4"})
        self.assertIsNotNone(ord_snap)
        self.assertEqual(ord_snap["filled_sz_str"], "20")
        self.assertEqual(ord_snap["avg_px"], "46600")

        algo_snap = extract_algo_snapshot({"algoId": "a1", "state": "effective", "actualSz": "1.7E+2", "actualPx": "4.66E+4"})
        self.assertIsNotNone(algo_snap)
        self.assertEqual(algo_snap["actual_sz_str"], "170")
        self.assertEqual(algo_snap["actual_px_str"], "46600")

        pos_cfg = ExecutionConfig(ExecutionMode.SHADOW, "SHADOW", self.db_path, Decimal("100"), Decimal("0.015"), 60)
        self.assertEqual(pos_cfg.stale_sec, 60)
        self.assertEqual(pos_cfg.max_pullback_pct, Decimal("0.15"))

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
            joined_ok = "\n".join(logs_ok.output)
            self.assertIn("ORDER_PLACED_LIMIT", joined_ok)
            self.assertIn("ord_type=limit", joined_ok)
            self.assertIn("state=live", joined_ok)

            # Successful market order -> INFO includes ord_type, sz, px, filled_sz, avg_px, state
            req_mkt = SignalIntentRequest(
                asset="WTI",
                timeframe="1h",
                direction="BUY",
                entry_type="now",
                signal_candle_ts=1_700_003_600,
                planned_entry=Decimal("83.35"),
            )
            with self.assertLogs("IndicatorEngine.Execution.Manager", level="INFO") as logs_mkt:
                placed_mkt = await mgr.on_signal_intent(req_mkt)
            self.assertEqual(placed_mkt.status, IntentStatus.FILLED.value)
            joined_mkt = "\n".join(logs_mkt.output)
            self.assertIn("ord_type=market", joined_mkt)
            self.assertIn("sz=8", joined_mkt)
            self.assertIn("px=None", joined_mkt)
            self.assertIn("filled_sz=8", joined_mkt)
            self.assertIn("avg_px=", joined_mkt)
            self.assertIn("state=filled", joined_mkt)

            # set_leverage error (containing secret) -> ERROR & redacted
            orig_set_lev = priv.set_leverage

            async def _reject_lev(*args, **kwargs):
                return OKXApiResponse(
                    ok=False,
                    code="51000",
                    msg=f"Set leverage failed {creds.api_secret}",
                    s_code="51000",
                    s_msg=f"Set leverage failed {creds.api_secret}",
                    data=[],
                )

            priv.set_leverage = _reject_lev
            req_lev_err = SignalIntentRequest(
                asset="BRENT",
                timeframe="1h",
                direction="BUY",
                entry_type="now",
                signal_candle_ts=1_700_003_600,
                planned_entry=Decimal("91.67"),
            )
            with self.assertLogs("IndicatorEngine.Execution.Manager", level="ERROR") as logs_lev_err:
                rej_lev = await mgr.on_signal_intent(req_lev_err)
            priv.set_leverage = orig_set_lev
            self.assertEqual(rej_lev.status, IntentStatus.REJECTED_EXCHANGE.value)
            self.assertEqual(rej_lev.reason_code, "REJECTED_SET_LEVERAGE_FAILED")
            joined_lev = "\n".join(logs_lev_err.output)
            self.assertIn("51000", joined_lev)
            self.assertNotIn(creds.api_secret, joined_lev)
            self.assertIn("[REDACTED]", joined_lev)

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
            self.assertTrue(summary["summary_available"])
            self.assertEqual(summary["active_slot_count"], 2)
            self.assertEqual(summary["status_counts"][IntentStatus.OPEN_ORDER.value], 1)
            self.assertEqual(summary["status_counts"][IntentStatus.FILLED.value], 1)
            self.assertEqual(summary["status_counts"][IntentStatus.REJECTED_EXCHANGE.value], 2)
            self.assertIsNotNone(summary["last_error"])
            self.assertEqual(summary["last_error"]["okx_code"], "50123")
            self.assertNotIn(creds.api_secret, summary["last_error"]["okx_msg"])

            # DB error in get_status_summary signals summary_available=False clearly
            with patch.object(mgr.store, "get_status_summary", side_effect=RuntimeError(f"db down {creds.api_secret}")):
                err_sum = mgr.get_status_summary()
            self.assertFalse(err_sum["summary_available"])
            self.assertIsNone(err_sum["active_slot_count"])
            self.assertIsNone(err_sum["status_counts"])
            self.assertIn("[REDACTED]", err_sum["summary_error"])
            self.assertNotIn(creds.api_secret, err_sum["summary_error"])

            # DashboardServer.handle_snapshot() exposes execution_summary and Dashboard HTML renders it safely
            tracker = SignalOutcomeTracker(db_path=str(Path(self._tmp.name) / "tr.db"), config=engine.CONFIG)
            orch = IndicatorOrchestrator(outcome_tracker=tracker, execution_manager=mgr)
            srv = DashboardServer(orch, "127.0.0.1", 0)
            resp = await srv.handle_snapshot(MagicMock())
            snap_payload = json.loads(resp.text)
            self.assertIn("execution_summary", snap_payload)
            self.assertEqual(snap_payload["execution_summary"], summary)
            html_resp = await srv.handle_index(MagicMock())
            self.assertIn("executionSummaryBar", html_resp.text)
            self.assertIn("renderExecutionSummary", html_resp.text)
            self.assertIn("errEl.textContent =", html_resp.text)
            self.assertIn("Chặn đặt lệnh (Fail-Closed)", html_resp.text)
            self.assertNotIn("? 'Active'", html_resp.text)

            # Verify renderExecutionSummary labels in Node when available (never emit 'LIVE (Active)' / 'INVALID (Active)')
            import shutil
            import subprocess
            node_bin = shutil.which("node")
            if node_bin:
                start_idx = html_resp.text.index("function renderExecutionSummary(es) {")
                end_idx = html_resp.text.index("\n    function renderPerformance(data) {", start_idx)
                fn_src = html_resp.text[start_idx:end_idx]
                js_probe = fn_src + """
function testRender(es) {
  const els = {
    executionSummaryBar: { style: {} },
    execSumMode: { textContent: '' },
    execSumSlots: { textContent: '' },
    execSumCounts: { textContent: '' },
    execSumErr: { style: {}, textContent: '' }
  };
  global.document = { getElementById: (id) => els[id] || null };
  renderExecutionSummary(es);
  return { mode: els.execSumMode.textContent, slots: els.execSumSlots.textContent, err: els.execSumErr.textContent };
}
console.log(JSON.stringify({
  live: testRender({ mode: 'LIVE', enabled: true }),
  invalid: testRender({ mode: 'INVALID', enabled: true }),
  shadow: testRender({ mode: 'SHADOW', enabled: true, active_slot_count: 1, status_counts: {} }),
  testnet: testRender({ mode: 'TESTNET', enabled: true, startup_reconciled: true, active_slot_count: 0, status_counts: {} }),
  off: testRender({ mode: 'OFF', enabled: false })
}));
"""
                proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                rendered = json.loads(proc.stdout)
                self.assertIn("Chặn đặt lệnh", rendered["live"]["mode"])
                self.assertNotIn("Active", rendered["live"]["mode"])
                self.assertIn("Chặn đặt lệnh", rendered["invalid"]["mode"])
                self.assertNotIn("Active", rendered["invalid"]["mode"])
                self.assertIn("Shadow", rendered["shadow"]["mode"])
                self.assertIn("Reconciled", rendered["testnet"]["mode"])
                self.assertIn("Disabled", rendered["off"]["mode"])
            await mgr.close()

        asyncio.run(_run_scenario())

    def test_r2_51603_reconcile_logs_error_and_same_second_last_error_tiebreak(self) -> None:
        creds = _make_demo_credentials()
        exchange = FakeOKXDemoExchange(creds=creds, pos_mode="net_mode")
        cfg = _make_testnet_config(self.db_path, mode="TESTNET", equity_usdt="100.0")

        async def _run():
            okx_pub, _ = _make_offline_okx_client(clock=self.clock)
            priv = OKXPrivateClient(creds, simulated=True, requester=exchange, clock=self.clock)
            mgr = ExecutionManager(cfg, okx_client=okx_pub, private_client=priv, clock=self.clock)
            await mgr.reconcile_on_startup()

            # 1) Create BTC intent in ORDER_UNKNOWN at t=1700003700 via ambiguous place error
            orig_place = priv.place_order

            async def _ambig_place(*args, **kwargs):
                return OKXApiResponse(ok=False, code="51016", msg="Transport ambiguous", s_code="51016", s_msg="Transport ambiguous", data=[], transport_error=True)

            priv.place_order = _ambig_place
            res_btc = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="BTC",
                    timeframe="1h",
                    direction="BUY",
                    entry_type="now",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("44642.3"),
                )
            )
            priv.place_order = orig_place
            self.assertEqual(res_btc.status, IntentStatus.ORDER_UNKNOWN.value)

            # 2) In the SAME second, ETH gets REJECTED_PREFLIGHT (higher intent id than BTC!)
            res_eth = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="ETH",
                    timeframe="1h",
                    direction="BUY",
                    entry_type="now",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("2000"),
                )
            )
            self.assertEqual(res_eth.status, IntentStatus.REJECTED_PREFLIGHT.value)

            # 3) In the SAME second, OKX returns 51603 for BTC during reconciliation -> logs ERROR (secret redacted)
            async def _not_found_51603(*args, **kwargs):
                return OKXApiResponse(
                    ok=False,
                    code="51603",
                    msg=f"Order does not exist {creds.api_secret}",
                    s_code="51603",
                    s_msg=f"Order does not exist {creds.api_secret}",
                    data=[],
                )

            with patch.object(priv, "get_order", side_effect=_not_found_51603):
                with self.assertLogs("IndicatorEngine.Execution.Manager", level="ERROR") as logs_51603:
                    await mgr.reconcile_and_process_cancellations()

            btc_after = mgr.store.get_intent_by_signal_key(res_btc.signal_key)
            self.assertIsNotNone(btc_after)
            self.assertEqual(btc_after.status, IntentStatus.REJECTED_EXCHANGE.value)
            self.assertEqual(btc_after.reason_code, "ORDER_NOT_FOUND_ON_EXCHANGE")

            joined_51603 = "\n".join(logs_51603.output)
            self.assertIn(res_btc.signal_key, joined_51603)
            self.assertIn("51603", joined_51603)
            self.assertIn("[REDACTED]", joined_51603)
            self.assertNotIn(creds.api_secret, joined_51603)

            # last_error must reflect the newer BTC 51603 decision (NOT older ETH intent in the same second)
            summary = mgr.get_status_summary()
            self.assertIsNotNone(summary["last_error"])
            self.assertEqual(summary["last_error"]["signal_key"], res_btc.signal_key)
            self.assertEqual(summary["last_error"]["reason_code"], "ORDER_NOT_FOUND_ON_EXCHANGE")
            self.assertEqual(summary["last_error"]["okx_code"], "51603")
            self.assertNotIn(creds.api_secret, summary["last_error"]["okx_msg"])
            await mgr.close()

        asyncio.run(_run())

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

            # 5) SHADOW concurrent/slot rejection logs WARNING & summary excludes SHADOW_REJECTED from last_error
            res_shadow_1 = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="XAU",
                    timeframe="4h",
                    direction="BUY",
                    entry_type="now",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("3795.9"),
                )
            )
            self.assertEqual(res_shadow_1.status, IntentStatus.SHADOW_APPROVED.value)
            with self.assertLogs("IndicatorEngine.Execution.Manager", level="WARNING") as logs_sh_rej:
                res_shadow_dup = await mgr.on_signal_intent(
                    SignalIntentRequest(
                        asset="XAU",
                        timeframe="1h",
                        direction="BUY",
                        entry_type="now",
                        signal_candle_ts=1_700_007_200,
                        planned_entry=Decimal("3795.9"),
                    )
                )
            self.assertEqual(res_shadow_dup.status, IntentStatus.SHADOW_REJECTED.value)
            self.assertEqual(res_shadow_dup.reason_code, "REJECTED_CONCURRENT_SAME_ASSET")
            self.assertTrue(any("REJECTED_CONCURRENT_SAME_ASSET" in m for m in logs_sh_rej.output))

            sh_summary = mgr.get_status_summary()
            self.assertEqual(sh_summary["mode"], "SHADOW")
            self.assertTrue(sh_summary["summary_available"])
            self.assertEqual(sh_summary["status_counts"][IntentStatus.SHADOW_REJECTED.value], 4)
            self.assertIsNone(sh_summary["last_error"])
            await mgr.close()

        asyncio.run(_run())

        # 6) End-to-end engine Pass 3b + both flush paths -> ExecutionManager TESTNET -> FakeOKXDemoExchange
        async def _run_e2e_engine_testnet():
            creds = _make_demo_credentials()
            exchange = FakeOKXDemoExchange(creds=creds, pos_mode="net_mode")
            e2e_db = str(Path(self._tmp.name) / "e2e_pass3b.db")
            cfg_t = _make_testnet_config(e2e_db, mode="TESTNET", equity_usdt="1000.0", stale_sec=900)
            okx_pub, _ = _make_offline_okx_client(clock=self.clock)
            priv = OKXPrivateClient(creds, simulated=True, requester=exchange, clock=self.clock)
            mgr_e2e = ExecutionManager(cfg_t, okx_client=okx_pub, private_client=priv, clock=self.clock)
            await mgr_e2e.reconcile_on_startup()

            tr = SignalOutcomeTracker(db_path=e2e_db, config=engine.CONFIG)
            orch = IndicatorOrchestrator(outcome_tracker=tr, execution_manager=mgr_e2e)
            ts_0 = 1_700_003_600
            for a, tf in (("BTC", "4h"), ("WTI", "1h"), ("ETH", "1h"), ("XAU", "1h")):
                orch._startup_history_cutoff_ts[(a, tf)] = ts_0 - 3600
                orch._bufs.setdefault(a, {})[tf] = CircularBuffer(10, a, tf)

            # A) Direct Pass 3b: BTC 4h wait_pullback with ~3.04% EMA20 & close within 1.5% -> limit order submitted!
            adv_btc_pb = TradeAdvice(
                action="SELL",
                confidence="Cao",
                confidence_score=4,
                entry_type="wait_pullback",
                entry_price=46000.0,
                take_profit_1=45540.0,
            )
            c_btc = Candle(ts=ts_0, open=44600.0, high=44800.0, low=44550.0, close=44700.0)
            orch._bufs["BTC"]["4h"].push(c_btc)
            with orch._capture_execution_batch() as batch_a:
                ok_p3b = orch._execute_pass3b_entry("BTC", "4h", c_btc, adv_btc_pb, ts_step=ts_0)
            self.assertTrue(ok_p3b)
            await orch._enqueue_and_flush_execution_batch(batch_a)

            # Verify HTTP POST /api/v5/trade/order sent ordType=limit & px="46000" (no scientific notation)
            btc_orders = [
                r["body"]
                for r in exchange.requests
                if r["method"] == "POST" and r["path"] == "/api/v5/trade/order" and isinstance(r["body"], dict) and r["body"].get("instId") == "BTC-USDT-SWAP"
            ]
            self.assertEqual(len(btc_orders), 1)
            self.assertEqual(btc_orders[0]["ordType"], "limit")
            self.assertEqual(btc_orders[0]["px"], "46000")

            # B) Flush Path 1 (_flush_pending_advice_inserts_for_asset): distinct entry_price=83.30 vs candle.close=83.40 -> 90 contracts ("90") & basis_ref_price="83.4"
            adv_wti_now = TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=83.30,
                take_profit_1=84.13,
            )
            c_wti = Candle(ts=ts_0, open=83.0, high=83.6, low=82.9, close=83.40)
            orch._bufs["WTI"]["1h"].push(c_wti)
            orch._pending_advice_inserts[("WTI", "1h")] = (ts_0, adv_wti_now)
            with orch._capture_execution_batch() as batch_b:
                orch._flush_pending_advice_inserts_for_asset("WTI", {"1h", "4h"}, set(), set(), dispatch_live=True)
            await orch._enqueue_and_flush_execution_batch(batch_b)
            wti_orders = [
                r["body"]
                for r in exchange.requests
                if r["method"] == "POST" and r["path"] == "/api/v5/trade/order" and isinstance(r["body"], dict) and r["body"].get("instId") == "CL-USDT-SWAP"
            ]
            wti_entries = [b for b in wti_orders if not b.get("reduceOnly")]
            self.assertEqual(len(wti_entries), 1)
            self.assertEqual(wti_entries[0]["sz"], "90")
            self.assertEqual(len(wti_orders), 4)  # 1 ENTRY + 3 TP reduceOnly legs
            for b in wti_orders:
                self.assertFalse(_has_sci_notation(b))
            import sqlite3 as _sq3
            conn_wti = _sq3.connect(e2e_db)
            try:
                wti_det_row = conn_wti.execute(
                    "SELECT details_json FROM execution_decisions WHERE signal_key = ? AND event_type = 'INTENT_APPROVED' ORDER BY id DESC LIMIT 1;",
                    ("WTI:1h:1700003600:BUY",),
                ).fetchone()
            finally:
                conn_wti.close()
            self.assertIsNotNone(wti_det_row)
            self.assertEqual(json.loads(wti_det_row[0])["basis_ref_price"], "83.4")

            # C) Flush Path 2 (_flush_one_deferred_capital_ts):
            # - ETH now with planned_entry=1413.66 matching okx_mid, but candle.close=1520 (>7% basis) -> REJECTED_BASIS_EXCEEDED
            # - XAU wait_pullback with candle.close=0 -> REJECTED_INVALID_SPEC via _schedule_execution_intent
            adv_eth_now = TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=1413.66,
                take_profit_1=1427.8,
            )
            c_eth = Candle(ts=ts_0, open=1413.0, high=1525.0, low=1410.0, close=1520.0)
            orch._bufs["ETH"]["1h"].push(c_eth)
            orch._deferred_capital_entries_by_ts[ts_0] = [
                ("ETH", "1h", c_eth, adv_eth_now),
            ]
            adv_xau_zero = TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="wait_pullback",
                entry_price=3795.9,
                take_profit_1=3833.8,
            )
            with orch._capture_execution_batch() as batch_c:
                ok_def = orch._flush_one_deferred_capital_ts(ts_0)
                self.assertTrue(ok_def)
                orch._schedule_execution_intent("XAU", "1h", adv_xau_zero, None, ts_0, candle_close=0.0)
            await orch._enqueue_and_flush_execution_batch(batch_c)

            eth_intent = mgr_e2e.store.get_intent_by_signal_key("ETH:1h:1700003600:BUY")
            self.assertIsNotNone(eth_intent)
            self.assertEqual(eth_intent.status, IntentStatus.REJECTED_PREFLIGHT.value)
            self.assertEqual(eth_intent.reason_code, "REJECTED_BASIS_EXCEEDED")

            xau_intent = mgr_e2e.store.get_intent_by_signal_key("XAU:1h:1700003600:BUY")
            self.assertIsNotNone(xau_intent)
            self.assertEqual(xau_intent.status, IntentStatus.REJECTED_PREFLIGHT.value)
            self.assertEqual(xau_intent.reason_code, "REJECTED_INVALID_SPEC")
            await mgr_e2e.close()

        asyncio.run(_run_e2e_engine_testnet())

    def test_r3_zero_max_pullback_pct_from_cfg_and_env(self) -> None:
        cfg_zero = ExecutionConfig.from_config_and_env(
            {"EXECUTION_MODE": "SHADOW", "EXECUTION_DB_PATH": self.db_path, "execution_max_pullback_pct": "0", "EXECUTION_STALE_SEC": 900},
            env={},
        )
        env_zero = ExecutionConfig.from_config_and_env(
            {"EXECUTION_MODE": "SHADOW", "EXECUTION_DB_PATH": self.db_path, "EXECUTION_STALE_SEC": 900},
            env={"EXECUTION_MAX_PULLBACK_PCT": "0"},
        )
        self.assertEqual(cfg_zero.max_pullback_pct, Decimal("0"))
        self.assertEqual(env_zero.max_pullback_pct, Decimal("0"))

        async def _run_zero():
            okx_pub, _ = _make_offline_okx_client(clock=self.clock)
            mgr = ExecutionManager(env_zero, okx_client=okx_pub, clock=self.clock)
            # ETH okx_mid is 1413.65; 0% offset passes, 3% offset rejected
            ok_exact = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="ETH",
                    timeframe="1h",
                    direction="BUY",
                    entry_type="wait_pullback",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("1413.65"),
                    reference_price=Decimal("1413.65"),
                )
            )
            self.assertEqual(ok_exact.status, IntentStatus.SHADOW_PENDING.value)

            rej_3pct = await mgr.on_signal_intent(
                SignalIntentRequest(
                    asset="BTC",
                    timeframe="1h",
                    direction="SELL",
                    entry_type="wait_pullback",
                    signal_candle_ts=1_700_003_600,
                    planned_entry=Decimal("46000"),
                    reference_price=Decimal("44642.3"),
                )
            )
            self.assertEqual(rej_3pct.status, IntentStatus.SHADOW_REJECTED.value)
            self.assertEqual(rej_3pct.reason_code, "REJECTED_PULLBACK_OUT_OF_RANGE")
            await mgr.close()

        asyncio.run(_run_zero())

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

            # Verify DCA_REJECTED_INSUFFICIENT_FUNDS logs plain decimals (no scientific notation)
            exchange.usdt_avail = "1.0"
            res_dca = mgr.on_closed_candle("XAU", "1h", 1_700_007_200, candle_ohlc=(3795.0, 3800.0, 3000.0, 3100.0))
            self.assertTrue(len(res_dca) >= 1)
            await mgr.reconcile_and_process_cancellations()
            import sqlite3
            conn_d = sqlite3.connect(self.db_path)
            try:
                ev_rows = conn_d.execute(
                    "SELECT details_json FROM execution_decisions WHERE signal_key = ? AND event_type = 'DCA_REJECTED_INSUFFICIENT_FUNDS';",
                    (placed.signal_key,),
                ).fetchall()
            finally:
                conn_d.close()
            self.assertEqual(len(ev_rows), 1)
            self.assertEqual(json.loads(ev_rows[0][0])["avail_usdt"], "1")
            self.assertFalse(_has_sci_notation(ev_rows[0][0]))
            await mgr.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
