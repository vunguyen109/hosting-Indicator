"""Offline deterministic tests for Phase 4 Execution Gateway (`EXECUTION_MODE=LIVE` & OKXPublicClient fix)."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping
from unittest.mock import patch

import engine
from execution import (
    ExecutionConfig,
    ExecutionManager,
    ExecutionMode,
    IntentStatus,
    OKXApiResponse,
    OKXCredentials,
    OKXPrivateClient,
    OKXPublicClient,
    SignalIntentRequest,
    TickerSnapshot,
    extract_usdt_balance_snapshot,
)
from execution.okx_specs import OKX_INSTRUMENTS_URL
from test_execution_phase1 import FakeClock, LIVE_OKX_SPECS, _make_offline_okx_client
from test_execution_phase2 import FakeOKXDemoExchange


def _make_live_creds() -> OKXCredentials:
    creds = OKXCredentials.from_env(
        ExecutionMode.LIVE,
        env={
            "OKX_LIVE_API_KEY": "live-key-id",
            "OKX_LIVE_API_SECRET": "live-secret-very-private",
            "OKX_LIVE_API_PASSPHRASE": "live-pass-very-private",
        },
        live_armed=True,
    )
    assert creds is not None
    return creds


def _make_live_config(
    db_path: str,
    live_armed: bool = True,
    equity_usdt: str = "100.0",
    min_equity_usdt: str = "50.0",
    max_active_positions: str = "3",
    max_dca: str = "2",
    kill_switch: bool = False,
) -> ExecutionConfig:
    env = {
        "EXECUTION_MODE": "LIVE",
        "EXECUTION_LIVE_ARMED": "true" if live_armed else "false",
        "EXECUTION_DB_PATH": db_path,
        "EXECUTION_EQUITY_USDT": equity_usdt,
        "EXECUTION_MIN_EQUITY_USDT": min_equity_usdt,
        "EXECUTION_MAX_ACTIVE_POSITIONS": max_active_positions,
        "EXECUTION_MAX_DCA_PER_POSITION": max_dca,
        "EXECUTION_MAX_BASIS_PCT": "0.02",
        "EXECUTION_STALE_SEC": "900",
        "EXECUTION_RECONCILE_SEC": "30",
        "EXECUTION_KILL_SWITCH": "true" if kill_switch else "false",
    }
    return ExecutionConfig.from_config_and_env(
        {
            "X5DCA_LEVERAGE": 5,
            "X5DCA_INITIAL_MARGIN_PCT": 0.15,
            "X5DCA_MAX_ACTIVE_POSITIONS": 5,
            "X5DCA_DCA_MARGIN_LOSS_TRIGGER": 0.80,
            "X5DCA_DCA_NOTIONAL_PCT": 0.25,
            "TRACK_PENDING_EXPIRY_CANDLES": {"1h": 5, "4h": 5},
        },
        env=env,
    )


class FakeOKXLiveExchange(FakeOKXDemoExchange):
    """Stateful OKX V5 Live REST simulator asserting absence of `x-simulated-trading` header."""

    def __init__(self, creds: OKXCredentials, pos_mode: str = "net_mode", acct_lv: str = "2") -> None:
        super().__init__(creds=creds, pos_mode=pos_mode)
        self.acct_lv: str | None = acct_lv
        self.usdt_avail = "100.0"
        self.usdt_eq = "100.0"
        self.seen_sim_headers: list[str | None] = []

    async def handle_request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body_str: str,
    ) -> tuple[int, Any]:
        # Capture header check before delegating (strip simulated check mismatch)
        self.seen_sim_headers.append(headers.get("x-simulated-trading"))
        if headers.get("x-simulated-trading") is not None:
            return 400, {"code": "50119", "msg": "unexpected simulated header on LIVE", "data": []}

        # Override account/config and account/balance to test acctLv and independent equity vs availBal
        if method.upper() == "GET" and "/api/v5/account/config" in url:
            self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body_str})
            fault = self._pop_fault("GET:/api/v5/account/config")
            if isinstance(fault, BaseException):
                raise fault
            if isinstance(fault, tuple):
                return fault
            if callable(fault):
                res = fault(method, "/api/v5/account/config", {}, {})
                if res is not None:
                    return res
            row: dict[str, Any] = {"posMode": self.pos_mode}
            if self.acct_lv is not None:
                row["acctLv"] = self.acct_lv
            return 200, {"code": "0", "msg": "", "data": [row]}

        if method.upper() == "GET" and "/api/v5/account/balance" in url:
            self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body_str})
            fault = self._pop_fault("GET:/api/v5/account/balance")
            if isinstance(fault, BaseException):
                raise fault
            if isinstance(fault, tuple):
                return fault
            if callable(fault):
                res = fault(method, "/api/v5/account/balance", {}, {})
                if res is not None:
                    return res
            return 200, {
                "code": "0",
                "msg": "",
                "data": [
                    {
                        "totalEq": self.usdt_eq,
                        "details": [
                            {
                                "ccy": "USDT",
                                "availBal": self.usdt_avail,
                                "eq": self.usdt_eq,
                            }
                        ],
                    }
                ],
            }

        # Reuse parent logic for order/algo/position endpoints with a temporary simulated header bypass
        patched_headers = dict(headers)
        patched_headers["x-simulated-trading"] = "1"
        return await super().__call__(method, url, patched_headers, body_str)


class _FakeAiohttpResp:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self.status = status
        self._payload = payload

    async def json(self, content_type: Any = None) -> dict[str, Any]:
        return self._payload

    async def __aenter__(self) -> _FakeAiohttpResp:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class _FakeAiohttpSession:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.closed = False
        self.calls: list[dict[str, Any]] = []
        self._payload = payload

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: Any = None) -> _FakeAiohttpResp:
        self.calls.append({"url": url, "params": params, "headers": headers})
        return _FakeAiohttpResp(self._payload)


class Phase4LiveExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "live_exec.db")
        self.clock = FakeClock(1_700_003_600.0)
        self.creds = _make_live_creds()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_live_manager(
        self,
        *,
        live_armed: bool = True,
        min_equity_usdt: str = "50.0",
        max_active_positions: str = "3",
        max_dca: str = "2",
        acct_lv: str = "2",
        pos_mode: str = "net_mode",
        kill_switch: bool = False,
        db_path: str | None = None,
    ) -> tuple[ExecutionManager, FakeOKXLiveExchange]:
        cfg = _make_live_config(
            db_path or self.db_path,
            live_armed=live_armed,
            min_equity_usdt=min_equity_usdt,
            max_active_positions=max_active_positions,
            max_dca=max_dca,
            kill_switch=kill_switch,
        )
        exchange = FakeOKXLiveExchange(self.creds, pos_mode=pos_mode, acct_lv=acct_lv)
        pub_client, _ = _make_offline_okx_client(self.clock)
        priv_client = (
            OKXPrivateClient(
                self.creds,
                simulated=False,
                allow_live=True,
                requester=exchange.handle_request,
                clock=self.clock,
            )
            if live_armed
            else None
        )
        mgr = ExecutionManager(
            cfg,
            okx_client=pub_client,
            private_client=priv_client,
            clock=self.clock,
        )
        return mgr, exchange

    def test_r1_public_client_simulated_headers_and_ct_mult(self) -> None:
        async def _run() -> None:
            demo_pub = OKXPublicClient(simulated=True)
            live_pub = OKXPublicClient(simulated=False)
            self.assertTrue(demo_pub.is_simulated)
            self.assertEqual(demo_pub.request_headers, {"x-simulated-trading": "1"})
            self.assertFalse(live_pub.is_simulated)
            self.assertEqual(live_pub.request_headers, {})

            # Verify actual session.get receives header strictly for simulated=True
            payload = {"code": "0", "data": [LIVE_OKX_SPECS["BRENT"]]}
            demo_sess = _FakeAiohttpSession(payload)
            live_sess = _FakeAiohttpSession(payload)
            demo_pub.attach_session(demo_sess)  # type: ignore[arg-type]
            live_pub.attach_session(live_sess)  # type: ignore[arg-type]

            await demo_pub._get_json(OKX_INSTRUMENTS_URL)
            await live_pub._get_json(OKX_INSTRUMENTS_URL)
            self.assertEqual(demo_sess.calls[0]["headers"], {"x-simulated-trading": "1"})
            self.assertIsNone(live_sess.calls[0]["headers"])

            # Verify parse_instrument multiplies ctVal * ctMult and rejects invalid ctMult
            raw_mult = dict(LIVE_OKX_SPECS["BRENT"], ctVal="0.01", ctMult="10")
            parsed = OKXPublicClient.parse_instrument(raw_mult)
            assert parsed is not None
            self.assertEqual(parsed.ct_val, Decimal("0.10"))

            raw_default = dict(LIVE_OKX_SPECS["BRENT"], ctVal="0.01")
            raw_default.pop("ctMult", None)
            parsed_def = OKXPublicClient.parse_instrument(raw_default)
            assert parsed_def is not None
            self.assertEqual(parsed_def.ct_val, Decimal("0.01"))

            for bad_mult in ("0", "-1", "abc"):
                raw_bad = dict(LIVE_OKX_SPECS["BRENT"], ctMult=bad_mult)
                self.assertIsNone(OKXPublicClient.parse_instrument(raw_bad))

            # Verify ExecutionManager passes simulated flag to auto-created OKXPublicClient
            t_cfg = ExecutionConfig.from_config_and_env({"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": str(Path(self._tmp.name) / "t.db")}, env={})
            l_cfg = _make_live_config(str(Path(self._tmp.name) / "l.db"))
            s_cfg = ExecutionConfig.from_config_and_env({"EXECUTION_MODE": "SHADOW", "EXECUTION_DB_PATH": str(Path(self._tmp.name) / "s.db")}, env={})
            t_mgr = ExecutionManager(t_cfg, clock=self.clock, env={})
            l_mgr = ExecutionManager(l_cfg, clock=self.clock, env={})
            s_mgr = ExecutionManager(s_cfg, clock=self.clock, env={})
            assert t_mgr.okx_client is not None and l_mgr.okx_client is not None and s_mgr.okx_client is not None
            self.assertTrue(t_mgr.okx_client.is_simulated)
            self.assertFalse(l_mgr.okx_client.is_simulated)
            self.assertFalse(s_mgr.okx_client.is_simulated)
            await t_mgr.close()
            await l_mgr.close()
            await s_mgr.close()

        asyncio.run(_run())

    def test_r2_credentials_isolation_arming_gate_and_balance_helper(self) -> None:
        async def _run() -> None:
            mixed_env = {
                "OKX_API_KEY": "legacy-key",
                "OKX_API_SECRET": "legacy-secret",
                "OKX_API_PASSPHRASE": "legacy-pass",
                "OKX_DEMO_API_KEY": "demo-key",
                "OKX_DEMO_API_SECRET": "demo-secret",
                "OKX_DEMO_API_PASSPHRASE": "demo-pass",
                "OKX_LIVE_API_KEY": "live-key-only",
                "OKX_LIVE_API_SECRET": "live-secret-only",
                "OKX_LIVE_API_PASSPHRASE": "live-pass-only",
            }
            # LIVE unarmed MUST return None even when OKX_LIVE_* exist
            self.assertIsNone(OKXCredentials.from_env(ExecutionMode.LIVE, env=mixed_env, live_armed=False))
            # LIVE armed MUST ignore OKX_DEMO_* and OKX_API_*
            live_c = OKXCredentials.from_env(ExecutionMode.LIVE, env=mixed_env, live_armed=True)
            assert live_c is not None
            self.assertEqual(live_c.api_key, "live-key-only")
            self.assertIsNone(
                OKXCredentials.from_env(
                    ExecutionMode.LIVE,
                    env={k: v for k, v in mixed_env.items() if not k.startswith("OKX_LIVE_")},
                    live_armed=True,
                )
            )

            # OKXPrivateClient fails closed without allow_live=True
            with self.assertRaises(RuntimeError):
                OKXPrivateClient(self.creds, simulated=False)
            with self.assertRaises(RuntimeError):
                OKXPrivateClient(self.creds, simulated=False, allow_live=False)

            # Cross-mode client attachment rejected
            pub_client, _ = _make_offline_okx_client(self.clock)
            sim_priv = OKXPrivateClient(self.creds, simulated=True, clock=self.clock)
            live_priv = OKXPrivateClient(self.creds, simulated=False, allow_live=True, clock=self.clock)
            with self.assertRaises(ValueError):
                ExecutionManager(_make_live_config(self.db_path), okx_client=pub_client, private_client=sim_priv, clock=self.clock)
            with self.assertRaises(ValueError):
                ExecutionManager(
                    ExecutionConfig.from_config_and_env({"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": self.db_path}, env={}),
                    okx_client=pub_client,
                    private_client=live_priv,
                    clock=self.clock,
                )

            # Unarmed LIVE ExecutionManager stays fail-closed
            unarmed_mgr, _ = self._build_live_manager(live_armed=False, db_path=str(Path(self._tmp.name) / "unarmed.db"))
            self.assertFalse(unarmed_mgr.is_live)
            self.assertFalse(unarmed_mgr.is_exchange_mode)
            self.assertIsNone(unarmed_mgr.private_client)
            rej = await unarmed_mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            assert rej is not None
            self.assertEqual(rej.status, IntentStatus.SHADOW_REJECTED.value)
            self.assertEqual(rej.reason_code, "REJECTED_MODE_NOT_ENABLED")

            # SSOT balance snapshot extractor
            ok_resp = OKXApiResponse(
                ok=True, code="0", msg="", s_code="", s_msg="",
                data=[{"totalEq": "98.5", "details": [{"ccy": "USDT", "availBal": "60.25", "eq": "97.10"}]}],
            )
            self.assertEqual(extract_usdt_balance_snapshot(ok_resp), (Decimal("60.25"), Decimal("97.10")))
            fb_resp = OKXApiResponse(
                ok=True, code="0", msg="", s_code="", s_msg="",
                data=[{"totalEq": "88.0", "details": [{"ccy": "USDT", "availBal": "40.0"}]}],
            )
            self.assertEqual(extract_usdt_balance_snapshot(fb_resp), (Decimal("40.0"), Decimal("88.0")))
            bad_resp = OKXApiResponse(
                ok=True, code="0", msg="", s_code="", s_msg="",
                data=[{"totalEq": "", "details": [{"ccy": "USDT", "availBal": "40.0"}]}],
            )
            self.assertIsNone(extract_usdt_balance_snapshot(bad_resp))
            await unarmed_mgr.close()

        asyncio.run(_run())

    def test_r3_startup_guards_min_equity_and_acct_lv(self) -> None:
        async def _run() -> None:
            # 1) min_equity_usdt <= 0 fails startup and rejects new intents
            m0, ex0 = self._build_live_manager(min_equity_usdt="0", db_path=str(Path(self._tmp.name) / "m0.db"))
            self.assertFalse(await m0.reconcile_on_startup())
            rej0 = await m0.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            assert rej0 is not None
            self.assertEqual(rej0.reason_code, "REJECTED_LIVE_CONFIG_INVALID")
            self.assertEqual(ex0.requests, [])

            # 2) acctLv == "1" (Simple Spot) blocked
            m1, _ = self._build_live_manager(acct_lv="1", db_path=str(Path(self._tmp.name) / "m1.db"))
            self.assertFalse(await m1.reconcile_on_startup())

            # 3) missing acctLv blocked in LIVE
            m_none, _ = self._build_live_manager(acct_lv="2", db_path=str(Path(self._tmp.name) / "mn.db"))
            # Force None acctLv on exchange
            m_none_ex = FakeOKXLiveExchange(self.creds, pos_mode="net_mode", acct_lv="2")
            m_none_ex.acct_lv = None
            m_none.private_client = OKXPrivateClient(
                self.creds, simulated=False, allow_live=True, requester=m_none_ex.handle_request, clock=self.clock
            )
            self.assertFalse(await m_none.reconcile_on_startup())

            # 4) acctLv == "2" succeeds and sends NO x-simulated-trading header
            m2, ex2 = self._build_live_manager(acct_lv="2", db_path=str(Path(self._tmp.name) / "m2.db"))
            self.assertTrue(await m2.reconcile_on_startup())
            self.assertTrue(all(h is None for h in ex2.seen_sim_headers))
            summary = m2.get_status_summary()
            self.assertTrue(summary["live_armed"])
            self.assertEqual(summary["acct_lv"], "2")
            self.assertEqual(summary["min_equity_usdt"], "50")
            self.assertEqual(summary["last_equity_usdt"], "100")
            self.assertFalse(summary["equity_floor_breached"])

            for m in (m0, m1, m_none, m2):
                await m.close()

        asyncio.run(_run())

    def test_r3_pre_entry_guards_and_max_3_slots(self) -> None:
        async def _run() -> None:
            mgr, ex = self._build_live_manager(min_equity_usdt="50", max_active_positions="3")
            self.assertTrue(await mgr.reconcile_on_startup())

            # 1) Equity below floor -> REJECTED_EQUITY_FLOOR (no set_leverage / place_order)
            ex.usdt_eq = "49.5"
            ex.usdt_avail = "49.5"
            r_floor = await mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            assert r_floor is not None
            self.assertEqual(r_floor.status, IntentStatus.REJECTED_PREFLIGHT.value)
            self.assertEqual(r_floor.reason_code, "REJECTED_EQUITY_FLOOR")
            self.assertTrue(mgr.get_status_summary()["equity_floor_breached"])
            self.assertEqual(ex.leverage_settings, {})
            self.assertEqual(ex.orders, {})

            # 2) Equity ok, availBal insufficient for entry margin * 1.05 -> REJECTED_INSUFFICIENT_BALANCE
            ex.usdt_eq = "100.0"
            ex.usdt_avail = "10.0"
            r_bal = await mgr.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            assert r_bal is not None
            self.assertEqual(r_bal.reason_code, "REJECTED_INSUFFICIENT_BALANCE")
            self.assertEqual(ex.orders, {})

            # 3) Balance API error -> REJECTED_BALANCE_UNAVAILABLE
            ex.queue_fault("GET:/api/v5/account/balance", asyncio.TimeoutError("bal down"))
            r_err = await mgr.on_signal_intent(
                SignalIntentRequest("XAU", "1h", "BUY", "now", 1_700_003_600, Decimal("3795.9"))
            )
            assert r_err is not None
            self.assertEqual(r_err.reason_code, "REJECTED_BALANCE_UNAVAILABLE")

            # 4) Sufficient balance -> 3 entries placed (fresh signal keys), 4th blocked by EXECUTION_MAX_ACTIVE_POSITIONS=3
            ex.usdt_eq = "100.0"
            ex.usdt_avail = "100.0"
            for asset, px in (("BTC", "44642.3"), ("ETH", "1413.70"), ("XAU", "3795.9")):
                ok_int = await mgr.on_signal_intent(
                    SignalIntentRequest(asset, "1h", "BUY", "now", 1_700_003_601, Decimal(px))
                )
                assert ok_int is not None
                self.assertEqual(ok_int.status, IntentStatus.FILLED.value)
            r_slot = await mgr.on_signal_intent(
                SignalIntentRequest("XAG", "1h", "BUY", "now", 1_700_003_601, Decimal("46.32"))
            )
            assert r_slot is not None
            self.assertEqual(r_slot.status, IntentStatus.REJECTED_PREFLIGHT.value)
            self.assertEqual(r_slot.reason_code, "REJECTED_MAX_SLOTS")
            self.assertTrue(all(h is None for h in ex.seen_sim_headers))
            await mgr.close()

        asyncio.run(_run())

    def test_r3_dca_blocked_at_equity_floor_while_tp1_be_sl_preserved(self) -> None:
        async def _run() -> None:
            mgr, ex = self._build_live_manager(min_equity_usdt="50", max_active_positions="3")
            self.assertTrue(await mgr.reconcile_on_startup())

            btc = await mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            assert btc is not None and btc.status == IntentStatus.FILLED.value
            assert mgr.store is not None

            # Drop equity below floor (45 < 50) while leaving enough availBal so only equity floor triggers
            ex.usdt_eq = "45.0"
            ex.usdt_avail = "40.0"

            # Feed a closed candle dropping -18% (beyond -16% DCA1 trigger at 5x/-80%)
            drop_ts = 1_700_007_200
            mgr.on_closed_candle(
                "BTC",
                "1h",
                drop_ts,
                latest_advice_validity_status="fresh",
                candle_ohlc=(44642.0, 44650.0, 36000.0, 37000.0),
            )
            await mgr.reconcile_and_process_cancellations()

            # DCA_1 MUST NOT be placed, event DCA_REJECTED_EQUITY_FLOOR MUST be recorded
            self.assertIsNone(mgr.store.get_order_by_role(btc.signal_key, "DCA_1"))
            self.assertTrue(mgr.get_status_summary()["equity_floor_breached"])
            decisions = mgr.store.list_decisions(btc.signal_key)
            self.assertTrue(any(d.event_type == "DCA_REJECTED_EQUITY_FLOOR" for d in decisions))

            # Protective TP1 fill MUST STILL lock DCA and place BE_SL while equity < 50
            tp1 = mgr.store.get_order_by_role(btc.signal_key, "TP1_G0")
            assert tp1 is not None
            ex.simulate_order_fill(tp1.cl_ord_id, fill_sz=tp1.sz, fill_px=tp1.px)
            with patch.object(
                mgr.okx_client,
                "get_ticker",
                return_value=TickerSnapshot("BTC-USDT-SWAP", Decimal("45090.0"), Decimal("45092.0"), Decimal("45091.0"), self.clock.now),
            ):
                await mgr.reconcile_and_process_cancellations()

            btc_after = mgr.store.get_intent_by_signal_key(btc.signal_key)
            assert btc_after is not None and btc_after.position_state is not None
            self.assertTrue(btc_after.position_state.get("dca_locked"))
            be_sl = mgr.store.get_order_by_role(btc.signal_key, "BE_SL")
            assert be_sl is not None and be_sl.exchange_state == "live"
            await mgr.close()

        asyncio.run(_run())

    def test_r3_dashboard_render_execution_summary_live_states(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not available")

        async def _run() -> None:
            mgr, ex = self._build_live_manager(min_equity_usdt="50")
            self.assertTrue(await mgr.reconcile_on_startup())
            orch = type("_StubOrch", (), {"execution_manager": mgr})()
            srv = engine.DashboardServer(orch, "127.0.0.1", 0)
            html_resp = await srv.handle_index(None)
            assert html_resp.text is not None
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
  return { mode: els.execSumMode.textContent, slots: els.execSumSlots.textContent };
}
console.log(JSON.stringify({
  unarmed: testRender({ mode: 'LIVE', enabled: true, live_armed: false, startup_reconciled: false }),
  armed_pending: testRender({ mode: 'LIVE', enabled: true, live_armed: true, startup_reconciled: false }),
  armed_ok: testRender({ mode: 'LIVE', enabled: true, live_armed: true, startup_reconciled: true }),
  floor_tripped: testRender({ mode: 'LIVE', enabled: true, live_armed: true, startup_reconciled: true, equity_floor_breached: true }),
}));
"""
            proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            out = json.loads(proc.stdout)
            self.assertIn("Chặn đặt lệnh (Fail-Closed)", out["unarmed"]["mode"])
            self.assertIn("Armed · Chưa Reconcile", out["armed_pending"]["mode"])
            self.assertIn("Armed · Reconciled", out["armed_ok"]["mode"])
            self.assertIn("EQUITY FLOOR TRIPPED", out["floor_tripped"]["mode"])
            await mgr.close()

        asyncio.run(_run())

    def test_r4_orchestrator_uses_is_exchange_mode_for_live_reconcile(self) -> None:
        async def _run() -> None:
            mgr, ex = self._build_live_manager(min_equity_usdt="50")
            orch = object.__new__(engine.Orchestrator)
            orch.execution_manager = mgr
            await orch._reconcile_execution_if_exchange()
            self.assertTrue(mgr._startup_reconciled)
            self.assertTrue(all(h is None for h in ex.seen_sim_headers))
            await mgr.close()

        asyncio.run(_run())

    def test_phase41_dynamic_equity_sizing_live_testnet_and_shadow(self) -> None:
        async def _run() -> None:
            # 1) LIVE default dynamic_equity=True: balance grows 100 -> 150 -> 200, then drops to 70
            mgr, ex = self._build_live_manager(min_equity_usdt="50", max_active_positions="5")
            self.assertTrue(mgr.config.dynamic_equity)
            self.assertTrue(mgr.get_status_summary()["dynamic_equity"])
            self.assertTrue(await mgr.reconcile_on_startup())

            def _count_bal_reqs() -> int:
                return sum(1 for r in ex.requests if "/api/v5/account/balance" in str(r.get("url", r.get("path", ""))))

            # Equity = 100 -> BTC margin=15, notional=75 -> sz=0.16 (1 balance call)
            ex.usdt_eq = "100.0"
            ex.usdt_avail = "100.0"
            b0 = _count_bal_reqs()
            i100 = await mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            self.assertEqual(_count_bal_reqs() - b0, 1)
            assert i100 is not None and i100.status == IntentStatus.FILLED.value
            self.assertEqual(i100.order_plan["entry_contracts"], "0.16")

            # Equity = 200 -> BTC margin=30, notional=150 -> sz=0.33 (2x growth, 1 balance call)
            ex.usdt_eq = "200.0"
            ex.usdt_avail = "200.0"
            b1 = _count_bal_reqs()
            i200 = await mgr.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            self.assertEqual(_count_bal_reqs() - b1, 1)
            assert i200 is not None and i200.status == IntentStatus.FILLED.value
            # ETH at 1413.70, ctVal=0.1 -> notional=150 -> 1.06 contracts (vs 0.53 at equity=100)
            self.assertEqual(i200.order_plan["entry_contracts"], "1.06")
            i200_stored = mgr.store.get_intent_by_signal_key(i200.signal_key)
            assert i200_stored is not None and i200_stored.position_state is not None
            self.assertGreater(Decimal(i200_stored.position_state["initial_entry_notional"]), Decimal("140"))

            # Equity = 70 -> XAU margin=10.5, notional=52.5 -> sz=13 (vs 19 at equity=100)
            ex.usdt_eq = "70.0"
            ex.usdt_avail = "70.0"
            i70 = await mgr.on_signal_intent(
                SignalIntentRequest("XAU", "1h", "BUY", "now", 1_700_003_600, Decimal("3795.9"))
            )
            assert i70 is not None and i70.status == IntentStatus.FILLED.value
            self.assertEqual(i70.order_plan["entry_contracts"], "13")

            # Equity = 200 but avail = 20 < required dynamic margin (~31.5) -> REJECTED_INSUFFICIENT_BALANCE
            ex.usdt_eq = "200.0"
            ex.usdt_avail = "20.0"
            pre_orders = len(ex.orders)
            i_ins = await mgr.on_signal_intent(
                SignalIntentRequest("XAG", "1h", "BUY", "now", 1_700_003_600, Decimal("46.32"))
            )
            assert i_ins is not None
            self.assertEqual(i_ins.reason_code, "REJECTED_INSUFFICIENT_BALANCE")
            self.assertEqual(len(ex.orders), pre_orders)
            decisions = mgr.store.list_decisions(i200.signal_key)
            self.assertTrue(any((d.details or {}).get("equity_source") == "exchange_live" for d in decisions))
            await mgr.close()

            # 2) TESTNET default dynamic_equity=True uses live Demo equity (400 -> ETH sz=2.12)
            demo_creds = OKXCredentials.from_env(
                ExecutionMode.TESTNET,
                env={
                    "OKX_DEMO_API_KEY": "demo-k",
                    "OKX_DEMO_API_SECRET": "demo-s",
                    "OKX_DEMO_API_PASSPHRASE": "demo-p",
                },
            )
            assert demo_creds is not None
            t_ex = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
            t_ex.usdt_avail = "400.0"
            t_pub, _ = _make_offline_okx_client(self.clock)
            t_priv = OKXPrivateClient(demo_creds, simulated=True, requester=t_ex, clock=self.clock)
            t_cfg = ExecutionConfig.from_config_and_env(
                {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": str(Path(self._tmp.name) / "tn_dyn.db"), "EXECUTION_EQUITY_USDT": "100.0"},
                env={},
            )
            self.assertTrue(t_cfg.dynamic_equity)
            t_mgr = ExecutionManager(t_cfg, okx_client=t_pub, private_client=t_priv, clock=self.clock)
            self.assertTrue(await t_mgr.reconcile_on_startup())
            t_eth = await t_mgr.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            assert t_eth is not None and t_eth.status == IntentStatus.FILLED.value
            self.assertEqual(t_eth.order_plan["entry_contracts"], "2.12")
            await t_mgr.close()

            # 3) TESTNET with EXECUTION_DYNAMIC_EQUITY=false keeps fixed EXECUTION_EQUITY_USDT=100
            t_ex2 = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
            t_ex2.usdt_avail = "400.0"
            t_priv2 = OKXPrivateClient(demo_creds, simulated=True, requester=t_ex2, clock=self.clock)
            t_cfg_fix = ExecutionConfig.from_config_and_env(
                {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": str(Path(self._tmp.name) / "tn_fix.db"), "EXECUTION_EQUITY_USDT": "100.0"},
                env={"EXECUTION_DYNAMIC_EQUITY": "false"},
            )
            t_mgr_fix = ExecutionManager(t_cfg_fix, okx_client=t_pub, private_client=t_priv2, clock=self.clock)
            self.assertTrue(await t_mgr_fix.reconcile_on_startup())
            t_eth_fix = await t_mgr_fix.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            assert t_eth_fix is not None and t_eth_fix.status == IntentStatus.FILLED.value
            self.assertEqual(t_eth_fix.order_plan["entry_contracts"], "0.53")
            await t_mgr_fix.close()

            # 4) SHADOW keeps config_fixed equity even when dynamic_equity=True
            s_cfg = ExecutionConfig.from_config_and_env(
                {"EXECUTION_MODE": "SHADOW", "EXECUTION_DB_PATH": str(Path(self._tmp.name) / "sh_dyn.db"), "EXECUTION_EQUITY_USDT": "100.0"},
                env={"EXECUTION_DYNAMIC_EQUITY": "true"},
            )
            s_mgr = ExecutionManager(s_cfg, okx_client=t_pub, clock=self.clock)
            s_eth = await s_mgr.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            assert s_eth is not None and s_eth.status == IntentStatus.SHADOW_APPROVED.value
            self.assertEqual(s_eth.order_plan["entry_contracts"], "0.53")
            s_dec = s_mgr.store.list_decisions(s_eth.signal_key)
            self.assertTrue(any((d.details or {}).get("equity_source") == "config_fixed" for d in s_dec))
            await s_mgr.close()

        asyncio.run(_run())

    def test_phase42_stream_active_forwards_when_exchange_slot_empty_without_spamming_when_held(self) -> None:
        async def _run() -> None:
            tracker_db = str(Path(self._tmp.name) / "tracker_stream_active.db")
            tracker = engine.SignalOutcomeTracker(db_path=tracker_db)
            mgr, ex = self._build_live_manager(min_equity_usdt="50", max_active_positions="3")
            self.assertTrue(await mgr.reconcile_on_startup())

            orch = object.__new__(engine.Orchestrator)
            orch.outcome_tracker = tracker
            orch.execution_manager = mgr
            orch._notifier = None
            orch._tg = None
            orch._recent_signals = []
            orch._recent_signals_by_stream = {}
            orch._bufs = {}
            orch._execution_batch_queue = None
            orch._active_execution_tasks = set()
            startup_ts = 1_700_000_000
            orch._startup_history_cutoff_ts = {("BTC", "1h"): startup_ts}
            orch.dispatch_advice_alert = lambda *a, **kw: None

            # 1) Seed startup Paper PENDING_ENTRY track on BTC 1h at startup_cutoff (no execution intent)
            adv0 = engine.TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=44642.3,
                take_profit_1=45088.7,
            )
            self.assertTrue(orch._create_track_and_dispatch_advice("BTC", "1h", adv0, candle_ts=startup_ts, candle_close=44642.3))
            self.assertIn("BTC_1h", tracker._active_tracks)
            self.assertFalse(mgr.has_active_asset_slot("BTC"))

            def _count_bal_reqs() -> int:
                return sum(1 for r in ex.requests if "/api/v5/account/balance" in str(r.get("url", r.get("path", ""))))

            # 2) Post-cutoff BTC 1h signal: Paper skips with 'stream_active', execution MUST still fill on LIVE
            t1 = 1_700_003_600
            self.clock.now = float(t1 + 5)
            b0 = _count_bal_reqs()
            with orch._capture_execution_batch() as batch1:
                self.assertTrue(orch._create_track_and_dispatch_advice("BTC", "1h", adv0, candle_ts=t1, candle_close=44642.3))
            self.assertEqual(len(batch1), 1)
            self.assertEqual(tracker._stream_create_reject_reason[("BTC", "1h")], "stream_active")
            res1 = await mgr.process_signal_batch(batch1)
            self.assertEqual(len(res1), 1)
            self.assertEqual(res1[0].status, IntentStatus.FILLED.value)
            self.assertTrue(mgr.has_active_asset_slot("BTC"))
            self.assertEqual(_count_bal_reqs() - b0, 1)

            # 3) Next hour BTC 1h signal while execution ALREADY holds BTC slot -> MUST NOT forward or spam balance API
            t2 = t1 + 3600
            self.clock.now = float(t2 + 5)
            b1 = _count_bal_reqs()
            with orch._capture_execution_batch() as batch2:
                self.assertTrue(orch._create_track_and_dispatch_advice("BTC", "1h", adv0, candle_ts=t2, candle_close=44642.3))
            self.assertEqual(len(batch2), 0)
            self.assertEqual(_count_bal_reqs() - b1, 0)
            self.assertEqual(mgr.get_status_summary()["active_slot_count"], 1)
            await mgr.close()

        asyncio.run(_run())

    def test_codex_r1_majors_1_2_3_4_6_7_8_regressions(self) -> None:
        import sqlite3
        from execution import ExecutionStore, is_equity_floor_breached

        async def _run() -> None:
            # --- Major 8: EXECUTION_MAX_ACTIVE_POSITIONS invalid fallback to X5DCA_MAX_ACTIVE_POSITIONS ---
            self.assertEqual(ExecutionConfig.from_config_and_env({"X5DCA_MAX_ACTIVE_POSITIONS": 2}, env={"EXECUTION_MAX_ACTIVE_POSITIONS": "bad"}).max_active_positions, 2)
            self.assertEqual(ExecutionConfig.from_config_and_env({"X5DCA_MAX_ACTIVE_POSITIONS": 2}, env={"EXECUTION_MAX_ACTIVE_POSITIONS": ""}).max_active_positions, 2)
            self.assertEqual(ExecutionConfig.from_config_and_env({"X5DCA_MAX_ACTIVE_POSITIONS": 2}, env={"EXECUTION_MAX_ACTIVE_POSITIONS": "0"}).max_active_positions, 1)
            self.assertEqual(ExecutionConfig.from_config_and_env({"X5DCA_MAX_ACTIVE_POSITIONS": 2}, env={"EXECUTION_MAX_ACTIVE_POSITIONS": "4"}).max_active_positions, 4)
            self.assertEqual(ExecutionConfig.from_config_and_env({"X5DCA_MAX_ACTIVE_POSITIONS": 2}, env={}).max_active_positions, 2)

            # --- Major 7: has_active_asset_slot() strictly read-only (no file creation, no meta upsert, fail-closed on corrupt) ---
            missing_db = Path(self._tmp.name) / "nonexistent_dir" / "missing.db"
            s_miss = ExecutionStore(str(missing_db))
            self.assertFalse(s_miss.has_active_asset_slot("BTC"))
            self.assertFalse(missing_db.exists())
            self.assertFalse(missing_db.parent.exists())

            ro_db = str(Path(self._tmp.name) / "ro_meta.db")
            s_init = ExecutionStore(ro_db)
            s_init.ensure_initialized()
            c_before = sqlite3.connect(ro_db)
            try:
                ts_before = c_before.execute("SELECT updated_at_ts FROM execution_meta WHERE key='schema_version';").fetchone()[0]
            finally:
                c_before.close()
            import time as _time
            _time.sleep(0.05)
            s_reopen = ExecutionStore(ro_db)
            self.assertFalse(s_reopen.has_active_asset_slot("BTC"))
            c_after = sqlite3.connect(ro_db)
            try:
                ts_after = c_after.execute("SELECT updated_at_ts FROM execution_meta WHERE key='schema_version';").fetchone()[0]
            finally:
                c_after.close()
            self.assertEqual(ts_before, ts_after)

            corrupt_db = str(Path(self._tmp.name) / "corrupt.db")
            Path(corrupt_db).write_bytes(b"not a valid sqlite database")
            c_mgr = ExecutionManager(
                _make_live_config(corrupt_db),
                okx_client=_make_offline_okx_client(self.clock)[0],
                clock=self.clock,
            )
            self.assertFalse(c_mgr._db_owner_ok)
            self.assertTrue(c_mgr.has_active_asset_slot("BTC"))
            await c_mgr.close()

            # --- Major 1: Cross-mode DB ownership isolation (LIVE <-> TESTNET & SHADOW -> LIVE) ---
            shared_db = str(Path(self._tmp.name) / "shared_mode.db")
            live_mgr, live_ex = self._build_live_manager(db_path=shared_db, min_equity_usdt="50")
            self.assertTrue(await live_mgr.reconcile_on_startup())
            btc_live = await live_mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            assert btc_live is not None and btc_live.status == IntentStatus.FILLED.value
            await live_mgr.close()

            demo_creds = OKXCredentials.from_env(
                ExecutionMode.TESTNET,
                env={"OKX_DEMO_API_KEY": "dk", "OKX_DEMO_API_SECRET": "ds", "OKX_DEMO_API_PASSPHRASE": "dp"},
            )
            assert demo_creds is not None
            empty_demo_ex = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
            t_pub, _ = _make_offline_okx_client(self.clock)
            t_priv = OKXPrivateClient(demo_creds, simulated=True, requester=empty_demo_ex, clock=self.clock)
            t_cfg_shared = ExecutionConfig.from_config_and_env(
                {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": shared_db, "EXECUTION_EQUITY_USDT": "100.0"},
                env={"EXECUTION_DYNAMIC_EQUITY": "false"},
            )
            t_mgr_shared = ExecutionManager(t_cfg_shared, okx_client=t_pub, private_client=t_priv, clock=self.clock)
            self.assertFalse(t_mgr_shared._db_owner_ok)
            self.assertFalse(await t_mgr_shared.reconcile_on_startup())
            rej_mix = await t_mgr_shared.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            assert rej_mix is not None and rej_mix.reason_code == "REJECTED_DB_MODE_MISMATCH"
            # BTC row from LIVE MUST remain FILLED and untouched
            assert live_mgr.store is not None
            self.assertEqual(live_mgr.store.get_intent_by_signal_key(btc_live.signal_key).status, IntentStatus.FILLED.value)
            await t_mgr_shared.close()

            # SHADOW -> LIVE isolation (no cross-mode slot poisoning)
            sh_db = str(Path(self._tmp.name) / "sh_owner.db")
            sh_store = ExecutionStore(sh_db)
            sh_store.record_intent_with_slot_check(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3")),
                proposed_status=IntentStatus.SHADOW_APPROVED.value,
                reason_code=None,
                order_plan=None,
                details={},
                max_active_positions=5,
                now_ts=1_700_003_600,
            )
            live_on_sh, _ = self._build_live_manager(db_path=sh_db, min_equity_usdt="50")
            self.assertFalse(live_on_sh._db_owner_ok)
            self.assertFalse(await live_on_sh.reconcile_on_startup())
            await live_on_sh.close()

            # Mode-scoped default DB fallback in Orchestrator
            base_trk = str(Path(self._tmp.name) / "trk.db")
            trk_obj = engine.SignalOutcomeTracker(db_path=base_trk)
            from unittest.mock import patch as _patch
            with _patch.dict(engine.CONFIG, {"EXECUTION_DB_PATH": "", "EXECUTION_MODE": "TESTNET", "EXECUTION_LIVE_ARMED": "false"}, clear=False):
                with _patch.dict("os.environ", {"EXECUTION_DB_PATH": "", "EXECUTION_MODE": "TESTNET"}, clear=False):
                    o_tn = engine.IndicatorOrchestrator(outcome_tracker=trk_obj)
                    self.assertTrue(o_tn.execution_manager.config.db_path.endswith("trk_testnet.db"))
            with _patch.dict(engine.CONFIG, {"EXECUTION_DB_PATH": "", "EXECUTION_MODE": "LIVE", "EXECUTION_LIVE_ARMED": "true"}, clear=False):
                with _patch.dict("os.environ", {"EXECUTION_DB_PATH": "", "EXECUTION_MODE": "LIVE", "EXECUTION_LIVE_ARMED": "true"}, clear=False):
                    o_lv = engine.IndicatorOrchestrator(outcome_tracker=trk_obj)
                    self.assertTrue(o_lv.execution_manager.config.db_path.endswith("trk_live.db"))

            # --- Major 2: TESTNET fixed equity (dynamic_equity=False, min_equity=0) STILL checks balance & telemetry ---
            tn_bal_db = str(Path(self._tmp.name) / "tn_bal_check.db")
            tn_ex = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
            tn_ex.usdt_avail = "0.0"
            tn_priv = OKXPrivateClient(demo_creds, simulated=True, requester=tn_ex, clock=self.clock)
            tn_cfg = ExecutionConfig.from_config_and_env(
                {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": tn_bal_db, "EXECUTION_EQUITY_USDT": "100.0"},
                env={"EXECUTION_DYNAMIC_EQUITY": "false", "EXECUTION_MIN_EQUITY_USDT": "0"},
            )
            tn_mgr = ExecutionManager(tn_cfg, okx_client=t_pub, private_client=tn_priv, clock=self.clock)
            self.assertTrue(await tn_mgr.reconcile_on_startup())
            self.assertEqual(tn_mgr.get_status_summary()["last_avail_usdt"], "0")
            r_zero = await tn_mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            assert r_zero is not None and r_zero.reason_code == "REJECTED_INSUFFICIENT_BALANCE"
            self.assertEqual(tn_ex.orders, {})
            tn_ex.queue_fault("GET:/api/v5/account/balance", asyncio.TimeoutError("bal timeout"))
            r_b_err = await tn_mgr.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            assert r_b_err is not None and r_b_err.reason_code == "REJECTED_BALANCE_UNAVAILABLE"
            tn_ex.usdt_avail = "100.0"
            r_ok = await tn_mgr.on_signal_intent(
                SignalIntentRequest("XAU", "1h", "BUY", "now", 1_700_003_600, Decimal("3795.9"))
            )
            assert r_ok is not None and r_ok.status == IntentStatus.FILLED.value
            await tn_mgr.close()

            # --- Major 3: Equity floor uses <= (49.99 blocked, 50.00 blocked, 50.01 allowed & recovered) ---
            self.assertTrue(is_equity_floor_breached(Decimal("49.99"), Decimal("50")))
            self.assertTrue(is_equity_floor_breached(Decimal("50"), Decimal("50")))
            self.assertFalse(is_equity_floor_breached(Decimal("50.01"), Decimal("50")))
            fl_mgr, fl_ex = self._build_live_manager(db_path=str(Path(self._tmp.name) / "floor_eq.db"), min_equity_usdt="50")
            fl_ex.usdt_eq = "50.00"
            fl_ex.usdt_avail = "50.00"
            self.assertTrue(await fl_mgr.reconcile_on_startup())
            self.assertTrue(fl_mgr.get_status_summary()["equity_floor_breached"])
            r_at_50 = await fl_mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            assert r_at_50 is not None and r_at_50.reason_code == "REJECTED_EQUITY_FLOOR"
            # Open at 50.01 -> allowed & recovered
            fl_ex.usdt_eq = "50.01"
            fl_ex.usdt_avail = "50.01"
            r_above = await fl_mgr.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            assert r_above is not None and r_above.status == IntentStatus.FILLED.value
            self.assertFalse(fl_mgr.get_status_summary()["equity_floor_breached"])
            # Drop to EXACTLY 50.00 -> DCA blocked
            fl_ex.usdt_eq = "50.00"
            fl_ex.usdt_avail = "40.00"
            fl_mgr.on_closed_candle("ETH", "1h", 1_700_007_200, "fresh", (1413.7, 1414.0, 1000.0, 1100.0))
            await fl_mgr.reconcile_and_process_cancellations()
            self.assertIsNone(fl_mgr.store.get_order_by_role(r_above.signal_key, "DCA_1"))
            self.assertTrue(any(d.event_type == "DCA_REJECTED_EQUITY_FLOOR" for d in fl_mgr.store.list_decisions(r_above.signal_key)))
            await fl_mgr.close()

            # --- Major 4: TESTNET rejects present-but-invalid acctLv ("", None, 0, "1") ---
            for bad_lv in ("", None, 0, "1"):
                lv_ex = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
                lv_ex.queue_fault(
                    "GET:/api/v5/account/config",
                    (200, {"code": "0", "msg": "", "data": [{"posMode": "net_mode", "acctLv": bad_lv}]}),
                )
                lv_priv = OKXPrivateClient(demo_creds, simulated=True, requester=lv_ex, clock=self.clock)
                lv_mgr = ExecutionManager(
                    ExecutionConfig.from_config_and_env(
                        {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": str(Path(self._tmp.name) / f"lv_{bad_lv}.db")},
                        env={},
                    ),
                    okx_client=t_pub,
                    private_client=lv_priv,
                    clock=self.clock,
                )
                self.assertFalse(await lv_mgr.reconcile_on_startup(), msg=f"acctLv={bad_lv!r} should fail")
                await lv_mgr.close()

            # --- Major 6: Batch 4h + 1h on same asset -> 1h rejected pre-HTTP (0 extra ticker/balance calls) ---
            b_mgr, b_ex = self._build_live_manager(db_path=str(Path(self._tmp.name) / "batch_prehttp.db"), min_equity_usdt="50")
            self.assertTrue(await b_mgr.reconcile_on_startup())
            bal_calls_before = sum(1 for r in b_ex.requests if "/api/v5/account/balance" in str(r.get("url", r.get("path", ""))))
            ticker_calls = {"n": 0}
            orig_get_ticker = b_mgr.okx_client.get_ticker

            async def _counting_ticker(asset: str):
                ticker_calls["n"] += 1
                return await orig_get_ticker(asset)

            with _patch.object(b_mgr.okx_client, "get_ticker", side_effect=_counting_ticker):
                b_res = await b_mgr.process_signal_batch([
                    SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3")),
                    SignalIntentRequest("BTC", "4h", "BUY", "now", 1_700_003_600, Decimal("44642.3")),
                ])
            bal_calls_after = sum(1 for r in b_ex.requests if "/api/v5/account/balance" in str(r.get("url", r.get("path", ""))))
            self.assertEqual([r.timeframe for r in b_res], ["4h", "1h"])
            self.assertEqual(b_res[0].status, IntentStatus.FILLED.value)
            self.assertEqual(b_res[1].reason_code, "REJECTED_CONCURRENT_SAME_ASSET")
            self.assertEqual(ticker_calls["n"], 1)
            self.assertEqual(bal_calls_after - bal_calls_before, 1)
            await b_mgr.close()

        asyncio.run(_run())

    def test_codex_r2_majors_1_2_4_5_regressions(self) -> None:
        import sqlite3
        from unittest.mock import patch as _patch
        from execution import ExecutionStore

        async def _run() -> None:
            t_pub, _ = _make_offline_okx_client(self.clock)
            demo_creds = OKXCredentials.from_env(
                ExecutionMode.TESTNET,
                env={"OKX_DEMO_API_KEY": "dk", "OKX_DEMO_API_SECRET": "ds", "OKX_DEMO_API_PASSPHRASE": "dp"},
            )
            assert demo_creds is not None

            # --- Major 1a: Foreign-mode manager hooks NEVER read/write DB or leak summary ---
            for owner_mode, foreign_mode in (("LIVE", "TESTNET"), ("TESTNET", "LIVE")):
                db_p = str(Path(self._tmp.name) / f"iso_{owner_mode}_{foreign_mode}.db")
                if owner_mode == "LIVE":
                    own_mgr, own_ex = self._build_live_manager(db_path=db_p, min_equity_usdt="50")
                else:
                    own_ex = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
                    own_priv = OKXPrivateClient(demo_creds, simulated=True, requester=own_ex, clock=self.clock)
                    own_mgr = ExecutionManager(
                        ExecutionConfig.from_config_and_env(
                            {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": db_p, "EXECUTION_EQUITY_USDT": "100.0"},
                            env={"EXECUTION_DYNAMIC_EQUITY": "false"},
                        ),
                        okx_client=t_pub,
                        private_client=own_priv,
                        clock=self.clock,
                    )
                self.assertTrue(await own_mgr.reconcile_on_startup())
                btc = await own_mgr.on_signal_intent(
                    SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
                )
                assert btc is not None and btc.status == IntentStatus.FILLED.value
                before_intent = own_mgr.store.get_intent_by_signal_key(btc.signal_key)
                before_orders = len(own_mgr.store.list_orders(btc.signal_key))
                assert before_intent is not None
                await own_mgr.close()

                if foreign_mode == "LIVE":
                    for_mgr, _ = self._build_live_manager(db_path=db_p, min_equity_usdt="50")
                else:
                    for_ex = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
                    for_priv = OKXPrivateClient(demo_creds, simulated=True, requester=for_ex, clock=self.clock)
                    for_mgr = ExecutionManager(
                        ExecutionConfig.from_config_and_env(
                            {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": db_p, "EXECUTION_EQUITY_USDT": "100.0"},
                            env={"EXECUTION_DYNAMIC_EQUITY": "false"},
                        ),
                        okx_client=t_pub,
                        private_client=for_priv,
                        clock=self.clock,
                    )
                self.assertFalse(for_mgr._db_owner_ok)
                self.assertFalse(await for_mgr.reconcile_on_startup())
                # All hooks must refuse touching/leaking foreign DB (including via orchestrator wrapper)
                orch = object.__new__(engine.Orchestrator)
                orch.execution_manager = for_mgr
                orch.outcome_tracker = None
                orch._latest_indicators = {}
                orch._sync_execution_after_closed_candle(
                    "BTC", "1h", 1_700_007_200, None, None, candle_ohlc=(44642.3, 44700.0, 35000.0, 36000.0)
                )
                self.assertEqual(for_mgr.on_closed_candle("BTC", "1h", 1_700_007_200, "fresh", (44642.3, 44700.0, 35000.0, 36000.0)), [])
                self.assertIsNone(for_mgr.on_shadow_track_closed(btc.signal_key))
                self.assertIsNone(for_mgr.get_pending_intent("BTC", "1h"))
                self.assertIsNone(for_mgr.get_active_candle_intent("BTC", "1h"))
                self.assertTrue(for_mgr.has_active_asset_slot("BTC"))
                f_sum = for_mgr.get_status_summary()
                self.assertFalse(f_sum["db_owner_ok"])
                self.assertFalse(f_sum["summary_available"])
                self.assertIsNone(f_sum["active_slot_count"])
                self.assertIsNone(f_sum["status_counts"])
                self.assertIsNone(f_sum["last_error"])

                # Verify foreign hooks did NOT mutate last_evaluated_candle_ts, position_state, or orders
                after_intent = own_mgr.store.get_intent_by_signal_key(btc.signal_key)
                assert after_intent is not None
                self.assertEqual(after_intent.last_evaluated_candle_ts, before_intent.last_evaluated_candle_ts)
                self.assertEqual(after_intent.position_state, before_intent.position_state)
                self.assertEqual(len(own_mgr.store.list_orders(btc.signal_key)), before_orders)
                await for_mgr.close()

            # --- Major 1b: Unowned DB with active FILLED row MUST be rejected by BOTH TESTNET and LIVE ---
            unowned_db = str(Path(self._tmp.name) / "unowned_filled.db")
            u_store = ExecutionStore(unowned_db)
            u_store.record_intent_with_slot_check(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3")),
                proposed_status=IntentStatus.FILLED.value,
                reason_code=None,
                order_plan=None,
                details={},
                max_active_positions=5,
                now_ts=1_700_003_600,
            )
            u_ex = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
            u_priv = OKXPrivateClient(demo_creds, simulated=True, requester=u_ex, clock=self.clock)
            u_tn_mgr = ExecutionManager(
                ExecutionConfig.from_config_and_env(
                    {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": unowned_db, "EXECUTION_EQUITY_USDT": "100.0"},
                    env={"EXECUTION_DYNAMIC_EQUITY": "false"},
                ),
                okx_client=t_pub,
                private_client=u_priv,
                clock=self.clock,
            )
            self.assertFalse(u_tn_mgr._db_owner_ok)
            self.assertFalse(await u_tn_mgr.reconcile_on_startup())
            conn_u = sqlite3.connect(unowned_db)
            try:
                owner_row = conn_u.execute("SELECT value FROM execution_meta WHERE key='execution_owner_mode';").fetchone()
                status_row = conn_u.execute("SELECT status FROM execution_intents WHERE asset='BTC';").fetchone()
            finally:
                conn_u.close()
            self.assertIsNone(owner_row)
            self.assertEqual(status_row[0], IntentStatus.FILLED.value)
            await u_tn_mgr.close()

            # --- Major 2: TESTNET fixed equity blocks equity_usdt <= 0 BEFORE build_order_plan/leverage/orders ---
            for eq_val, avail_val in (("0", "0"), ("0", "100")):
                z_db = str(Path(self._tmp.name) / f"tn_eq0_{avail_val}.db")
                z_ex = FakeOKXDemoExchange(creds=demo_creds, pos_mode="net_mode")
                z_ex.usdt_avail = avail_val
                z_priv = OKXPrivateClient(demo_creds, simulated=True, requester=z_ex, clock=self.clock)
                z_mgr = ExecutionManager(
                    ExecutionConfig.from_config_and_env(
                        {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": z_db, "EXECUTION_EQUITY_USDT": "100.0"},
                        env={"EXECUTION_DYNAMIC_EQUITY": "false", "EXECUTION_MIN_EQUITY_USDT": "0"},
                    ),
                    okx_client=t_pub,
                    private_client=z_priv,
                    clock=self.clock,
                )
                self.assertTrue(await z_mgr.reconcile_on_startup())
                z_ex.queue_fault(
                    "GET:/api/v5/account/balance",
                    (
                        200,
                        {
                            "code": "0",
                            "msg": "",
                            "data": [{"totalEq": eq_val, "details": [{"ccy": "USDT", "eq": eq_val, "availBal": avail_val}]}],
                        },
                    ),
                )
                with _patch("execution.manager.build_order_plan") as spy_plan:
                    r_eq0 = await z_mgr.on_signal_intent(
                        SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
                    )
                    self.assertEqual(spy_plan.call_count, 0)
                assert r_eq0 is not None and r_eq0.reason_code == "REJECTED_INSUFFICIENT_BALANCE"
                self.assertEqual(z_ex.orders, {})
                self.assertFalse(any("set-leverage" in str(r.get("url", r.get("path", ""))) for r in z_ex.requests))
                await z_mgr.close()

            # --- Major 4: One-time transient SQLite OperationalError does NOT permanently poison _db_owner_ok ---
            tr_db = str(Path(self._tmp.name) / "transient_lock.db")
            tr_mgr, tr_ex = self._build_live_manager(db_path=tr_db, min_equity_usdt="50")
            self.assertTrue(await tr_mgr.reconcile_on_startup())
            self.clock.now = float(1_700_003_605)
            lim = await tr_mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", 1_700_003_600, Decimal("44000.0"), reference_price=Decimal("44642.3"))
            )
            assert lim is not None and lim.status == IntentStatus.OPEN_ORDER.value
            tr_mgr.on_closed_candle("BTC", "1h", 1_700_007_200, "INVALIDATED", (44600.0, 44700.0, 44500.0, 44600.0))
            assert tr_mgr.store.get_intent_by_signal_key(lim.signal_key).status == IntentStatus.CANCEL_PENDING.value

            # Simulate restart where first claim_mode_owner hits transient OperationalError("database is locked")
            tr_mgr._startup_reconciled = False
            tr_mgr._db_owner_claimed = False
            orig_claim = tr_mgr.store.claim_mode_owner
            hit_once = {"n": 0}

            def _flaky_claim(mode: str, now_ts=None):
                if hit_once["n"] == 0:
                    hit_once["n"] += 1
                    raise sqlite3.OperationalError("database is locked")
                return orig_claim(mode, now_ts=now_ts)

            with _patch.object(tr_mgr.store, "claim_mode_owner", side_effect=_flaky_claim):
                res_lock = await tr_mgr.reconcile_and_process_cancellations()
                self.assertFalse(res_lock["reconciled"])
                self.assertTrue(tr_mgr._db_owner_ok)
                # Next cycle MUST recover automatically and complete CANCEL_PENDING -> CANCELLED_INVALIDATED
                res_recover = await tr_mgr.reconcile_and_process_cancellations()
                self.assertTrue(res_recover["reconciled"])
                self.assertTrue(tr_mgr._db_owner_ok)
            self.assertEqual(
                tr_mgr.store.get_intent_by_signal_key(lim.signal_key).status,
                IntentStatus.CANCELLED_INVALIDATED.value,
            )
            await tr_mgr.close()

            # --- Major 5: Invalid mode (SHADWO) NEVER claims DB owner; fixing to SHADOW works on same DB ---
            inv_db = str(Path(self._tmp.name) / "invalid_then_shadow.db")
            inv_cfg = ExecutionConfig.from_config_and_env(
                {"EXECUTION_MODE": "SHADWO", "EXECUTION_DB_PATH": inv_db, "EXECUTION_EQUITY_USDT": "100.0"},
                env={},
            )
            inv_mgr = ExecutionManager(inv_cfg, okx_client=t_pub, clock=self.clock)
            r_inv = await inv_mgr.on_signal_intent(
                SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
            )
            assert r_inv is not None and r_inv.reason_code == "REJECTED_MODE_NOT_ENABLED"
            self.assertEqual(inv_mgr.store.claim_mode_owner("INVALID")[0], False)
            await inv_mgr.close()

            sh_cfg = ExecutionConfig.from_config_and_env(
                {"EXECUTION_MODE": "SHADOW", "EXECUTION_DB_PATH": inv_db, "EXECUTION_EQUITY_USDT": "100.0"},
                env={},
            )
            sh_mgr = ExecutionManager(sh_cfg, okx_client=t_pub, clock=self.clock)
            self.assertTrue(sh_mgr._db_owner_ok)
            r_sh = await sh_mgr.on_signal_intent(
                SignalIntentRequest("ETH", "1h", "BUY", "now", 1_700_003_600, Decimal("1413.70"))
            )
            assert r_sh is not None and r_sh.status == IntentStatus.SHADOW_APPROVED.value
            await sh_mgr.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
