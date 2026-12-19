"""Comprehensive offline deterministic tests for Phase 2 Execution Gateway (TESTNET · OKX V5 Demo)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Optional
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import aiohttp

import engine
from execution import (
    ExecutionConfig,
    ExecutionManager,
    ExecutionMode,
    ExecutionStore,
    IntentStatus,
    OKXCredentials,
    OKXPrivateClient,
    OKXPublicClient,
    SignalIntentRequest,
    make_client_order_id,
    make_signal_key,
    sign_okx_request,
)
from test_execution_phase1 import FakeClock, _make_offline_okx_client


def _make_testnet_config(
    db_path: str,
    mode: str = "TESTNET",
    equity_usdt: str = "1000.0",
    kill_switch: bool = False,
    stale_sec: int = 900,
    reconcile_sec: int = 30,
    dynamic_equity: bool = False,
) -> ExecutionConfig:
    cfg = {
        "EXECUTION_MODE": mode,
        "EXECUTION_DB_PATH": db_path,
        "EXECUTION_EQUITY_USDT": equity_usdt,
        "EXECUTION_DYNAMIC_EQUITY": dynamic_equity,
        "EXECUTION_MAX_BASIS_PCT": "0.02",
        "EXECUTION_STALE_SEC": stale_sec,
        "EXECUTION_RECONCILE_SEC": reconcile_sec,
        "EXECUTION_KILL_SWITCH": kill_switch,
        "X5DCA_LEVERAGE": 5,
        "X5DCA_INITIAL_MARGIN_PCT": 0.15,
        "X5DCA_MAX_ACTIVE_POSITIONS": 5,
        "X5DCA_DCA_MARGIN_LOSS_TRIGGER": 0.80,
        "X5DCA_DCA_NOTIONAL_PCT": 0.25,
        "TRACK_PENDING_EXPIRY_CANDLES": {"1h": 5, "4h": 5},
    }
    return ExecutionConfig.from_config_and_env(cfg, env={})


def _make_demo_credentials() -> OKXCredentials:
    creds = OKXCredentials.from_env(
        ExecutionMode.TESTNET,
        env={
            "OKX_DEMO_API_KEY": "demo-key-public-id",
            "OKX_DEMO_API_SECRET": "demo-secret-super-sensitive",
            "OKX_DEMO_API_PASSPHRASE": "demo-pass-super-sensitive",
        },
    )
    assert creds is not None
    return creds


class FakeOKXDemoExchange:
    """Deterministic stateful OKX V5 Demo REST simulator with signature & simulated-header verification."""

    def __init__(self, creds: OKXCredentials, pos_mode: str = "net_mode") -> None:
        self.creds = creds
        self.pos_mode = pos_mode
        self.requests: list[dict[str, Any]] = []
        self.leverage_settings: dict[tuple[str, str, str], str] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.algo_orders: dict[str, dict[str, Any]] = {}
        self.positions: dict[tuple[str, str], Decimal] = {}
        self.position_avg_px: dict[tuple[str, str], str] = {}
        self.usdt_avail: str = "10000.0"
        self._ord_seq = 100000
        self.on_before_place_hook: Any = None

        # Scriptable fault queues: endpoint_key -> deque of callables or outcome tokens
        self.faults: dict[str, deque[Any]] = {}

    @staticmethod
    def _default_px_for_inst(inst_id: str) -> str:
        prefix = str(inst_id or "").split("-", 1)[0].upper()
        defaults = {
            "BTC": "44642.5",
            "ETH": "1413.70",
            "XAU": "3795.9",
            "XAG": "46.32",
            "CL": "83.35",
            "BZ": "91.67",
        }
        return defaults.get(prefix, "100.0")

    def queue_fault(self, key: str, fault: Any) -> None:
        self.faults.setdefault(key, deque()).append(fault)

    def _pop_fault(self, key: str) -> Any:
        q = self.faults.get(key)
        if q:
            return q.popleft()
        return None

    def set_position(
        self,
        inst_id: str,
        signed_or_abs_sz: str,
        pos_side: str = "net",
        avg_px: Optional[str] = None,
    ) -> None:
        dec = Decimal(signed_or_abs_sz)
        if dec == Decimal("0"):
            self.positions.pop((inst_id, pos_side), None)
            self.position_avg_px.pop((inst_id, pos_side), None)
        else:
            self.positions[(inst_id, pos_side)] = dec
            if avg_px is not None:
                self.position_avg_px[(inst_id, pos_side)] = str(avg_px)
            elif (inst_id, pos_side) not in self.position_avg_px:
                self.position_avg_px[(inst_id, pos_side)] = self._default_px_for_inst(inst_id)

    def _apply_position_fill(
        self,
        inst_id: str,
        side: str,
        pos_side: str,
        fill_delta: Decimal,
        fill_px: str,
        reduce_only: bool,
    ) -> None:
        key = (inst_id, pos_side)
        cur = self.positions.get(key, Decimal("0"))
        if pos_side == "net":
            signed_delta = fill_delta if side == "buy" else -fill_delta
            new_pos = cur + signed_delta
        elif reduce_only or (pos_side == "long" and side == "sell") or (pos_side == "short" and side == "buy"):
            new_pos = max(Decimal("0"), cur - fill_delta)
        else:
            new_pos = cur + fill_delta

        if new_pos == Decimal("0"):
            self.positions.pop(key, None)
            self.position_avg_px.pop(key, None)
            return

        self.positions[key] = new_pos
        prev_abs = abs(cur)
        new_abs = abs(new_pos)
        if prev_abs == Decimal("0"):
            self.position_avg_px[key] = str(fill_px)
        elif new_abs > prev_abs:
            old_avg = Decimal(self.position_avg_px.get(key, str(fill_px)))
            weighted = (old_avg * prev_abs + Decimal(str(fill_px)) * fill_delta) / new_abs
            self.position_avg_px[key] = format(weighted.quantize(Decimal("0.000001")), "f").rstrip("0").rstrip(".") or "0"

    def simulate_order_fill(
        self,
        cl_ord_id: str,
        fill_sz: Optional[str] = None,
        fill_px: Optional[str] = None,
    ) -> dict[str, Any]:
        """Simulate an exchange partial or full fill on an existing live/partially_filled order."""
        order = self.orders[cl_ord_id]
        total_sz = Decimal(str(order["sz"]))
        prev_filled = Decimal(str(order.get("accFillSz") or "0"))
        new_filled = total_sz if fill_sz is None else min(total_sz, prev_filled + Decimal(str(fill_sz)))
        delta = new_filled - prev_filled
        px_used = str(fill_px or order.get("px") or self._default_px_for_inst(order["instId"]))
        if delta > Decimal("0"):
            old_avg = Decimal(str(order.get("avgPx") or px_used))
            weighted = (old_avg * prev_filled + Decimal(px_used) * delta) / new_filled
            order["avgPx"] = format(weighted.quantize(Decimal("0.000001")), "f").rstrip("0").rstrip(".") or "0"
            order["accFillSz"] = str(new_filled)
            self._apply_position_fill(
                inst_id=order["instId"],
                side=order["side"],
                pos_side=order["posSide"],
                fill_delta=delta,
                fill_px=px_used,
                reduce_only=bool(order.get("reduceOnly", False)),
            )
        order["state"] = "filled" if new_filled >= total_sz else "partially_filled"
        return dict(order)

    async def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body_str: str,
    ) -> tuple[int, Any]:
        parsed = urlparse(url)
        request_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        params = {k: vals[-1] for k, vals in parse_qs(parsed.query).items()}
        body = json.loads(body_str) if body_str else {}

        # Verify simulated trading header & HMAC-SHA256 signature on EVERY request
        assert headers.get("x-simulated-trading") == "1", f"Missing simulated header on {request_path}"
        assert headers.get("OK-ACCESS-KEY") == self.creds.api_key
        assert headers.get("OK-ACCESS-PASSPHRASE") == self.creds.passphrase
        expected_sig = sign_okx_request(
            headers["OK-ACCESS-TIMESTAMP"],
            method,
            request_path,
            body_str,
            self.creds.api_secret,
        )
        assert headers.get("OK-ACCESS-SIGN") == expected_sig, f"Invalid HMAC signature for {method} {request_path}"

        self.requests.append({"method": method, "path": parsed.path, "params": params, "body": body, "headers": dict(headers)})

        route_key = f"{method}:{parsed.path}"
        fault = self._pop_fault(route_key)
        if callable(fault):
            res = fault(method, parsed.path, params, body)
            if res is not None:
                return res
        elif isinstance(fault, BaseException):
            raise fault
        elif isinstance(fault, tuple):
            return fault

        if route_key == "GET:/api/v5/account/config":
            return 200, {"code": "0", "msg": "", "data": [{"posMode": self.pos_mode}]}

        if route_key == "POST:/api/v5/account/set-leverage":
            inst_id = str(body["instId"])
            mgn_mode = str(body["mgnMode"])
            ps = str(body.get("posSide") or "net")
            self.leverage_settings[(inst_id, mgn_mode, ps)] = str(body["lever"])
            return 200, {"code": "0", "msg": "", "data": [{"instId": inst_id, "lever": str(body["lever"]), "mgnMode": mgn_mode}]}

        if route_key == "POST:/api/v5/trade/order":
            if self.on_before_place_hook is not None:
                self.on_before_place_hook(body)
            self._ord_seq += 1
            cl_ord_id = str(body["clOrdId"])
            ord_id = str(self._ord_seq)
            inst_id = str(body["instId"])
            side = str(body["side"]).lower()
            pos_side = str(body.get("posSide") or "net").lower()
            ord_type = str(body["ordType"]).lower()
            sz = Decimal(str(body["sz"]))
            px = body.get("px")
            reduce_only = bool(body.get("reduceOnly", False))

            if ord_type == "market":
                fill_px = self._default_px_for_inst(inst_id)
                self.orders[cl_ord_id] = {
                    "instId": inst_id,
                    "clOrdId": cl_ord_id,
                    "ordId": ord_id,
                    "side": side,
                    "posSide": pos_side,
                    "ordType": ord_type,
                    "px": px or fill_px,
                    "sz": str(sz),
                    "accFillSz": str(sz),
                    "avgPx": fill_px,
                    "reduceOnly": reduce_only,
                    "state": "filled",
                }
                self._apply_position_fill(
                    inst_id=inst_id,
                    side=side,
                    pos_side=pos_side,
                    fill_delta=sz,
                    fill_px=fill_px,
                    reduce_only=reduce_only,
                )
            else:
                self.orders[cl_ord_id] = {
                    "instId": inst_id,
                    "clOrdId": cl_ord_id,
                    "ordId": ord_id,
                    "side": side,
                    "posSide": pos_side,
                    "ordType": ord_type,
                    "px": str(px),
                    "sz": str(sz),
                    "accFillSz": "0",
                    "avgPx": "",
                    "reduceOnly": reduce_only,
                    "state": "live",
                }
            return 200, {"code": "0", "msg": "", "data": [{"clOrdId": cl_ord_id, "ordId": ord_id, "sCode": "0", "sMsg": ""}]}

        if route_key == "GET:/api/v5/trade/order":
            cl_ord_id = str(params.get("clOrdId") or "")
            ord_id = str(params.get("ordId") or "")
            found = self.orders.get(cl_ord_id)
            if found is None and ord_id:
                for row in self.orders.values():
                    if row["ordId"] == ord_id:
                        found = row
                        break
            if found is None:
                return 200, {"code": "51603", "msg": "Order does not exist", "data": []}
            return 200, {"code": "0", "msg": "", "data": [dict(found)]}

        if route_key == "POST:/api/v5/trade/cancel-order":
            cl_ord_id = str(body.get("clOrdId") or "")
            ord_id = str(body.get("ordId") or "")
            found = self.orders.get(cl_ord_id)
            if found is None and ord_id:
                for row in self.orders.values():
                    if row["ordId"] == ord_id:
                        found = row
                        break
            if found is None:
                return 200, {"code": "0", "msg": "", "data": [{"clOrdId": cl_ord_id, "ordId": ord_id, "sCode": "51603", "sMsg": "Order does not exist"}]}
            if found["state"] in ("filled", "canceled"):
                return 200, {"code": "0", "msg": "", "data": [{"clOrdId": found["clOrdId"], "ordId": found["ordId"], "sCode": "51400", "sMsg": "Cancellation failed as order has already been filled or canceled"}]}
            found["state"] = "canceled"
            return 200, {"code": "0", "msg": "", "data": [{"clOrdId": found["clOrdId"], "ordId": found["ordId"], "sCode": "0", "sMsg": ""}]}

        if route_key == "GET:/api/v5/trade/orders-pending":
            inst_filter = params.get("instId")
            rows = [
                dict(o)
                for o in self.orders.values()
                if o["state"] in ("live", "partially_filled")
                and (not inst_filter or o["instId"] == inst_filter)
            ]
            return 200, {"code": "0", "msg": "", "data": rows}

        if route_key == "POST:/api/v5/trade/order-algo":
            self._ord_seq += 1
            algo_cl = str(body["algoClOrdId"])
            algo_id = str(self._ord_seq)
            inst_id = str(body["instId"])
            pos_side = str(body.get("posSide") or "net").lower()
            self.algo_orders[algo_cl] = {
                "instId": inst_id,
                "algoId": algo_id,
                "algoClOrdId": algo_cl,
                "side": str(body["side"]).lower(),
                "posSide": pos_side,
                "ordType": str(body.get("ordType") or "conditional"),
                "sz": str(body["sz"]),
                "slTriggerPx": str(body.get("slTriggerPx") or ""),
                "slOrdPx": str(body.get("slOrdPx") or "-1"),
                "slTriggerPxType": str(body.get("slTriggerPxType") or "mark"),
                "reduceOnly": bool(body.get("reduceOnly", False)),
                "state": "live",
            }
            return 200, {"code": "0", "msg": "", "data": [{"algoClOrdId": algo_cl, "algoId": algo_id, "sCode": "0", "sMsg": ""}]}

        if route_key == "POST:/api/v5/trade/cancel-algos":
            items = body if isinstance(body, list) else []
            results = []
            for item in items:
                algo_cl = str(item.get("algoClOrdId") or "")
                algo_id = str(item.get("algoId") or "")
                found = self.algo_orders.get(algo_cl)
                if found is None and algo_id:
                    for row in self.algo_orders.values():
                        if row["algoId"] == algo_id:
                            found = row
                            break
                if found is None:
                    results.append({"algoClOrdId": algo_cl, "algoId": algo_id, "sCode": "51603", "sMsg": "Order does not exist"})
                elif found["state"] in ("effective", "canceled", "order_failed"):
                    results.append({"algoClOrdId": found["algoClOrdId"], "algoId": found["algoId"], "sCode": "51400", "sMsg": "Already inactive"})
                else:
                    found["state"] = "canceled"
                    results.append({"algoClOrdId": found["algoClOrdId"], "algoId": found["algoId"], "sCode": "0", "sMsg": ""})
            return 200, {"code": "0", "msg": "", "data": results}

        if route_key == "GET:/api/v5/trade/order-algo":
            algo_cl = str(params.get("algoClOrdId") or "")
            algo_id = str(params.get("algoId") or "")
            found = self.algo_orders.get(algo_cl)
            if found is None and algo_id:
                for row in self.algo_orders.values():
                    if row["algoId"] == algo_id:
                        found = row
                        break
            if found is None:
                return 200, {"code": "51603", "msg": "Order does not exist", "data": []}
            return 200, {"code": "0", "msg": "", "data": [dict(found)]}

        if route_key == "GET:/api/v5/trade/orders-algo-pending":
            inst_filter = params.get("instId")
            ord_type_filter = params.get("ordType")
            after = str(params.get("after") or "")
            limit = int(params.get("limit") or 100)
            rows = [
                dict(a)
                for a in self.algo_orders.values()
                if a["state"] in ("live", "pause", "partially_effective")
                and (not inst_filter or a["instId"] == inst_filter)
                and (not ord_type_filter or a["ordType"] == ord_type_filter)
            ]
            if after:
                idx = next((i for i, r in enumerate(rows) if r["algoId"] == after), -1)
                rows = rows[idx + 1 :] if idx >= 0 else []
            return 200, {"code": "0", "msg": "", "data": rows[:limit]}

        if route_key == "GET:/api/v5/account/balance":
            return 200, {
                "code": "0",
                "msg": "",
                "data": [
                    {
                        "totalEq": self.usdt_avail,
                        "details": [
                            {
                                "ccy": "USDT",
                                "availBal": self.usdt_avail,
                                "eq": self.usdt_avail,
                            }
                        ],
                    }
                ],
            }

        if route_key == "GET:/api/v5/account/positions":
            inst_filter = params.get("instId")
            rows = []
            for (inst_id, pos_side), pos_sz in self.positions.items():
                if inst_filter and inst_id != inst_filter:
                    continue
                if pos_sz == Decimal("0"):
                    continue
                rows.append(
                    {
                        "instId": inst_id,
                        "posSide": pos_side,
                        "pos": str(pos_sz),
                        "avgPx": self.position_avg_px.get((inst_id, pos_side), self._default_px_for_inst(inst_id)),
                        "mgnMode": "isolated",
                    }
                )
            return 200, {"code": "0", "msg": "", "data": rows}

        raise AssertionError(f"Unexpected route {route_key}")


class TestExecutionPhase2Testnet(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "phase2.db")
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
        credentials: Optional[OKXCredentials] = None,
    ) -> tuple[ExecutionManager, FakeOKXDemoExchange, list]:
        cfg = _make_testnet_config(self.db_path, mode=mode, equity_usdt=equity_usdt, kill_switch=kill_switch)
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

    async def test_r1_credentials_isolation_redaction_and_live_fail_closed(self) -> None:
        # LIVE credentials in env must be ignored even in TESTNET; only OKX_DEMO_* are accepted
        env_mixed = {
            "OKX_API_KEY": "live-key-do-not-read",
            "OKX_API_SECRET": "live-secret-do-not-read",
            "OKX_API_PASSPHRASE": "live-pass-do-not-read",
            "OKX_LIVE_API_KEY": "live-key-2",
            "OKX_LIVE_API_SECRET": "live-secret-2",
            "OKX_LIVE_API_PASSPHRASE": "live-pass-2",
        }
        self.assertIsNone(OKXCredentials.from_env(ExecutionMode.TESTNET, env=env_mixed))
        self.assertIsNone(
            OKXCredentials.from_env(
                ExecutionMode.LIVE,
                env={
                    "OKX_DEMO_API_KEY": "a",
                    "OKX_DEMO_API_SECRET": "b",
                    "OKX_DEMO_API_PASSPHRASE": "c",
                    **env_mixed,
                },
            )
        )
        demo_creds = OKXCredentials.from_env(
            ExecutionMode.TESTNET,
            env={
                **env_mixed,
                "OKX_DEMO_API_KEY": "demo-k",
                "OKX_DEMO_API_SECRET": "demo-s",
                "OKX_DEMO_API_PASSPHRASE": "demo-p",
            },
        )
        assert demo_creds is not None
        self.assertEqual(demo_creds.api_key, "demo-k")
        self.assertNotIn("demo-s", repr(demo_creds))
        self.assertNotIn("demo-p", str(demo_creds))
        self.assertEqual(demo_creds.passphrase, "demo-p")

        # LIVE mode stays strictly fail-closed in Phase 2
        live_cfg = _make_testnet_config(self.db_path, mode="LIVE")
        self.assertNotIn("demo-s", repr(live_cfg))
        public_client, _ = _make_offline_okx_client(self.clock)
        live_mgr = ExecutionManager(live_cfg, okx_client=public_client, clock=self.clock)
        self.assertIsNone(live_mgr.private_client)
        intent = await live_mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
        )
        assert intent is not None
        self.assertEqual(intent.status, IntentStatus.SHADOW_REJECTED.value)
        self.assertEqual(intent.reason_code, "REJECTED_MODE_NOT_ENABLED")

        # TESTNET without credentials rejects safely with REJECTED_MISSING_CREDENTIALS
        no_cred_cfg = _make_testnet_config(str(Path(self._tmp.name) / "no_cred.db"), mode="TESTNET")
        no_cred_mgr = ExecutionManager(no_cred_cfg, okx_client=public_client, clock=self.clock, env={})
        self.assertFalse(await no_cred_mgr.reconcile_on_startup())
        missing_intent = await no_cred_mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
        )
        assert missing_intent is not None
        self.assertEqual(missing_intent.status, IntentStatus.REJECTED_PREFLIGHT.value)
        self.assertEqual(missing_intent.reason_code, "REJECTED_MISSING_CREDENTIALS")

    async def test_r2_hmac_signing_simulated_header_and_error_classification(self) -> None:
        with self.assertRaises(RuntimeError):
            OKXPrivateClient(self.creds, simulated=False)

        captured: list[dict[str, Any]] = []

        async def _recorder(method: str, url: str, headers: Mapping[str, str], body: str) -> tuple[int, Any]:
            captured.append({"method": method, "url": url, "headers": dict(headers), "body": body})
            return 200, {"code": "0", "msg": "", "data": [{"posMode": "net_mode", "state": "live", "accFillSz": "0"}]}

        client = OKXPrivateClient(self.creds, simulated=True, requester=_recorder, clock=self.clock)
        resp_get = await client.get_order("BTC-USDT-SWAP", cl_ord_id="ind123")
        self.assertTrue(resp_get.ok)
        self.assertEqual(captured[0]["headers"]["x-simulated-trading"], "1")
        self.assertTrue(captured[0]["headers"]["OK-ACCESS-TIMESTAMP"].endswith("Z"))
        self.assertEqual(
            captured[0]["headers"]["OK-ACCESS-SIGN"],
            sign_okx_request(
                captured[0]["headers"]["OK-ACCESS-TIMESTAMP"],
                "GET",
                "/api/v5/trade/order?clOrdId=ind123&instId=BTC-USDT-SWAP",
                "",
                self.creds.api_secret,
            ),
        )

        # POST compact JSON signature check
        resp_post = await client.set_leverage("BTC-USDT-SWAP", "5", mgn_mode="isolated")
        self.assertTrue(resp_post.ok)
        expected_body = '{"instId":"BTC-USDT-SWAP","lever":"5","mgnMode":"isolated"}'
        self.assertEqual(captured[1]["body"], expected_body)
        self.assertEqual(
            captured[1]["headers"]["OK-ACCESS-SIGN"],
            sign_okx_request(
                captured[1]["headers"]["OK-ACCESS-TIMESTAMP"],
                "POST",
                "/api/v5/account/set-leverage",
                expected_body,
                self.creds.api_secret,
            ),
        )

        # Transport error classification: timeout, 500, 429 vs 400 JSON business rejection
        async def _timeout_req(*_args: Any) -> tuple[int, Any]:
            raise asyncio.TimeoutError("boom")

        t_client = OKXPrivateClient(self.creds, simulated=True, requester=_timeout_req, clock=self.clock)
        with self.assertLogs("IndicatorEngine.Execution.OKXPrivate", level="WARNING") as cm:
            r_to = await t_client.get_account_config()
        self.assertFalse(r_to.ok)
        self.assertTrue(r_to.transport_error)
        self.assertNotIn(self.creds.api_secret, "\n".join(cm.output))
        self.assertNotIn(self.creds.passphrase, "\n".join(cm.output))

        async def _http500_req(*_args: Any) -> tuple[int, Any]:
            return 500, "Server Error"

        e500_client = OKXPrivateClient(self.creds, simulated=True, requester=_http500_req, clock=self.clock)
        self.assertTrue((await e500_client.get_account_config()).transport_error)

        async def _http400_req(*_args: Any) -> tuple[int, Any]:
            return 400, {"code": "50111", "msg": "Invalid key", "data": []}

        e400_client = OKXPrivateClient(self.creds, simulated=True, requester=_http400_req, clock=self.clock)
        r400 = await e400_client.get_account_config()
        self.assertFalse(r400.ok)
        self.assertFalse(r400.transport_error)
        self.assertEqual(r400.code, "50111")

    async def test_r3_schema_v2_migration_and_commit_before_submit(self) -> None:
        # Seed a Phase 1 schema_version=1 DB + signal_tracks + existing SHADOW_APPROVED intent
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE signal_tracks (track_id TEXT PRIMARY KEY, status TEXT);")
        conn.execute("INSERT INTO signal_tracks (track_id, status) VALUES ('trk_1', 'OPEN');")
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
        conn.execute("INSERT INTO execution_meta VALUES ('schema_version', '1', 1700000000);")
        conn.execute(
            """
            INSERT INTO execution_intents (
                signal_key, asset, timeframe, direction, entry_type,
                signal_candle_ts, planned_entry, status, created_at_ts, updated_at_ts
            ) VALUES ('BTC:4h:1700000000:BUY', 'BTC', '4h', 'BUY', 'now', 1700000000, '44642.3', 'SHADOW_CLOSED', 1700000000, 1700000000);
            """
        )
        conn.commit()
        conn.close()

        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0")
        assert mgr.store is not None
        mgr.store.ensure_initialized()

        # Verify schema upgraded to >= '2' (v3 in Phase 3), Phase 1 rows & signal_tracks preserved
        conn = sqlite3.connect(self.db_path)
        try:
            ver = conn.execute("SELECT value FROM execution_meta WHERE key = 'schema_version';").fetchone()[0]
            self.assertEqual(ver, "3")
            self.assertGreaterEqual(int(ver), 2)
            self.assertEqual(conn.execute("SELECT status FROM signal_tracks WHERE track_id='trk_1';").fetchone()[0], "OPEN")
            self.assertEqual(
                conn.execute("SELECT status FROM execution_intents WHERE signal_key='BTC:4h:1700000000:BUY';").fetchone()[0],
                "SHADOW_CLOSED",
            )
        finally:
            conn.close()

        # Deterministic clOrdId check (verbatim ROLE:signal_key digest per [R3])
        sig_key = make_signal_key("BTC", "1h", 1_700_003_600, "BUY")
        cl_id = make_client_order_id(sig_key, role="ENTRY")
        self.assertEqual(cl_id, "indf1518046fd0842de421278829b626")
        self.assertEqual(cl_id, make_client_order_id(sig_key, role="ENTRY"))
        self.assertLessEqual(len(cl_id), 32)
        self.assertTrue(cl_id.isalnum() and cl_id.islower())

        # Prove Commit-Before-Submit writes SUBMITTING + execution_orders BEFORE HTTP POST /trade/order runs
        saw_committed_before_http: list[tuple[str, str]] = []

        def _inspect_db_before_http(body: Mapping[str, Any]) -> None:
            c = sqlite3.connect(self.db_path)
            st_row = c.execute(
                "SELECT status FROM execution_intents WHERE signal_key = ?;",
                (sig_key,),
            ).fetchone()
            ord_row = c.execute(
                "SELECT cl_ord_id, exchange_state FROM execution_orders WHERE signal_key = ? AND role = 'ENTRY';",
                (sig_key,),
            ).fetchone()
            c.close()
            if st_row and ord_row:
                saw_committed_before_http.append((st_row[0], f"{ord_row[0]}:{ord_row[1]}"))

        exchange.on_before_place_hook = _inspect_db_before_http
        self.assertTrue(await mgr.reconcile_on_startup())
        res = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", 1_700_003_600, Decimal("44642.0"))
        )
        assert res is not None
        self.assertEqual(saw_committed_before_http, [(IntentStatus.SUBMITTING.value, f"{cl_id}:submitting")])
        self.assertEqual(res.status, IntentStatus.OPEN_ORDER.value)

        # Same-asset 4h signal conflicts with OPEN_ORDER 1h -> rejected WITHOUT HTTP place_order
        place_count_before = sum(1 for r in exchange.requests if r["path"] == "/api/v5/trade/order")
        conflict = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "SELL", "now", 1_700_003_600, Decimal("44642.0"))
        )
        assert conflict is not None
        self.assertEqual(conflict.status, IntentStatus.REJECTED_PREFLIGHT.value)
        self.assertEqual(conflict.reason_code, "REJECTED_CONCURRENT_SAME_ASSET")
        self.assertIsNone(mgr.store.get_entry_order(conflict.signal_key))
        place_count_after = sum(1 for r in exchange.requests if r["path"] == "/api/v5/trade/order")
        self.assertEqual(place_count_after, place_count_before)

    async def test_r4_testnet_entry_lifecycle_modes_and_unknown_handling(self) -> None:
        # 1. net_mode: market order -> FILLED + limit order -> OPEN_ORDER
        mgr, exchange, _ = self._build_manager(mode="TESTNET", pos_mode="net_mode", equity_usdt="1000.0")
        self.assertTrue(await mgr.reconcile_on_startup())

        btc_now = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
        )
        assert btc_now is not None
        self.assertEqual(btc_now.status, IntentStatus.FILLED.value)
        assert mgr.store is not None
        btc_ord = mgr.store.get_entry_order(btc_now.signal_key)
        assert btc_ord is not None
        self.assertEqual(btc_ord.ord_type, "market")
        self.assertEqual(btc_ord.td_mode, "isolated")
        self.assertIsNone(btc_ord.pos_side)
        self.assertEqual(btc_ord.exchange_state, "filled")
        self.assertEqual(exchange.leverage_settings.get(("BTC-USDT-SWAP", "isolated", "net")), "5")

        # 2. Place-order transport timeout -> ORDER_UNKNOWN (holds slot!)
        exchange.queue_fault("POST:/api/v5/trade/order", asyncio.TimeoutError("network timeout"))
        eth_timeout = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "SELL", "wait_pullback", 1_700_003_600, Decimal("1413.66"))
        )
        assert eth_timeout is not None
        self.assertEqual(eth_timeout.status, IntentStatus.ORDER_UNKNOWN.value)
        self.assertEqual(eth_timeout.reason_code, "EXCHANGE_ORDER_UNKNOWN")
        # Another ETH signal on 4h MUST be blocked while ORDER_UNKNOWN holds the slot
        eth_blocked = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "4h", "BUY", "now", 1_700_003_600, Decimal("1413.66"))
        )
        assert eth_blocked is not None
        self.assertEqual(eth_blocked.reason_code, "REJECTED_CONCURRENT_SAME_ASSET")

        # 3. Deterministic exchange reject -> REJECTED_EXCHANGE and releases slot
        exchange.queue_fault(
            "POST:/api/v5/trade/order",
            (200, {"code": "0", "msg": "", "data": [{"sCode": "51008", "sMsg": "Order failed. Insufficient USDT margin"}]}),
        )
        xau_rej = await mgr.on_signal_intent(
            SignalIntentRequest("XAU", "1h", "BUY", "wait_pullback", 1_700_003_600, Decimal("3795.9"))
        )
        assert xau_rej is not None
        self.assertEqual(xau_rej.status, IntentStatus.REJECTED_EXCHANGE.value)
        self.assertEqual(xau_rej.reason_code, "OKX_51008")
        # Slot was released so a new XAU signal can try immediately
        xau_ok = await mgr.on_signal_intent(
            SignalIntentRequest("XAU", "4h", "BUY", "wait_pullback", 1_700_003_600, Decimal("3795.9"))
        )
        assert xau_ok is not None
        self.assertEqual(xau_ok.status, IntentStatus.OPEN_ORDER.value)

        # 4. long_short_mode: sends posSide='long'/'short' on set-leverage & place-order
        db_ls = str(Path(self._tmp.name) / "ls.db")
        cfg_ls = _make_testnet_config(db_ls, mode="TESTNET", equity_usdt="1000.0")
        pub_ls, _ = _make_offline_okx_client(self.clock)
        ex_ls = FakeOKXDemoExchange(self.creds, pos_mode="long_short_mode")
        priv_ls = OKXPrivateClient(self.creds, simulated=True, requester=ex_ls, clock=self.clock)
        mgr_ls = ExecutionManager(cfg_ls, okx_client=pub_ls, clock=self.clock, private_client=priv_ls)
        self.assertTrue(await mgr_ls.reconcile_on_startup())
        ls_sell = await mgr_ls.on_signal_intent(
            SignalIntentRequest("XAG", "1h", "SELL", "wait_pullback", 1_700_003_600, Decimal("46.32"))
        )
        assert ls_sell is not None
        self.assertEqual(ls_sell.status, IntentStatus.OPEN_ORDER.value)
        assert mgr_ls.store is not None
        ls_ord = mgr_ls.store.get_entry_order(ls_sell.signal_key)
        assert ls_ord is not None
        self.assertEqual(ls_ord.pos_side, "short")
        self.assertEqual(ex_ls.leverage_settings.get(("XAG-USDT-SWAP", "isolated", "short")), "5")

    async def test_r5_expiry_invalidation_and_cancel_vs_fill_races(self) -> None:
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0")
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None

        # A. Expiry after 5 closed bars -> CANCEL_PENDING -> CANCELLED_EXPIRED
        sig_ts = 1_700_003_600
        lim_btc = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", sig_ts, Decimal("44642.0"))
        )
        assert lim_btc is not None and lim_btc.status == IntentStatus.OPEN_ORDER.value
        for bar_idx in range(1, 6):
            bar_ts = sig_ts + bar_idx * 3600
            self.clock.now = float(bar_ts + 5)
            # Repeat call on same bar_ts to test idempotency
            mgr.on_closed_candle("BTC", "1h", bar_ts, "fresh")
            mgr.on_closed_candle("BTC", "1h", bar_ts, "fresh")

        after_5 = mgr.store.get_intent_by_signal_key(lim_btc.signal_key)
        assert after_5 is not None
        self.assertEqual(after_5.status, IntentStatus.CANCEL_PENDING.value)
        self.assertEqual(after_5.reason_code, "CANCELLED_EXPIRED")
        self.assertEqual(after_5.pending_bars_elapsed, 5)

        # Cancel transport timeout keeps CANCEL_PENDING, retry resolves to CANCELLED_EXPIRED
        exchange.queue_fault("POST:/api/v5/trade/cancel-order", asyncio.TimeoutError("cancel timeout"))
        exchange.queue_fault("GET:/api/v5/trade/order", asyncio.TimeoutError("query timeout"))
        await mgr.reconcile_and_process_cancellations()
        still_cancelling = mgr.store.get_intent_by_signal_key(lim_btc.signal_key)
        assert still_cancelling is not None
        self.assertEqual(still_cancelling.status, IntentStatus.CANCEL_PENDING.value)

        await mgr.reconcile_and_process_cancellations()
        expired_final = mgr.store.get_intent_by_signal_key(lim_btc.signal_key)
        assert expired_final is not None
        self.assertEqual(expired_final.status, IntentStatus.CANCELLED_EXPIRED.value)
        self.assertEqual([], mgr.store.list_slot_holding_intents())

        # B. Cancel-vs-Full-Fill Race: order fills before cancel arrives (51400 on cancel) -> stays FILLED!
        sig_ts2 = int(self.clock.now) - 60
        eth_sig = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "wait_pullback", sig_ts2, Decimal("1413.60"))
        )
        assert eth_sig is not None
        eth_ord = mgr.store.get_entry_order(eth_sig.signal_key)
        assert eth_ord is not None
        # Simulate fill on OKX right before invalidation candle
        exchange.orders[eth_ord.cl_ord_id]["state"] = "filled"
        exchange.orders[eth_ord.cl_ord_id]["accFillSz"] = eth_ord.sz
        exchange.orders[eth_ord.cl_ord_id]["avgPx"] = "1413.60"
        exchange.set_position("ETH-USDT-SWAP", eth_ord.sz, "net")

        mgr.on_closed_candle("ETH", "1h", sig_ts2 + 3600, "INVALIDATED")
        self.assertEqual(mgr.store.get_intent_by_signal_key(eth_sig.signal_key).status, IntentStatus.CANCEL_PENDING.value)
        await mgr.reconcile_and_process_cancellations()
        eth_resolved = mgr.store.get_intent_by_signal_key(eth_sig.signal_key)
        assert eth_resolved is not None
        self.assertEqual(eth_resolved.status, IntentStatus.FILLED.value)
        self.assertEqual(eth_resolved.reason_code, "FILLED_BEFORE_CANCEL")
        self.assertEqual([i.signal_key for i in mgr.store.list_slot_holding_intents()], [eth_sig.signal_key])

        # C. Partial-Fill + Cancel Remainder -> FILLED (MUST preserve position & keep slot)
        xau_sig = await mgr.on_signal_intent(
            SignalIntentRequest("XAU", "1h", "SELL", "wait_pullback", sig_ts2, Decimal("3796.0"))
        )
        assert xau_sig is not None
        xau_ord = mgr.store.get_entry_order(xau_sig.signal_key)
        assert xau_ord is not None
        exchange.orders[xau_ord.cl_ord_id]["state"] = "partially_filled"
        exchange.orders[xau_ord.cl_ord_id]["accFillSz"] = "1"
        exchange.orders[xau_ord.cl_ord_id]["avgPx"] = "3796.0"
        exchange.set_position("XAU-USDT-SWAP", "-1", "net")

        mgr.on_closed_candle("XAU", "1h", sig_ts2 + 3600, "INVALIDATED")
        await mgr.reconcile_and_process_cancellations()
        xau_resolved = mgr.store.get_intent_by_signal_key(xau_sig.signal_key)
        assert xau_resolved is not None
        self.assertEqual(xau_resolved.status, IntentStatus.FILLED.value)
        self.assertEqual(xau_resolved.reason_code, "PARTIALLY_FILLED_REMAINDER_CANCELLED")
        self.assertEqual(mgr.store.get_entry_order(xau_sig.signal_key).filled_sz, "1")

        # D. Pure INVALIDATED with 0 fill -> CANCELLED_INVALIDATED
        xag_sig = await mgr.on_signal_intent(
            SignalIntentRequest("XAG", "1h", "BUY", "wait_pullback", sig_ts2, Decimal("46.30"))
        )
        assert xag_sig is not None
        mgr.on_closed_candle("XAG", "1h", sig_ts2 + 3600, "INVALIDATED")
        await mgr.reconcile_and_process_cancellations()
        xag_res = mgr.store.get_intent_by_signal_key(xag_sig.signal_key)
        assert xag_res is not None
        self.assertEqual(xag_res.status, IntentStatus.CANCELLED_INVALIDATED.value)
        self.assertEqual(xag_res.pending_bars_elapsed, 0)

    async def test_r6_restart_reconcile_closed_sync_and_drift_guard(self) -> None:
        mgr1, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0")
        # Before reconcile_on_startup completes -> REJECTED_RECONCILE_REQUIRED
        blocked = await mgr1.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
        )
        assert blocked is not None
        self.assertEqual(blocked.status, IntentStatus.REJECTED_PREFLIGHT.value)
        self.assertEqual(blocked.reason_code, "REJECTED_RECONCILE_REQUIRED")

        self.assertTrue(await mgr1.reconcile_on_startup())
        assert mgr1.store is not None

        # Create 4 varied states before simulated restart:
        # 1) BTC now -> FILLED (then closed manually on exchange -> position=0)
        btc_filled = await mgr1.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "now", 1_700_003_600, Decimal("44642.3"))
        )
        assert btc_filled is not None
        # Confirm on_shadow_track_closed is strictly a no-op in TESTNET!
        self.assertIsNone(mgr1.on_shadow_track_closed(btc_filled.signal_key, reason="TP3_HIT"))
        self.assertEqual(mgr1.store.get_intent_by_signal_key(btc_filled.signal_key).status, IntentStatus.FILLED.value)

        # 2) ETH timeout -> ORDER_UNKNOWN (actually live on exchange)
        exchange.queue_fault("POST:/api/v5/trade/order", asyncio.TimeoutError("drop"))
        eth_unk = await mgr1.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "wait_pullback", 1_700_003_600, Decimal("1413.60"))
        )
        assert eth_unk is not None and eth_unk.status == IntentStatus.ORDER_UNKNOWN.value
        eth_ord = mgr1.store.get_entry_order(eth_unk.signal_key)
        assert eth_ord is not None
        exchange.orders[eth_ord.cl_ord_id] = {
            "instId": "ETH-USDT-SWAP",
            "clOrdId": eth_ord.cl_ord_id,
            "ordId": "999001",
            "side": "buy",
            "posSide": "net",
            "ordType": "limit",
            "px": "1413.60",
            "sz": eth_ord.sz,
            "accFillSz": "0",
            "avgPx": "",
            "state": "live",
        }

        # 3) XAU timeout -> ORDER_UNKNOWN (never reached OKX -> 51603)
        exchange.queue_fault("POST:/api/v5/trade/order", asyncio.TimeoutError("drop before match"))
        xau_unk = await mgr1.on_signal_intent(
            SignalIntentRequest("XAU", "1h", "BUY", "wait_pullback", 1_700_003_600, Decimal("3795.9"))
        )
        assert xau_unk is not None and xau_unk.status == IntentStatus.ORDER_UNKNOWN.value

        # Simulate close of BTC position on OKX & restart ExecutionManager on the same SQLite DB
        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        public_client2, _ = _make_offline_okx_client(self.clock)
        priv_client2 = OKXPrivateClient(self.creds, simulated=True, requester=exchange, clock=self.clock)
        mgr2 = ExecutionManager(
            _make_testnet_config(self.db_path, mode="TESTNET", equity_usdt="1000.0"),
            okx_client=public_client2,
            clock=self.clock,
            private_client=priv_client2,
        )
        self.assertTrue(await mgr2.reconcile_on_startup())
        assert mgr2.store is not None
        self.assertEqual(mgr2.store.get_intent_by_signal_key(btc_filled.signal_key).status, IntentStatus.CLOSED_EXCHANGE.value)
        self.assertEqual(mgr2.store.get_intent_by_signal_key(eth_unk.signal_key).status, IntentStatus.OPEN_ORDER.value)
        self.assertEqual(mgr2.store.get_intent_by_signal_key(xau_unk.signal_key).reason_code, "ORDER_NOT_FOUND_ON_EXCHANGE")
        self.assertEqual(mgr2.store.get_intent_by_signal_key(xau_unk.signal_key).status, IntentStatus.REJECTED_EXCHANGE.value)

        # 4) Untracked Exchange Drift Guard on BTC -> blocks BTC, allows WTI, self-heals when cleared
        exchange.set_position("BTC-USDT-SWAP", "1.5", "net")
        with self.assertLogs("IndicatorEngine.Execution.Manager", level="ERROR"):
            rec = await mgr2.reconcile_and_process_cancellations()
        self.assertIn("BTC", rec["halted_assets"])

        btc_drift_rej = await mgr2.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "SELL", "now", 1_700_007_200, Decimal("44642.3"))
        )
        assert btc_drift_rej is not None
        self.assertEqual(btc_drift_rej.reason_code, "REJECTED_EXCHANGE_DRIFT")

        wti_ok = await mgr2.on_signal_intent(
            SignalIntentRequest("WTI", "1h", "BUY", "wait_pullback", 1_700_007_200, Decimal("83.35"))
        )
        assert wti_ok is not None
        self.assertEqual(wti_ok.status, IntentStatus.OPEN_ORDER.value)

        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        rec2 = await mgr2.reconcile_and_process_cancellations()
        self.assertEqual(rec2["halted_assets"], [])
        btc_resumed = await mgr2.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "SELL", "now", 1_700_014_400, Decimal("44642.3"))
        )
        assert btc_resumed is not None
        self.assertEqual(btc_resumed.status, IntentStatus.FILLED.value)

    async def test_r7_kill_switch_and_engine_testnet_integration(self) -> None:
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0")
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None

        # Open 4 positions + 1 expiring pending limit (total 5 slots)
        t0 = 1_700_003_600
        for asset in ("BTC", "ETH", "XAU", "XAG"):
            px = {"BTC": "44642.3", "ETH": "1413.66", "XAU": "3795.9", "XAG": "46.32"}[asset]
            r = await mgr.on_signal_intent(SignalIntentRequest(asset, "4h", "BUY", "now", t0, Decimal(px)))
            assert r is not None and r.status == IntentStatus.FILLED.value

        wti_lim = await mgr.on_signal_intent(
            SignalIntentRequest("WTI", "1h", "BUY", "wait_pullback", t0, Decimal("83.35"))
        )
        assert wti_lim is not None and wti_lim.status == IntentStatus.OPEN_ORDER.value

        # Kill-switch blocks new BRENT signal, but MUST NOT block closing WTI cancellation
        mgr.config = _make_testnet_config(self.db_path, mode="TESTNET", equity_usdt="1000.0", kill_switch=True)
        brent_ks = await mgr.on_signal_intent(
            SignalIntentRequest("BRENT", "1h", "BUY", "now", t0, Decimal("91.67"))
        )
        assert brent_ks is not None
        self.assertEqual(brent_ks.status, IntentStatus.REJECTED_PREFLIGHT.value)
        self.assertEqual(brent_ks.reason_code, "REJECTED_KILL_SWITCH")

        mgr.on_closed_candle("WTI", "1h", t0 + 3600, "INVALIDATED")
        await mgr.reconcile_and_process_cancellations()
        self.assertEqual(
            mgr.store.get_intent_by_signal_key(wti_lim.signal_key).status,
            IntentStatus.CANCELLED_INVALIDATED.value,
        )

        # Engine integration check: closed candle expiry on T frees slot before batch signal on T
        mgr.config = _make_testnet_config(self.db_path, mode="TESTNET", equity_usdt="1000.0", kill_switch=False)
        orch = engine.IndicatorOrchestrator(
            tracker_db_path=self.db_path,
            execution_manager=mgr,
        )
        # Seed WTI again so 5 slots are full, then expire it at T_next while BRENT enters at T_next
        t1 = t0 + 7200
        self.clock.now = float(t1 + 10)
        wti_lim2 = await mgr.on_signal_intent(
            SignalIntentRequest("WTI", "1h", "BUY", "wait_pullback", t1, Decimal("83.35"))
        )
        assert wti_lim2 is not None and wti_lim2.status == IntentStatus.OPEN_ORDER.value
        t_next = t1 + 5 * 3600
        self.clock.now = float(t_next + 5)
        for idx in range(1, 5):
            mgr.on_closed_candle("WTI", "1h", t1 + idx * 3600, "fresh")
        orch._sync_execution_after_closed_candle("WTI", "1h", t_next, None, None, candle_close=83.35)
        await orch._enqueue_and_flush_execution_batch(
            [SignalIntentRequest("BRENT", "4h", "SELL", "now", t_next, Decimal("91.67"))]
        )
        self.assertEqual(mgr.store.get_intent_by_signal_key(wti_lim2.signal_key).status, IntentStatus.CANCELLED_EXPIRED.value)
        brent_ok = mgr.store.get_intent_by_signal_key(make_signal_key("BRENT", "4h", t_next, "SELL"))
        assert brent_ok is not None
        self.assertEqual(brent_ok.status, IntentStatus.FILLED.value)

        # Verify OFF and SHADOW modes do NOT schedule _execution_reconcile_loop or call reconcile_on_startup
        for passive_mode in ("OFF", "SHADOW"):
            cfg_p = _make_testnet_config(str(Path(self._tmp.name) / f"{passive_mode}.db"), mode=passive_mode)
            pub_p, _ = _make_offline_okx_client(self.clock)
            mgr_p = ExecutionManager(cfg_p, okx_client=pub_p, clock=self.clock)
            orch_p = engine.IndicatorOrchestrator(execution_manager=mgr_p)
            scheduled_names: list[str] = []

            async def _fake_gather(*coros: Any, **kwargs: Any) -> list[Any]:
                return []

            def _fake_create_task(coro: Any, name: Optional[str] = None) -> asyncio.Task:
                scheduled_names.append(str(name or ""))
                coro.close()
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                fut.set_result(None)
                return fut  # type: ignore[return-value]

            class _FakeDash:
                async def start(self) -> None:
                    return None

                async def stop(self) -> None:
                    return None

            with patch.object(orch_p, "_init_session", return_value=None), \
                 patch.object(orch_p, "_init_buffers", return_value=None), \
                 patch.object(engine, "DashboardServer", return_value=_FakeDash()), \
                 patch.object(asyncio, "create_task", side_effect=_fake_create_task), \
                 patch.object(asyncio, "gather", side_effect=_fake_gather):
                await orch_p.run()
            self.assertNotIn("execution_reconcile", scheduled_names)

    async def test_round2_audit_security_reconciliation_and_drift_regressions(self) -> None:
        """Regression suite covering Blocker and Majors 1..8 from Phase 2 Round 1 Audit."""
        # --- Blocker: HTTPS requirement + allow_redirects=False + 3xx handling ---
        http_client = OKXPrivateClient(self.creds, simulated=True, base_url="http://evil.example", clock=self.clock)
        resp_http = await http_client.get_account_config()
        self.assertFalse(resp_http.ok)
        self.assertTrue(resp_http.transport_error)

        captured_kwargs: list[dict[str, Any]] = []

        class _RedirectResp:
            status = 302

            async def __aenter__(self) -> "_RedirectResp":
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def json(self, content_type: Any = None) -> Any:
                return {}

        class _FakeSession:
            closed = False

            def request(self, method: str, url: str, **kwargs: Any) -> _RedirectResp:
                captured_kwargs.append({"method": method, "url": url, **kwargs})
                return _RedirectResp()

            async def close(self) -> None:
                return None

        redir_client = OKXPrivateClient(
            self.creds,
            simulated=True,
            base_url="https://www.okx.com",
            session=_FakeSession(),  # type: ignore[arg-type]
            clock=self.clock,
        )
        resp_302 = await redir_client.get_account_config()
        self.assertFalse(resp_302.ok)
        self.assertTrue(resp_302.transport_error)
        self.assertEqual(resp_302.http_status, 302)
        self.assertFalse(captured_kwargs[0]["allow_redirects"])

        # --- Major 1 & Major 4: startup/periodic reconciled=False on timeout or missing accFillSz ---
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0")
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None
        t0 = 1_700_003_600
        lim_btc = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", t0, Decimal("44642.0"))
        )
        assert lim_btc is not None and lim_btc.status == IntentStatus.OPEN_ORDER.value

        # Simulate restart where get_order times out while positions/pending succeed
        pub2, _ = _make_offline_okx_client(self.clock)
        priv2 = OKXPrivateClient(self.creds, simulated=True, requester=exchange, clock=self.clock)
        mgr_restart = ExecutionManager(
            _make_testnet_config(self.db_path, mode="TESTNET", equity_usdt="1000.0"),
            okx_client=pub2,
            clock=self.clock,
            private_client=priv2,
        )
        exchange.queue_fault("GET:/api/v5/trade/order", asyncio.TimeoutError("order query timeout"))
        self.assertFalse(await mgr_restart.reconcile_on_startup())
        blocked_new = await mgr_restart.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "now", t0, Decimal("1413.66"))
        )
        assert blocked_new is not None
        self.assertEqual(blocked_new.reason_code, "REJECTED_RECONCILE_REQUIRED")

        # Once get_order recovers, reconcile_and_process_cancellations sets reconciled=True & opens gate
        rec_ok = await mgr_restart.reconcile_and_process_cancellations()
        self.assertTrue(rec_ok["reconciled"])
        self.assertTrue(mgr_restart._startup_reconciled)

        # Major 4: missing / malformed accFillSz on canceled order must keep CANCEL_PENDING
        mgr_restart.on_closed_candle("BTC", "1h", t0 + 3600, "INVALIDATED")
        exchange.queue_fault(
            "GET:/api/v5/trade/order",
            (200, {"code": "0", "msg": "", "data": [{"instId": "BTC-USDT-SWAP", "ordId": "100001", "state": "canceled"}]}),
        )
        rec_bad_fill = await mgr_restart.reconcile_and_process_cancellations()
        self.assertFalse(rec_bad_fill["reconciled"])
        self.assertEqual(mgr_restart.store.get_intent_by_signal_key(lim_btc.signal_key).status, IntentStatus.CANCEL_PENDING.value)

        # --- Major 6: Unfilled OPEN_ORDER must NOT mask same-direction untracked position ---
        # First let pending cancel complete with valid zero fill, then open unfilled limit BTC
        rec_done = await mgr_restart.reconcile_and_process_cancellations()
        self.assertTrue(rec_done["reconciled"])
        self.assertEqual(mgr_restart.store.get_intent_by_signal_key(lim_btc.signal_key).status, IntentStatus.CANCELLED_INVALIDATED.value)

        t1 = t0 + 7200
        self.clock.now = float(t1 + 10)
        lim_btc2 = await mgr_restart.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "wait_pullback", t1, Decimal("44642.0"))
        )
        assert lim_btc2 is not None and lim_btc2.status == IntentStatus.OPEN_ORDER.value
        exchange.set_position("BTC-USDT-SWAP", "1", "net")
        with self.assertLogs("IndicatorEngine.Execution.Manager", level="ERROR"):
            rec_drift = await mgr_restart.reconcile_and_process_cancellations()
        self.assertIn("BTC", rec_drift["halted_assets"])
        # Remains locked while external position stays open
        rec_drift2 = await mgr_restart.reconcile_and_process_cancellations()
        self.assertIn("BTC", rec_drift2["halted_assets"])
        # Unlocks only once external position closes
        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        rec_clear = await mgr_restart.reconcile_and_process_cancellations()
        self.assertEqual(rec_clear["halted_assets"], [])

        # --- Major 5: Cross-mode SHADOW isolation sharing same SQLite DB ---
        shadow_pub, _ = _make_offline_okx_client(self.clock)
        shadow_mgr = ExecutionManager(
            _make_testnet_config(self.db_path, mode="SHADOW", equity_usdt="1000.0"),
            okx_client=shadow_pub,
            clock=self.clock,
        )
        shadow_mgr.on_closed_candle("BTC", "4h", t1 + 14400, "INVALIDATED", candle_ohlc=(44642.0, 44645.0, 44640.0, 44641.0))
        shadow_mgr.on_shadow_track_closed(lim_btc2.signal_key, reason="TP3_HIT")
        # TESTNET OPEN_ORDER MUST remain intact!
        self.assertEqual(mgr_restart.store.get_intent_by_signal_key(lim_btc2.signal_key).status, IntentStatus.OPEN_ORDER.value)

        # --- Major 2 & Major 3: 50004 timeout code + malformed JSON envelopes ({}, data:null) ---
        exchange.queue_fault("POST:/api/v5/trade/order", (400, {"code": "50004", "msg": "Endpoint request timeout", "data": []}))
        eth_50004 = await mgr_restart.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "wait_pullback", t1, Decimal("1413.60"))
        )
        assert eth_50004 is not None
        self.assertEqual(eth_50004.status, IntentStatus.ORDER_UNKNOWN.value)

        exchange.queue_fault("POST:/api/v5/trade/order", (200, {}))
        xau_empty_json = await mgr_restart.on_signal_intent(
            SignalIntentRequest("XAU", "1h", "BUY", "wait_pullback", t1, Decimal("3795.9"))
        )
        assert xau_empty_json is not None
        self.assertEqual(xau_empty_json.status, IntentStatus.ORDER_UNKNOWN.value)

        exchange.queue_fault("GET:/api/v5/account/positions", (200, {"code": "0", "msg": "", "data": None}))
        rec_null_pos = await mgr_restart.reconcile_and_process_cancellations()
        self.assertFalse(rec_null_pos["reconciled"])

        # --- Major 7: Multi-page orders-pending pagination + legacy stored cl_ord_id preserved ---
        page1_rows = [
            {
                "instId": "SOL-USDT-SWAP",
                "clOrdId": f"other{i:04d}",
                "ordId": str(5000 - i),
                "state": "live",
                "accFillSz": "0",
            }
            for i in range(100)
        ]
        page2_rows = [
            {
                "instId": "XAG-USDT-SWAP",
                "clOrdId": "untrackedpage2order",
                "ordId": "4899",
                "state": "live",
                "accFillSz": "0",
            }
        ]
        # Clean previous UNKNOWN orders on exchange first by simulating 51603 cleanly
        exchange.queue_fault("GET:/api/v5/trade/orders-pending", (200, {"code": "0", "msg": "", "data": page1_rows}))
        exchange.queue_fault("GET:/api/v5/trade/orders-pending", (200, {"code": "0", "msg": "", "data": page2_rows}))
        rec_pag = await mgr_restart.reconcile_and_process_cancellations()
        self.assertIn("XAG", rec_pag["halted_assets"])

        # Verify page-2 failure causes get_pending_orders to fail completely (no partial list!)
        exchange.queue_fault("GET:/api/v5/trade/orders-pending", (200, {"code": "0", "msg": "", "data": page1_rows}))
        exchange.queue_fault("GET:/api/v5/trade/orders-pending", asyncio.TimeoutError("page 2 timeout"))
        pend_fail = await priv2.get_pending_orders(inst_type="SWAP")
        self.assertFalse(pend_fail.ok)
        self.assertTrue(pend_fail.transport_error)
        self.assertEqual(pend_fail.data, [])

        # Major 8: Legacy pre-existing stored clOrdId continues to reconcile seamlessly
        btc_ord_saved = mgr_restart.store.get_entry_order(lim_btc2.signal_key)
        assert btc_ord_saved is not None
        legacy_cl_id = "indb4b44d821145f59d555e309178c77"
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE execution_orders SET cl_ord_id = ? WHERE signal_key = ? AND role = 'ENTRY';", (legacy_cl_id, lim_btc2.signal_key))
        conn.commit()
        conn.close()
        old_entry = exchange.orders.pop(btc_ord_saved.cl_ord_id)
        old_entry["clOrdId"] = legacy_cl_id
        exchange.orders[legacy_cl_id] = old_entry
        mgr_restart.on_closed_candle("BTC", "4h", t1 + 14400, "INVALIDATED")
        await mgr_restart.reconcile_and_process_cancellations()
        self.assertEqual(mgr_restart.store.get_intent_by_signal_key(lim_btc2.signal_key).status, IntentStatus.CANCELLED_INVALIDATED.value)

    async def test_round3_audit_malformed_pos_capped_fill_startup_order_and_secret_redaction(self) -> None:
        """Regression suite covering Majors 1..4 from Phase 2 Round 2 Audit."""
        from execution.manager import _find_matching_position_sz

        # --- Major 1: Empty / malformed `pos` MUST NOT resolve as 0 (keeps FILLED & CANCEL_PENDING held) ---
        self.assertIsNone(
            _find_matching_position_sz(
                [{"instId": "BTC-USDT-SWAP", "posSide": "net", "pos": "", "mgnMode": "isolated"}],
                "BTC-USDT-SWAP",
                "buy",
                None,
                td_mode="isolated",
            )
        )
        mgr, exchange, _ = self._build_manager(mode="TESTNET", equity_usdt="1000.0")
        self.assertTrue(await mgr.reconcile_on_startup())
        assert mgr.store is not None
        t0 = 1_700_003_600

        btc_filled = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "now", t0, Decimal("44642.3"))
        )
        assert btc_filled is not None and btc_filled.status == IntentStatus.FILLED.value

        # Corrupt `pos=""` in positions payload -> get_positions rejects envelope, FILLED NOT closed!
        exchange.queue_fault(
            "GET:/api/v5/account/positions",
            (200, {"code": "0", "msg": "", "data": [{"instId": "BTC-USDT-SWAP", "posSide": "net", "pos": "", "mgnMode": "isolated"}]}),
        )
        rec_bad_pos = await mgr.reconcile_and_process_cancellations()
        self.assertFalse(rec_bad_pos["reconciled"])
        self.assertEqual(mgr.store.get_intent_by_signal_key(btc_filled.signal_key).status, IntentStatus.FILLED.value)

        # Also check 51603 cancel path with corrupt `pos=""` keeps CANCEL_PENDING
        eth_lim = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "wait_pullback", t0, Decimal("1413.60"))
        )
        assert eth_lim is not None and eth_lim.status == IntentStatus.OPEN_ORDER.value
        eth_ord = mgr.store.get_entry_order(eth_lim.signal_key)
        assert eth_ord is not None
        exchange.orders.pop(eth_ord.cl_ord_id, None)
        mgr.on_closed_candle("ETH", "1h", t0 + 3600, "INVALIDATED")
        exchange.queue_fault(
            "GET:/api/v5/account/positions",
            (200, {"code": "0", "msg": "", "data": [{"instId": "ETH-USDT-SWAP", "posSide": "net", "pos": "", "mgnMode": "isolated"}]}),
        )
        rec_51603_bad = await mgr.reconcile_and_process_cancellations()
        self.assertFalse(rec_51603_bad["reconciled"])
        self.assertEqual(mgr.store.get_intent_by_signal_key(eth_lim.signal_key).status, IntentStatus.CANCEL_PENDING.value)
        # Clear ETH cancel once valid 0 pos returns
        await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_intent_by_signal_key(eth_lim.signal_key).status, IntentStatus.CANCELLED_INVALIDATED.value)

        # Close BTC normally on exchange so we have a clean slate for Major 2
        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_intent_by_signal_key(btc_filled.signal_key).status, IntentStatus.CLOSED_EXCHANGE.value)

        # --- Major 2: 51603 fill attribution MUST be capped at order.sz so excess pos triggers drift halt ---
        # Case A: OPEN_ORDER reconcile 51603 with order.sz=1.68 and exchange pos=3.36
        t1 = t0 + 7200
        self.clock.now = float(t1 + 10)
        btc_lim = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", t1, Decimal("44642.0"))
        )
        assert btc_lim is not None and btc_lim.status == IntentStatus.OPEN_ORDER.value
        btc_lim_ord = mgr.store.get_entry_order(btc_lim.signal_key)
        assert btc_lim_ord is not None
        self.assertEqual(btc_lim_ord.sz, "1.68")
        exchange.orders.pop(btc_lim_ord.cl_ord_id, None)
        exchange.set_position("BTC-USDT-SWAP", "3.36", "net")
        with self.assertLogs("IndicatorEngine.Execution.Manager", level="ERROR"):
            rec_cap_a = await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_intent_by_signal_key(btc_lim.signal_key).status, IntentStatus.FILLED.value)
        self.assertEqual(mgr.store.get_entry_order(btc_lim.signal_key).filled_sz, "1.68")
        self.assertIn("BTC", rec_cap_a["halted_assets"])

        # Clear Case A cleanly before testing Case B (CANCEL_PENDING 51603)
        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_intent_by_signal_key(btc_lim.signal_key).status, IntentStatus.CLOSED_EXCHANGE.value)

        t2 = t1 + 3600
        self.clock.now = float(t2 + 10)
        btc_canc = await mgr.on_signal_intent(
            SignalIntentRequest("BTC", "4h", "BUY", "wait_pullback", t2, Decimal("44642.0"))
        )
        assert btc_canc is not None
        btc_canc_ord = mgr.store.get_entry_order(btc_canc.signal_key)
        assert btc_canc_ord is not None
        self.assertEqual(btc_canc_ord.sz, "1.68")
        mgr.on_closed_candle("BTC", "4h", t2 + 14400, "INVALIDATED")
        exchange.orders.pop(btc_canc_ord.cl_ord_id, None)
        exchange.set_position("BTC-USDT-SWAP", "3.36", "net")
        with self.assertLogs("IndicatorEngine.Execution.Manager", level="ERROR"):
            rec_cap_b = await mgr.reconcile_and_process_cancellations()
        self.assertEqual(mgr.store.get_intent_by_signal_key(btc_canc.signal_key).status, IntentStatus.FILLED.value)
        self.assertEqual(mgr.store.get_entry_order(btc_canc.signal_key).filled_sz, "1.68")
        self.assertIn("BTC", rec_cap_b["halted_assets"])
        exchange.set_position("BTC-USDT-SWAP", "0", "net")
        await mgr.reconcile_and_process_cancellations()

        # --- Major 4: Secrets & signatures reflected in OKX error msg/sMsg are scrubbed in logs & SQLite ---
        sig_probe_seen: list[str] = []

        def _echo_secret_in_cfg(method: str, path: str, params: Mapping[str, str], body: Mapping[str, Any]) -> Any:
            last_hdrs = exchange.requests[-1]["headers"]
            sig_probe_seen.append(last_hdrs["OK-ACCESS-SIGN"])
            return 200, {
                "code": "50011",
                "msg": f"key={self.creds.api_key} sec={self.creds.api_secret} pass={self.creds.passphrase} sig={last_hdrs['OK-ACCESS-SIGN']}",
                "data": [],
            }

        mgr._startup_reconciled = False
        exchange.queue_fault("GET:/api/v5/account/config", _echo_secret_in_cfg)
        with self.assertLogs("IndicatorEngine.Execution.Manager", level="WARNING") as cm_cfg:
            self.assertFalse(await mgr.reconcile_on_startup())
        joined_cfg_log = "\n".join(cm_cfg.output)
        self.assertNotIn(self.creds.api_secret, joined_cfg_log)
        self.assertNotIn(self.creds.passphrase, joined_cfg_log)
        self.assertNotIn(self.creds.api_key, joined_cfg_log)
        if sig_probe_seen:
            self.assertNotIn(sig_probe_seen[-1], joined_cfg_log)
        self.assertTrue(await mgr.reconcile_on_startup())

        t3 = t2 + 18000
        self.clock.now = float(t3 + 10)
        exchange.queue_fault(
            "POST:/api/v5/trade/order",
            (
                200,
                {
                    "code": "0",
                    "msg": f"outer={self.creds.api_secret}",
                    "data": [
                        {
                            "sCode": "51008",
                            "sMsg": f"reject pass={self.creds.passphrase} sec={self.creds.api_secret}",
                        }
                    ],
                },
            ),
        )
        eth_red = await mgr.on_signal_intent(
            SignalIntentRequest("ETH", "1h", "BUY", "wait_pullback", t3, Decimal("1413.60"))
        )
        assert eth_red is not None and eth_red.status == IntentStatus.REJECTED_EXCHANGE.value
        eth_red_ord = mgr.store.get_entry_order(eth_red.signal_key)
        assert eth_red_ord is not None
        self.assertNotIn(self.creds.passphrase, eth_red_ord.last_error_msg or "")
        self.assertNotIn(self.creds.api_secret, eth_red_ord.last_error_msg or "")
        dec_json = json.dumps([d.details for d in mgr.store.list_decisions(eth_red.signal_key)])
        self.assertNotIn(self.creds.passphrase, dec_json)
        self.assertNotIn(self.creds.api_secret, dec_json)

        # --- Major 3: Startup reconcile runs BEFORE _init_buffers() candle replay & drains after ---
        # Seed a clean persisted ORDER_UNKNOWN wait_pullback limit order from before restart
        restart_db = str(Path(self._tmp.name) / "restart_major3.db")
        t_sig = 1_700_000_000
        clock_r = FakeClock(float(t_sig + 10))
        pub_r1, _ = _make_offline_okx_client(clock_r)
        ex_r = FakeOKXDemoExchange(self.creds, pos_mode="net_mode")
        priv_r1 = OKXPrivateClient(self.creds, simulated=True, requester=ex_r, clock=clock_r)
        mgr_r1 = ExecutionManager(
            _make_testnet_config(restart_db, mode="TESTNET", equity_usdt="1000.0"),
            okx_client=pub_r1,
            clock=clock_r,
            private_client=priv_r1,
        )
        self.assertTrue(await mgr_r1.reconcile_on_startup())
        ex_r.queue_fault("POST:/api/v5/trade/order", asyncio.TimeoutError("response lost after OKX matched limit"))
        unk_lim = await mgr_r1.on_signal_intent(
            SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", t_sig, Decimal("44642.0"))
        )
        assert unk_lim is not None and unk_lim.status == IntentStatus.ORDER_UNKNOWN.value
        unk_ord = mgr_r1.store.get_entry_order(unk_lim.signal_key)
        assert unk_ord is not None
        # OKX actually accepted the limit order before the response timed out
        ex_r.orders[unk_ord.cl_ord_id] = {
            "instId": "BTC-USDT-SWAP",
            "clOrdId": unk_ord.cl_ord_id,
            "ordId": "777001",
            "side": "buy",
            "posSide": "net",
            "ordType": "limit",
            "px": "44642.0",
            "sz": unk_ord.sz,
            "accFillSz": "0",
            "avgPx": "",
            "state": "live",
        }

        # Advance clock across 5 missed 1h candles and restart IndicatorOrchestrator
        clock_r.now = float(t_sig + 5 * 3600 + 30)
        pub_r2, _ = _make_offline_okx_client(clock_r)
        priv_r2 = OKXPrivateClient(self.creds, simulated=True, requester=ex_r, clock=clock_r)
        mgr_r2 = ExecutionManager(
            _make_testnet_config(restart_db, mode="TESTNET", equity_usdt="1000.0"),
            okx_client=pub_r2,
            clock=clock_r,
            private_client=priv_r2,
        )
        orch_r = engine.IndicatorOrchestrator(tracker_db_path=restart_db, execution_manager=mgr_r2)
        call_order: list[str] = []
        orig_reconcile = mgr_r2.reconcile_on_startup

        async def _wrapped_reconcile() -> bool:
            call_order.append("reconcile_on_startup")
            return await orig_reconcile()

        async def _fake_init_buffers() -> None:
            call_order.append("init_buffers")
            # Confirm ORDER_UNKNOWN was ALREADY promoted to OPEN_ORDER before candle replay!
            cur = mgr_r2.store.get_intent_by_signal_key(unk_lim.signal_key)
            assert cur is not None
            call_order.append(f"status_before_replay:{cur.status}")
            for bar_i in range(1, 6):
                orch_r._sync_execution_after_closed_candle(
                    "BTC", "1h", t_sig + bar_i * 3600, None, None, candle_close=44642.0
                )

        async def _fake_gather(*_args: Any, **_kwargs: Any) -> list[Any]:
            return []

        def _fake_create_task(coro: Any, name: Optional[str] = None) -> asyncio.Task:
            coro.close()
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            fut.set_result(None)
            return fut  # type: ignore[return-value]

        class _FakeDash2:
            async def start(self) -> None:
                return None

            async def stop(self) -> None:
                return None

        with patch.object(mgr_r2, "reconcile_on_startup", side_effect=_wrapped_reconcile), \
             patch.object(orch_r, "_init_session", return_value=None), \
             patch.object(orch_r, "_init_buffers", side_effect=_fake_init_buffers), \
             patch.object(engine, "DashboardServer", return_value=_FakeDash2()), \
             patch.object(asyncio, "create_task", side_effect=_fake_create_task), \
             patch.object(asyncio, "gather", side_effect=_fake_gather):
            await orch_r.run()

        self.assertEqual(call_order, ["reconcile_on_startup", "init_buffers", "status_before_replay:OPEN_ORDER"])
        final_unk = mgr_r2.store.get_intent_by_signal_key(unk_lim.signal_key)
        assert final_unk is not None
        self.assertEqual(final_unk.status, IntentStatus.CANCELLED_EXPIRED.value)
        self.assertEqual(final_unk.pending_bars_elapsed, 5)
        self.assertEqual([], mgr_r2.store.list_slot_holding_intents())

    async def test_round4_replay_unsynced_pending_intent_scoped_to_testnet_only(self) -> None:
        """[engine.py:10611] [R7] Unsynced replay branch without active paper track must run only in TESTNET, never SHADOW."""
        t_sig = 1_700_003_600
        unsynced_bars = [
            engine.Candle(ts=t_sig + i * 3600, open=44642.0, high=44645.0, low=44640.0, close=44642.0, volume=10.0)
            for i in range(1, 6)
        ]

        # 1. SHADOW mode with NO active paper track MUST keep SHADOW_PENDING intact across unsynced replay
        shadow_db = str(Path(self._tmp.name) / "r4_shadow.db")
        clock_s = FakeClock(float(t_sig + 10))
        pub_s, _ = _make_offline_okx_client(clock_s)
        mgr_s = ExecutionManager(
            _make_testnet_config(shadow_db, mode="SHADOW", equity_usdt="1000.0"),
            okx_client=pub_s,
            clock=clock_s,
        )
        req_s = SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", t_sig, Decimal("44642.0"))
        sh_intent = await mgr_s.on_signal_intent(req_s)
        assert sh_intent is not None and sh_intent.status == IntentStatus.SHADOW_PENDING.value
        assert mgr_s.store is not None

        orch_s = engine.IndicatorOrchestrator(tracker_db_path=shadow_db, execution_manager=mgr_s)
        orch_s._bufs["BTC"] = {"1h": engine.CircularBuffer(50, "BTC", "1h")}
        for c in unsynced_bars:
            orch_s._bufs["BTC"]["1h"].push(c)
        orch_s._replay_synced_and_backfill_portfolio(
            [("BTC", ["1h"], {"1h": unsynced_bars}, {"1h": []}, {"1h": t_sig})]
        )
        sh_after = mgr_s.store.get_intent_by_signal_key(sh_intent.signal_key)
        assert sh_after is not None
        self.assertEqual(sh_after.status, IntentStatus.SHADOW_PENDING.value)
        self.assertEqual(sh_after.pending_bars_elapsed, 0)
        self.assertEqual(len(mgr_s.store.list_slot_holding_intents()), 1)

        # 2. TESTNET mode with NO active paper track advances all 5 unsynced bars and frees slot via cancel reconcile
        tn_db = str(Path(self._tmp.name) / "r4_testnet.db")
        clock_t = FakeClock(float(t_sig + 10))
        pub_t, _ = _make_offline_okx_client(clock_t)
        ex_t = FakeOKXDemoExchange(self.creds, pos_mode="net_mode")
        priv_t = OKXPrivateClient(self.creds, simulated=True, requester=ex_t, clock=clock_t)
        mgr_t = ExecutionManager(
            _make_testnet_config(tn_db, mode="TESTNET", equity_usdt="1000.0"),
            okx_client=pub_t,
            clock=clock_t,
            private_client=priv_t,
        )
        self.assertTrue(await mgr_t.reconcile_on_startup())
        req_t = SignalIntentRequest("BTC", "1h", "BUY", "wait_pullback", t_sig, Decimal("44642.0"))
        tn_intent = await mgr_t.on_signal_intent(req_t)
        assert tn_intent is not None and tn_intent.status == IntentStatus.OPEN_ORDER.value
        assert mgr_t.store is not None

        orch_t = engine.IndicatorOrchestrator(tracker_db_path=tn_db, execution_manager=mgr_t)
        orch_t._bufs["BTC"] = {"1h": engine.CircularBuffer(50, "BTC", "1h")}
        for c in unsynced_bars:
            orch_t._bufs["BTC"]["1h"].push(c)
        orch_t._replay_synced_and_backfill_portfolio(
            [("BTC", ["1h"], {"1h": unsynced_bars}, {"1h": []}, {"1h": t_sig})]
        )
        tn_mid = mgr_t.store.get_intent_by_signal_key(tn_intent.signal_key)
        assert tn_mid is not None
        self.assertEqual(tn_mid.status, IntentStatus.CANCEL_PENDING.value)
        self.assertEqual(tn_mid.pending_bars_elapsed, 5)
        await mgr_t.reconcile_and_process_cancellations()
        tn_after = mgr_t.store.get_intent_by_signal_key(tn_intent.signal_key)
        assert tn_after is not None
        self.assertEqual(tn_after.status, IntentStatus.CANCELLED_EXPIRED.value)
        self.assertEqual([], mgr_t.store.list_slot_holding_intents())
