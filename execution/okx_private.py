"""Authenticated OKX V5 REST client (TESTNET Demo and armed LIVE modes)."""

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
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

import aiohttp

from execution.models import ExecutionMode
from execution.sizing import format_decimal_plain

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
        live_armed: bool = False,
    ) -> Optional[OKXCredentials]:
        """
        Load strictly isolated credentials per mode:
        - TESTNET: ONLY OKX_DEMO_*
        - LIVE (only when live_armed=True): ONLY OKX_LIVE_*
        Never reads OKX_API_* and never mixes Demo and Live keys.
        """
        e = os.environ if env is None else env
        if mode == ExecutionMode.TESTNET:
            prefix = "OKX_DEMO_"
        elif mode == ExecutionMode.LIVE and bool(live_armed):
            prefix = "OKX_LIVE_"
        else:
            return None
        api_key = str(e.get(f"{prefix}API_KEY", "") or "").strip()
        api_secret = str(e.get(f"{prefix}API_SECRET", "") or "").strip()
        passphrase = str(e.get(f"{prefix}API_PASSPHRASE", "") or "").strip()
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


def _invalid_envelope(http_status: int, reason: str) -> OKXApiResponse:
    return OKXApiResponse(
        ok=False,
        code="",
        msg=reason,
        s_code="",
        s_msg="",
        data=[],
        transport_error=True,
        http_status=int(http_status),
    )


def redact_okx_secrets(
    text: str,
    credentials: Optional[OKXCredentials],
    signature: str = "",
) -> str:
    """Scrub raw or URL-encoded OKX credentials and request signatures from external messages."""
    clean = str(text or "")
    if not clean:
        return ""
    candidates: list[str] = []
    if credentials is not None:
        candidates.extend([credentials.api_secret, credentials.passphrase, credentials.api_key])
    if signature:
        candidates.append(signature)
    for raw_val in candidates:
        if not raw_val:
            continue
        clean = clean.replace(raw_val, "[REDACTED]")
        quoted = urllib.parse.quote(raw_val, safe="")
        if quoted and quoted != raw_val:
            clean = clean.replace(quoted, "[REDACTED]")
    return clean


def _parse_balance_decimal(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        dec = Decimal(s)
        if not dec.is_finite() or dec < Decimal("0"):
            return None
        return dec
    except (InvalidOperation, ValueError, TypeError):
        return None


def extract_usdt_balance_snapshot(resp: OKXApiResponse) -> Optional[tuple[Decimal, Decimal]]:
    """
    SSOT extractor for OKX `/api/v5/account/balance` USDT snapshot.
    Returns `(avail_usdt, equity_usdt)` or `None` if response is incomplete/invalid.
    """
    if not resp.ok or not resp.data:
        return None
    top = resp.data[0]
    if not isinstance(top, Mapping):
        return None
    details = top.get("details")
    if not isinstance(details, list):
        return None
    usdt_item: Optional[Mapping[str, Any]] = None
    for item in details:
        if isinstance(item, Mapping) and str(item.get("ccy", "") or "").strip().upper() == "USDT":
            usdt_item = item
            break
    if usdt_item is None:
        return None
    avail_usdt = _parse_balance_decimal(usdt_item.get("availBal"))
    if avail_usdt is None:
        return None
    equity_usdt = _parse_balance_decimal(usdt_item.get("eq"))
    if equity_usdt is None:
        equity_usdt = _parse_balance_decimal(top.get("totalEq"))
    if equity_usdt is None:
        return None
    return avail_usdt, equity_usdt


class OKXPrivateClient:
    """
    OKX V5 private REST client.
    Fail-closed by default: simulated=False raises RuntimeError unless allow_live=True.
    Injects `x-simulated-trading: 1` strictly when simulated=True and omits it for LIVE.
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
        allow_live: bool = False,
    ) -> None:
        sim_flag = bool(simulated)
        live_flag = bool(allow_live)
        if not sim_flag and not live_flag:
            raise RuntimeError("Live OKX trading requires allow_live=True")
        self._credentials = credentials
        self._simulated = sim_flag
        self._allow_live = live_flag
        self._base_url = (str(base_url or "https://www.okx.com").strip().rstrip("/")) or "https://www.okx.com"
        self._session = session
        self._owns_session = False
        self._requester = requester
        self._clock = clock or time.time
        self._timeout_seconds = max(1.0, float(timeout_seconds))

    @property
    def is_simulated(self) -> bool:
        return self._simulated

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
        body_payload: Optional[Any] = None,
    ) -> OKXApiResponse:
        if not self._simulated and not self._allow_live:
            raise RuntimeError("Live OKX trading requires allow_live=True")
        if self._credentials is None:
            mode_label = "OKX Demo" if self._simulated else "OKX Live"
            return OKXApiResponse(
                ok=False,
                code="MISSING_CREDENTIALS",
                msg=f"{mode_label} credentials are not configured",
                s_code="",
                s_msg="",
                data=[],
                transport_error=False,
                http_status=0,
            )

        if self._requester is None:
            parsed_base = urllib.parse.urlparse(self._base_url)
            if parsed_base.scheme.lower() != "https" or not parsed_base.netloc:
                logger.error("[OKXPrivate] Refusing real HTTP transport on non-HTTPS base URL.")
                return _invalid_envelope(0, "HTTPS_REQUIRED")

        method_up = str(method).strip().upper()
        norm_path = path if path.startswith("/") else f"/{path}"
        if params:
            clean_params = sorted((str(k), str(v)) for k, v in params.items() if v is not None)
            query = urllib.parse.urlencode(clean_params)
            request_path = f"{norm_path}?{query}" if query else norm_path
        else:
            request_path = norm_path

        effective_payload = body_payload if body_payload is not None else body_dict
        body_str = (
            json.dumps(effective_payload, separators=(",", ":"), sort_keys=True)
            if effective_payload is not None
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
        }
        if self._simulated:
            headers["x-simulated-trading"] = "1"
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
                    allow_redirects=False,
                ) as resp:
                    status = int(resp.status)
                    if 300 <= status < 400:
                        logger.warning(f"[OKXPrivate] Blocked HTTP {status} redirect on {method_up} {norm_path}")
                        return _invalid_envelope(status, f"HTTP_REDIRECT_{status}")
                    try:
                        raw_payload = await resp.json(content_type=None)
                    except Exception:
                        raw_payload = None
        except (asyncio.TimeoutError, TimeoutError, aiohttp.ClientError, OSError) as exc:
            logger.warning(f"[OKXPrivate] Transport error on {method_up} {norm_path}: {type(exc).__name__}")
            return _invalid_envelope(0, type(exc).__name__)

        status_int = int(status)
        if status_int >= 500 or status_int == 429 or (300 <= status_int < 400) or not isinstance(raw_payload, dict):
            logger.warning(f"[OKXPrivate] Transient HTTP {status_int} / invalid payload on {method_up} {norm_path}")
            return _invalid_envelope(status_int, f"HTTP {status_int}")

        raw_code = raw_payload.get("code")
        code = str(raw_code).strip() if isinstance(raw_code, (str, int)) else ""
        if not code:
            logger.warning(f"[OKXPrivate] Missing/empty code in response on {method_up} {norm_path}")
            return _invalid_envelope(status_int, "MISSING_OKX_CODE")
        code = redact_okx_secrets(code, self._credentials, signature=signature)

        msg = redact_okx_secrets(
            str(raw_payload.get("msg", "") or "").strip(),
            self._credentials,
            signature=signature,
        )
        raw_data = raw_payload.get("data")
        if code == "0":
            if not isinstance(raw_data, list) or not all(isinstance(item, Mapping) for item in raw_data):
                logger.warning(f"[OKXPrivate] Malformed data list in OKX response on {method_up} {norm_path}")
                return _invalid_envelope(status_int, "MALFORMED_OKX_DATA")
            data_rows = [dict(item) for item in raw_data]
        else:
            data_rows = (
                [dict(item) for item in raw_data if isinstance(item, Mapping)]
                if isinstance(raw_data, list)
                else []
            )

        s_code = ""
        s_msg = ""
        for item in data_rows:
            if item.get("sMsg") is not None:
                item["sMsg"] = redact_okx_secrets(
                    str(item.get("sMsg", "") or "").strip(),
                    self._credentials,
                    signature=signature,
                )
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
        resp = await self._request("GET", "/api/v5/account/config")
        if resp.ok and (not resp.data or not str(resp.data[0].get("posMode", "") or "").strip()):
            return _invalid_envelope(resp.http_status, "INVALID_ACCOUNT_CONFIG_DATA")
        return resp

    async def set_leverage(
        self,
        inst_id: str,
        leverage: str,
        mgn_mode: str = "isolated",
        pos_side: Optional[str] = None,
    ) -> OKXApiResponse:
        payload: dict[str, Any] = {
            "instId": str(inst_id),
            "lever": format_decimal_plain(leverage),
            "mgnMode": str(mgn_mode),
        }
        if pos_side:
            payload["posSide"] = str(pos_side)
        resp = await self._request("POST", "/api/v5/account/set-leverage", body_dict=payload)
        if resp.ok and not resp.data:
            return _invalid_envelope(resp.http_status, "EMPTY_SET_LEVERAGE_DATA")
        return resp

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
        reduce_only: bool = False,
    ) -> OKXApiResponse:
        payload: dict[str, Any] = {
            "instId": str(inst_id),
            "tdMode": str(td_mode),
            "side": str(side),
            "ordType": str(ord_type),
            "sz": format_decimal_plain(sz),
            "clOrdId": str(cl_ord_id),
        }
        if px is not None:
            payload["px"] = format_decimal_plain(px)
        if pos_side:
            payload["posSide"] = str(pos_side)
        if reduce_only:
            payload["reduceOnly"] = True
        resp = await self._request("POST", "/api/v5/trade/order", body_dict=payload)
        if resp.ok:
            if not resp.data:
                return _invalid_envelope(resp.http_status, "EMPTY_PLACE_ORDER_DATA")
            row = resp.data[0]
            if not str(row.get("ordId", "") or "").strip() and not str(row.get("clOrdId", "") or "").strip():
                return _invalid_envelope(resp.http_status, "MISSING_ORDER_IDS_IN_RESPONSE")
        return resp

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
        resp = await self._request("POST", "/api/v5/trade/cancel-order", body_dict=payload)
        if resp.ok and not resp.data:
            return _invalid_envelope(resp.http_status, "EMPTY_CANCEL_ORDER_DATA")
        return resp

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
        resp = await self._request("GET", "/api/v5/trade/order", params=params)
        if resp.ok:
            if not resp.data or not str(resp.data[0].get("state", "") or "").strip():
                return _invalid_envelope(resp.http_status, "INVALID_GET_ORDER_DATA")
        return resp

    async def _paginate_after(
        self,
        path: str,
        base_params: Mapping[str, Any],
        id_field: str,
        page_limit: int = 100,
    ) -> OKXApiResponse:
        limit_val = max(1, min(100, int(page_limit)))
        all_rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        used_cursors: set[str] = set()
        after: Optional[str] = None
        last_resp: Optional[OKXApiResponse] = None

        while True:
            params: dict[str, Any] = {str(k): str(v) for k, v in base_params.items() if v is not None}
            params["limit"] = str(limit_val)
            if after:
                params["after"] = after
            resp = await self._request("GET", path, params=params)
            last_resp = resp
            if not resp.ok:
                return OKXApiResponse(
                    ok=False,
                    code=resp.code,
                    msg=resp.msg,
                    s_code=resp.s_code,
                    s_msg=resp.s_msg,
                    data=[],
                    transport_error=resp.transport_error,
                    http_status=resp.http_status,
                )
            page_rows = resp.data
            if not page_rows:
                break
            new_unique = 0
            last_id = ""
            page_missing_id = False
            for row in page_rows:
                item_id = str(row.get(id_field, "") or "").strip()
                if not item_id:
                    page_missing_id = True
                else:
                    last_id = item_id
                    if item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                    new_unique += 1
                all_rows.append(row)
            if len(page_rows) < limit_val:
                break
            if (
                page_missing_id
                or not last_id
                or new_unique == 0
                or last_id == after
                or last_id in used_cursors
            ):
                return _invalid_envelope(last_resp.http_status, "INVALID_PAGINATION_CURSOR")
            used_cursors.add(last_id)
            after = last_id

        assert last_resp is not None
        return OKXApiResponse(
            ok=True,
            code=last_resp.code,
            msg=last_resp.msg,
            s_code=last_resp.s_code,
            s_msg=last_resp.s_msg,
            data=all_rows,
            transport_error=False,
            http_status=last_resp.http_status,
        )

    async def get_pending_orders(
        self,
        inst_type: str = "SWAP",
        inst_id: Optional[str] = None,
        page_limit: int = 100,
    ) -> OKXApiResponse:
        params: dict[str, Any] = {"instType": str(inst_type)}
        if inst_id:
            params["instId"] = str(inst_id)
        return await self._paginate_after(
            "/api/v5/trade/orders-pending",
            base_params=params,
            id_field="ordId",
            page_limit=page_limit,
        )

    async def place_algo_order(
        self,
        inst_id: str,
        td_mode: str,
        side: str,
        sz: str,
        sl_trigger_px: str,
        algo_cl_ord_id: str,
        sl_ord_px: str = "-1",
        sl_trigger_px_type: str = "mark",
        reduce_only: bool = True,
        pos_side: Optional[str] = None,
    ) -> OKXApiResponse:
        sl_ord_norm = "-1" if str(sl_ord_px).strip() == "-1" else format_decimal_plain(sl_ord_px)
        payload: dict[str, Any] = {
            "instId": str(inst_id),
            "tdMode": str(td_mode),
            "side": str(side),
            "ordType": "conditional",
            "sz": format_decimal_plain(sz),
            "slTriggerPx": format_decimal_plain(sl_trigger_px),
            "slOrdPx": sl_ord_norm,
            "slTriggerPxType": str(sl_trigger_px_type),
            "algoClOrdId": str(algo_cl_ord_id),
        }
        if reduce_only:
            payload["reduceOnly"] = True
        if pos_side:
            payload["posSide"] = str(pos_side)
        resp = await self._request("POST", "/api/v5/trade/order-algo", body_payload=payload)
        if resp.ok:
            if not resp.data:
                return _invalid_envelope(resp.http_status, "EMPTY_PLACE_ALGO_DATA")
            row = resp.data[0]
            if not str(row.get("algoId", "") or "").strip() and not str(row.get("algoClOrdId", "") or "").strip():
                return _invalid_envelope(resp.http_status, "MISSING_ALGO_IDS_IN_RESPONSE")
        return resp

    async def cancel_algo_orders(
        self,
        items: Sequence[Mapping[str, str]],
    ) -> OKXApiResponse:
        clean_items: list[dict[str, str]] = []
        for item in items:
            inst_id = str(item.get("instId", "") or "").strip()
            algo_id = str(item.get("algoId", "") or "").strip()
            algo_cl_id = str(item.get("algoClOrdId", "") or "").strip()
            if not inst_id or (not algo_id and not algo_cl_id):
                continue
            entry: dict[str, str] = {"instId": inst_id}
            if algo_id:
                entry["algoId"] = algo_id
            if algo_cl_id:
                entry["algoClOrdId"] = algo_cl_id
            clean_items.append(entry)
        if not clean_items:
            return OKXApiResponse(
                ok=False,
                code="INVALID_CANCEL_ALGO_REQUEST",
                msg="No valid cancel-algos items supplied",
                s_code="",
                s_msg="",
                data=[],
                transport_error=False,
                http_status=0,
            )

        all_rows: list[dict[str, Any]] = []
        last_resp: Optional[OKXApiResponse] = None
        for idx in range(0, len(clean_items), 10):
            chunk = clean_items[idx : idx + 10]
            resp = await self._request("POST", "/api/v5/trade/cancel-algos", body_payload=chunk)
            last_resp = resp
            if not resp.ok or not resp.data:
                return resp if not resp.ok else _invalid_envelope(resp.http_status, "EMPTY_CANCEL_ALGO_DATA")
            if len(resp.data) != len(chunk):
                return _invalid_envelope(resp.http_status, "INVALID_CANCEL_ALGO_DATA")
            matched_indices: set[int] = set()
            for row in resp.data:
                if not isinstance(row, Mapping):
                    return _invalid_envelope(resp.http_status, "INVALID_CANCEL_ALGO_DATA")
                row_sc = str(row.get("sCode", "") or "").strip()
                if not row_sc:
                    return _invalid_envelope(resp.http_status, "INVALID_CANCEL_ALGO_DATA")
                if row_sc != "0":
                    return OKXApiResponse(
                        ok=False,
                        code=resp.code,
                        msg=resp.msg,
                        s_code=row_sc,
                        s_msg=redact_okx_secrets(str(row.get("sMsg", "") or ""), self._credentials),
                        data=resp.data,
                        transport_error=False,
                        http_status=resp.http_status,
                    )
                r_cl = str(row.get("algoClOrdId", "") or "").strip()
                r_aid = str(row.get("algoId", "") or "").strip()
                if not r_cl and not r_aid:
                    return _invalid_envelope(resp.http_status, "INVALID_CANCEL_ALGO_DATA")
                match_idx: Optional[int] = None
                for c_idx, req_item in enumerate(chunk):
                    if c_idx in matched_indices:
                        continue
                    req_cl = str(req_item.get("algoClOrdId", "") or "").strip()
                    req_aid = str(req_item.get("algoId", "") or "").strip()
                    if req_cl and r_cl and req_cl != r_cl:
                        continue
                    if req_aid and r_aid and req_aid != r_aid:
                        continue
                    if (req_cl and r_cl == req_cl) or (req_aid and r_aid == req_aid):
                        match_idx = c_idx
                        break
                if match_idx is None:
                    return _invalid_envelope(resp.http_status, "INVALID_CANCEL_ALGO_DATA")
                matched_indices.add(match_idx)
            if len(matched_indices) != len(chunk):
                return _invalid_envelope(resp.http_status, "INVALID_CANCEL_ALGO_DATA")
            all_rows.extend(resp.data)

        assert last_resp is not None
        return OKXApiResponse(
            ok=True,
            code=last_resp.code,
            msg=last_resp.msg,
            s_code=last_resp.s_code,
            s_msg=last_resp.s_msg,
            data=all_rows,
            transport_error=False,
            http_status=last_resp.http_status,
        )

    async def get_algo_order(
        self,
        algo_cl_ord_id: Optional[str] = None,
        algo_id: Optional[str] = None,
    ) -> OKXApiResponse:
        params: dict[str, Any] = {}
        if algo_id:
            params["algoId"] = str(algo_id)
        if algo_cl_ord_id:
            params["algoClOrdId"] = str(algo_cl_ord_id)
        if not params:
            return _invalid_envelope(0, "MISSING_ALGO_QUERY_ID")
        resp = await self._request("GET", "/api/v5/trade/order-algo", params=params)
        if resp.ok:
            if not resp.data or not str(resp.data[0].get("state", "") or "").strip():
                return _invalid_envelope(resp.http_status, "INVALID_GET_ALGO_ORDER_DATA")
        return resp

    async def get_pending_algo_orders(
        self,
        ord_type: str = "conditional",
        inst_type: str = "SWAP",
        inst_id: Optional[str] = None,
        page_limit: int = 100,
    ) -> OKXApiResponse:
        params: dict[str, Any] = {
            "ordType": str(ord_type),
            "instType": str(inst_type),
        }
        if inst_id:
            params["instId"] = str(inst_id)
        return await self._paginate_after(
            "/api/v5/trade/orders-algo-pending",
            base_params=params,
            id_field="algoId",
            page_limit=page_limit,
        )

    async def get_balance(self, ccy: str = "USDT") -> OKXApiResponse:
        params: dict[str, Any] = {}
        if ccy:
            params["ccy"] = str(ccy).strip().upper()
        resp = await self._request("GET", "/api/v5/account/balance", params=params or None)
        if resp.ok:
            if not resp.data:
                return _invalid_envelope(resp.http_status, "EMPTY_BALANCE_DATA")
            details = resp.data[0].get("details")
            if not isinstance(details, list) or not all(isinstance(d, Mapping) for d in details):
                return _invalid_envelope(resp.http_status, "INVALID_BALANCE_DETAILS")
            ccy_target = params.get("ccy", "")
            for item in details:
                if ccy_target and str(item.get("ccy", "") or "").strip().upper() != ccy_target:
                    continue
                raw_avail = item.get("availBal")
                if raw_avail is None or isinstance(raw_avail, bool):
                    return _invalid_envelope(resp.http_status, "INVALID_BALANCE_AVAIL")
                s_avail = str(raw_avail).strip()
                if not s_avail:
                    return _invalid_envelope(resp.http_status, "INVALID_BALANCE_AVAIL")
                try:
                    dec = Decimal(s_avail)
                    if not dec.is_finite() or dec < Decimal("0"):
                        return _invalid_envelope(resp.http_status, "INVALID_BALANCE_AVAIL")
                except (InvalidOperation, ValueError, TypeError):
                    return _invalid_envelope(resp.http_status, "INVALID_BALANCE_AVAIL")
        return resp

    async def get_positions(
        self,
        inst_type: str = "SWAP",
        inst_id: Optional[str] = None,
    ) -> OKXApiResponse:
        params: dict[str, Any] = {"instType": str(inst_type)}
        if inst_id:
            params["instId"] = str(inst_id)
        resp = await self._request("GET", "/api/v5/account/positions", params=params)
        if resp.ok:
            for row in resp.data:
                if not str(row.get("instId", "") or "").strip():
                    return _invalid_envelope(resp.http_status, "INVALID_POSITIONS_DATA")
                raw_pos = row.get("pos")
                if raw_pos is None or isinstance(raw_pos, bool):
                    return _invalid_envelope(resp.http_status, "INVALID_POSITIONS_DATA")
                pos_s = str(raw_pos).strip()
                if not pos_s:
                    return _invalid_envelope(resp.http_status, "INVALID_POSITIONS_DATA")
                try:
                    if not Decimal(pos_s).is_finite():
                        return _invalid_envelope(resp.http_status, "INVALID_POSITIONS_DATA")
                except (InvalidOperation, ValueError, TypeError):
                    return _invalid_envelope(resp.http_status, "INVALID_POSITIONS_DATA")
        return resp

    async def get_positions_history(
        self,
        inst_type: str = "SWAP",
        inst_id: Optional[str] = None,
        limit: int = 100,
    ) -> OKXApiResponse:
        """Read-only fetch of closed positions history (`GET /api/v5/account/positions-history`)."""
        try:
            clamped_limit = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            clamped_limit = 100
        params: dict[str, Any] = {
            "instType": str(inst_type),
            "limit": str(clamped_limit),
        }
        if inst_id:
            params["instId"] = str(inst_id)
        resp = await self._request("GET", "/api/v5/account/positions-history", params=params)
        if not resp.ok and resp.transport_error and resp.msg == "MALFORMED_OKX_DATA":
            return _invalid_envelope(resp.http_status, "INVALID_POSITIONS_HISTORY_DATA")
        if resp.ok:
            if not isinstance(resp.data, list) or not all(isinstance(row, Mapping) for row in resp.data):
                return _invalid_envelope(resp.http_status, "INVALID_POSITIONS_HISTORY_DATA")
        return resp
