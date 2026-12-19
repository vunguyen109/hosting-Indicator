"""Read-only public OKX V5 market data & instrument spec client (no API keys)."""

from __future__ import annotations

import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping, Optional

import aiohttp

from execution.models import OKX_SWAP_SYMBOLS, InstrumentSpec, TickerSnapshot

logger = logging.getLogger("IndicatorEngine.Execution.OKXPublic")

OKX_INSTRUMENTS_URL = "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
OKX_TICKER_URL = "https://www.okx.com/api/v5/market/ticker"

JsonFetcher = Callable[[str, Optional[Mapping[str, str]]], Awaitable[Optional[dict[str, Any]]]]


def _to_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    try:
        dec = Decimal(str(val).strip())
        if not dec.is_finite():
            return None
        return dec
    except (InvalidOperation, ValueError, TypeError):
        return None


class OKXPublicClient:
    """
    Read-only OKX V5 public market data client with TTL spec caching and offline DI support.
    Never requires API credentials and never calls private trading endpoints.
    """

    def __init__(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        fetcher: Optional[JsonFetcher] = None,
        clock: Optional[Callable[[], float]] = None,
        spec_ttl_seconds: float = 3600.0,
        timeout_seconds: float = 10.0,
        simulated: bool = False,
    ) -> None:
        self._session = session
        self._owns_session = False
        self._fetcher = fetcher
        self._clock = clock or time.time
        self._spec_ttl_seconds = max(0.0, float(spec_ttl_seconds))
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._simulated = bool(simulated)
        self._spec_cache: dict[str, InstrumentSpec] = {}
        self._spec_cache_ts: float = 0.0

    @property
    def is_simulated(self) -> bool:
        return self._simulated

    @property
    def request_headers(self) -> dict[str, str]:
        return {"x-simulated-trading": "1"} if self._simulated else {}

    def attach_session(self, session: Optional[aiohttp.ClientSession]) -> None:
        """Attach orchestrator's shared ClientSession when initialized."""
        if session is not None:
            self._session = session
            self._owns_session = False

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        if self._owns_session:
            self._session = None
            self._owns_session = False

    async def _get_json(self, url: str, params: Optional[Mapping[str, str]] = None) -> Optional[dict[str, Any]]:
        if self._fetcher is not None:
            try:
                return await self._fetcher(url, params)
            except Exception as exc:
                logger.warning(f"[OKXPublic] Custom fetcher failed for {url}: {exc}")
                return None

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout_seconds),
            )
            self._owns_session = True

        try:
            headers = self.request_headers or None
            async with self._session.get(
                url,
                params=dict(params) if params else None,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self._timeout_seconds),
            ) as resp:
                if resp.status != 200:
                    logger.warning(f"[OKXPublic] HTTP {resp.status} from {url}")
                    return None
                data = await resp.json(content_type=None)
                return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.warning(f"[OKXPublic] Request failed for {url}: {exc}")
            return None

    @staticmethod
    def parse_instrument(item: Mapping[str, Any]) -> Optional[InstrumentSpec]:
        inst_id = str(item.get("instId", "") or "").strip()
        if not inst_id:
            return None
        raw_ct_mult = item.get("ctMult")
        if raw_ct_mult in (None, ""):
            ct_mult = Decimal("1")
        else:
            ct_mult = _to_decimal(raw_ct_mult)
            if ct_mult is None or ct_mult <= 0:
                return None
        ct_val = _to_decimal(item.get("ctVal"))
        min_sz = _to_decimal(item.get("minSz"))
        lot_sz = _to_decimal(item.get("lotSz"))
        tick_sz = _to_decimal(item.get("tickSz"))
        max_lev = _to_decimal(item.get("lever"))
        if (
            ct_val is None or ct_val <= 0
            or min_sz is None or min_sz <= 0
            or lot_sz is None or lot_sz <= 0
            or tick_sz is None or tick_sz <= 0
            or max_lev is None or max_lev <= 0
        ):
            return None
        effective_ct_val = ct_val * ct_mult
        return InstrumentSpec(
            inst_id=inst_id,
            ct_val=effective_ct_val,
            min_sz=min_sz,
            lot_sz=lot_sz,
            tick_sz=tick_sz,
            max_lev=max_lev,
            ct_val_ccy=str(item.get("ctValCcy", "") or "").strip(),
            state=str(item.get("state", "") or "").strip(),
        )

    @staticmethod
    def parse_ticker(inst_id: str, item: Mapping[str, Any], now_sec: float) -> Optional[TickerSnapshot]:
        bid = _to_decimal(item.get("bidPx"))
        ask = _to_decimal(item.get("askPx"))
        last = _to_decimal(item.get("last"))
        if bid is None or ask is None or bid <= 0 or ask < bid:
            return None
        if last is None or last <= 0:
            last = (bid + ask) / Decimal("2")
        ts_ms = _to_decimal(item.get("ts"))
        ts_sec = float(ts_ms / Decimal("1000")) if (ts_ms is not None and ts_ms > 0) else float(now_sec)
        return TickerSnapshot(
            inst_id=str(item.get("instId") or inst_id),
            bid=bid,
            ask=ask,
            last=last,
            ts_sec=ts_sec,
        )

    async def refresh_specs(self, force: bool = False) -> dict[str, InstrumentSpec]:
        now = float(self._clock())
        if not force and self._spec_cache and (now - self._spec_cache_ts) < self._spec_ttl_seconds:
            return dict(self._spec_cache)

        # Invalidate stale/expired cache before refreshing so errors or empty data never leak stale specs
        self._spec_cache = {}
        self._spec_cache_ts = 0.0

        payload = await self._get_json(OKX_INSTRUMENTS_URL, None)
        if not isinstance(payload, dict) or str(payload.get("code", "")) not in ("0", ""):
            return {}

        rows = payload.get("data")
        if not isinstance(rows, list):
            return {}

        target_ids = set(OKX_SWAP_SYMBOLS.values())
        parsed: dict[str, InstrumentSpec] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            spec = self.parse_instrument(row)
            if spec is not None and spec.inst_id in target_ids:
                parsed[spec.inst_id] = spec

        self._spec_cache = parsed
        self._spec_cache_ts = now
        return dict(self._spec_cache)

    async def get_spec(self, asset: str) -> Optional[InstrumentSpec]:
        inst_id = OKX_SWAP_SYMBOLS.get(str(asset or "").strip().upper())
        if not inst_id:
            return None
        now = float(self._clock())
        was_cached_fresh = bool(self._spec_cache and (now - self._spec_cache_ts) < self._spec_ttl_seconds)
        specs = await self.refresh_specs(force=False)
        spec = specs.get(inst_id)
        if spec is None and was_cached_fresh:
            specs = await self.refresh_specs(force=True)
            spec = specs.get(inst_id)
        return spec

    async def get_ticker(self, asset: str) -> Optional[TickerSnapshot]:
        inst_id = OKX_SWAP_SYMBOLS.get(str(asset or "").strip().upper())
        if not inst_id:
            return None
        payload = await self._get_json(OKX_TICKER_URL, {"instId": inst_id})
        if not isinstance(payload, dict):
            return None
        code = str(payload.get("code", ""))
        if code and code != "0":
            return None
        rows = payload.get("data")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], Mapping):
            return None
        return self.parse_ticker(inst_id, rows[0], float(self._clock()))
