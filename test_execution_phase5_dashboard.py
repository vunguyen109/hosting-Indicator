"""Offline deterministic tests for Phase 5: Live OKX API Dashboard replacing Paper Simulator display."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

import engine
from execution import (
    ExecutionConfig,
    ExecutionManager,
    ExecutionMode,
    ExecutionStore,
    IntentStatus,
    OKXCredentials,
    OKXPrivateClient,
    SignalIntentRequest,
    make_client_order_id,
    make_signal_key,
)
from test_execution_phase1 import FakeClock, _make_offline_okx_client
from test_execution_phase4_live import FakeOKXLiveExchange, _make_live_config, _make_live_creds


class _FakePhase5Exchange(FakeOKXLiveExchange):
    """Extends FakeOKXLiveExchange with `/api/v5/account/positions-history` and custom snapshot overrides."""

    def __init__(self, creds: OKXCredentials) -> None:
        super().__init__(creds=creds, pos_mode="net_mode", acct_lv="2")
        self.custom_positions: list[dict[str, Any]] | None = None
        self.custom_pending_orders: list[dict[str, Any]] | None = None
        self.custom_algo_orders: list[dict[str, Any]] | None = None
        self.custom_frozen_bal: str | None = None
        self.positions_history_rows: list[dict[str, Any]] = []
        self.positions_history_calls: int = 0
        self.positions_history_queries: list[dict[str, list[str]]] = []

    async def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body_str: str,
    ) -> tuple[int, Any]:
        return await self.handle_request(method, url, headers, body_str)

    async def handle_request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body_str: str,
    ) -> tuple[int, Any]:
        self.seen_sim_headers.append(headers.get("x-simulated-trading"))
        if headers.get("x-simulated-trading") is not None:
            return 400, {"code": "50119", "msg": "unexpected simulated header on LIVE", "data": []}

        parsed = urlsplit(url)
        path = parsed.path
        if method.upper() == "GET" and path == "/api/v5/account/positions-history":
            self.positions_history_calls += 1
            self.positions_history_queries.append(parse_qs(parsed.query))
            self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body_str})
            fault = self._pop_fault("GET:/api/v5/account/positions-history")
            if isinstance(fault, BaseException):
                raise fault
            if isinstance(fault, tuple):
                return fault
            return 200, {"code": "0", "msg": "", "data": list(self.positions_history_rows)}

        if method.upper() == "GET" and path == "/api/v5/account/balance" and self.custom_frozen_bal is not None:
            self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body_str})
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
                                "frozenBal": self.custom_frozen_bal,
                            }
                        ],
                    }
                ],
            }

        if method.upper() == "GET" and path == "/api/v5/account/positions" and self.custom_positions is not None:
            self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body_str})
            return 200, {"code": "0", "msg": "", "data": list(self.custom_positions)}

        if method.upper() == "GET" and path == "/api/v5/trade/orders-pending" and self.custom_pending_orders is not None:
            self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body_str})
            return 200, {"code": "0", "msg": "", "data": list(self.custom_pending_orders)}

        if method.upper() == "GET" and path == "/api/v5/trade/orders-algo-pending" and self.custom_algo_orders is not None:
            self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body_str})
            return 200, {"code": "0", "msg": "", "data": list(self.custom_algo_orders)}

        if method.upper() == "GET" and path == "/api/v5/trade/order" and self.custom_pending_orders is not None:
            q = parse_qs(parsed.query)
            cl_id = (q.get("clOrdId") or [""])[0]
            ord_id = (q.get("ordId") or [""])[0]
            hit = next(
                (o for o in self.custom_pending_orders if (cl_id and o.get("clOrdId") == cl_id) or (ord_id and o.get("ordId") == ord_id)),
                None,
            )
            if hit is not None:
                return 200, {"code": "0", "msg": "", "data": [dict(hit)]}
            return 200, {"code": "1", "msg": "", "data": [{"sCode": "51603", "sMsg": "Order does not exist"}]}

        if method.upper() == "GET" and path == "/api/v5/trade/order-algo" and self.custom_algo_orders is not None:
            q = parse_qs(parsed.query)
            acl_id = (q.get("algoClOrdId") or [""])[0]
            aid = (q.get("algoId") or [""])[0]
            hit = next(
                (o for o in self.custom_algo_orders if (acl_id and o.get("algoClOrdId") == acl_id) or (aid and o.get("algoId") == aid)),
                None,
            )
            if hit is not None:
                return 200, {"code": "0", "msg": "", "data": [dict(hit)]}
            return 200, {"code": "1", "msg": "", "data": [{"sCode": "51603", "sMsg": "Order does not exist"}]}

        return await super().handle_request(method, url, headers, body_str)


class _MockReq:
    def __init__(self, query: dict[str, str] | None = None) -> None:
        self.query = query or {}


def _seed_intent_and_orders(
    store: ExecutionStore,
    asset: str,
    tf: str,
    direction: str,
    sig_ts: int,
    status: str,
    planned_entry: str,
    now_ts: int,
    position_state: dict[str, Any] | None = None,
    tp_orders: list[tuple[str, str, str]] | None = None,
    be_sl_order: tuple[str, str, str] | None = None,
    entry_sz: str = "1",
) -> str:
    req = SignalIntentRequest(asset, tf, direction, "now", sig_ts, Decimal(planned_entry))
    sig_key = make_signal_key(asset, tf, sig_ts, direction)
    inst_id = engine.OKX_SWAP_SYMBOLS[asset] if hasattr(engine, "OKX_SWAP_SYMBOLS") else {
        "BTC": "BTC-USDT-SWAP",
        "ETH": "ETH-USDT-SWAP",
        "XAU": "XAU-USDT-SWAP",
        "XAG": "XAG-USDT-SWAP",
        "WTI": "CL-USDT-SWAP",
        "BRENT": "BZ-USDT-SWAP",
    }[asset]
    side = "buy" if direction == "BUY" else "sell"
    opp_side = "sell" if direction == "BUY" else "buy"
    intent, _ = store.record_intent_with_slot_check(
        request=req,
        proposed_status=status,
        reason_code=None if status == IntentStatus.FILLED.value else status,
        order_plan=None,
        details={},
        max_active_positions=10,
        now_ts=now_ts,
        reject_status=IntentStatus.REJECTED_PREFLIGHT.value,
        initial_order={
            "role": "ENTRY",
            "inst_id": inst_id,
            "cl_ord_id": make_client_order_id(sig_key, "ENTRY"),
            "side": side,
            "ord_type": "market",
            "td_mode": "isolated",
            "sz": entry_sz,
            "filled_sz": entry_sz,
            "avg_px": planned_entry,
            "exchange_state": "filled",
        } if status in (IntentStatus.FILLED.value, IntentStatus.PARTIALLY_FILLED.value) else None,
    )
    if position_state is not None:
        store.update_position_state(sig_key, position_state, now_ts=now_ts)
    for role, px, sz in (tp_orders or []):
        store.upsert_child_order(
            intent_id=intent.intent_id,
            signal_key=sig_key,
            role=role,
            order_data={
                "inst_id": inst_id,
                "cl_ord_id": make_client_order_id(sig_key, role),
                "side": opp_side,
                "ord_type": "limit",
                "td_mode": "isolated",
                "px": px,
                "sz": sz,
                "exchange_state": "live",
            },
            now_ts=now_ts,
        )
    if be_sl_order is not None:
        role, trig_px, sz = be_sl_order
        store.upsert_child_order(
            intent_id=intent.intent_id,
            signal_key=sig_key,
            role=role,
            order_data={
                "inst_id": inst_id,
                "cl_ord_id": make_client_order_id(sig_key, role),
                "side": opp_side,
                "ord_type": "conditional",
                "td_mode": "isolated",
                "px": trig_px,
                "sz": sz,
                "exchange_state": "live",
            },
            now_ts=now_ts,
        )
    return sig_key


class Phase5LiveDashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock(1_700_003_605.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_env(self, mode: str = "LIVE", db_name: str = "live_dash.db") -> tuple[ExecutionManager, _FakePhase5Exchange]:
        db_path = str(Path(self._tmp.name) / db_name)
        pub, _ = _make_offline_okx_client(self.clock)
        if mode == "LIVE":
            creds = _make_live_creds()
            ex = _FakePhase5Exchange(creds)
            priv = OKXPrivateClient(creds, simulated=False, allow_live=True, requester=ex, clock=self.clock)
            cfg = _make_live_config(db_path=db_path, min_equity_usdt="50")
        else:
            creds = OKXCredentials.from_env(
                ExecutionMode.TESTNET,
                env={"OKX_DEMO_API_KEY": "dk", "OKX_DEMO_API_SECRET": "ds", "OKX_DEMO_API_PASSPHRASE": "dp"},
            )
            assert creds is not None
            ex = _FakePhase5Exchange(creds)
            priv = OKXPrivateClient(creds, simulated=True, requester=ex, clock=self.clock)
            cfg = ExecutionConfig.from_config_and_env(
                {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": db_path, "EXECUTION_EQUITY_USDT": "100.0"},
                env={"EXECUTION_DYNAMIC_EQUITY": "true"},
            )
        mgr = ExecutionManager(cfg, okx_client=pub, private_client=priv, clock=self.clock)
        return mgr, ex

    def test_get_positions_history_headers_limit_clamp_and_invalid_envelope(self) -> None:
        async def _run() -> None:
            # LIVE: no x-simulated-trading header, limit clamped to 100
            live_creds = _make_live_creds()
            live_ex = _FakePhase5Exchange(live_creds)
            live_ex.positions_history_rows = [{"instId": "BTC-USDT-SWAP", "realizedPnl": "1.25"}]
            live_client = OKXPrivateClient(live_creds, simulated=False, allow_live=True, requester=live_ex, clock=self.clock)
            resp = await live_client.get_positions_history(inst_type="SWAP", inst_id="BTC-USDT-SWAP", limit=999)
            self.assertTrue(resp.ok)
            self.assertEqual(live_ex.positions_history_queries[-1]["limit"], ["100"])
            self.assertEqual(live_ex.positions_history_queries[-1]["instId"], ["BTC-USDT-SWAP"])
            self.assertTrue(all(h is None for h in live_ex.seen_sim_headers))

            # Malformed non-mapping row -> invalid envelope
            live_ex.queue_fault(
                "GET:/api/v5/account/positions-history",
                (200, {"code": "0", "msg": "", "data": ["not-a-dict"]}),
            )
            bad_resp = await live_client.get_positions_history(limit=0)
            self.assertFalse(bad_resp.ok)
            self.assertTrue(bad_resp.transport_error or bad_resp.code == "INVALID_POSITIONS_HISTORY_DATA")
            self.assertEqual(live_ex.positions_history_queries[-1]["limit"], ["1"])

            # Error redaction
            live_ex.queue_fault(
                "GET:/api/v5/account/positions-history",
                (500, {"code": "50000", "msg": f"boom {live_creds.api_secret}", "data": []}),
            )
            err_resp = await live_client.get_positions_history()
            self.assertFalse(err_resp.ok)
            self.assertNotIn(live_creds.api_secret, err_resp.msg)
            await live_client.close()

            # TESTNET: sends x-simulated-trading: 1
            seen_sim: list[str | None] = []
            demo_creds = OKXCredentials.from_env(
                ExecutionMode.TESTNET,
                env={"OKX_DEMO_API_KEY": "dk", "OKX_DEMO_API_SECRET": "ds", "OKX_DEMO_API_PASSPHRASE": "dp"},
            )
            assert demo_creds is not None

            async def _demo_req(method: str, url: str, headers: Mapping[str, str], body: str) -> tuple[int, Any]:
                seen_sim.append(headers.get("x-simulated-trading"))
                return 200, {"code": "0", "msg": "", "data": []}

            demo_client = OKXPrivateClient(demo_creds, simulated=True, requester=_demo_req, clock=self.clock)
            d_resp = await demo_client.get_positions_history()
            self.assertTrue(d_resp.ok)
            self.assertEqual(seen_sim, ["1"])
            await demo_client.close()

        asyncio.run(_run())

    def test_reconcile_caches_3_positions_9_orders_throttle_and_soft_fail(self) -> None:
        async def _run() -> None:
            mgr, ex = self._build_env(mode="LIVE")
            assert mgr.store is not None
            mgr.store.claim_mode_owner("LIVE", now_ts=1_700_003_600)

            now_ts = int(self.clock.now)
            eth_key = _seed_intent_and_orders(
                mgr.store, "ETH", "1h", "BUY", 1_700_000_000, IntentStatus.FILLED.value, "1561.81", now_ts,
                position_state={"dca_count": 0, "be_sl_active": True, "be_sl_price": "1561.81", "tp_gen": 0, "tp_orders_placed": True, "entry_filled_sz": "3"},
                tp_orders=[("TP2_G0", "1585.24", "1.7"), ("TP3_G0", "1593.05", "1.3")],
                be_sl_order=("BE_SL", "1561.81", "3"),
                entry_sz="3",
            )
            wti_key = _seed_intent_and_orders(
                mgr.store, "WTI", "1h", "BUY", 1_700_000_000, IntentStatus.FILLED.value, "83.89", now_ts,
                position_state={"dca_count": 0, "be_sl_active": False, "tp_gen": 0, "tp_orders_placed": True, "entry_filled_sz": "9"},
                tp_orders=[("TP1_G0", "84.73", "3"), ("TP2_G0", "85.15", "3"), ("TP3_G0", "85.57", "3")],
                entry_sz="9",
            )
            xau_key = _seed_intent_and_orders(
                mgr.store, "XAU", "1h", "SELL", 1_700_000_000, IntentStatus.FILLED.value, "3607.6", now_ts,
                position_state={"dca_count": 0, "be_sl_active": False, "tp_gen": 0, "tp_orders_placed": True, "entry_filled_sz": "2.1"},
                tp_orders=[("TP1_G0", "3571.5", "0.8"), ("TP2_G0", "3553.5", "0.7"), ("TP3_G0", "3535.4", "0.6")],
                entry_sz="2.1",
            )
            # Closed & expired DB intents for KPI calculation
            _seed_intent_and_orders(mgr.store, "BTC", "4h", "BUY", 1_699_900_000, IntentStatus.CLOSED_EXCHANGE.value, "45000", now_ts - 3600)
            _seed_intent_and_orders(mgr.store, "XAG", "1h", "BUY", 1_699_910_000, IntentStatus.CANCELLED_EXPIRED.value, "50", now_ts - 3600)
            _seed_intent_and_orders(mgr.store, "BRENT", "4h", "SELL", 1_699_920_000, IntentStatus.CANCELLED_INVALIDATED.value, "88", now_ts - 3600)

            ex.usdt_eq = "104.55"
            ex.usdt_avail = "67.73"
            ex.custom_frozen_bal = "36.81"
            ex.custom_positions = [
                {"instId": "ETH-USDT-SWAP", "pos": "3", "posSide": "net", "mgnMode": "isolated", "avgPx": "1561.81", "markPx": "1580.29", "liqPx": "1255.10", "margin": "9.37", "upl": "0.55", "uplRatio": "0.0591", "lever": "5", "cTime": "1700000000000", "uTime": "1700003600000"},
                {"instId": "CL-USDT-SWAP", "pos": "9", "posSide": "net", "mgnMode": "isolated", "avgPx": "83.89", "markPx": "81.06", "liqPx": "67.42", "margin": "15.10", "upl": "-2.55", "uplRatio": "-0.1687", "lever": "5", "cTime": "1700000100000", "uTime": "1700003600000"},
                {"instId": "XAU-USDT-SWAP", "pos": "-2.1", "posSide": "net", "mgnMode": "isolated", "avgPx": "3607.6", "markPx": "3647.3", "liqPx": "4310.9", "margin": "15.17", "upl": "-0.84", "uplRatio": "-0.0551", "lever": "5", "cTime": "1700000200000", "uTime": "1700003600000"},
            ]
            ex.custom_pending_orders = [
                {"instId": "ETH-USDT-SWAP", "ordId": "1", "clOrdId": make_client_order_id(eth_key, "TP2_G0"), "side": "sell", "ordType": "limit", "px": "1585.24", "sz": "1.7", "accFillSz": "0", "reduceOnly": "true", "state": "live", "cTime": "1700000300000"},
                {"instId": "ETH-USDT-SWAP", "ordId": "2", "clOrdId": make_client_order_id(eth_key, "TP3_G0"), "side": "sell", "ordType": "limit", "px": "1593.05", "sz": "1.3", "accFillSz": "0", "reduceOnly": "true", "state": "live", "cTime": "1700000301000"},
                {"instId": "CL-USDT-SWAP", "ordId": "3", "clOrdId": make_client_order_id(wti_key, "TP1_G0"), "side": "sell", "ordType": "limit", "px": "84.73", "sz": "3", "accFillSz": "0", "reduceOnly": "true", "state": "live", "cTime": "1700000302000"},
                {"instId": "CL-USDT-SWAP", "ordId": "4", "clOrdId": make_client_order_id(wti_key, "TP2_G0"), "side": "sell", "ordType": "limit", "px": "85.15", "sz": "3", "accFillSz": "0", "reduceOnly": "true", "state": "live", "cTime": "1700000303000"},
                {"instId": "CL-USDT-SWAP", "ordId": "5", "clOrdId": make_client_order_id(wti_key, "TP3_G0"), "side": "sell", "ordType": "limit", "px": "85.57", "sz": "3", "accFillSz": "0", "reduceOnly": "true", "state": "live", "cTime": "1700000304000"},
                {"instId": "XAU-USDT-SWAP", "ordId": "6", "clOrdId": make_client_order_id(xau_key, "TP1_G0"), "side": "buy", "ordType": "limit", "px": "3571.5", "sz": "0.8", "accFillSz": "0", "reduceOnly": "true", "state": "live", "cTime": "1700000305000"},
                {"instId": "XAU-USDT-SWAP", "ordId": "7", "clOrdId": make_client_order_id(xau_key, "TP2_G0"), "side": "buy", "ordType": "limit", "px": "3553.5", "sz": "0.7", "accFillSz": "0", "reduceOnly": "true", "state": "live", "cTime": "1700000306000"},
                {"instId": "XAU-USDT-SWAP", "ordId": "8", "clOrdId": make_client_order_id(xau_key, "TP3_G0"), "side": "buy", "ordType": "limit", "px": "3535.4", "sz": "0.6", "accFillSz": "0", "reduceOnly": "true", "state": "live", "cTime": "1700000307000"},
            ]
            ex.custom_algo_orders = [
                {"instId": "ETH-USDT-SWAP", "algoId": "a1", "algoClOrdId": make_client_order_id(eth_key, "BE_SL"), "side": "sell", "ordType": "conditional", "slTriggerPx": "1561.81", "slOrdPx": "-1", "sz": "3", "reduceOnly": "true", "state": "live", "cTime": "1700000400000"},
            ]
            ex.positions_history_rows = [
                {"instId": "BTC-USDT-SWAP", "direction": "long", "openAvgPx": "45000", "closeAvgPx": "46000", "closeTotalPos": "0.1", "realizedPnl": "6.0", "pnl": "6.2", "fee": "-0.15", "fundingFee": "-0.05", "pnlRatio": "0.12", "type": "2", "cTime": "1699900000000", "uTime": str((now_ts - 3600) * 1000)},
                {"instId": "ETH-USDT-SWAP", "direction": "short", "openAvgPx": "1600", "closeAvgPx": "1620", "closeTotalPos": "1.0", "realizedPnl": "-2.0", "pnl": "-1.9", "fee": "-0.10", "fundingFee": "0.0", "pnlRatio": "-0.04", "type": "3", "cTime": "1699800000000", "uTime": str((now_ts - 7200) * 1000)},
            ]

            self.assertTrue(await mgr.reconcile_on_startup())
            self.assertEqual(ex.positions_history_calls, 1)

            # Throttle: calling reconcile again within 60s MUST NOT re-hit positions-history
            self.clock.now += 20.0
            r2 = await mgr.reconcile_and_process_cancellations()
            self.assertTrue(r2["reconciled"])
            self.assertEqual(ex.positions_history_calls, 1)

            # After 60s, soft-fail on timeout/500 keeps prior cache and reconciled=True
            self.clock.now += 45.0
            ex.queue_fault("GET:/api/v5/account/positions-history", asyncio.TimeoutError("hist timeout"))
            r3 = await mgr.reconcile_and_process_cancellations()
            self.assertTrue(r3["reconciled"])
            self.assertEqual(ex.positions_history_calls, 2)

            # Verify live dashboard snapshot & real KPIs
            snap = mgr.get_live_dashboard_snapshot()
            self.assertEqual(snap["tracking_mode"], "exchange_live")
            self.assertEqual(len(snap["open_positions"]), 3)
            self.assertEqual(len(snap["open_orders"]), 9)
            self.assertEqual(len(snap["closed_positions"]), 2)
            self.assertEqual(snap["recent_tracks"], [])
            self.assertEqual(snap["wallet"]["total_equity"], 104.55)
            self.assertEqual(snap["wallet"]["free_cash"], 67.73)
            self.assertEqual(snap["wallet"]["locked_margin"], 36.81)
            self.assertAlmostEqual(snap["wallet"]["unrealized_pnl"], -2.84, places=2)

            eth_pos = next(p for p in snap["open_positions"] if p["asset"] == "ETH")
            self.assertTrue(eth_pos["tracked"])
            self.assertEqual(eth_pos["timeframe"], "1h")
            self.assertTrue(eth_pos["be_sl_active"])
            self.assertEqual(eth_pos["be_sl_price"], "1561.81")
            self.assertEqual(eth_pos["tp_orders_count"], 2)

            m = snap["metrics"]
            self.assertAlmostEqual(m["net_pnl_usdt"], 4.0, places=4)
            self.assertAlmostEqual(m["total_fees_paid"], 0.30, places=4)
            self.assertAlmostEqual(m["avg_roi_margin_pct"], 4.0, places=2)
            self.assertEqual(m["win_count"], 1)
            self.assertEqual(m["loss_count"], 1)
            self.assertEqual(m["closed_count"], 2)
            self.assertEqual(m["win_rate_pct"], 50.0)
            self.assertAlmostEqual(m["profit_factor"], 3.0, places=4)
            self.assertAlmostEqual(m["expectancy_usdt"], 2.0, places=4)
            self.assertAlmostEqual(m["max_drawdown_usdt"], 2.0, places=4)
            self.assertEqual(m["liquidated_count"], 1)
            self.assertEqual(m["pending_expired_count"], 2)
            self.assertEqual([pt["cumulative_usdt"] for pt in m["equity_curve_usdt"]], [-2.0, 4.0])
            # BTC closed matched to CLOSED_EXCHANGE intent -> timeframe='4h'
            btc_closed = next(c for c in snap["closed_positions"] if c["asset"] == "BTC")
            self.assertEqual(btc_closed["timeframe"], "4h")

            # Filtering: asset=ETH, direction=BUY
            f_eth = mgr.get_live_dashboard_snapshot(asset="ETH", direction="BUY")
            self.assertEqual([p["asset"] for p in f_eth["open_positions"]], ["ETH"])
            self.assertEqual(len(f_eth["open_orders"]), 3)
            self.assertEqual(f_eth["closed_positions"], [])
            # Summary enriches /api/snapshot
            s_sum = mgr.get_status_summary()
            self.assertEqual(s_sum["max_active_positions"], 3)
            self.assertEqual(s_sum["open_positions_count"], 3)
            self.assertEqual(s_sum["open_orders_count"], 9)
            self.assertEqual(s_sum["in_use_margin_usdt"], "36.81")

            await mgr.close()

        asyncio.run(_run())

    def test_drift_detection_and_dashboard_server_live_vs_off_and_db_isolation(self) -> None:
        async def _run() -> None:
            mgr, ex = self._build_env(mode="LIVE", db_name="srv_live.db")
            assert mgr.store is not None
            mgr.store.claim_mode_owner("LIVE", now_ts=1_700_003_600)
            # Untracked BTC position on OKX -> DRIFT
            ex.custom_positions = [
                {"instId": "BTC-USDT-SWAP", "pos": "1", "posSide": "net", "mgnMode": "isolated", "avgPx": "45000", "markPx": "45100", "liqPx": "36000", "margin": "90", "upl": "1.0", "uplRatio": "0.01", "lever": "5", "cTime": "1700000000000", "uTime": "1700003600000"},
            ]
            ex.custom_pending_orders = []
            ex.custom_algo_orders = []
            await mgr.reconcile_on_startup()
            self.assertIn("BTC", mgr.get_status_summary()["halted_assets"])

            tracker = engine.SignalOutcomeTracker(db_path=str(Path(self._tmp.name) / "paper_trk.db"))
            adv = engine.TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("ETH", "1h", adv, candle_ts=1000)

            orch = object.__new__(engine.Orchestrator)
            orch.outcome_tracker = tracker
            orch.execution_manager = mgr
            orch._start_time = 1_700_000_000.0
            orch._latest_indicators = {}
            orch._latest_advice = {}
            orch._recent_signals = []
            orch._bufs = {}
            orch._tg = None
            orch._twelve = None
            orch._notifier = None

            srv = engine.DashboardServer(orch, "127.0.0.1", 8080)
            resp_live = await srv.handle_performance(_MockReq({"asset": "ALL", "tf": "ALL", "direction": "ALL"}))
            self.assertEqual(resp_live.status, 200)
            payload_live = json.loads(resp_live.text)
            self.assertEqual(payload_live["tracking_mode"], "exchange_live")
            self.assertEqual(payload_live["recent_tracks"], [])
            self.assertEqual(len(payload_live["open_positions"]), 1)
            self.assertFalse(payload_live["open_positions"][0]["tracked"])
            self.assertIn("BTC", payload_live["halted_assets"])

            # /api/snapshot exposes real wallet telemetry in execution_summary
            resp_snap = await srv.handle_snapshot(_MockReq())
            self.assertEqual(resp_snap.status, 200)
            snap_json = json.loads(resp_snap.text)
            self.assertEqual(snap_json["execution_summary"]["open_positions_count"], 1)
            self.assertEqual(snap_json["execution_summary"]["last_equity_usdt"], "100")

            # DB owner mismatch fails closed (503, empty positions, no leak)
            mgr._db_owner_confirmed_mismatch = True
            mgr._db_owner_error = "DB owned by mode=TESTNET, expected=LIVE"
            resp_bad = await srv.handle_performance(_MockReq())
            self.assertEqual(resp_bad.status, 503)
            bad_json = json.loads(resp_bad.text)
            self.assertFalse(bad_json["summary_available"])
            self.assertEqual(bad_json["open_positions"], [])
            await mgr.close()

            # OFF mode keeps Paper Simulator response untouched
            orch_off = object.__new__(engine.Orchestrator)
            orch_off.outcome_tracker = tracker
            orch_off.execution_manager = None
            orch_off._bufs = {}
            orch_off._latest_indicators = {}
            srv_off = engine.DashboardServer(orch_off, "127.0.0.1", 8080)
            resp_off = await srv_off.handle_performance(_MockReq())
            self.assertEqual(resp_off.status, 200)
            off_json = json.loads(resp_off.text)
            self.assertEqual(off_json["tracking_mode"], "paper_forward_test")

        asyncio.run(_run())

    def test_dashboard_html_has_live_tables_xss_escape_and_valid_js(self) -> None:
        html = engine.render_dashboard_html()
        for token in (
            "escapeHtml",
            "liveOpenPositionsSection",
            "liveOpenPositionsTbody",
            "liveOpenOrdersSection",
            "liveOpenOrdersTbody",
            "liveClosedPositionsSection",
            "liveClosedPositionsTbody",
            "liveExchangeInfoBar",
            "liveDriftAlert",
            "paperTracksSection",
            "renderLiveOpenPositions",
            "renderLiveOpenOrders",
            "renderLiveClosedPositions",
            "renderEquitySvgUsdt",
            "query.set('direction', perfFilters.dir)",
        ):
            self.assertIn(token, html)

        # Verify inline JS parses cleanly when node is available
        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S | re.I)
            self.assertTrue(len(scripts) >= 1)
            js_code = scripts[-1]
            js_path = Path(self._tmp.name) / "dashboard_check.js"
            js_path.write_text(js_code, encoding="utf-8")
            proc = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, msg=f"node --check failed: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
