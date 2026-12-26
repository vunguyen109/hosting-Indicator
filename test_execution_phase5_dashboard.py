"""Offline deterministic tests for Phase 5: Live OKX API Dashboard replacing Paper Simulator display."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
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
        self.include_frozen_bal: bool = True
        self.extra_bal_fields: dict[str, Any] = {}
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

        if method.upper() == "GET" and path == "/api/v5/account/balance" and (self.custom_frozen_bal is not None or self.extra_bal_fields):
            self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body_str})
            fault = self._pop_fault("GET:/api/v5/account/balance")
            if isinstance(fault, BaseException):
                raise fault
            if isinstance(fault, tuple):
                return fault
            detail: dict[str, Any] = {
                "ccy": "USDT",
                "availBal": self.usdt_avail,
                "eq": self.usdt_eq,
                **self.extra_bal_fields,
            }
            if self.include_frozen_bal and self.custom_frozen_bal is not None:
                detail["frozenBal"] = self.custom_frozen_bal
            return 200, {"code": "0", "msg": "", "data": [{"totalEq": self.usdt_eq, "details": [detail]}]}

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
    entry_filled_sz: str | None = None,
    with_entry_order: bool | None = None,
    pos_side: str | None = None,
    td_mode: str = "isolated",
    inst_id_override: str | None = None,
) -> str:
    req = SignalIntentRequest(asset, tf, direction, "now", sig_ts, Decimal(planned_entry))
    sig_key = make_signal_key(asset, tf, sig_ts, direction)
    inst_id = inst_id_override or {
        "BTC": "BTC-USDT-SWAP",
        "ETH": "ETH-USDT-SWAP",
        "XAU": "XAU-USDT-SWAP",
        "XAG": "XAG-USDT-SWAP",
        "WTI": "CL-USDT-SWAP",
        "BRENT": "BZ-USDT-SWAP",
    }[asset]
    side = "buy" if direction == "BUY" else "sell"
    opp_side = "sell" if direction == "BUY" else "buy"
    include_entry = (
        with_entry_order
        if with_entry_order is not None
        else status in (IntentStatus.FILLED.value, IntentStatus.PARTIALLY_FILLED.value, IntentStatus.CLOSED_EXCHANGE.value)
    )
    eff_filled = entry_sz if entry_filled_sz is None else entry_filled_sz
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
            "pos_side": pos_side,
            "ord_type": "market",
            "td_mode": td_mode,
            "sz": entry_sz,
            "filled_sz": eff_filled,
            "avg_px": planned_entry,
            "exchange_state": "filled" if Decimal(eff_filled) > 0 else "canceled",
        } if include_entry else None,
    )
    if include_entry and store.get_entry_order(sig_key) is None:
        store.upsert_child_order(
            intent_id=intent.intent_id,
            signal_key=sig_key,
            role="ENTRY",
            order_data={
                "inst_id": inst_id,
                "cl_ord_id": make_client_order_id(sig_key, "ENTRY"),
                "side": side,
                "pos_side": pos_side,
                "ord_type": "market",
                "td_mode": td_mode,
                "sz": entry_sz,
                "filled_sz": eff_filled,
                "avg_px": planned_entry,
                "exchange_state": "filled" if Decimal(eff_filled) > 0 else "canceled",
            },
            now_ts=now_ts,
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
                "pos_side": pos_side,
                "ord_type": "limit",
                "td_mode": td_mode,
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
                "pos_side": pos_side,
                "ord_type": "conditional",
                "td_mode": td_mode,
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

    def test_r1_positions_history_headers_limit_envelope_and_http200_redaction(self) -> None:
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

            # Major 1: HTTP 200 code="0" data=[1] returns exact INVALID_POSITIONS_HISTORY_DATA
            live_ex.queue_fault(
                "GET:/api/v5/account/positions-history",
                (200, {"code": "0", "msg": "", "data": [1]}),
            )
            bad_resp = await live_client.get_positions_history(limit=0)
            self.assertFalse(bad_resp.ok)
            self.assertEqual(bad_resp.http_status, 200)
            self.assertEqual(bad_resp.msg, "INVALID_POSITIONS_HISTORY_DATA")
            self.assertEqual(live_ex.positions_history_queries[-1]["limit"], ["1"])

            # Major 2: HTTP 200 business error with secret marker in BOTH code and msg -> redacted in response & log
            live_ex.queue_fault(
                "GET:/api/v5/account/positions-history",
                (200, {"code": f"ERR_{live_creds.api_secret}", "msg": f"boom {live_creds.api_secret}", "data": []}),
            )
            err_resp = await live_client.get_positions_history()
            self.assertFalse(err_resp.ok)
            self.assertNotIn(live_creds.api_secret, err_resp.code)
            self.assertNotIn(live_creds.api_secret, err_resp.msg)
            await live_client.close()

            # Manager log redaction check for HTTP 200 business error code & msg
            mgr, ex = self._build_env(mode="LIVE", db_name="redact_log.db")
            assert mgr.store is not None
            mgr.store.claim_mode_owner("LIVE", now_ts=1_700_003_600)
            ex.custom_positions = []
            ex.custom_pending_orders = []
            ex.custom_algo_orders = []
            secret_tok = _make_live_creds().api_secret
            ex.queue_fault(
                "GET:/api/v5/account/positions-history",
                (200, {"code": f"BAD_{secret_tok}", "msg": f"fail {secret_tok}", "data": []}),
            )
            with self.assertLogs("IndicatorEngine.Execution.Manager", level="WARNING") as cm:
                self.assertTrue(await mgr.reconcile_on_startup())
            joined_logs = "\n".join(cm.output)
            self.assertIn("Positions history unavailable", joined_logs)
            self.assertNotIn(secret_tok, joined_logs)
            await mgr.close()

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

    def test_r2_reconcile_cache_throttle_frozen_bal_non_usdt_types_fees_fill_rate_and_matching(self) -> None:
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
            # Closed & expired DB intents + REJECTED_SET_LEVERAGE_FAILED (no ENTRY order -> excluded from fill rate)
            _seed_intent_and_orders(mgr.store, "BTC", "4h", "BUY", 1_699_900_000, IntentStatus.CLOSED_EXCHANGE.value, "45000", now_ts - 3600)
            _seed_intent_and_orders(mgr.store, "XAG", "1h", "BUY", 1_699_910_000, IntentStatus.CANCELLED_EXPIRED.value, "50", now_ts - 3600, with_entry_order=True, entry_filled_sz="0")
            _seed_intent_and_orders(mgr.store, "BRENT", "4h", "SELL", 1_699_920_000, IntentStatus.CANCELLED_INVALIDATED.value, "88", now_ts - 3600, with_entry_order=True, entry_filled_sz="0")
            # Leverage failure without ENTRY order must NOT lower fill rate
            mgr.store.record_intent_with_slot_check(
                SignalIntentRequest("BTC", "1h", "SELL", "now", 1_699_930_000, Decimal("45000")),
                proposed_status=IntentStatus.REJECTED_EXCHANGE.value,
                reason_code="REJECTED_SET_LEVERAGE_FAILED",
                order_plan=None,
                details={},
                max_active_positions=10,
                now_ts=now_ts - 3600,
                reject_status=IntentStatus.REJECTED_PREFLIGHT.value,
            )

            ex.usdt_eq = "104.55"
            ex.usdt_avail = "67.73"
            ex.custom_frozen_bal = "36.81"
            ex.custom_positions = [
                {"instId": "ETH-USDT-SWAP", "ccy": "USDT", "pos": "3", "posSide": "net", "mgnMode": "isolated", "avgPx": "1561.81", "markPx": "1580.29", "liqPx": "1255.10", "margin": "9.37", "upl": "0.55", "uplRatio": "0.0591", "lever": "5", "cTime": "1700000000000", "uTime": "1700003600000"},
                {"instId": "CL-USDT-SWAP", "ccy": "USDT", "pos": "9", "posSide": "net", "mgnMode": "isolated", "avgPx": "83.89", "markPx": "81.06", "liqPx": "67.42", "margin": "15.10", "upl": "-2.55", "uplRatio": "-0.1687", "lever": "5", "cTime": "1700000100000", "uTime": "1700003600000"},
                {"instId": "XAU-USDT-SWAP", "ccy": "USDT", "pos": "-2.1", "posSide": "net", "mgnMode": "isolated", "avgPx": "3607.6", "markPx": "3647.3", "liqPx": "4310.9", "margin": "15.17", "upl": "-0.84", "uplRatio": "-0.0551", "lever": "5", "cTime": "1700000200000", "uTime": "1700003600000"},
                # Non-USDT inverse SWAP must stay OUT of USDT KPIs/margin/UPL
                {"instId": "BTC-USD-SWAP", "ccy": "BTC", "pos": "1", "posSide": "net", "mgnMode": "isolated", "avgPx": "45000", "markPx": "46000", "liqPx": "36000", "margin": "0.5", "upl": "0.02", "uplRatio": "0.04", "lever": "5", "cTime": "1700000200000", "uTime": "1700003600000"},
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
            # OKX type 2 (full close), 3 (full liq), 6 (full ADL); type 1/4/5 (partial) & non-USDT must be excluded from KPIs
            ex.positions_history_rows = [
                {"instId": "BTC-USDT-SWAP", "ccy": "USDT", "direction": "long", "openAvgPx": "45000", "closeAvgPx": "46000", "closeTotalPos": "0.1", "realizedPnl": "6.0", "pnl": "6.2", "fee": "-0.15", "fundingFee": "-0.05", "pnlRatio": "0.12", "type": "2", "cTime": "1699900000000", "uTime": str((now_ts - 3600) * 1000)},
                {"instId": "ETH-USDT-SWAP", "ccy": "USDT", "direction": "short", "openAvgPx": "1600", "closeAvgPx": "1620", "closeTotalPos": "1.0", "realizedPnl": "-2.0", "pnl": "-1.9", "fee": "-0.10", "fundingFee": "0.0", "pnlRatio": "-0.04", "type": "3", "cTime": "1699800000000", "uTime": str((now_ts - 7200) * 1000)},
                {"instId": "XAU-USDT-SWAP", "ccy": "USDT", "direction": "long", "openAvgPx": "3500", "closeAvgPx": "3500", "closeTotalPos": "0.5", "realizedPnl": "0.0", "pnl": "0.0", "fee": "0.12", "fundingFee": "0.03", "pnlRatio": "0.0", "type": "6", "cTime": "1699700000000", "uTime": str((now_ts - 10800) * 1000)},
                # Partial close/liq/ADL & non-USDT -> excluded from closed_count & KPIs
                {"instId": "BTC-USDT-SWAP", "ccy": "USDT", "direction": "long", "realizedPnl": "99", "type": "1", "uTime": str((now_ts - 1000) * 1000)},
                {"instId": "BTC-USDT-SWAP", "ccy": "USDT", "direction": "long", "realizedPnl": "-99", "type": "4", "uTime": str((now_ts - 1000) * 1000)},
                {"instId": "BTC-USDT-SWAP", "ccy": "USDT", "direction": "long", "realizedPnl": "99", "type": "5", "uTime": str((now_ts - 1000) * 1000)},
                {"instId": "BTC-USD-SWAP", "ccy": "BTC", "direction": "long", "realizedPnl": "0.001", "type": "2", "uTime": str((now_ts - 1000) * 1000)},
            ]

            self.assertTrue(await mgr.reconcile_on_startup())
            self.assertEqual(ex.positions_history_calls, 1)

            # Major 3: Within 60s without closes -> throttled
            self.clock.now += 20.0
            self.assertTrue((await mgr.reconcile_and_process_cancellations())["reconciled"])
            self.assertEqual(ex.positions_history_calls, 1)

            # Major 3: Timeout at t+60s updates attempt ts, retains cached closed_positions immediately, and t+61s MUST NOT retry
            self.clock.now += 45.0
            ex.queue_fault("GET:/api/v5/account/positions-history", asyncio.TimeoutError("hist timeout"))
            self.assertTrue((await mgr.reconcile_and_process_cancellations())["reconciled"])
            self.assertEqual(ex.positions_history_calls, 2)
            cached_after_to = mgr.get_live_dashboard_snapshot()
            self.assertEqual(len(cached_after_to["closed_positions"]), 3)
            self.assertAlmostEqual(cached_after_to["metrics"]["net_pnl_usdt"], 4.0, places=4)
            self.clock.now += 1.0
            self.assertTrue((await mgr.reconcile_and_process_cancellations())["reconciled"])
            self.assertEqual(ex.positions_history_calls, 2)

            # Major 3: Immediate refresh when closed_positions > 0 within 60s window
            async with mgr._get_lock():
                await mgr._reconcile_exchange_locked(summary={"closed_positions": 1})
            self.assertEqual(ex.positions_history_calls, 3)

            snap = mgr.get_live_dashboard_snapshot()
            self.assertEqual(snap["tracking_mode"], "exchange_live")
            self.assertEqual(len(snap["open_positions"]), 3)
            self.assertEqual(len(snap["non_usdt_positions"]), 1)
            self.assertEqual(snap["non_usdt_positions"][0]["inst_id"], "BTC-USD-SWAP")
            self.assertEqual(snap["non_usdt_positions_count"], 1)
            self.assertEqual(len(snap["open_orders"]), 9)
            self.assertEqual(len(snap["closed_positions"]), 3)
            self.assertEqual(len(snap["partial_closed_positions"]), 4)
            self.assertEqual(snap["recent_tracks"], [])
            self.assertEqual(snap["wallet"]["total_equity"], 104.55)
            self.assertEqual(snap["wallet"]["free_cash"], 67.73)
            self.assertEqual(snap["wallet"]["locked_margin"], 36.81)
            self.assertAlmostEqual(snap["wallet"]["unrealized_pnl"], -2.84, places=2)
            self.assertFalse(snap["balance_stale"])
            ok_bal_ts = snap["last_balance_sync_ts"]
            self.assertGreater(ok_bal_ts, 0)

            eth_pos = next(p for p in snap["open_positions"] if p["asset"] == "ETH")
            self.assertTrue(eth_pos["tracked"])
            self.assertTrue(eth_pos["be_sl_verified"])
            self.assertTrue(eth_pos["be_sl_active"])
            self.assertEqual(eth_pos["be_sl_price"], "1561.81")
            self.assertEqual(eth_pos["tp_orders_count"], 2)

            m = snap["metrics"]
            self.assertAlmostEqual(m["net_pnl_usdt"], 4.0, places=4)
            # Rebate (+0.12 fee, +0.03 funding) MUST NOT inflate total_fees_paid -> only 0.15+0.05+0.10 = 0.30
            self.assertAlmostEqual(m["total_fees_paid"], 0.30, places=4)
            self.assertAlmostEqual(m["net_fees_usdt"], -0.15, places=4)
            self.assertEqual(m["win_count"], 1)
            self.assertEqual(m["loss_count"], 1)
            self.assertEqual(m["closed_count"], 3)
            self.assertAlmostEqual(m["win_rate_pct"], 33.33, places=2)
            self.assertAlmostEqual(m["profit_factor"], 3.0, places=4)
            self.assertAlmostEqual(m["max_drawdown_usdt"], 2.0, places=4)
            self.assertEqual(m["liquidated_count"], 1)
            self.assertEqual(m["pending_expired_count"], 2)
            # Fill rate: 6 intents with ENTRY orders (ETH, WTI, XAU, BTC closed = 4 filled; XAG, BRENT = 0) -> 66.67%
            self.assertAlmostEqual(m["entry_fill_rate_pct"], 66.67, places=2)
            self.assertEqual([pt["cumulative_usdt"] for pt in m["equity_curve_usdt"]], [0.0, -2.0, 4.0])
            btc_closed = next(c for c in snap["closed_positions"] if c["asset"] == "BTC")
            self.assertEqual(btc_closed["timeframe"], "4h")

            # Restored asset + direction filter check (ETH BUY across multi-asset sample)
            f_eth = mgr.get_live_dashboard_snapshot(asset="ETH", direction="BUY")
            self.assertEqual([p["asset"] for p in f_eth["open_positions"]], ["ETH"])
            self.assertEqual(len(f_eth["open_orders"]), 3)
            self.assertEqual(f_eth["closed_positions"], [])
            self.assertEqual(f_eth["metrics"]["closed_count"], 0)
            self.assertEqual(f_eth["metrics"]["net_pnl_usdt"], 0.0)
            self.assertAlmostEqual(f_eth["metrics"]["entry_fill_rate_pct"], 100.0, places=2)

            # Timeframe filtering: tf=4h returns BTC closed + BRENT expired only
            f_4h = mgr.get_live_dashboard_snapshot(timeframe="4h")
            self.assertEqual(f_4h["metrics"]["closed_count"], 1)
            self.assertEqual(f_4h["closed_positions"][0]["asset"], "BTC")
            self.assertEqual(f_4h["metrics"]["pending_expired_count"], 1)

            # Major 4: frozenBal="0" must be honored (NOT overridden with margin sum); missing frozenBal ignores imr/ordFrozen
            ex.custom_frozen_bal = "0"
            await mgr.reconcile_and_process_cancellations()
            self.assertEqual(mgr.get_live_dashboard_snapshot()["wallet"]["locked_margin"], 0.0)
            ex.include_frozen_bal = False
            ex.extra_bal_fields = {"imr": "99", "ordFrozen": "88"}
            await mgr.reconcile_and_process_cancellations()
            # Sum of USDT position margins only: 9.37 + 15.10 + 15.17 = 39.64 (excludes BTC-USD-SWAP 0.5)
            self.assertAlmostEqual(mgr.get_live_dashboard_snapshot()["wallet"]["locked_margin"], 39.64, places=2)

            # Major 4 (Round 2): Balance timeout keeps last_balance_sync_ts & flags balance_stale=True
            ok_bal_ts = mgr.get_live_dashboard_snapshot()["last_balance_sync_ts"]
            self.clock.now += 60.0
            ex.queue_fault("GET:/api/v5/account/balance", asyncio.TimeoutError("bal timeout"))
            r_bal_err = await mgr.reconcile_and_process_cancellations()
            self.assertFalse(r_bal_err["reconciled"])
            stale_snap = mgr.get_live_dashboard_snapshot()
            self.assertTrue(stale_snap["balance_stale"])
            self.assertEqual(stale_snap["last_balance_sync_ts"], ok_bal_ts)
            self.assertTrue(mgr.get_status_summary()["balance_stale"])
            self.assertEqual(mgr.get_status_summary()["last_balance_sync_ts"], ok_bal_ts)
            self.assertEqual(stale_snap["wallet"]["total_equity"], 104.55)
            self.assertEqual(stale_snap["wallet"]["free_cash"], 67.73)
            self.assertAlmostEqual(stale_snap["wallet"]["locked_margin"], 39.64, places=2)

            # Major 1 (Round 3): In net_mode, BE_SL conditional order with SAME side ("buy" for LONG) MUST NOT verify
            ex.custom_algo_orders[0]["side"] = "buy"
            await mgr.reconcile_and_process_cancellations()
            bad_side_snap = mgr.get_live_dashboard_snapshot()
            eth_bad_side = next(p for p in bad_side_snap["open_positions"] if p["asset"] == "ETH")
            self.assertFalse(eth_bad_side["be_sl_active"])
            self.assertFalse(eth_bad_side["be_sl_verified"])
            self.assertIsNone(eth_bad_side["be_sl_price"])
            self.assertEqual(eth_bad_side["be_sl_planned_price"], "1561.81")
            ex.custom_algo_orders[0]["side"] = "sell"

            await mgr.close()

        asyncio.run(_run())

    def test_r2_major7_strict_matching_hedge_mode_and_wal_sidecars(self) -> None:
        async def _run() -> None:
            # 1) WAL sidecar check: closed WAL DB must NOT materialize -wal/-shm during _ro reads
            wal_dir = Path(self._tmp.name) / "wal_check"
            wal_dir.mkdir()
            wal_db = str(wal_dir / "closed.db")
            st = ExecutionStore(wal_db)
            st.claim_mode_owner("LIVE", now_ts=1_700_003_600)
            _seed_intent_and_orders(st, "ETH", "1h", "BUY", 1_700_000_000, IntentStatus.FILLED.value, "1500", 1_700_003_600, entry_sz="2")
            # Ensure clean checkpointed WAL with no sidecars
            c = sqlite3.connect(wal_db)
            c.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            c.close()
            for ext in ("-wal", "-shm"):
                p = Path(wal_db + ext)
                if p.exists():
                    p.unlink()
            before_files = sorted(os.listdir(wal_dir))
            self.assertEqual(len(st.list_recent_intents_ro(10)), 1)
            self.assertEqual(len(st.list_all_intents_ro()), 1)
            self.assertEqual(len(st.list_intents_by_statuses_ro((IntentStatus.FILLED.value,))), 1)
            self.assertEqual(len(st.list_orders_ro()), 1)
            ok_s, _, _, _ = st.read_dashboard_snapshot_ro("LIVE")
            self.assertTrue(ok_s)
            self.assertEqual(sorted(os.listdir(wal_dir)), before_files)

            # Active WAL DB with uncheckpointed row MUST still be visible
            conn_w = sqlite3.connect(wal_db)
            conn_w.execute("PRAGMA journal_mode=WAL;")
            conn_w.execute(
                "INSERT INTO execution_intents (signal_key, asset, timeframe, direction, entry_type, signal_candle_ts, planned_entry, status, created_at_ts, updated_at_ts) "
                "VALUES ('BTC:1h:1700001000:BUY', 'BTC', '1h', 'BUY', 'now', 1700001000, '45000', 'CLOSED_EXCHANGE', 1700003600, 1700003600);"
            )
            conn_w.commit()
            try:
                ok_live, _, i_live, _ = st.read_dashboard_snapshot_ro("LIVE")
                self.assertTrue(ok_live)
                self.assertEqual(len(i_live), 2)
            finally:
                conn_w.close()

            # 2) Strict matching: LONG tracked + SHORT drift on same asset do NOT share TP;
            #    unfilled CANCEL_PENDING is NOT tracked; hedge-mode Sell TP (posSide=long, reduceOnly=false) filters under BUY
            mgr, ex = self._build_env(mode="LIVE", db_name="strict_match.db")
            assert mgr.store is not None
            mgr.store.claim_mode_owner("LIVE", now_ts=1_700_003_600)
            now_ts = int(self.clock.now)
            ek_long = _seed_intent_and_orders(
                mgr.store, "ETH", "1h", "BUY", 1_700_000_000, IntentStatus.FILLED.value, "1500", now_ts,
                tp_orders=[("TP1_G0", "1520", "1")], entry_sz="2", pos_side="long",
            )
            # Unfilled CANCEL_PENDING on BTC must NOT match open BTC position
            _seed_intent_and_orders(
                mgr.store, "BTC", "1h", "BUY", 1_700_000_000, IntentStatus.CANCEL_PENDING.value, "45000", now_ts,
                entry_sz="1", entry_filled_sz="0", with_entry_order=True,
            )
            mgr._last_exchange_positions = [
                {"inst_id": "ETH-USDT-SWAP", "asset": "ETH", "ccy": "USDT", "is_usdt_margined": True, "direction": "BUY", "pos_side": "long", "mgn_mode": "isolated", "size_contracts": "2", "avg_px": "1500", "mark_px": "1505", "liq_px": "1200", "margin": "6", "upl": "1", "upl_ratio_pct": 1.0, "lever": "5", "c_time_ms": 1700000000000, "u_time_ms": 1700003600000},
                {"inst_id": "ETH-USDT-SWAP", "asset": "ETH", "ccy": "USDT", "is_usdt_margined": True, "direction": "SELL", "pos_side": "short", "mgn_mode": "isolated", "size_contracts": "1", "avg_px": "1510", "mark_px": "1505", "liq_px": "1800", "margin": "3", "upl": "0.5", "upl_ratio_pct": 1.0, "lever": "5", "c_time_ms": 1700000000000, "u_time_ms": 1700003600000},
                {"inst_id": "BTC-USDT-SWAP", "asset": "BTC", "ccy": "USDT", "is_usdt_margined": True, "direction": "BUY", "pos_side": "net", "mgn_mode": "isolated", "size_contracts": "1", "avg_px": "45000", "mark_px": "45100", "liq_px": "36000", "margin": "9", "upl": "1", "upl_ratio_pct": 1.0, "lever": "5", "c_time_ms": 1700000000000, "u_time_ms": 1700003600000},
            ]
            mgr._last_exchange_pending_orders = [
                {"order_kind": "limit", "ord_id": "t1", "cl_ord_id": make_client_order_id(ek_long, "TP1_G0"), "inst_id": "ETH-USDT-SWAP", "asset": "ETH", "side": "sell", "pos_side": "long", "ord_type": "limit", "px": "1520", "trigger_px": None, "sz": "1", "filled_sz": "0", "reduce_only": False, "state": "live", "c_time_ms": 1700000100000, "created_at_str": ""},
            ]
            snap = mgr.get_live_dashboard_snapshot()
            eth_long = next(p for p in snap["open_positions"] if p["asset"] == "ETH" and p["direction"] == "BUY")
            eth_short = next(p for p in snap["open_positions"] if p["asset"] == "ETH" and p["direction"] == "SELL")
            btc_pos = next(p for p in snap["open_positions"] if p["asset"] == "BTC")
            self.assertTrue(eth_long["tracked"])
            self.assertEqual(eth_long["tp_orders_count"], 1)
            self.assertFalse(eth_short["tracked"])
            self.assertEqual(eth_short["tp_orders_count"], 0)
            self.assertFalse(btc_pos["tracked"])
            self.assertEqual(len(mgr.get_live_dashboard_snapshot(direction="BUY")["open_orders"]), 1)
            self.assertEqual(len(mgr.get_live_dashboard_snapshot(direction="SELL")["open_orders"]), 0)

            # Major 2 (Round 2): BE SL verified strictly against live conditional order (trigger 1510 overrides DB 1500;
            # DB-only BE SL without live conditional order reports be_sl_verified=False & be_sl_planned_price="1500")
            mgr.store.update_position_state(ek_long, {"be_sl_active": True, "be_sl_price": "1500"}, now_ts=now_ts)
            snap_no_cond = mgr.get_live_dashboard_snapshot()
            eth_no_cond = next(p for p in snap_no_cond["open_positions"] if p["asset"] == "ETH" and p["direction"] == "BUY")
            self.assertFalse(eth_no_cond["be_sl_active"])
            self.assertFalse(eth_no_cond["be_sl_verified"])
            self.assertIsNone(eth_no_cond["be_sl_price"])
            self.assertEqual(eth_no_cond["be_sl_planned_price"], "1500")

            ek_intent = mgr.store.get_intent_by_signal_key(ek_long)
            assert ek_intent is not None
            mgr.store.upsert_child_order(
                intent_id=ek_intent.intent_id,
                signal_key=ek_long,
                role="BE_SL",
                order_data={
                    "inst_id": "ETH-USDT-SWAP",
                    "cl_ord_id": make_client_order_id(ek_long, "BE_SL"),
                    "side": "sell",
                    "pos_side": "long",
                    "ord_type": "conditional",
                    "td_mode": "isolated",
                    "px": "1510",
                    "sz": "2",
                    "exchange_state": "live",
                },
                now_ts=now_ts,
            )
            # Wrong closing side ("buy" for LONG position) MUST remain unverified
            mgr._last_exchange_pending_orders.append({
                "order_kind": "conditional", "ord_id": "a_be", "cl_ord_id": make_client_order_id(ek_long, "BE_SL"),
                "inst_id": "ETH-USDT-SWAP", "asset": "ETH", "side": "buy", "pos_side": "long",
                "ord_type": "conditional", "px": "MARKET", "trigger_px": "1510", "sz": "2",
                "filled_sz": "0", "reduce_only": True, "state": "live", "c_time_ms": 1700000200000, "created_at_str": "",
            })
            snap_bad_side = mgr.get_live_dashboard_snapshot()
            eth_bad = next(p for p in snap_bad_side["open_positions"] if p["asset"] == "ETH" and p["direction"] == "BUY")
            self.assertFalse(eth_bad["be_sl_active"])
            self.assertFalse(eth_bad["be_sl_verified"])
            self.assertIsNone(eth_bad["be_sl_price"])
            self.assertEqual(eth_bad["be_sl_planned_price"], "1500")

            # Valid opposite closing side ("sell" for LONG position) verifies trigger 1510
            mgr._last_exchange_pending_orders[-1]["side"] = "sell"
            snap_with_cond = mgr.get_live_dashboard_snapshot()
            eth_cond = next(p for p in snap_with_cond["open_positions"] if p["asset"] == "ETH" and p["direction"] == "BUY")
            self.assertTrue(eth_cond["be_sl_active"])
            self.assertTrue(eth_cond["be_sl_verified"])
            self.assertEqual(eth_cond["be_sl_price"], "1510")
            await mgr.close()

        asyncio.run(_run())

    def test_r3_endpoints_live_zero_paper_real_db_isolation_and_off_defaults(self) -> None:
        async def _run() -> None:
            tracker = engine.SignalOutcomeTracker(db_path=str(Path(self._tmp.name) / "paper_trk.db"))
            adv = engine.TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("ETH", "1h", adv, candle_ts=1000)

            # 1) LIVE with 3 real positions -> /api/snapshot AND /api/performance return 0 Paper rows
            mgr, ex = self._build_env(mode="LIVE", db_name="srv_live.db")
            assert mgr.store is not None
            mgr.store.claim_mode_owner("LIVE", now_ts=1_700_003_600)
            ex.custom_positions = [
                {"instId": "BTC-USDT-SWAP", "ccy": "USDT", "pos": "1", "posSide": "net", "mgnMode": "isolated", "avgPx": "45000", "markPx": "45100", "liqPx": "36000", "margin": "9", "upl": "1.0", "uplRatio": "0.01", "lever": "5", "cTime": "1700000000000", "uTime": "1700003600000"},
                {"instId": "ETH-USDT-SWAP", "ccy": "USDT", "pos": "1", "posSide": "net", "mgnMode": "isolated", "avgPx": "1500", "markPx": "1510", "liqPx": "1200", "margin": "6", "upl": "1.0", "uplRatio": "0.01", "lever": "5", "cTime": "1700000000000", "uTime": "1700003600000"},
                {"instId": "XAU-USDT-SWAP", "ccy": "USDT", "pos": "-1", "posSide": "net", "mgnMode": "isolated", "avgPx": "3600", "markPx": "3610", "liqPx": "4300", "margin": "15", "upl": "-1.0", "uplRatio": "-0.01", "lever": "5", "cTime": "1700000000000", "uTime": "1700003600000"},
            ]
            ex.custom_pending_orders = []
            ex.custom_algo_orders = []
            await mgr.reconcile_on_startup()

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
            snap_live = json.loads((await srv.handle_snapshot(_MockReq())).text)
            self.assertIsNone(snap_live["tracker_summary"])
            self.assertEqual(snap_live["active_tracks"], [])
            self.assertEqual(snap_live["execution_summary"]["open_positions_count"], 3)
            perf_live = json.loads((await srv.handle_performance(_MockReq())).text)
            self.assertEqual(perf_live["tracking_mode"], "exchange_live")
            self.assertEqual(len(perf_live["open_positions"]), 3)
            self.assertEqual(perf_live["recent_tracks"], [])
            # Restored halted_assets drift assertion (all 3 mock positions have no DB intent)
            self.assertEqual(sorted(perf_live["halted_assets"]), ["BTC", "ETH", "XAU"])
            self.assertEqual(sorted(snap_live["execution_summary"]["halted_assets"]), ["BTC", "ETH", "XAU"])
            await mgr.close()

            # 2) REAL cross-owner DB file (TESTNET DB opened by LIVE) -> 503 degraded;
            #    and unarmed LIVE direct call to get_live_dashboard_snapshot() -> degraded
            tn_db = str(Path(self._tmp.name) / "real_tn_owner.db")
            ExecutionStore(tn_db).claim_mode_owner("TESTNET", now_ts=1_700_003_600)
            pub, _ = _make_offline_okx_client(self.clock)
            live_on_tn = ExecutionManager(_make_live_config(db_path=tn_db), okx_client=pub, clock=self.clock)
            orch.execution_manager = live_on_tn
            resp_cross = await srv.handle_performance(_MockReq())
            self.assertEqual(resp_cross.status, 503)
            self.assertFalse(json.loads(resp_cross.text)["summary_available"])
            await live_on_tn.close()

            live_owned_db = str(Path(self._tmp.name) / "live_owned_unarmed.db")
            ExecutionStore(live_owned_db).claim_mode_owner("LIVE", now_ts=1_700_003_600)
            unarmed_live = ExecutionManager(_make_live_config(db_path=live_owned_db, live_armed=False), okx_client=pub, clock=self.clock)
            self.assertFalse(unarmed_live.get_live_dashboard_snapshot()["summary_available"])
            await unarmed_live.close()

            # 3) Unowned DB with only CLOSED_EXCHANGE opened by TESTNET -> BOTH /api/performance (503) AND /api/snapshot degraded
            unowned_db = str(Path(self._tmp.name) / "unowned_closed.db")
            _seed_intent_and_orders(
                ExecutionStore(unowned_db), "BTC", "4h", "BUY", 1_699_900_000, IntentStatus.CLOSED_EXCHANGE.value, "45000", 1_700_003_600
            )
            tn_on_unowned = ExecutionManager(
                ExecutionConfig.from_config_and_env(
                    {"EXECUTION_MODE": "TESTNET", "EXECUTION_DB_PATH": unowned_db, "EXECUTION_EQUITY_USDT": "100.0"},
                    env={},
                ),
                okx_client=pub,
                clock=self.clock,
            )
            orch.execution_manager = tn_on_unowned
            resp_unowned = await srv.handle_performance(_MockReq())
            self.assertEqual(resp_unowned.status, 503)
            self.assertFalse(json.loads(resp_unowned.text)["summary_available"])
            snap_unowned = json.loads((await srv.handle_snapshot(_MockReq())).text)
            self.assertFalse(snap_unowned["execution_summary"]["summary_available"])
            self.assertIsNone(snap_unowned["execution_summary"]["active_slot_count"])
            await tn_on_unowned.close()

            # 4) OFF mode keeps Paper snapshot & default limit=20
            orch_off = object.__new__(engine.Orchestrator)
            orch_off.outcome_tracker = tracker
            orch_off.execution_manager = None
            orch_off._start_time = 1_700_000_000.0
            orch_off._latest_indicators = {}
            orch_off._latest_advice = {}
            orch_off._recent_signals = []
            orch_off._bufs = {}
            orch_off._tg = None
            orch_off._twelve = None
            orch_off._notifier = None
            srv_off = engine.DashboardServer(orch_off, "127.0.0.1", 8080)
            snap_off = json.loads((await srv_off.handle_snapshot(_MockReq())).text)
            self.assertIsNotNone(snap_off["tracker_summary"])
            self.assertEqual(len(snap_off["active_tracks"]), 1)

            seen_limits: list[int] = []
            orig_get_recent = tracker.get_recent_tracks

            def _spy_recent(*a: Any, **kw: Any) -> Any:
                seen_limits.append(int(kw.get("limit", -1)))
                return orig_get_recent(*a, **kw)

            tracker.get_recent_tracks = _spy_recent  # type: ignore[method-assign]
            try:
                off_perf = json.loads((await srv_off.handle_performance(_MockReq())).text)
                self.assertEqual(off_perf["tracking_mode"], "paper_forward_test")
                off_perf_bad = json.loads((await srv_off.handle_performance(_MockReq({"limit": "bad"}))).text)
                self.assertEqual(off_perf_bad["tracking_mode"], "paper_forward_test")
            finally:
                tracker.get_recent_tracks = orig_get_recent  # type: ignore[method-assign]
            self.assertEqual(seen_limits, [20, 20])

        asyncio.run(_run())

    def test_r3_html_js_dom_xss_503_recovery_stale_wallet_and_breakeven_label(self) -> None:
        html = engine.render_dashboard_html()
        for token in (
            "escapeHtml",
            "applyPerformanceViewMode",
            "renderPerformanceUnavailable",
            "liveOpenPositionsTbody",
            "liveOpenOrdersTbody",
            "liveClosedPositionsTbody",
            "paperTracksSection",
            "query.set('direction', perfFilters.dir)",
        ):
            self.assertIn(token, html)

        node_bin = shutil.which("node")
        if not node_bin:
            return
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S | re.I)
        self.assertTrue(len(scripts) >= 1)
        js_code = scripts[-1]

        # Restored explicit `node --check` via stdin
        chk = subprocess.run([node_bin, "--check", "-"], input=js_code, capture_output=True, text=True, timeout=15)
        self.assertEqual(chk.returncode, 0, msg=f"node --check failed: {chk.stderr}")

        harness = r"""
const elements = {};
function mkEl(id) {
  return {
    id, textContent: '', innerHTML: '', className: '', style: { display: '' },
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] || ''; },
    classList: { toggle() {} },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    prepend() {},
    remove() {},
  };
}
global.__createdElements = [];
global.document = {
  getElementById(id) { if (!elements[id]) elements[id] = mkEl(id); return elements[id]; },
  querySelectorAll() { return []; },
  createElement(tag) { const el = mkEl(tag); global.__createdElements.push(el); return el; },
};
global.window = { addEventListener() {} };
global.console = { warn() {}, error() {}, log() {} };
let nextFetchResp = null;
global.fetch = async () => nextFetchResp;
global.LightweightCharts = { createChart() { return { addCandlestickSeries() { return { setData() {} }; }, addLineSeries() { return { setData() {} }; }, timeScale() { return { fitContent() {} }; }, resize() {} }; } };
global.sessionStorage = { getItem() { return ''; }, setItem() {}, removeItem() {} };
""" + js_code + r"""
(async () => {
  // 1) Paper XSS escaping + SVG cumulative_r sanitization
  renderRecentTracks([{
    status: 'open', direction: 'BUY', asset: '<b>BTC</b>', timeframe: '1h',
    confidence: 'Cao', confidence_score: 4, result_note: '<b>audit</b>',
    created_at_str: '2026-01-01', net_pnl_usdt: 0, roi_margin_pct: 0, realized_r: 0,
  }]);
  const paperHtml = document.getElementById('recentTracksTbody').innerHTML;
  if (paperHtml.includes('<b>audit</b>') || paperHtml.includes('<b>BTC</b>')) {
    throw new Error('XSS leaked in paper table: ' + paperHtml);
  }
  renderEquitySvg([{ cumulative_r: '<b>probe</b>' }]);
  if (document.getElementById('equitySvg').innerHTML.includes('<b>probe</b>')) {
    throw new Error('XSS leaked in Paper SVG tooltip');
  }

  // 2) Unknown asset name in snapshot table & validity.reason in advice banner escaped
  nextFetchResp = {
    ok: true, status: 200, async json() {
      return {
        indicators: { '<b>probe</b>': { '1h': { close: 10, rsi: 50, rsi_zone: 'NEUTRAL' } } },
        advice: { '<b>probe</b>': { '1h': { action: 'BUY', entry_type: 'now', entry_price: 10, validity: { status: 'invalidated', reason: '<b>probe</b>' }, reasoning: [] } } },
        signals: [],
        execution_summary: { mode: 'LIVE', enabled: true, live_armed: true, halted_assets: [], last_equity_usdt: '105.00', last_avail_usdt: '70.00' },
      };
    }
  };
  currentAsset = '<b>probe</b>';
  currentTimeframe = '1h';
  await updateDashboard();
  if (document.getElementById('indicatorsTbody').innerHTML.includes('<b>probe</b>')) {
    throw new Error('XSS leaked in unknown asset name');
  }
  const banner = global.__createdElements.find(el => el.id === 'advice-stale-banner');
  if (!banner) {
    throw new Error('Expected advice-stale-banner to be created');
  }
  if (banner.innerHTML.includes('<b>probe</b>') || !banner.innerHTML.includes('&lt;b&gt;probe&lt;/b&gt;')) {
    throw new Error('XSS leaked or escaped text missing in validity.reason banner: ' + banner.innerHTML);
  }

  // 3) LIVE wallet set from execution_summary must NOT be overwritten by stale renderPerformance()
  document.getElementById('kpiTotalEquity').textContent = '$105.00';
  document.getElementById('kpiFreeCash').textContent = '$70.00';
  cachedSnapshot = { execution_summary: { mode: 'LIVE', enabled: true, live_armed: true, halted_assets: [], last_equity_usdt: '105.00', last_avail_usdt: '70.00' } };
  renderPerformance({
    status: 'ok', mode: 'LIVE', tracking_mode: 'exchange_live', summary_available: true,
    last_updated: '2026-12-26 16:00:00 UTC',
    halted_assets: [],
    wallet: { total_equity: 99.0, free_cash: 50.0, locked_margin: 10.0, unrealized_pnl: 0.0 },
    metrics: {
      total_equity: 99.0, free_cash: 50.0, locked_margin: 10.0, unrealized_pnl: 0.0,
      net_pnl_usdt: 42.0, total_fees_paid: 0.1, avg_roi_margin_pct: 1.0,
      liquidated_count: 0, pending_expired_count: 0,
      win_count: 1, loss_count: 0, closed_count: 2, win_rate_pct: 100.0,
      profit_factor: null, expectancy_usdt: 21.0, max_drawdown_usdt: 0.0,
      entry_fill_rate_pct: 100.0, equity_curve_usdt: [{ cumulative_usdt: 42, asset: 'ETH', closed_at_str: 't' }], sample_size_warning: 'warn',
    },
    open_positions: [{ inst_id: 'ETH-USDT-SWAP', asset: '<img>', direction: 'BUY', size_contracts: '1', avg_px: '1500', mark_px: '1510', upl: '1', tracked: true, be_sl_verified: false, be_sl_planned_price: '1500', tp_prices: [] }],
    non_usdt_positions: [],
    open_orders: [], closed_positions: [],
  });
  if (document.getElementById('kpiTotalEquity').textContent !== '$105.00') {
    throw new Error('Stale performance overwrote LIVE equity!');
  }
  if (document.getElementById('kpiWinCountSub').textContent !== '1 thắng / 2 lệnh đóng') {
    throw new Error('Wrong win count denom: ' + document.getElementById('kpiWinCountSub').textContent);
  }
  if (!document.getElementById('liveOpenPositionsTbody').innerHTML.includes('Chưa xác minh')) {
    throw new Error('Expected unverified BE SL label');
  }
  if (document.getElementById('liveOpenPositionsTbody').innerHTML.includes('<img>')) {
    throw new Error('XSS leaked in live positions table');
  }

  // 4) 503 clears stale KPIs, SVG, timestamp, rows; error banner survives snapshot update without halted_assets; recovers on 200
  if (!document.getElementById('liveOpenPositionsTbody').innerHTML.includes('ETH-USDT-SWAP')) {
    throw new Error('Expected ETH-USDT-SWAP row to be present immediately before 503');
  }
  if (!document.getElementById('equitySvg').innerHTML.includes('<polyline')) {
    throw new Error('Expected SVG polyline to be present immediately before 503');
  }
  nextFetchResp = { ok: false, status: 503, async json() { return { tracking_mode: 'exchange_live', mode: 'LIVE', summary_available: false, error: 'DB mismatch' }; } };
  await fetchPerformanceData();
  if (document.getElementById('liveOpenPositionsTbody').innerHTML.includes('ETH-USDT-SWAP')) {
    throw new Error('503 did not clear stale live positions row');
  }
  if (document.getElementById('equitySvg').innerHTML.includes('<polyline')) {
    throw new Error('503 did not clear stale SVG polyline');
  }
  if (document.getElementById('kpiNetPnlUsdt').textContent !== '--' || document.getElementById('kpiWinRate').textContent !== '--' || document.getElementById('perfLastUpdated').textContent !== '--') {
    throw new Error('503 did not clear stale KPIs or timestamp');
  }
  if (!document.getElementById('livePerfErrorBanner').textContent.includes('DB mismatch')) {
    throw new Error('503 error banner missing');
  }
  // Snapshot update with empty halted_assets must NOT hide livePerfErrorBanner
  applyPerformanceViewMode(true, 'LIVE', []);
  if (document.getElementById('livePerfErrorBanner').style.display === 'none') {
    throw new Error('Snapshot update hid 503 error banner before recovery');
  }
  nextFetchResp = {
    ok: true, status: 200, async json() {
      return {
        status: 'ok', mode: 'LIVE', tracking_mode: 'exchange_live', summary_available: true, halted_assets: [],
        wallet: { total_equity: 105, free_cash: 70 },
        metrics: { net_pnl_usdt: 0, total_fees_paid: 0, avg_roi_margin_pct: 0, liquidated_count: 0, pending_expired_count: 0, win_count: 0, loss_count: 0, closed_count: 0, win_rate_pct: 0, profit_factor: null, expectancy_usdt: 0, max_drawdown_usdt: 0, entry_fill_rate_pct: 0, equity_curve_usdt: [] },
        open_positions: [{ inst_id: 'CL-USDT-SWAP', asset: 'WTI', direction: 'BUY', size_contracts: '9', avg_px: '83', mark_px: '84', upl: '1', tracked: true, tp_prices: [] }],
        non_usdt_positions: [],
        open_orders: [], closed_positions: [],
      };
    }
  };
  await fetchPerformanceData();
  if (!document.getElementById('liveOpenPositionsTbody').innerHTML.includes('CL-USDT-SWAP')) {
    throw new Error('Did not recover on 200 after 503');
  }
  if (document.getElementById('livePerfErrorBanner').style.display !== 'none') {
    throw new Error('200 recovery did not clear error banner');
  }

  // 5) Non-USDT-only position notice visible
  renderLiveOpenPositions([], [{ inst_id: 'BTC-USD-SWAP', ccy: 'BTC', direction: 'BUY', size_contracts: '1' }]);
  if (!document.getElementById('liveNonUsdtNotice').textContent.includes('BTC-USD-SWAP')) {
    throw new Error('Non-USDT position warning missing');
  }
  if (!document.getElementById('liveOpenPositionsTbody').innerHTML.includes('ngoài USDT')) {
    throw new Error('Empty USDT message should reference non-USDT position');
  }
})().catch(e => { process.stderr.write(String(e) + '\n'); process.exit(1); });
"""
        proc = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"node harness failed: stderr={proc.stderr} stdout={proc.stdout}")


if __name__ == "__main__":
    unittest.main()
