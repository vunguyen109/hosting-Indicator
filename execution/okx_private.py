"""Authenticated OKX V5 Demo (simulated) REST client (Phase 2: TESTNET only)."""

from __future__ import annotations

import asyncio
import base64
import datetime
import hmac
import json
import logging
import os
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional

import aiohttp

from execution.models import ExecutionMode

logger = logging.getLogger("IndicatorEngine.Execution.OKXPrivate")

PrivateRequester = Callable[
    [str, str, Mapping[str, str], str],
    Awaitable[tuple[int, Any]],
]


@dataclass(frozen=True)
class OKXCredentials:
    """Isolated OKX Demo API credentials with strict secret redaction."""

    api_key: str
    api_secret: str
    passphrase: str

    def __repr__(self) -> str:
        return "OKXCredentials(api_key='***', api_secret='***', passphrase='***')"

    def __str__(self) -> str:
        return self.__repr__()

    @classmethod
    def from_env(
        cls,
        mode: ExecutionMode,
        env: Optional[Mapping[str, str]] = None,
    ) -> Optional[OKXCredentials]:
        """
        Load ONLY isolated OKX_DEMO_* credentials when mode == TESTNET.
        Never reads OKX_API_* or OKX_LIVE_* variables.
        """
        if mode != ExecutionMode.TESTNET:
            return None
        e = os.environ if env is None else env
        api_key = str(e.get("OKX_DEMO_API_KEY", "") or "").strip()
        api_secret = str(e.get("OKX_DEMO_API_SECRET", "") or "").strip()
        passphrase = str(e.get("OKX_DEMO_API_PASSPHRASE", "") or "").strip()
        if not api_key or not api_secret or not passphrase:
            return None
        return cls(
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
        )


def format_okx_timestamp(ts_sec: float) -> str:
    """Format epoch seconds as OKX V5 UTC ISO-8601 timestamp with millisecond precision."""
    dt = datetime.datetime.fromtimestamp(float(ts_sec), tz=datetime.timezone.utc)
    ms = dt.microsecond // 1000
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{ms:03d}Z"


def sign_okx_request(
    timestamp: str,
    method: str,
    request_path: str,
    body: str,
    api_secret: str,
) -> str:
    """Compute OKX V5 Base64(HMAC-SHA256(secret, timestamp + METHOD + requestPath + body))."""
    prehash = f"{timestamp}{str(method).upper()}{request_path}{body}"
    digest = hmac.new(
        api_secret.encode("utf-8"),
        prehash.encode("utf-8"),
        digestmod="sha256",
    ).digest()
    return base64.b64encode(digest).decode("utf-8")


@dataclass(frozen=True)
class OKXApiResponse:
    ok: bool
    code: str
    msg: str
    s_code: str
    s_msg: str
    data: list[dict[str, Any]]
    transport_error: bool = False
    http_status: int = 0


class OKXPrivateClient:
    """
    OKX V5 Demo Trading private REST client.
    Hard-enforces simulated=True (`x-simulated-trading: 1`) in Phase 2.
    """

    def __init__(
        self,
        credentials: Optional[OKXCredentials],
        simulated: bool = True,
        base_url: str = "https://www.okx.com",
        session: Optional[aiohttp.ClientSession] = None,
        requester: Optional[PrivateRequester] = None,
        clock: Optional[Callable[[], float]] = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not simulated:
            raise RuntimeError("Live OKX trading is disabled in Phase 2")
        self._credentials = credentials
        self._simulated = True
        self._base_url = (str(base_url or "https://www.okx.com").strip().rstrip("/")) or "https://www.okx.com"
        self._session = session
        self._owns_session = False
        self._requester = requester
        self._clock = clock or time.time
        self._timeout_seconds = max(1.0, float(timeout_seconds))

    @property
    def has_credentials(self) -> bool:
        return self._credentials is not None

    def attach_session(self, session: Optional[aiohttp.ClientSession]) -> None:
        if session is not None:
            self._session = session
            self._owns_session = False

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        if self._owns_session:
            self._session = None
            self._owns_session = False

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[Mapping[str, Any]] = None,
        body_dict: Optional[Mapping[str, Any]] = None,
    ) -> OKXApiResponse:
        if not self._simulated:
            raise RuntimeError("Live OKX trading is disabled in Phase 2")
        if self._credentials is None:
            return OKXApiResponse(
                ok=False,
                code="MISSING_CREDENTIALS",
                msg="OKX Demo credentials are not configured",
                s_code="",
                s_msg="",
                data=[],
                transport_error=False,
                http_status=0,
            )

        method_up = str(method).strip().upper()
        norm_path = path if path.startswith("/") else f"/{path}"
        if params:
            clean_params = sorted((str(k), str(v)) for k, v in params.items() if v is not None)
            query = urllib.parse.urlencode(clean_params)
            request_path = f"{norm_path}?{query}" if query else norm_path
        else:
            request_path = norm_path

        body_str = (
            json.dumps(body_dict, separators=(",", ":"), sort_keys=True)
            if body_dict is not None
            else ""
        )
        ts_str = format_okx_timestamp(float(self._clock()))
        signature = sign_okx_request(
            timestamp=ts_str,
            method=method_up,
            request_path=request_path,
            body=body_str,
            api_secret=self._credentials.api_secret,
        )
        headers = {
            "OK-ACCESS-KEY": self._credentials.api_key,
            "OK-ACCESS-SIGN": signature,
            "OK-ACCESS-TIMESTAMP": ts_str,
            "OK-ACCESS-PASSPHRASE": self._credentials.passphrase,
            "Content-Type": "application/json",
            "x-simulated-trading": "1",
        }
        url = f"{self._base_url}{request_path}"

        try:
            if self._requester is not None:
                status, raw_payload = await self._requester(method_up, url, headers, body_str)
            else:
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=self._timeout_seconds),
                    )
                    self._owns_session = True
                timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
                async with self._session.request(
                    method_up,
                    url,
                    headers=headers,
                    data=body_str if body_str else None,
                    timeout=timeout,
                ) as resp:
                    status = int(resp.status)
                    try:
                        raw_payload = await resp.json(content_type=None)
                    except Exception:
                        raw_payload = None
        except (asyncio.TimeoutError, TimeoutError, aiohttp.ClientError, OSError) as exc:
            logger.warning(f"[OKXPrivate] Transport error on {method_up} {norm_path}: {type(exc).__name__}")
            return OKXApiResponse(
                ok=False,
                code="",
                msg=type(exc).__name__,
                s_code="",
                s_msg="",
                data=[],
                transport_error=True,
                http_status=0,
            )

        status_int = int(status)
        if status_int >= 500 or status_int == 429 or not isinstance(raw_payload, dict):
            logger.warning(f"[OKXPrivate] Transient HTTP {status_int} / invalid payload on {method_up} {norm_path}")
            return OKXApiResponse(
                ok=False,
                code="",
                msg=f"HTTP {status_int}",
                s_code="",
                s_msg="",
                data=[],
                transport_error=True,
                http_status=status_int,
            )

        code = str(raw_payload.get("code", "") or "").strip()
        msg = str(raw_payload.get("msg", "") or "").strip()
        raw_data = raw_payload.get("data")
        data_rows: list[dict[str, Any]] = (
            [dict(item) for item in raw_data if isinstance(item, Mapping)]
            if isinstance(raw_data, list)
            else []
        )
        s_code = ""
        s_msg = ""
        if data_rows:
            s_code = str(data_rows[0].get("sCode", "") or "").strip()
            s_msg = str(data_rows[0].get("sMsg", "") or "").strip()

        is_ok = (status_int == 200) and (code == "0") and (s_code in ("", "0"))
        return OKXApiResponse(
            ok=is_ok,
            code=code,
            msg=msg,
            s_code=s_code,
            s_msg=s_msg,
            data=data_rows,
            transport_error=False,
            http_status=status_int,
        )

    async def get_account_config(self) -> OKXApiResponse:
        return await self._request("GET", "/api/v5/account/config")

    async def set_leverage(
        self,
        inst_id: str,
        leverage: str,
        mgn_mode: str = "isolated",
        pos_side: Optional[str] = None,
    ) -> OKXApiResponse:
        payload: dict[str, Any] = {
            "instId": str(inst_id),
            "lever": str(leverage),
            "mgnMode": str(mgn_mode),
        }
        if pos_side:
            payload["posSide"] = str(pos_side)
        return await self._request("POST", "/api/v5/account/set-leverage", body_dict=payload)

    async def place_order(
        self,
        inst_id: str,
        td_mode: str,
        side: str,
        ord_type: str,
        sz: str,
        cl_ord_id: str,
        px: Optional[str] = None,
        pos_side: Optional[str] = None,
    ) -> OKXApiResponse:
        payload: dict[str, Any] = {
            "instId": str(inst_id),
            "tdMode": str(td_mode),
            "side": str(side),
            "ordType": str(ord_type),
            "sz": str(sz),
            "clOrdId": str(cl_ord_id),
        }
        if px is not None:
            payload["px"] = str(px)
        if pos_side:
            payload["posSide"] = str(pos_side)
        return await self._request("POST", "/api/v5/trade/order", body_dict=payload)

    async def cancel_order(
        self,
        inst_id: str,
        cl_ord_id: Optional[str] = None,
        ord_id: Optional[str] = None,
    ) -> OKXApiResponse:
        payload: dict[str, Any] = {"instId": str(inst_id)}
        if cl_ord_id:
            payload["clOrdId"] = str(cl_ord_id)
        if ord_id:
            payload["ordId"] = str(ord_id)
        return await self._request("POST", "/api/v5/trade/cancel-order", body_dict=payload)

    async def get_order(
        self,
        inst_id: str,
        cl_ord_id: Optional[str] = None,
        ord_id: Optional[str] = None,
    ) -> OKXApiResponse:
        params: dict[str, Any] = {"instId": str(inst_id)}
        if cl_ord_id:
            params["clOrdId"] = str(cl_ord_id)
        if ord_id:
            params["ordId"] = str(ord_id)
        return await self._request("GET", "/api/v5/trade/order", params=params)

    async def get_pending_orders(
        self,
        inst_type: str = "SWAP",
        inst_id: Optional[str] = None,
    ) -> OKXApiResponse:
        params: dict[str, Any] = {"instType": str(inst_type)}
        if inst_id:
            params["instId"] = str(inst_id)
        return await self._request("GET", "/api/v5/trade/orders-pending", params=params)

    async def get_positions(
        self,
        inst_type: str = "SWAP",
        inst_id: Optional[str] = None,
    ) -> OKXApiResponse:
        params: dict[str, Any] = {"instType": str(inst_type)}
        if inst_id:
            params["instId"] = str(inst_id)
        return await self._request("GET", "/api/v5/account/positions", params=params)
