"""
HOSTING INDICATOR ENGINE v1.0
Low-Resource Quant Engine | 1.5vCore - 2GB RAM - 2GB Disk

Assets  : BTC/USDT - XAU/USD - USO (Crude Oil ETF)
Signals : EMA crossover - RSI OB/OS - BB squeeze - ATR breakout
Stack   : Python 3.11+ - asyncio - aiohttp (with aiohttp.web Dashboard) - stdlib only

Memory strategy:
  - CircularBuffer fixed 300 candles/asset  -> ~72 KB total RAM
  - No pandas/numpy (saves ~80MB baseline RAM)
  - All indicator functions are pure-math implementations
  - State persist = atomic JSON write every 15 min (<2MB)
  - Log rotating 5MB x 2 files = max 15MB on disk
  - Embedded aiohttp.web Dashboard: 0 external dependencies, <5MB RAM
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import hmac
import json
import logging
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.parse
import uuid
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from logging.handlers import RotatingFileHandler
from typing import Any, Mapping, Optional

# Force stdout/stderr unbuffered mode immediately for cloud container environments (Botkeep/Docker)
os.environ["PYTHONUNBUFFERED"] = "1"
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")
except Exception:
    pass

print("[BOOT] Indicator Engine bootstrapping...", flush=True)

import aiohttp  # pip install aiohttp
from aiohttp import web

from x5dca_simulation import (
    Candle as X5Candle,
    Direction as X5Direction,
    Position as X5Position,
    PositionLedger as X5PositionLedger,
    PositionStatus as X5PositionStatus,
    SimConfig as X5SimConfig,
    X5DCASimulator,
)
from execution import (
    DEFAULT_EXECUTION_ASSETS,
    ExecutionConfig,
    ExecutionManager,
    ExecutionMode,
    SignalIntentRequest,
    make_signal_key,
)


def _load_dotenv(filepath: str = ".env") -> None:
    """Zero-dependency .env loader using standard library only."""
    target_path = filepath
    if not os.path.exists(target_path) and filepath == ".env":
        fallback_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
        if os.path.exists(fallback_path):
            target_path = fallback_path
    if not os.path.exists(target_path):
        return
    try:
        with open(target_path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
                    v = v[1:-1]
                if k and (k not in os.environ or (not os.environ.get(k, "").strip() and v != "")):
                    os.environ[k] = v
    except Exception:
        pass


_load_dotenv()


ENV_CONFIG_WHITELIST: frozenset[str] = frozenset({
    "TWELVE_API_KEY",
    "TG_BOT_TOKEN",
    "TG_CHAT_ID",
    "DISCORD_WEBHOOK_URL",
})

API_CONFIG_ALLOWED_KEYS: frozenset[str] = frozenset({
    "twelvedata_api_key",
    "telegram_bot_token",
    "telegram_chat_id",
    "discord_webhook_url",
})


def _get_admin_token() -> str:
    """Read ADMIN_TOKEN from environment without exposing it in CONFIG or API responses."""
    return os.environ.get("ADMIN_TOKEN", "").strip()


_FORBIDDEN_CONFIG_VALUE_CHARS: frozenset[str] = frozenset({'"', "'", "\\", "#"})


def _is_empty_or_spaces_only(raw_val: str) -> bool:
    """Return True only if raw_val is empty or consists strictly of ASCII space (0x20) characters."""
    return raw_val == "" or all(ch == " " for ch in raw_val)


def _is_valid_config_value(val: str, max_len: int = 512) -> bool:
    """
    Validate hot-config value before applying:
    - Printable ASCII without whitespace (0x21..0x7E)
    - Disallow ", ', \\, #
    - Length 1..max_len (<= 512)
    """
    if not isinstance(val, str) or not (1 <= len(val) <= max_len):
        return False
    for ch in val:
        code = ord(ch)
        if code < 0x21 or code > 0x7E or ch in _FORBIDDEN_CONFIG_VALUE_CHARS:
            return False
    return True


def _check_bearer_authorization(request: web.Request, admin_token: str) -> bool:
    """
    Verify Authorization: Bearer <token> using constant-time byte comparison.
    Reads raw header bytes so arbitrary non-ASCII bytes never raise 500.
    """
    if not admin_token:
        return False
    try:
        raw_auth: Optional[bytes] = None
        for h_name, h_val in getattr(request, "raw_headers", ()):
            if isinstance(h_name, bytes) and h_name.lower() == b"authorization":
                raw_auth = (
                    h_val
                    if isinstance(h_val, bytes)
                    else str(h_val).encode("utf-8", errors="surrogateescape")
                )
                break
        if raw_auth is None:
            auth_str = request.headers.get("Authorization", "")
            if not auth_str:
                return False
            raw_auth = auth_str.encode("utf-8", errors="surrogateescape")
        prefix = b"Bearer "
        if not raw_auth.startswith(prefix):
            return False
        provided_bytes = raw_auth[len(prefix):].strip()
        if not provided_bytes:
            return False
        expected_bytes = admin_token.encode("utf-8", errors="surrogateescape")
        return hmac.compare_digest(provided_bytes, expected_bytes)
    except Exception:
        return False


def _update_dotenv(updates: dict[str, str], filepath: Optional[str] = None) -> None:
    """Safely update or append whitelisted key-value pairs to .env file, preserving all other lines."""
    if filepath is None:
        filepath = CONFIG.get("DOTENV_PATH", os.path.join(BASE_DIR, ".env"))
    allowed_env_keys = set(CONFIG.get("ENV_CONFIG_WHITELIST", ENV_CONFIG_WHITELIST))
    max_val_len = int(CONFIG.get("CONFIG_MAX_VALUE_LEN", 512))
    safe_updates: dict[str, str] = {}
    for k, v in updates.items():
        if k in allowed_env_keys and k != "ADMIN_TOKEN":
            if not isinstance(v, str) or not _is_valid_config_value(v, max_len=max_val_len):
                raise ValueError(f"Invalid configuration value for {k}")
            safe_updates[k] = v
    if not safe_updates:
        return

    lines: list[str] = []
    keys_updated: set[str] = set()
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        lines = []

    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in safe_updates:
                new_lines.append(f"{k}={safe_updates[k]}\n")
                keys_updated.add(k)
                continue
        new_lines.append(line)

    if new_lines and not new_lines[-1].endswith("\n"):
        new_lines[-1] = new_lines[-1] + "\n"

    for k, v in safe_updates.items():
        if k not in keys_updated and v:
            new_lines.append(f"{k}={v}\n")

    dir_path = os.path.dirname(os.path.abspath(filepath)) or "."
    fd, tmp_path = tempfile.mkstemp(dir=dir_path, prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
        os.replace(tmp_path, filepath)
    except Exception as exc:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        print(f"[WARN] Failed to write to {filepath}: {redact(exc, extra_secrets=safe_updates.values())}", flush=True)
        raise


def _parse_port(default: int = 8080) -> int:
    """Safely parse web port from environment variables, handling empty/invalid strings."""
    raw = os.environ.get("SERVER_PORT") or os.environ.get("PORT")
    if not raw:
        return default
    raw_clean = str(raw).strip().lstrip(":")
    try:
        port = int(raw_clean)
        return port if 1 <= port <= 65535 else default
    except (ValueError, TypeError):
        return default


BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# =============================================================================
# SECTION 1: CONFIGURATION
# =============================================================================

CONFIG = {
    # ---- Web Dashboard --------------------------------------------------
    # Botkeep assigns port via SERVER_PORT, or standard PORT env var
    "web_host":           os.environ.get("HOST", "0.0.0.0"),
    "web_port":           _parse_port(8080),

    # ---- Telegram (legacy/optional) & Discord Webhook -------------------
    # Optional: If not provided or default placeholder, engine runs in Web/Console mode
    "telegram_bot_token":     os.environ.get("TG_BOT_TOKEN", "").strip(),
    "telegram_chat_id":       os.environ.get("TG_CHAT_ID",   "").strip(),
    "discord_webhook_url":    os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
    "alert_cooldown_minutes": 15,
    "dedup_window_seconds":   300,

    # ---- API Keys -------------------------------------------------------
    # TwelveData free tier: 800 requests/day (~33/hour). Used for XAU & OIL.
    "twelvedata_api_key": os.environ.get("TWELVE_API_KEY", "").strip(),

    # ---- Asset definitions ----------------------------------------------
    "assets": {
        "BTC": {
            "name":       "Bitcoin",
            "source":     "binance",
            "symbol":     "BTCUSDT",
            "timeframes": ["1h", "4h"],
            "enabled":    True,
        },
        "ETH": {
            "name":       "Ethereum",
            "source":     "binance",
            "symbol":     "ETHUSDT",
            "timeframes": ["1h", "4h"],
            "enabled":    True,
        },
        "XAU": {
            "name":       "Gold",
            "source":     "twelvedata",
            "symbol":     "XAU/USD",
            "timeframes": ["1h", "4h"],
            "enabled":    True,
        },
        "XAG": {
            "name":       "Silver",
            "source":     "yahoo",
            "symbol":     "SI=F",
            "timeframes": ["1h", "4h"],
            "enabled":    True,
        },
        "WTI": {
            "name":       "WTI Crude Oil",
            "source":     "yahoo",
            "symbol":     "CL=F",
            "timeframes": ["1h", "4h"],
            "enabled":    True,
        },
        "BRENT": {
            "name":       "Brent Crude Oil",
            "source":     "yahoo",
            "symbol":     "BZ=F",
            "timeframes": ["1h", "4h"],
            "enabled":    True,
        },
    },

    # ---- Circular buffer ------------------------------------------------
    "buffer_size": 300,          # candles kept in RAM per (asset, timeframe)

    # ---- Indicator parameters -------------------------------------------
    "ema_fast":    20,
    "ema_slow":    50,
    "rsi_period":  14,
    "bb_period":   20,
    "bb_std":      2.0,
    "atr_period":  14,

    # ---- Signal thresholds ----------------------------------------------
    "rsi_overbought":          70.0,
    "rsi_oversold":            30.0,
    "atr_breakout_multiplier": 1.5,   # ATR x1.5 spike = breakout signal

    # ---- Confluence Decision Engine thresholds --------------------------
    # Ngưỡng phân loại EMA Trend (đơn vị: số lần ATR giữa EMA20-EMA50)
    "EMA_TREND_STRONG_ATR_MULT":    0.5,   # > 0.5*ATR => "rõ rệt"
    "EMA_TREND_WEAK_ATR_MULT":      0.15,  # > 0.15*ATR => "nghiêng"

    # Ngưỡng phân loại RSI Zone
    "RSI_EXTREME_OVERSOLD":         25,
    "RSI_LEAN_OVERSOLD":            40,
    "RSI_LEAN_OVERBOUGHT":          60,
    "RSI_EXTREME_OVERBOUGHT":       75,

    # Ngưỡng phân loại vị trí Bollinger Band (% độ rộng dải)
    "BB_EDGE_ZONE_PCT":             0.15,  # 15% sát biên => "chạm biên"

    # Số nến gần nhất để kiểm tra tín hiệu mâu thuẫn
    "CONFLICT_LOOKBACK_CANDLES":    2,

    # Hệ số ATR cho Stop Loss / Take Profit
    "SL_ATR_MULTIPLIER":            1.5,
    "TP1_RR_RATIO":                 1.0,   # R:R 1:1 cho TP1
    "TP2_ATR_MULTIPLIER":           3.0,   # TP2 tham khảo (song song rule trailing theo EMA)

    # Ngưỡng coi là "giá đã gần EMA20, có thể entry ngay" thay vì "chờ pullback"
    "ENTRY_PULLBACK_ATR_THRESHOLD": 0.3,

    # Ngưỡng cảnh báo advice có khả năng lỗi thời khi giá trôi quá X lần ATR kể từ lúc tính
    "STALE_ADVICE_ATR_THRESHOLD":    1.0,

    # Ngưỡng cập nhật/làm tươi lại vùng entry_zone (bội số ATR lệch khỏi EMA20)
    "ENTRY_ZONE_REFRESH_ATR_THRESHOLD": 0.3,

    # Số nến gần nhất dùng để phát hiện biến động ngược dòng mạnh
    "COUNTER_MOVE_LOOKBACK_CANDLES": 3,
    # Ngưỡng: biến động giá (đơn vị lần ATR) trong N nến gần nhất được coi là "counter-move" đủ mạnh để nghi ngờ xu hướng EMA
    "COUNTER_MOVE_ATR_THRESHOLD":    2.0,

    # Đòn bẩy và % vốn mặc định — dùng để quy đổi và hiển thị minh họa
    "DEFAULT_LEVERAGE":             5,
    "DEFAULT_ACCOUNT_RISK_PCT":     0.10,

    # X5-DCA + TP1 Breakeven SL (Single Source of Truth với x5dca_simulation.py)
    "ENABLE_X5_DCA":                 True,
    "ENABLE_TP1_BREAKEVEN_SL":       True,
    "X5DCA_INITIAL_EQUITY":          100.0,
    "X5DCA_COMPOUNDING_ENABLED":     str(os.environ.get("X5DCA_COMPOUNDING_ENABLED", "true")).strip().lower() not in ("0", "false", "no", "off"),
    "X5DCA_LEVERAGE":                5.0,
    "X5DCA_INITIAL_MARGIN_PCT":      0.15,
    "X5DCA_MAX_ACTIVE_POSITIONS":    5,
    "X5DCA_DCA_MARGIN_LOSS_TRIGGER": 0.80,
    "X5DCA_DCA_NOTIONAL_PCT":        0.25,
    "X5DCA_DCA_SLIPPAGE":            0.0002,
    "X5DCA_TAKER_FEE":               0.0005,
    "X5DCA_MAKER_FEE":               0.0002,
    "X5DCA_SL_SLIPPAGE":             0.0005,
    "X5DCA_LIQ_SLIPPAGE":            0.0005,
    "X5DCA_LIQ_BUFFER":              0.975,
    "X5DCA_TP_TIERS":                (0.010, 0.015, 0.020),
    "X5DCA_TP_PCTS":                 (0.40, 0.35, 0.25),
    "X5DCA_TP_PRICE_DECIMALS":       4,

    # Multi-tier TP định nghĩa trực tiếp bằng % LỢI NHUẬN TRÊN VỐN KÝ QUỸ mong muốn
    # price_move_pct = margin_profit_pct / leverage (với leverage=5, margin 5% -> giá 1%)
    "SWING_TP_LEVELS_MARGIN_PCT": [
        {"margin_profit_pct": 5.0,  "close_pct": 0.40, "label": "TP1 - Chốt lời sớm"},
        {"margin_profit_pct": 7.5,  "close_pct": 0.35, "label": "TP2 - Mục tiêu chính"},
        {"margin_profit_pct": 10.0, "close_pct": 0.25, "label": "TP3 - Mục tiêu tối đa"},
    ],

    # Ngưỡng đánh giá tính khả thi — tính theo % BIẾN ĐỘNG GIÁ thực tế (đã quy đổi từ margin %)
    "PRICE_MOVE_FEASIBLE_MAX_PCT":      0.03,  # price move > 3% mới coi là "tham vọng"
    "PRICE_MOVE_FEASIBLE_MIN_ATR_MULT": 1.0,   # price move < 1x ATR thì "quá gần, dễ đạt nhưng R:R kém"

    # ---- Polling timing -------------------------------------------------
    # Poll 5 seconds after candle close for Binance; 20 seconds for TwelveData & Yahoo Finance to settle
    "poll_offset_seconds":            5,
    "twelvedata_poll_offset_seconds": 20,
    "yahoo_poll_offset_seconds":      20,

    # ---- State persistence (absolute path based on BASE_DIR) ------------
    "state_file":           os.path.abspath(os.environ.get("STATE_FILE", os.path.join(BASE_DIR, "data", "state.json"))),
    "state_max_bytes":      1_500_000,   # 1.5 MB ceiling before trim
    "state_flush_interval": 900,         # flush every 15 minutes

    # ---- Logging (absolute path based on BASE_DIR) ----------------------
    "log_file":        os.path.abspath(os.environ.get("LOG_FILE", os.path.join(BASE_DIR, "logs", "app.log"))),
    "log_max_bytes":    5_242_880,       # 5 MB per file
    "log_backup_count": 2,               # 2 backup files => max 15 MB logs

    # ---- Disk watchdog --------------------------------------------------
    "disk_alert_threshold_pct": 70,      # alert when disk > 70 %
    "disk_check_interval":      21600,   # check every 6 hours

    # ---- Signal Outcome Tracker (Paper-tracking / Forward-testing) ------
    "TRACKER_ENABLED_TIMEFRAMES":   ["1h", "4h"],
    "TRACK_PENDING_EXPIRY_CANDLES": {"1h": 5, "4h": 5},
    "TRACK_OPEN_EXPIRY_CANDLES":    {"1h": 72, "4h": 18},
    "TRACKER_DEFAULT_LEVERAGE":     5,
    "TRACKER_MAX_HISTORY_RECORDS":  500,
    "TRACKER_MAX_DB_SIZE_MB":       20,
    "TRACKER_DB_PATH":              os.path.abspath(os.environ.get("TRACKER_DB_PATH", os.path.join(BASE_DIR, "data", "signal_tracker.db"))),

    # ---- Supported & Deprecated Timeframes ------------------------------
    "SUPPORTED_TIMEFRAMES":         ["1h", "4h"],
    "DEPRECATED_TIMEFRAMES":        ["15m", "15min"],
    "TIMEFRAME_ORDER":              ["1h", "4h"],
    "TRACKABLE_TIMEFRAMES":         ["1h", "4h"],
    "CONFIDENCE_HIDE_ACTION_LEVELS":["LOW", "Thấp"],

    # ---- Security & Hot-Config Controls (WP-S) --------------------------
    "DOTENV_PATH":                  os.path.abspath(os.environ.get("DOTENV_PATH", os.path.join(BASE_DIR, ".env"))),
    "ENV_CONFIG_WHITELIST":         ("TWELVE_API_KEY", "TG_BOT_TOKEN", "TG_CHAT_ID", "DISCORD_WEBHOOK_URL"),
    "API_CONFIG_ALLOWED_KEYS":      ("twelvedata_api_key", "telegram_bot_token", "telegram_chat_id", "discord_webhook_url"),
    "CONFIG_MAX_BODY_BYTES":        4096,
    "CONFIG_MAX_VALUE_LEN":         512,
    "CONFIG_MIN_ADMIN_TOKEN_LEN":   32,
    "CONFIG_AUTH_MAX_FAILURES_PER_MIN": 5,
    "CONFIG_AUTH_WINDOW_SECONDS":   60,
    "CONFIG_AUTH_MAX_TRACKED_IPS":  1024,

    # ---- Minimal Discord Alert Controls ---------------------------------
    "DISCORD_ALERT_WHITELIST": ("ADVICE_BUY", "ADVICE_SELL", "BREAKEVEN_SL_ACTIVATED", "ORDER_EXPIRED", "DCA_FILLED"),
    "DISCORD_RULE_SIGNALS_ENABLED": False,
    "DISCORD_STARTUP_ALERT_ENABLED": False,
    "DISCORD_DISK_ALERT_ENABLED": False,

    # ---- Execution Gateway (OFF -> SHADOW -> TESTNET -> LIVE) -------------
    "EXECUTION_MODE":                 os.environ.get("EXECUTION_MODE", "OFF"),
    "EXECUTION_LIVE_ARMED":           os.environ.get("EXECUTION_LIVE_ARMED", "false"),
    "EXECUTION_DB_PATH":              os.environ.get("EXECUTION_DB_PATH", ""),
    "EXECUTION_EQUITY_USDT":          os.environ.get("EXECUTION_EQUITY_USDT", "100.0"),
    "EXECUTION_DYNAMIC_EQUITY":       os.environ.get("EXECUTION_DYNAMIC_EQUITY", "true"),
    "EXECUTION_MIN_EQUITY_USDT":      os.environ.get("EXECUTION_MIN_EQUITY_USDT", "0"),
    "EXECUTION_MAX_ACTIVE_POSITIONS": os.environ.get("EXECUTION_MAX_ACTIVE_POSITIONS", ""),
    "EXECUTION_MAX_DCA_PER_POSITION": os.environ.get("EXECUTION_MAX_DCA_PER_POSITION", "2"),
    "EXECUTION_MAX_BASIS_PCT":        os.environ.get("EXECUTION_MAX_BASIS_PCT", "0.015"),
    "EXECUTION_STALE_SEC":            os.environ.get("EXECUTION_STALE_SEC", "900"),
    "EXECUTION_KILL_SWITCH":          os.environ.get("EXECUTION_KILL_SWITCH", "false"),
    "EXECUTION_ASSETS":               DEFAULT_EXECUTION_ASSETS,
}


_RE_DISCORD_WEBHOOK = re.compile(
    r"(https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/webhooks/\d+/)([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_RE_TG_BOT_URL = re.compile(r"(bot\d{5,15}:)[A-Za-z0-9_-]{8,}", re.IGNORECASE)
_RE_TG_STANDALONE = re.compile(r"\b(\d{6,15}):[A-Za-z0-9_-]{20,}\b")
_RE_QUERY_SECRET = re.compile(
    r"((?:apikey|api_key|access_token|secret|password|admin_token)\s*(?:=|:|%3D)\s*[\'\"]?)([^\s&\"'\]\)\,;>]+)",
    re.IGNORECASE,
)
_RE_AUTH_HEADER = re.compile(
    r"(Authorization\s*[\"'=:]+\s*(?:Bearer\s+)?)([^\s\"'\]\)\,;>]+)",
    re.IGNORECASE,
)
_RE_BEARER = re.compile(r"(\bBearer\s+)([^\s\"'\]\)\,;>]+)", re.IGNORECASE)
_RE_CHAT_ID = re.compile(r"(chat_id\s*[\"'=:]+\s*[\'\"]?)(-?\d{6,15})", re.IGNORECASE)

_DEFAULT_DISCORD_ALERT_WHITELIST = (
    "ADVICE_BUY",
    "ADVICE_SELL",
    "BREAKEVEN_SL_ACTIVATED",
    "ORDER_EXPIRED",
    "DCA_FILLED",
)
_RULE_ENGINE_SIGNAL_TYPES = frozenset({
    "EMA_CROSS_UP",
    "EMA_CROSS_DOWN",
    "RSI_OVERBOUGHT",
    "RSI_OVERSOLD",
    "BB_BREAKOUT_UP",
    "BB_BREAKOUT_DOWN",
    "ATR_SPIKE",
})


def _is_discord_signal_allowed(signal_type: str, flag_key: Optional[str] = None) -> bool:
    """Return True iff `signal_type` is in `DISCORD_ALERT_WHITELIST` and optional config flag is enabled."""
    whitelist = set(CONFIG.get("DISCORD_ALERT_WHITELIST", _DEFAULT_DISCORD_ALERT_WHITELIST) or ())
    if str(signal_type) not in whitelist:
        return False
    if flag_key is not None:
        return bool(CONFIG.get(flag_key, False))
    return True


def redact(value: Any, extra_secrets: Any = None) -> str:
    """
    Redact secrets, tokens, API keys, webhooks, and chat IDs from strings or exceptions.
    Handles str(exc), exc.args, aiohttp request_info URLs, and optional extra in-flight secrets.
    """
    if value is None:
        return ""
    if isinstance(value, BaseException):
        parts: list[str] = []
        s_exc = str(value)
        if s_exc:
            parts.append(s_exc)
        if getattr(value, "args", None):
            for arg in value.args:
                s_arg = str(arg)
                if s_arg and s_arg not in parts:
                    parts.append(s_arg)
        req_info = getattr(value, "request_info", None)
        if req_info is not None:
            real_url = getattr(req_info, "real_url", None)
            if real_url is not None and str(real_url) not in " ".join(parts):
                parts.append(f"url={real_url}")
        url_attr = getattr(value, "url", None)
        if url_attr is not None and str(url_attr) not in " ".join(parts):
            parts.append(f"url={url_attr}")
        text = " | ".join(parts) if parts else repr(value)
    else:
        text = str(value)

    if not text:
        return text

    text = _RE_DISCORD_WEBHOOK.sub(r"\1****", text)
    text = _RE_TG_BOT_URL.sub(r"\1****", text)
    text = _RE_TG_STANDALONE.sub(r"\1:****", text)
    text = _RE_QUERY_SECRET.sub(r"\1****", text)
    text = _RE_AUTH_HEADER.sub(r"\1****", text)
    text = _RE_BEARER.sub(r"\1****", text)
    text = _RE_CHAT_ID.sub(r"\1****", text)

    extra_list = [str(s).strip() for s in (extra_secrets or ()) if s and len(str(s).strip()) >= 6]
    raw_discord_urls = (
        str(CONFIG.get("discord_webhook_url") or ""),
        os.environ.get("DISCORD_WEBHOOK_URL", ""),
        *extra_list,
    )
    discord_tokens: list[str] = []
    for raw_du in raw_discord_urls:
        m_du = _RE_DISCORD_WEBHOOK.search(raw_du or "")
        if m_du and m_du.group(2):
            discord_tokens.append(m_du.group(2))

    dynamic_secrets = (
        _get_admin_token(),
        str(CONFIG.get("twelvedata_api_key") or ""),
        str(CONFIG.get("telegram_bot_token") or ""),
        str(CONFIG.get("telegram_chat_id") or ""),
        os.environ.get("DISCORD_WEBHOOK_URL", ""),
        str(CONFIG.get("discord_webhook_url") or ""),
        os.environ.get("TWELVE_API_KEY", ""),
        os.environ.get("TG_BOT_TOKEN", ""),
        os.environ.get("TG_CHAT_ID", ""),
    )
    secrets_to_mask: list[str] = []
    for raw_sec in dynamic_secrets:
        sec = (raw_sec or "").strip()
        if len(sec) >= 6 and not sec.startswith(("YOUR_", "your_")):
            secrets_to_mask.append(sec)
    # Validated webhook tokens and caller-supplied in-flight secrets must always be redacted even if prefixed with YOUR_/your_
    for tok_or_extra in (*discord_tokens, *extra_list):
        sec = (tok_or_extra or "").strip()
        if len(sec) >= 6:
            secrets_to_mask.append(sec)
    for sec in secrets_to_mask:
        if sec in text:
            text = text.replace(sec, "****")
        quoted = urllib.parse.quote(sec, safe="")
        if len(quoted) >= 6 and quoted in text:
            text = text.replace(quoted, "****")

    return text


class RedactingLogFilter(logging.Filter):
    """Second-layer defense filter attached to all logging handlers and loggers."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = redact(rendered)
            record.args = ()
        except Exception:
            record.msg = redact(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(redact(a) if isinstance(a, (str, BaseException)) else a for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {
                    k: (redact(v) if isinstance(v, (str, BaseException)) else v)
                    for k, v in record.args.items()
                }
        if record.exc_info and record.exc_info[1] is not None:
            fmt = logging.Formatter()
            record.exc_text = redact(fmt.formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)
        if getattr(record, "stack_info", None):
            record.stack_info = redact(record.stack_info)
        return True

# Timeframe identifier -> seconds
TF_SECONDS: dict[str, int] = {
    "15m":   900,
    "15min": 900,
    "1h":    3600,
    "4h":    14400,
}


# =============================================================================
# SECTION 2: CIRCULAR BUFFER
# =============================================================================

@dataclass
class Candle:
    """
    Single OHLCV bar.
    Python object overhead ~80 bytes.
    300 candles x 80 B = 24 KB per buffer slot.
    Convention: `ts` is strictly `close_ts_utc` (Unix epoch seconds UTC when the candle closed).
    """
    ts:          int    # Unix timestamp UTC (candle close, seconds)
    open:        float
    high:        float
    low:         float
    close:       float
    volume:      float = 0.0
    open_ts_utc: Optional[int] = None

    @property
    def close_ts_utc(self) -> int:
        return int(self.ts)


class CircularBuffer:
    """
    Fixed-capacity FIFO buffer backed by collections.deque(maxlen=N).
    push() is O(1). Oldest elements are dropped automatically.
    RAM usage is strictly bounded.
    Enforces monotonic timestamps: drops out-of-order bars (ts < last_ts) and
    replaces duplicate bars (ts == last_ts) in place.
    """

    def __init__(self, maxlen: int, asset: str, timeframe: str) -> None:
        self._buf: deque[Candle] = deque(maxlen=maxlen)
        self.asset     = asset
        self.timeframe = timeframe

    def push(self, candle: Candle) -> None:
        if self._buf:
            last_ts = self._buf[-1].ts
            if candle.ts < last_ts:
                logger.warning(
                    f"[CircularBuffer] [{self.asset} {self.timeframe}] "
                    f"Ignoring out-of-order candle ts={candle.ts} < last_ts={last_ts}"
                )
                return
            if candle.ts == last_ts:
                self._buf[-1] = candle
                return
        self._buf.append(candle)

    def is_full(self) -> bool:
        return len(self._buf) == self._buf.maxlen

    def __len__(self) -> int:
        return len(self._buf)

    @property
    def closes(self) -> list[float]:
        return [c.close for c in self._buf]

    @property
    def highs(self) -> list[float]:
        return [c.high for c in self._buf]

    @property
    def lows(self) -> list[float]:
        return [c.low for c in self._buf]

    @property
    def latest(self) -> Optional[Candle]:
        return self._buf[-1] if self._buf else None

    def last_n_candles(self, n: int) -> list[Candle]:
        return list(self._buf)[-n:]

    def candles_as_of(self, decision_ts_utc: int, limit: int = 200) -> list[Candle]:
        """Return closed candles with close_ts_utc <= decision_ts_utc (strict as-of slice)."""
        eligible = [c for c in self._buf if int(c.ts) <= int(decision_ts_utc)]
        return eligible[-limit:] if limit > 0 else eligible


# =============================================================================
# SECTION 3: INDICATOR ENGINE  (pure-math, zero external dependencies)
# =============================================================================

class IndicatorEngine:
    """
    All technical indicators implemented with Python built-ins.
    Zero NumPy / Pandas dependencies saves ~80 MB baseline RAM.
    """

    # --------------------------------------------------------------------- EMA
    @staticmethod
    def ema(values: list[float], period: int) -> Optional[float]:
        """
        Exponential Moving Average.
        Seed: SMA of first `period` values.
        Multiplier k = 2 / (period + 1).
        """
        if len(values) < period:
            return None
        k   = 2.0 / (period + 1)
        val = sum(values[:period]) / period
        for p in values[period:]:
            val = p * k + val * (1.0 - k)
        return val

    # --------------------------------------------------------------------- RSI
    @staticmethod
    def rsi(closes: list[float], period: int = 14) -> Optional[float]:
        """
        Relative Strength Index using Wilder's smoothing technique.
        RSI = 100 - (100 / (1 + RS))
        """
        if len(closes) < period + 1:
            return None
        deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        gains  = [max(d, 0.0)  for d in deltas]
        losses = [max(-d, 0.0) for d in deltas]
        avg_gain = sum(gains[:period])  / period
        avg_loss = sum(losses[:period]) / period
        for i in range(period, len(deltas)):
            avg_gain = (avg_gain * (period - 1) + gains[i])  / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0.0:
            return 100.0
        rs = avg_gain / avg_loss
        return 100.0 - (100.0 / (1.0 + rs))

    # --------------------------------------------------------- BOLLINGER BANDS
    @staticmethod
    def bollinger_bands(
        closes: list[float],
        period: int = 20,
        num_std: float = 2.0,
    ) -> Optional[tuple[float, float, float]]:
        """
        Bollinger Bands: returns (upper, middle, lower).
        middle = SMA(closes, period)
        upper  = middle + num_std * population_std
        lower  = middle - num_std * population_std
        """
        if len(closes) < period:
            return None
        window = closes[-period:]
        mid    = sum(window) / period
        var    = sum((x - mid) ** 2 for x in window) / period
        sd     = math.sqrt(var)
        return (mid + num_std * sd, mid, mid - num_std * sd)

    # --------------------------------------------------------------------- ATR
    @staticmethod
    def atr(candles: list[Candle], period: int = 14) -> Optional[float]:
        """
        Average True Range using Wilder's smoothing.
        TR = max(H - L, |H - C_prev|, |L - C_prev|)
        """
        if len(candles) < period + 1:
            return None
        trs: list[float] = []
        for i in range(1, len(candles)):
            c      = candles[i]
            prev_c = candles[i - 1]
            tr = max(
                c.high - c.low,
                abs(c.high - prev_c.close),
                abs(c.low  - prev_c.close),
            )
            trs.append(tr)
        if len(trs) < period:
            return None
        atr_val = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr_val = (atr_val * (period - 1) + tr) / period
        return atr_val

    # ------------------------------------------------------------------
    @classmethod
    def compute_all_from_candles(cls, candles: list[Candle], asset: str, timeframe: str) -> dict:
        """Compute every indicator from an explicit closed-candle slice."""
        closes = [c.close for c in candles]
        cfg    = CONFIG
        result: dict = {
            "ts":        int(candles[-1].ts) if candles else int(time.time()),
            "asset":     asset,
            "timeframe": timeframe,
            "close":     closes[-1] if closes else None,
            "ema_fast":  cls.ema(closes, cfg["ema_fast"]),
            "ema_slow":  cls.ema(closes, cfg["ema_slow"]),
            "rsi":       cls.rsi(closes, cfg["rsi_period"]),
            "atr":       cls.atr(candles, cfg["atr_period"]),
        }
        bb = cls.bollinger_bands(closes, cfg["bb_period"], cfg["bb_std"])
        if bb:
            result["bb_upper"], result["bb_mid"], result["bb_lower"] = bb
        else:
            result["bb_upper"] = result["bb_mid"] = result["bb_lower"] = None
        return result

    @classmethod
    def compute_all(cls, buf: CircularBuffer) -> dict:
        """Compute every indicator for one CircularBuffer. Returns a result dict."""
        candles = buf.last_n_candles(200)   # last 200 bars is enough
        return cls.compute_all_from_candles(candles, buf.asset, buf.timeframe)


# =============================================================================
# SECTION 4: SIGNAL RULE ENGINE
# =============================================================================

@dataclass
class Signal:
    asset:       str
    timeframe:   str
    signal_type: str   # e.g. "EMA_CROSS_UP", "RSI_OVERBOUGHT", ...
    message:     str   # human-readable text
    price:       float
    ts:          int = field(default_factory=lambda: int(time.time()))
    embed:       Optional[dict] = None
    confidence:  Optional[str] = None
    confidence_score: Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "asset": self.asset,
            "timeframe": self.timeframe,
            "signal_type": self.signal_type,
            "message": self.message,
            "price": self.price,
            "ts": self.ts,
            "time_str": datetime.datetime.fromtimestamp(self.ts, datetime.timezone.utc).strftime("%H:%M:%S UTC"),
            "confidence": self.confidence,
            "confidence_score": self.confidence_score,
        }


class RuleEngine:
    """
    Compares current indicator snapshot to previous to detect state transitions.
    Each call to evaluate() may produce zero or more Signal objects.
    """

    def __init__(self) -> None:
        # prev_state[asset][timeframe] = last indicator dict
        self._prev: dict[str, dict[str, dict]] = {}

    def evaluate(self, curr: dict) -> list[Signal]:
        signals: list[Signal] = []
        asset = curr["asset"]
        tf    = curr["timeframe"]
        prev  = self._prev.get(asset, {}).get(tf, {})
        cfg   = CONFIG

        # ------ 1. EMA Golden / Death Cross ----------------------------------
        ef_now, es_now   = curr.get("ema_fast"), curr.get("ema_slow")
        ef_prev, es_prev = prev.get("ema_fast"), prev.get("ema_slow")

        if all(v is not None for v in (ef_now, es_now, ef_prev, es_prev)):
            if ef_prev <= es_prev and ef_now > es_now:
                signals.append(Signal(
                    asset=asset, timeframe=tf,
                    signal_type="EMA_CROSS_UP",
                    message=(
                        f"*[GOLDEN CROSS] {asset} {tf}*\n"
                        f"EMA{cfg['ema_fast']}={ef_now:.2f} crossed above "
                        f"EMA{cfg['ema_slow']}={es_now:.2f}\n"
                        f"Price: `{curr['close']:.4f}`"
                    ),
                    price=curr["close"],
                ))
            elif ef_prev >= es_prev and ef_now < es_now:
                signals.append(Signal(
                    asset=asset, timeframe=tf,
                    signal_type="EMA_CROSS_DOWN",
                    message=(
                        f"*[DEATH CROSS] {asset} {tf}*\n"
                        f"EMA{cfg['ema_fast']}={ef_now:.2f} crossed below "
                        f"EMA{cfg['ema_slow']}={es_now:.2f}\n"
                        f"Price: `{curr['close']:.4f}`"
                    ),
                    price=curr["close"],
                ))

        # ------ 2. RSI Overbought / Oversold ---------------------------------
        rsi_now, rsi_prev = curr.get("rsi"), prev.get("rsi")
        if rsi_now is not None and rsi_prev is not None:
            ob, oss = cfg["rsi_overbought"], cfg["rsi_oversold"]
            if rsi_prev < ob <= rsi_now:
                signals.append(Signal(
                    asset=asset, timeframe=tf,
                    signal_type="RSI_OVERBOUGHT",
                    message=(
                        f"*[RSI OVERBOUGHT] {asset} {tf}*\n"
                        f"RSI=`{rsi_now:.1f}` > {ob}\n"
                        f"Price: `{curr['close']:.4f}` -- Consider closing long"
                    ),
                    price=curr["close"],
                ))
            elif rsi_prev > oss >= rsi_now:
                signals.append(Signal(
                    asset=asset, timeframe=tf,
                    signal_type="RSI_OVERSOLD",
                    message=(
                        f"*[RSI OVERSOLD] {asset} {tf}*\n"
                        f"RSI=`{rsi_now:.1f}` < {oss}\n"
                        f"Price: `{curr['close']:.4f}` -- Consider buying"
                    ),
                    price=curr["close"],
                ))

        # ------ 3. Bollinger Band Breakout -----------------------------------
        close    = curr.get("close")
        bb_upper = curr.get("bb_upper")
        bb_lower = curr.get("bb_lower")
        if all(v is not None for v in (close, bb_upper, bb_lower)):
            if close > bb_upper:
                signals.append(Signal(
                    asset=asset, timeframe=tf,
                    signal_type="BB_BREAKOUT_UP",
                    message=(
                        f"*[BB BREAKOUT UP] {asset} {tf}*\n"
                        f"Price `{close:.4f}` > BB Upper `{bb_upper:.4f}`"
                    ),
                    price=close,
                ))
            elif close < bb_lower:
                signals.append(Signal(
                    asset=asset, timeframe=tf,
                    signal_type="BB_BREAKOUT_DOWN",
                    message=(
                        f"*[BB BREAKOUT DOWN] {asset} {tf}*\n"
                        f"Price `{close:.4f}` < BB Lower `{bb_lower:.4f}`"
                    ),
                    price=close,
                ))

        # ------ 4. ATR Volatility Spike --------------------------------------
        atr_now, atr_prev = curr.get("atr"), prev.get("atr")
        if atr_now is not None and atr_prev and atr_prev > 0:
            mult = cfg["atr_breakout_multiplier"]
            if atr_now > atr_prev * mult:
                signals.append(Signal(
                    asset=asset, timeframe=tf,
                    signal_type="ATR_SPIKE",
                    message=(
                        f"*[ATR SPIKE] {asset} {tf}*\n"
                        f"ATR=`{atr_now:.4f}` > {mult}x prev ATR=`{atr_prev:.4f}`\n"
                        f"Extreme volatility -- exercise caution!"
                    ),
                    price=curr["close"],
                ))

        # Persist current as previous for next evaluation
        self._prev.setdefault(asset, {})[tf] = curr
        return signals


# =============================================================================
# SECTION 4.5: CONFLUENCE DECISION ENGINE
# =============================================================================

from enum import Enum


class TrendState(str, Enum):
    STRONG_UP = "Tăng rõ rệt"
    LEAN_UP = "Nghiêng tăng"
    NEUTRAL = "Cân bằng"
    LEAN_DOWN = "Nghiêng giảm"
    STRONG_DOWN = "Giảm rõ rệt"


class RsiZone(str, Enum):
    EXTREME_OVERSOLD = "Quá bán sâu"
    LEAN_OVERSOLD = "Nghiêng bán"
    NEUTRAL = "Cân bằng"
    LEAN_OVERBOUGHT = "Nghiêng mua"
    EXTREME_OVERBOUGHT = "Quá mua sâu"


RSI_ZONE_LABEL_MAP: dict[str, str] = {
    "EXTREME_OVERSOLD": "Quá bán sâu",
    "LEAN_OVERSOLD": "Nghiêng bán",
    "NEUTRAL": "Cân bằng",
    "LEAN_OVERBOUGHT": "Nghiêng mua",
    "EXTREME_OVERBOUGHT": "Quá mua sâu",
}


def classify_rsi_zone(rsi: float, cfg: Optional[dict] = None) -> str:
    """Classify RSI value into one of 5 standard zones using unified thresholds (SSOT)."""
    c = cfg or CONFIG
    extreme_os = c.get("RSI_EXTREME_OVERSOLD", 25)
    lean_os = c.get("RSI_LEAN_OVERSOLD", 40)
    lean_ob = c.get("RSI_LEAN_OVERBOUGHT", 60)
    extreme_ob = c.get("RSI_EXTREME_OVERBOUGHT", 75)

    if rsi <= extreme_os:
        return "EXTREME_OVERSOLD"
    if rsi <= lean_os:
        return "LEAN_OVERSOLD"
    if rsi >= extreme_ob:
        return "EXTREME_OVERBOUGHT"
    if rsi >= lean_ob:
        return "LEAN_OVERBOUGHT"
    return "NEUTRAL"


def build_market_mood_gauge(
    rsi: float = 50.0,
    ema_trend: str = "NEUTRAL",
    bb_pos: str = "MIDDLE",
    cfg: Optional[dict] = None,
) -> dict:
    """
    Build Market Mood Gauge object with unified RSI zone classification.
    Guarantees exact label consistency across Gauge and Advice Cards.
    """
    zone = classify_rsi_zone(rsi, cfg=cfg)
    rsi_label = RSI_ZONE_LABEL_MAP.get(zone, "Cân bằng")
    score_rsi = max(0.0, min(100.0, float(rsi)))
    score_ema = 50.0
    score_bb = 50.0
    total_score = round(0.40 * score_ema + 0.35 * score_rsi + 0.25 * score_bb)
    return {
        "total_score": total_score,
        "rsi": float(rsi),
        "rsi_zone": zone,
        "rsi_label": rsi_label,
    }


def _compute_indicators_with_zone(buf: "CircularBuffer") -> dict:
    """SSOT wrapper: tính indicators + gắn rsi_zone ngay tại nguồn.
    PHẢI dùng thay cho IndicatorEngine.compute_all() ở MỌI nơi ghi vào
    _latest_indicators (init / hot-reload / nến đóng), để đảm bảo rsi_zone
    không bao giờ lệch pha giữa các điểm gọi.
    Field mới: "rsi_zone". Không đổi bất kỳ field nào khác của ind (constraint #6).
    """
    ind = IndicatorEngine.compute_all(buf)
    if ind.get("rsi") is not None:
        ind["rsi_zone"] = classify_rsi_zone(ind["rsi"], cfg=CONFIG)
    return ind


def _compute_indicators_as_of(buf: "CircularBuffer", decision_ts_utc: int) -> Optional[dict]:
    """Deterministic MTF As-Of wrapper: compute indicators strictly from candles with close_ts_utc <= decision_ts_utc."""
    candles = buf.candles_as_of(int(decision_ts_utc), limit=200)
    if not candles:
        return None
    ind = IndicatorEngine.compute_all_from_candles(candles, buf.asset, buf.timeframe)
    if ind.get("rsi") is not None:
        ind["rsi_zone"] = classify_rsi_zone(ind["rsi"], cfg=CONFIG)
    return ind


class BbPosition(str, Enum):
    BREAK_UPPER = "Vượt đỉnh"
    NEAR_UPPER = "Chạm biên trên"
    MIDDLE = "Trong dải"
    NEAR_LOWER = "Chạm biên dưới"
    BREAK_LOWER = "Thủng đáy"


class Action(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    WAIT = "WAIT"


class Confidence(str, Enum):
    HIGH = "Cao"
    MEDIUM = "Trung bình"
    LOW = "Thấp"


class AdviceValidityStatus(str, Enum):
    FRESH = "fresh"              # advice còn mới, giá chưa đi xa
    STALE = "stale"              # giá đã đi khá xa, cần thận trọng
    INVALIDATED = "invalidated"  # giá đã vượt qua SL/Entry, advice vô nghĩa
    ZONE_UPDATED = "zone_updated"  # vùng chờ EMA20 đã dịch chuyển và giá hiện tại đã chạm vùng mới
    ZONE_DRIFTED = "zone_drifted"  # vùng chờ EMA20 đã dịch chuyển đáng kể so với lúc tính toán


@dataclass
class TradeAdvice:
    action: str = "WAIT"                    # BUY / SELL / WAIT
    confidence: str = "Thấp"                # Cao / Trung bình / Thấp
    confidence_score: int = 0               # 0-5, số yếu tố đồng thuận
    entry_type: str = "none"                # "now" / "wait_pullback" / "none"
    entry_price: Optional[float] = None
    entry_zone: Optional[float] = None      # giá EMA20 (vùng chờ pullback)
    stop_loss: Optional[float] = None
    take_profit_1: Optional[float] = None
    take_profit_2: Optional[float] = None
    tp2_rule: str = ""                      # mô tả quy tắc trailing bằng text
    reasoning: list[str] = field(default_factory=list) # checklist lý do (để hiển thị UI)
    conflict_detected: bool = False
    mtf_agreement: Optional[bool] = None    # None nếu không có dữ liệu khung kia
    counter_move_detected: bool = False
    counter_move_magnitude_atr: float = 0.0
    swing_mode: bool = False
    tp_levels: list = field(default_factory=list)
    sl_margin_loss_pct: float = 0.0
    dca_trigger_price: Optional[float] = None
    liquidation_proxy_price: Optional[float] = None
    sl_rule: str = ""
    target_feasibility: str = ""
    estimated_holding_time: str = ""
    validity: dict = field(default_factory=lambda: {"status": "fresh", "reason": None})
    disclaimer: str = (
        "Đây là khuyến nghị dựa trên thuật toán kỹ thuật, "
        "KHÔNG PHẢI lời khuyên đầu tư. Người dùng tự chịu "
        "trách nhiệm với quyết định giao dịch của mình."
    )

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "confidence": self.confidence,
            "confidence_score": self.confidence_score,
            "entry_type": self.entry_type,
            "entry_price": self.entry_price,
            "entry_zone": self.entry_zone,
            "stop_loss": self.stop_loss,
            "take_profit_1": self.take_profit_1,
            "take_profit_2": self.take_profit_2,
            "tp2_rule": self.tp2_rule,
            "reasoning": self.reasoning,
            "conflict_detected": self.conflict_detected,
            "mtf_agreement": self.mtf_agreement,
            "counter_move_detected": self.counter_move_detected,
            "counter_move_magnitude_atr": round(self.counter_move_magnitude_atr, 4),
            "swing_mode": self.swing_mode,
            "tp_levels": self.tp_levels,
            "sl_margin_loss_pct": self.sl_margin_loss_pct,
            "dca_trigger_price": self.dca_trigger_price,
            "liquidation_proxy_price": self.liquidation_proxy_price,
            "sl_rule": self.sl_rule,
            "target_feasibility": self.target_feasibility,
            "estimated_holding_time": self.estimated_holding_time,
            "disclaimer": self.disclaimer,
        }


def build_x5dca_sim_config(cfg: Optional[dict] = None) -> X5SimConfig:
    """Build X5SimConfig mapped from engine CONFIG with RESET_TP_LADDER_ON_DCA enabled."""
    c = cfg if cfg is not None else CONFIG
    tp_tiers_raw = c.get("X5DCA_TP_TIERS", (0.010, 0.015, 0.020))
    tp_pcts_raw = c.get("X5DCA_TP_PCTS", (0.40, 0.35, 0.25))
    return X5SimConfig(
        ENABLE_X5_DCA=bool(c.get("ENABLE_X5_DCA", True)),
        ENABLE_TP1_BREAKEVEN_SL=bool(c.get("ENABLE_TP1_BREAKEVEN_SL", True)),
        RESET_TP_LADDER_ON_DCA=True,
        INITIAL_EQUITY=float(c.get("X5DCA_INITIAL_EQUITY", 100.0)),
        LEVERAGE=float(c.get("X5DCA_LEVERAGE", c.get("TRACKER_DEFAULT_LEVERAGE", c.get("DEFAULT_LEVERAGE", 5.0)))),
        INITIAL_MARGIN_PCT=float(c.get("X5DCA_INITIAL_MARGIN_PCT", 0.15)),
        MAX_ACTIVE_POSITIONS=int(c.get("X5DCA_MAX_ACTIVE_POSITIONS", 5)),
        DCA_MARGIN_LOSS_TRIGGER=float(c.get("X5DCA_DCA_MARGIN_LOSS_TRIGGER", 0.80)),
        DCA_NOTIONAL_PCT=float(c.get("X5DCA_DCA_NOTIONAL_PCT", 0.25)),
        DCA_SLIPPAGE=float(c.get("X5DCA_DCA_SLIPPAGE", 0.0002)),
        TAKER_FEE=float(c.get("X5DCA_TAKER_FEE", 0.0005)),
        MAKER_FEE=float(c.get("X5DCA_MAKER_FEE", 0.0002)),
        SL_SLIPPAGE=float(c.get("X5DCA_SL_SLIPPAGE", 0.0005)),
        LIQ_SLIPPAGE=float(c.get("X5DCA_LIQ_SLIPPAGE", 0.0005)),
        LIQ_BUFFER=float(c.get("X5DCA_LIQ_BUFFER", 0.975)),
        TP_TIERS=(float(tp_tiers_raw[0]), float(tp_tiers_raw[1]), float(tp_tiers_raw[2])),
        TP_PCTS=(float(tp_pcts_raw[0]), float(tp_pcts_raw[1]), float(tp_pcts_raw[2])),
        TP_PRICE_DECIMALS=(
            int(c.get("X5DCA_TP_PRICE_DECIMALS", 4))
            if c.get("X5DCA_TP_PRICE_DECIMALS", 4) is not None
            else None
        ),
    )


def calc_x5dca_reference_levels(
    ref_price: Optional[float],
    direction: str,
    sim_cfg: Optional[X5SimConfig] = None,
) -> tuple[Optional[float], Optional[float]]:
    """Compute DCA trigger (-80% margin) and liquidation proxy (-97.5% margin) via X5DCASimulator."""
    if ref_price is None or float(ref_price) <= 0 or direction not in ("BUY", "SELL"):
        return None, None
    sc = sim_cfg or build_x5dca_sim_config()
    margin = sc.INITIAL_EQUITY * sc.INITIAL_MARGIN_PCT
    if margin <= 0:
        margin = 15.0
    notional = margin * sc.LEVERAGE
    qty = notional / float(ref_price)
    sim = X5DCASimulator(sc)
    pos = X5Position(
        pos_id="ref",
        asset="REF",
        timeframe="1h",
        direction=X5Direction.BUY if direction == "BUY" else X5Direction.SELL,
        entry_ts=0,
        entry_price=float(ref_price),
        planned_entry=float(ref_price),
        qty=qty,
        current_notional=notional,
        initial_notional=notional,
        ladder_base_qty=qty,
        ledger=X5PositionLedger(initial_margin=margin, margin_balance=margin),
    )
    return round(sim.calc_dca_trigger(pos), 4), round(sim.calc_liquidation_proxy(pos), 4)


def calc_x5dca_tp_levels(
    base_price: Optional[float],
    direction: str,
    sim_cfg: Optional[X5SimConfig] = None,
) -> list[dict]:
    """Single Source of Truth 3-tier TP ladder matching X5DCASimulator.calc_tp_price."""
    if base_price is None or not math.isfinite(float(base_price)) or float(base_price) <= 0.0:
        return []
    if direction not in ("BUY", "SELL"):
        return []
    sc = sim_cfg or build_x5dca_sim_config()
    labels = ("TP1", "TP2", "TP3")
    levels: list[dict] = []
    for idx, (delta, pct) in enumerate(zip(sc.TP_TIERS, sc.TP_PCTS)):
        px = X5DCASimulator.calc_tp_price(float(base_price), direction, float(delta), sc.TP_PRICE_DECIMALS)
        levels.append({
            "label": labels[idx] if idx < len(labels) else f"TP{idx + 1}",
            "price": px,
            "close_pct": float(pct),
            "margin_profit_pct": round(float(delta) * sc.LEVERAGE * 100.0, 2),
        })
    return levels


TIMEFRAME_ORDER = {"1h": 1, "4h": 2}
TRACKER_TF_PRIORITY: dict[str, int] = {"4h": 1, "1h": 2}


def _tracker_tf_rank(tf: str) -> int:
    """Return portfolio/tracker allocation priority rank (4h before 1h at shared closes)."""
    return TRACKER_TF_PRIORITY.get(str(tf), 99)


@dataclass
class QualityResult:
    is_official_recommendation: bool
    reject_reasons: list[str]


def evaluate_quality(advice: TradeAdvice) -> QualityResult:
    """Evaluate whether advice qualifies as an official high-conviction recommendation."""
    reasons = []
    tf = getattr(advice, "timeframe", "1h")
    trackable_tfs = CONFIG.get("TRACKABLE_TIMEFRAMES", ["1h", "4h"])
    if tf not in trackable_tfs:
        reasons.append("timeframe_not_eligible")
    if advice.action not in ("BUY", "SELL"):
        reasons.append("action_not_decisive")

    conf = getattr(advice, "confidence_level", None) or getattr(advice, "confidence", "")
    if conf not in ("HIGH", "MEDIUM", "Cao", "Trung bình"):
        reasons.append("confidence_too_low")

    val = getattr(advice, "validity", {})
    val_status = getattr(advice, "validity_status", None) or (val.get("status") if isinstance(val, dict) else str(val))
    if val_status in ("INVALIDATED", AdviceValidityStatus.INVALIDATED.value):
        reasons.append("advice_invalidated")

    entry = getattr(advice, "entry_price_or_zone", None) or getattr(advice, "entry_price", None) or getattr(advice, "entry_zone", None)
    tp1 = getattr(advice, "tp1", None) or getattr(advice, "take_profit_1", None) or (advice.tp_levels[0]["price"] if getattr(advice, "tp_levels", None) else None)
    if not (entry and tp1):
        reasons.append("incomplete_risk_geometry")

    return QualityResult(is_official_recommendation=(len(reasons) == 0), reject_reasons=reasons)


def build_advice_payload(advice: TradeAdvice) -> dict:
    """Build enriched advice payload with quality gate and action hiding for low confidence."""
    if hasattr(advice, "to_dict"):
        payload = advice.to_dict()
    elif isinstance(advice, dict):
        payload = dict(advice)
    else:
        payload = {}

    quality = evaluate_quality(advice)
    payload["is_official_recommendation"] = quality.is_official_recommendation
    payload["reject_reasons"] = quality.reject_reasons

    conf = getattr(advice, "confidence_level", None) or getattr(advice, "confidence", "")
    hide_levels = CONFIG.get("CONFIDENCE_HIDE_ACTION_LEVELS", ["LOW", "Thấp"])
    if advice.action in ("BUY", "SELL") and conf in hide_levels:
        payload["display_action"] = "HIDDEN"
        payload["display_label"] = "Tín hiệu yếu – chưa đủ điều kiện khuyến nghị"
        payload["entry_price"] = None
        payload["tp1_price"] = None
        payload["tp2_price"] = None
        payload["tp3_price"] = None
        payload["sl_price"] = None
        payload["dca_trigger_price"] = None
        payload["liquidation_proxy_price"] = None
        payload["sl_rule"] = ""
    else:
        payload["display_action"] = advice.action
        payload["display_label"] = None

        entry = getattr(advice, "entry_price", None) or getattr(advice, "entry_zone", None)
        if entry is not None:
            payload["entry_price"] = float(entry)
        tp_lvls = getattr(advice, "tp_levels", None) or []
        tp1_val = tp_lvls[0].get("price") if len(tp_lvls) > 0 and isinstance(tp_lvls[0], dict) else getattr(advice, "take_profit_1", None)
        tp2_val = tp_lvls[1].get("price") if len(tp_lvls) > 1 and isinstance(tp_lvls[1], dict) else getattr(advice, "take_profit_2", None)
        tp3_val = tp_lvls[2].get("price") if len(tp_lvls) > 2 and isinstance(tp_lvls[2], dict) else None
        if getattr(advice, "take_profit_1", None) is not None and len(tp_lvls) == 0:
            tp1_val = advice.take_profit_1
        if getattr(advice, "take_profit_2", None) is not None and len(tp_lvls) <= 1:
            tp2_val = advice.take_profit_2
        if tp1_val is not None:
            payload["tp1_price"] = float(tp1_val)
        if tp2_val is not None:
            payload["tp2_price"] = float(tp2_val)
        if tp3_val is not None:
            payload["tp3_price"] = float(tp3_val)
        if getattr(advice, "stop_loss", None) is not None:
            payload["sl_price"] = float(advice.stop_loss)
        if getattr(advice, "dca_trigger_price", None) is not None:
            payload["dca_trigger_price"] = float(advice.dca_trigger_price)
        if getattr(advice, "liquidation_proxy_price", None) is not None:
            payload["liquidation_proxy_price"] = float(advice.liquidation_proxy_price)
        if getattr(advice, "sl_rule", ""):
            payload["sl_rule"] = str(advice.sl_rule)

    return payload


def build_timeframe_payload(asset: str, tf: str) -> dict:
    dep_tfs = CONFIG.get("DEPRECATED_TIMEFRAMES", ["15m", "15min"])
    if tf in dep_tfs:
        return {
            "timeframe": tf,
            "status": "deprecated",
            "available": False,
            "enabled": False,
            "deprecated": True,
            "deprecated_reason": "Hệ thống ngừng hỗ trợ khung 15m để tối ưu tải hosting",
            "reason": "Hệ thống ngừng hỗ trợ khung 15m để tối ưu tải hosting",
            "replacement_timeframes": ["1h", "4h"],
            "candles": [],
            "indicators": None,
            "advice": None,
        }
    return {
        "timeframe": tf,
        "status": "active",
        "available": True,
        "enabled": True,
        "deprecated": False,
        "deprecated_reason": None,
        "replacement_timeframes": [],
    }


def build_snapshot(orchestrator: Optional[Any] = None) -> dict:
    snapshot = {"timeframes": {}}
    assets = CONFIG.get("assets", {})
    for a in assets:
        snapshot[a] = {}
        snapshot["timeframes"][a] = {}
        for tf in ["15m", "1h", "4h"]:
            tf_data = build_timeframe_payload(a, tf)
            snapshot[a][tf] = tf_data
            snapshot["timeframes"][a][tf] = tf_data
    if orchestrator:
        for a, tfs in getattr(orchestrator, "_latest_indicators", {}).items():
            for tf, ind in tfs.items():
                if a in snapshot and tf in snapshot[a]:
                    snapshot[a][tf]["indicators"] = ind
                    snapshot["timeframes"][a][tf]["indicators"] = ind
        for a, tfs in getattr(orchestrator, "_latest_advice", {}).items():
            for tf, adv in tfs.items():
                if a in snapshot and tf in snapshot[a]:
                    adv_payload = build_advice_payload(adv) if adv else None
                    snapshot[a][tf]["advice"] = adv_payload
                    snapshot["timeframes"][a][tf]["advice"] = adv_payload
    return snapshot


def make_advice(action="BUY", confidence="HIGH", **kwargs) -> TradeAdvice:
    """Helper for testing & simulation."""
    conf = kwargs.get("confidence", kwargs.get("confidence_level", confidence))
    entry = kwargs.get("entry_price", kwargs.get("entry", 100.0))
    sl = kwargs.get("stop_loss", kwargs.get("sl", None))
    dca_trig = kwargs.get("dca_trigger_price")
    liq_proxy = kwargs.get("liquidation_proxy_price")
    if (dca_trig is None or liq_proxy is None) and action in ("BUY", "SELL") and entry:
        auto_dca, auto_liq = calc_x5dca_reference_levels(float(entry), action)
        if dca_trig is None:
            dca_trig = auto_dca
        if liq_proxy is None:
            liq_proxy = auto_liq
    shared_levels = calc_x5dca_tp_levels(float(entry), action) if (entry and action in ("BUY", "SELL")) else []
    default_tp1 = shared_levels[0]["price"] if len(shared_levels) > 0 else 101.0
    default_tp2 = shared_levels[1]["price"] if len(shared_levels) > 1 else 101.5
    default_tp3 = shared_levels[2]["price"] if len(shared_levels) > 2 else 102.0
    tp1 = kwargs.get("take_profit_1", kwargs.get("tp1", default_tp1))
    tp2 = kwargs.get("take_profit_2", kwargs.get("tp2", default_tp2))
    tp3 = kwargs.get("take_profit_3", kwargs.get("tp3", default_tp3))
    has_custom_tp = any(
        k in kwargs for k in ("take_profit_1", "tp1", "take_profit_2", "tp2", "take_profit_3", "tp3")
    )
    tp_levels = kwargs.get(
        "tp_levels",
        [
            {"label": "TP1", "price": tp1, "close_pct": 0.4, "margin_profit_pct": 5.0},
            {"label": "TP2", "price": tp2, "close_pct": 0.35, "margin_profit_pct": 7.5},
            {"label": "TP3", "price": tp3, "close_pct": 0.25, "margin_profit_pct": 10.0},
        ]
        if has_custom_tp
        else (
            shared_levels
            or [
                {"label": "TP1", "price": tp1, "close_pct": 0.4, "margin_profit_pct": 5.0},
                {"label": "TP2", "price": tp2, "close_pct": 0.35, "margin_profit_pct": 7.5},
                {"label": "TP3", "price": tp3, "close_pct": 0.25, "margin_profit_pct": 10.0},
            ]
        ),
    )
    reasoning = kwargs.get("reasoning", ["Test reasoning"])

    return TradeAdvice(
        action=action,
        confidence=conf,
        confidence_score=kwargs.get("confidence_score", 4),
        entry_type=kwargs.get("entry_type", "now"),
        entry_price=entry,
        stop_loss=sl,
        take_profit_1=tp1,
        take_profit_2=tp2,
        tp_levels=tp_levels,
        reasoning=reasoning,
        dca_trigger_price=dca_trig,
        liquidation_proxy_price=liq_proxy,
        sl_rule=kwargs.get(
            "sl_rule",
            "Không đặt SL cố định ban đầu (X5-DCA -80% margin). Tự động kích hoạt Breakeven SL tại avg_entry sau khi chốt TP1."
            if action in ("BUY", "SELL") else "",
        ),
    )


def replay_case_btc_1h() -> TradeAdvice:
    """Replay exact verified BTC 1h test case."""
    return TradeAdvice(
        action="SELL",
        confidence="Cao",
        confidence_score=4,
        entry_type="now",
        entry_price=81698.1219,
        stop_loss=82594.2353,
        take_profit_1=80881.1407,
        take_profit_2=80472.6501,
        tp_levels=[
            {"label": "TP1", "price": 80881.1407, "close_pct": 0.4, "margin_profit_pct": 5.0},
            {"label": "TP2", "price": 80472.6501, "close_pct": 0.35, "margin_profit_pct": 7.5},
            {"label": "TP3", "price": 80064.1594, "close_pct": 0.25, "margin_profit_pct": 10.0},
        ],
        reasoning=["Trend giảm", "RSI nghiêng bán"],
    )


def migrate_deprecated_timeframe_trades(db_conn_or_path: Any = None) -> int:
    """Standalone migration helper closing stale tracks on deprecated timeframes (15m)."""
    close_conn = False
    if db_conn_or_path is None:
        db_path = CONFIG.get("TRACKER_DB_PATH", os.path.join(BASE_DIR, "data", "signal_tracker.db"))
        conn = sqlite3.connect(db_path)
        close_conn = True
    elif isinstance(db_conn_or_path, str):
        conn = sqlite3.connect(db_conn_or_path)
        close_conn = True
    else:
        conn = db_conn_or_path

    try:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE signal_tracks
            SET status = 'expired',
                result_note = 'timeframe_deprecated_migration'
            WHERE timeframe IN ('15m', '15min')
              AND status IN ('pending_entry', 'open', 'partial_tp1', 'partial_tp2')
        """)
        closed_cnt = cursor.rowcount
        conn.commit()
        logger.info(f"[MIGRATION] Closed {closed_cnt} stale 15m tracks")
        return closed_cnt
    except Exception as e:
        logger.error(f"[MIGRATION] Migration error: {e}", exc_info=True)
        raise
    finally:
        if close_conn:
            try:
                conn.close()
            except Exception:
                pass


def migrate_orphaned_asset_tracks(
    db_conn_or_path: Any = None,
    active_assets: Optional[list[str]] = None,
) -> int:
    """Expire orphaned pending_entry tracks for removed or disabled assets without touching open positions."""
    if active_assets is None:
        raw_assets = CONFIG.get("assets") or {}
        if isinstance(raw_assets, dict):
            active_assets = [
                k for k, v in raw_assets.items()
                if isinstance(v, dict) and v.get("enabled", True)
            ]
        else:
            active_assets = []
    enabled = sorted({str(a).strip() for a in active_assets if str(a).strip()})
    if not enabled:
        return 0

    close_conn = False
    if db_conn_or_path is None:
        db_path = CONFIG.get("TRACKER_DB_PATH", os.path.join(BASE_DIR, "data", "signal_tracker.db"))
        conn = sqlite3.connect(db_path)
        close_conn = True
    elif isinstance(db_conn_or_path, str):
        conn = sqlite3.connect(db_conn_or_path)
        close_conn = True
    else:
        conn = db_conn_or_path

    try:
        cursor = conn.cursor()
        placeholders = ",".join(["?"] * len(enabled))
        now_ts = int(time.time())
        cursor.execute(
            f"""
            UPDATE signal_tracks
            SET status = 'expired',
                closed_at_ts = COALESCE(closed_at_ts, ?),
                result_note = 'asset_deprecated_or_disabled_migration'
            WHERE status = 'pending_entry'
              AND asset NOT IN ({placeholders})
            """,
            [now_ts, *enabled],
        )
        expired_cnt = cursor.rowcount
        conn.commit()
        if expired_cnt > 0:
            logger.info(
                f"[MIGRATION] Expired {expired_cnt} orphaned pending track(s) for removed/disabled assets"
            )
        return expired_cnt
    except Exception as e:
        logger.error(f"[MIGRATION] Orphaned asset track migration error: {e}", exc_info=True)
        raise
    finally:
        if close_conn:
            try:
                conn.close()
            except Exception:
                pass



def check_advice_validity(
    advice: TradeAdvice,
    current_price: float,
    *args,
    atr: float | None = None,
    cfg: dict | None = None,
    current_ema_fast: float | None = None,
    **kwargs,
) -> dict:
    """
    Phép so sánh NHẸ (O(1)), gọi mỗi request API — KHÔNG tính lại 
    indicator hay re-run toàn bộ decide(). Chỉ kiểm tra xem Entry/SL 
    đã tính trước đó còn ý nghĩa với giá HIỆN TẠI hay không.
    Hỗ trợ kiểm tra trôi vùng EMA20 cho entry_type="wait_pullback" (v1.3).
    """
    if len(args) == 1:
        if atr is None:
            atr = args[0]
    elif len(args) == 2:
        if atr is None:
            atr = args[0]
        if cfg is None:
            cfg = args[1]
    elif len(args) >= 3:
        if current_ema_fast is None:
            current_ema_fast = args[0]
        if atr is None:
            atr = args[1]
        if cfg is None:
            cfg = args[2]

    if cfg is None:
        cfg = CONFIG
    if atr is None:
        atr = 0.0

    if advice.action not in ("BUY", "SELL"):
        return {
            "status": AdviceValidityStatus.FRESH.value,
            "reason": None,
            "price_drift_atr": 0.0,
        }

    reference_price = advice.entry_price or advice.entry_zone
    drift = (current_price - reference_price) if reference_price is not None else 0.0
    drift_in_atr = (
        abs(drift) / atr
        if (reference_price is not None and atr > 0)
        else 0.0
    )

    is_sell = advice.action == "SELL"

    # 1. Kiểm tra INVALIDATED trước — kể cả khi ATR == 0 (Snapshot thiếu ATR):
    # giá đã di chuyển ngược chiều vượt qua ngưỡng Liquidation proxy X5-DCA (hoặc stop_loss nếu fixture thủ công)
    liq_price = getattr(advice, "liquidation_proxy_price", None)
    if liq_price is not None:
        if (is_sell and current_price >= float(liq_price)) or (not is_sell and current_price <= float(liq_price)):
            return {
                "status": AdviceValidityStatus.INVALIDATED.value,
                "reason": (
                    f"Giá hiện tại (${current_price:.2f}) đã vượt "
                    f"qua ngưỡng Thanh lý tham chiếu (${float(liq_price):.2f}). "
                    f"Khuyến nghị này không còn hợp lệ."
                ),
                "price_drift_atr": round(drift_in_atr, 2),
            }
    elif advice.stop_loss is not None:
        if is_sell and current_price >= advice.stop_loss:
            return {
                "status": AdviceValidityStatus.INVALIDATED.value,
                "reason": (
                    f"Giá hiện tại (${current_price:.2f}) đã vượt "
                    f"qua mức Cắt Lỗ dự kiến (${advice.stop_loss:.2f}). "
                    f"Khuyến nghị này không còn hợp lệ."
                ),
                "price_drift_atr": round(drift_in_atr, 2),
            }
        if not is_sell and current_price <= advice.stop_loss:
            return {
                "status": AdviceValidityStatus.INVALIDATED.value,
                "reason": (
                    f"Giá hiện tại (${current_price:.2f}) đã vượt "
                    f"qua mức Cắt Lỗ dự kiến (${advice.stop_loss:.2f}). "
                    f"Khuyến nghị này không còn hợp lệ."
                ),
                "price_drift_atr": round(drift_in_atr, 2),
            }

    if atr <= 0 or reference_price is None:
        return {
            "status": AdviceValidityStatus.FRESH.value,
            "reason": None,
            "price_drift_atr": 0.0,
        }

    # 2. Xử lý riêng cho entry_type == "wait_pullback" (v1.3)
    if advice.entry_type == "wait_pullback" and advice.entry_zone is not None and current_ema_fast is not None:
        zone_drift = abs(current_ema_fast - advice.entry_zone)
        zone_drift_atr = zone_drift / atr if atr > 0 else 0.0
        refresh_threshold = cfg.get("ENTRY_ZONE_REFRESH_ATR_THRESHOLD", 0.3)

        if zone_drift_atr >= refresh_threshold:
            # Kiểm tra xem giá hiện tại đã "chạm" vùng EMA20 MỚI hay chưa
            distance_to_new_zone = abs(current_price - current_ema_fast) / atr if atr > 0 else 0.0
            pullback_threshold = cfg.get("ENTRY_PULLBACK_ATR_THRESHOLD", 0.3)

            if distance_to_new_zone <= pullback_threshold:
                return {
                    "status": AdviceValidityStatus.ZONE_UPDATED.value,
                    "reason": (
                        f"Vùng chờ Entry đã thay đổi theo chỉ báo "
                        f"mới nhất (EMA20 hiện tại: ${current_ema_fast:.2f}). "
                        f"Giá hiện tại đã nằm trong vùng này — "
                        f"có thể cân nhắc vào lệnh ngay thay vì chờ "
                        f"mức ${advice.entry_zone:.2f} cũ."
                    ),
                    "updated_entry_zone": round(current_ema_fast, 4),
                    "price_drift_atr": round(zone_drift_atr, 2),
                }
            else:
                return {
                    "status": AdviceValidityStatus.ZONE_DRIFTED.value,
                    "reason": (
                        f"Vùng chờ Entry đã dịch chuyển: "
                        f"EMA20 hiện tại là ${current_ema_fast:.2f}, "
                        f"không còn là ${advice.entry_zone:.2f} như "
                        f"lúc tính toán ban đầu."
                    ),
                    "updated_entry_zone": round(current_ema_fast, 4),
                    "price_drift_atr": round(zone_drift_atr, 2),
                }

    # 3. Kiểm tra STALE — áp dụng khi entry_type == "now" (hoặc không phải wait_pullback)
    threshold = cfg.get("STALE_ADVICE_ATR_THRESHOLD", 1.0)
    if drift_in_atr >= threshold:
        direction = "tăng" if drift > 0 else "giảm"
        return {
            "status": AdviceValidityStatus.STALE.value,
            "reason": (
                f"Giá đã {direction} đáng kể "
                f"(~{drift_in_atr:.1f}x ATR) kể từ lúc tính "
                f"khuyến nghị. Cân nhắc chờ cập nhật mới."
            ),
            "price_drift_atr": round(drift_in_atr, 2),
        }

    return {
        "status": AdviceValidityStatus.FRESH.value,
        "reason": None,
        "price_drift_atr": round(drift_in_atr, 2),
    }


class ConfluenceDecisionEngine:
    """
    Đọc snapshot hiện tại từ IndicatorEngine + lịch sử tín hiệu từ 
    RuleEngine để sinh ra khuyến nghị BUY/SELL/WAIT kèm Entry/SL/TP.
    
    Phạm vi: CHỈ phục vụ hiển thị UI qua /api/snapshot. 
    KHÔNG dispatch qua bất kỳ kênh thông báo nào (Telegram, email...).
    
    Nguyên tắc: Pure function, KHÔNG giữ state nội bộ ngoài việc 
    đọc input truyền vào. Được gọi lại mỗi khi có nến mới đóng, 
    KHÔNG gọi lại mỗi request HTTP.
    """

    def __init__(self, config: dict) -> None:
        self.cfg = config

    def _get_relative_tf_label(self, current_tf: str, other_tf: Optional[str]) -> str:
        """Trả về mô tả tương đối chính xác về mặt ngữ nghĩa, không giả định cố định 'khung lớn' hay 'khung nhỏ'."""
        if not other_tf:
            return "khung thời gian khác"
        current_rank = TIMEFRAME_ORDER.get(current_tf, 0)
        other_rank = TIMEFRAME_ORDER.get(other_tf, 0)
        other_tf_display = {"15m": "15 phút", "15min": "15 phút", "1h": "1 giờ", "4h": "4 giờ"}.get(other_tf, other_tf)
        if other_rank > current_rank:
            return f"khung {other_tf_display} (dài hạn hơn)"
        elif other_rank < current_rank:
            return f"khung {other_tf_display} (ngắn hạn hơn)"
        else:
            return f"khung {other_tf_display}"

    def detect_counter_move(
        self,
        recent_candles: Optional[list],
        atr: float,
        trend: TrendState,
        asset: str = "",
        timeframe: str = "",
    ) -> tuple[bool, float]:
        """
        Phát hiện biến động giá ngược chiều với xu hướng EMA hiện tại trong N nến gần nhất,
        kể cả khi không có Signal rời rạc nào được RuleEngine kích hoạt.
        Trả về: (có_phát_hiện: bool, độ_lớn_theo_ATR: float)
        """
        n = self.cfg.get("COUNTER_MOVE_LOOKBACK_CANDLES", 3)
        if not recent_candles or len(recent_candles) < n or atr <= 0:
            return False, 0.0

        window = recent_candles[-n:]
        c_first = getattr(window[0], "close", None) if not isinstance(window[0], dict) else window[0].get("close")
        c_last = getattr(window[-1], "close", None) if not isinstance(window[-1], dict) else window[-1].get("close")
        if c_first is None or c_last is None:
            return False, 0.0

        price_change = float(c_last) - float(c_first)
        change_in_atr = price_change / atr
        threshold = self.cfg.get("COUNTER_MOVE_ATR_THRESHOLD", 2.0)

        trend_is_down = trend in (TrendState.STRONG_DOWN, TrendState.LEAN_DOWN)
        trend_is_up = trend in (TrendState.STRONG_UP, TrendState.LEAN_UP)

        # Counter-move = giá tăng mạnh NGƯỢC xu hướng giảm, hoặc ngược lại
        detected = False
        if trend_is_down and change_in_atr > threshold:
            detected = True
        elif trend_is_up and change_in_atr < -threshold:
            detected = True

        window_closes = [
            getattr(c, "close", None) if not isinstance(c, dict) else c.get("close")
            for c in window
        ]
        trend_val = trend.value if hasattr(trend, "value") else str(trend)
        logger.debug(
            f"[{asset}/{timeframe}] counter_move check: "
            f"window_closes={window_closes}, "
            f"change_in_atr={change_in_atr:.2f}, "
            f"threshold={threshold}, trend={trend_val}, "
            f"detected={detected}"
        )
        return detected, change_in_atr

    def estimate_holding_period(self, price_distance: float, atr: float, timeframe: str) -> dict:
        """
        Ước tính thời gian cần thiết để giá di chuyển khoảng cách price_distance dựa trên ATR và timeframe.
        Tốc độ dịch chuyển trung bình khi có trend ước tính ~0.46 ATR / nến.
        """
        if atr <= 0 or price_distance <= 0:
            return {"candles": 1, "hours": 1.0, "time_label": "1h"}

        drift_rate = 0.46 * atr
        candles = max(1, round(price_distance / drift_rate))

        tf_normalized = timeframe.lower()
        if "15" in tf_normalized:
            hours = candles * 0.25
        elif "4h" in tf_normalized:
            hours = candles * 4.0
        elif "1d" in tf_normalized or "d" in tf_normalized:
            hours = candles * 24.0
        else:  # default 1h
            hours = candles * 1.0

        if hours < 24:
            time_label = f"{int(round(hours))}h"
        else:
            days = round(hours / 24, 1)
            time_label = f"{days:g}d"

        return {
            "candles": candles,
            "hours": round(hours, 1),
            "time_label": time_label,
        }

    def classify_ema_trend(self, ema_fast: float, ema_slow: float, atr: float) -> TrendState:
        if atr <= 0:
            return TrendState.NEUTRAL
        diff_in_atr = (ema_fast - ema_slow) / atr
        s = self.cfg["EMA_TREND_STRONG_ATR_MULT"]
        w = self.cfg["EMA_TREND_WEAK_ATR_MULT"]
        if diff_in_atr > s:
            return TrendState.STRONG_UP
        if diff_in_atr > w:
            return TrendState.LEAN_UP
        if diff_in_atr < -s:
            return TrendState.STRONG_DOWN
        if diff_in_atr < -w:
            return TrendState.LEAN_DOWN
        return TrendState.NEUTRAL

    def classify_rsi(self, rsi: float) -> RsiZone:
        zone_str = classify_rsi_zone(rsi, self.cfg)
        return RsiZone[zone_str]

    def classify_bb_position(self, close: float, bb_upper: float, bb_lower: float) -> BbPosition:
        width = bb_upper - bb_lower
        if width <= 0:
            return BbPosition.MIDDLE
        edge = width * self.cfg["BB_EDGE_ZONE_PCT"]
        if close > bb_upper:
            return BbPosition.BREAK_UPPER
        if close < bb_lower:
            return BbPosition.BREAK_LOWER
        if close > bb_upper - edge:
            return BbPosition.NEAR_UPPER
        if close < bb_lower + edge:
            return BbPosition.NEAR_LOWER
        return BbPosition.MIDDLE

    def detect_conflict(
        self,
        recent_signals: list,
        asset: str,
        timeframe: str,
        trend: TrendState,
        current_candle_ts: Optional[int] = None,
    ) -> bool:
        """Kiểm tra tín hiệu trong cửa sổ CONFLICT_LOOKBACK_CANDLES cây nến gần nhất của asset/timeframe có NGƯỢC CHIỀU với xu hướng EMA hiện tại không."""
        lookback = int(self.cfg.get("CONFLICT_LOOKBACK_CANDLES", 2))
        tf_sec = TF_SECONDS.get(timeframe, 3600)
        bullish_types = {"EMA_CROSS_UP", "BB_BREAKOUT_UP", "RSI_OVERSOLD"}
        bearish_types = {"EMA_CROSS_DOWN", "BB_BREAKOUT_DOWN", "RSI_OVERBOUGHT"}

        relevant = [
            s for s in recent_signals
            if (s.get("asset") if isinstance(s, dict) else getattr(s, "asset", None)) == asset
            and (s.get("timeframe") if isinstance(s, dict) else getattr(s, "timeframe", None)) == timeframe
        ]
        if current_candle_ts is not None:
            cutoff_ts = int(current_candle_ts) - lookback * tf_sec
            relevant = [
                s for s in relevant
                if int((s.get("ts") if isinstance(s, dict) else getattr(s, "ts", 0)) or 0) >= cutoff_ts
                and int((s.get("ts") if isinstance(s, dict) else getattr(s, "ts", 0)) or 0) <= int(current_candle_ts)
            ]
            relevant.sort(key=lambda x: x.get("ts", 0) if isinstance(x, dict) else getattr(x, "ts", 0))
            # WP-3: Inspect ALL signals within the [current_candle_ts - lookback*tf_sec, current_candle_ts] window
            recent_window = relevant
        else:
            relevant.sort(key=lambda x: x.get("ts", 0) if isinstance(x, dict) else getattr(x, "ts", 0))
            recent_window = relevant[-lookback:] if lookback > 0 else []

        trend_is_up = trend in (TrendState.STRONG_UP, TrendState.LEAN_UP)
        trend_is_down = trend in (TrendState.STRONG_DOWN, TrendState.LEAN_DOWN)

        for s in recent_window:
            sig_type = s.get("signal_type") if isinstance(s, dict) else getattr(s, "signal_type", None)
            if trend_is_up and sig_type in bearish_types:
                return True
            if trend_is_down and sig_type in bullish_types:
                return True
        return False

    def check_mtf_agreement(self, trend_current_tf: TrendState, trend_other_tf: Optional[TrendState]) -> Optional[bool]:
        if trend_other_tf is None or trend_other_tf == TrendState.NEUTRAL:
            return None
        up_states = (TrendState.STRONG_UP, TrendState.LEAN_UP)
        down_states = (TrendState.STRONG_DOWN, TrendState.LEAN_DOWN)
        if trend_current_tf in up_states and trend_other_tf in up_states:
            return True
        if trend_current_tf in down_states and trend_other_tf in down_states:
            return True
        return False

    def decide(
        self,
        asset: str,
        timeframe: str,
        snapshot: dict,
        recent_signals: list,
        recent_candles: Optional[list] = None,
        other_tf_snapshot: Optional[dict] = None,
        other_timeframe: Optional[str] = None,
    ) -> TradeAdvice:
        """
        snapshot: dict với các key close, ema_fast, ema_slow, rsi, bb_upper, bb_mid, bb_lower, atr.
        other_tf_snapshot: snapshot của timeframe còn lại CÙNG asset.
        """
        if (
            not snapshot
            or snapshot.get("close") is None
            or snapshot.get("atr") is None
            or snapshot.get("ema_fast") is None
            or snapshot.get("ema_slow") is None
            or snapshot.get("rsi") is None
            or snapshot.get("bb_upper") is None
            or snapshot.get("bb_lower") is None
        ):
            return TradeAdvice(
                action=Action.WAIT.value,
                confidence=Confidence.LOW.value,
                confidence_score=0,
                entry_type="none",
                entry_price=None,
                entry_zone=None,
                stop_loss=None,
                take_profit_1=None,
                take_profit_2=None,
                tp2_rule="",
                reasoning=["Đang thu thập đủ dữ liệu nến để tính toán chỉ báo..."],
                conflict_detected=False,
                mtf_agreement=None,
                counter_move_detected=False,
                counter_move_magnitude_atr=0.0,
                swing_mode=False,
                tp_levels=[],
                sl_margin_loss_pct=0.0,
                target_feasibility="",
                estimated_holding_time="",
            )

        close = snapshot["close"]
        atr = snapshot["atr"]
        trend = self.classify_ema_trend(snapshot["ema_fast"], snapshot["ema_slow"], atr)
        rsi_zone = self.classify_rsi(snapshot["rsi"])
        bb_pos = self.classify_bb_position(close, snapshot["bb_upper"], snapshot["bb_lower"])
        
        conflict_from_signals = self.detect_conflict(
            recent_signals,
            asset,
            timeframe,
            trend,
            current_candle_ts=snapshot.get("ts"),
        )
        counter_move_detected, counter_move_magnitude = self.detect_counter_move(
            recent_candles, atr, trend, asset, timeframe
        )
        conflict = conflict_from_signals or counter_move_detected

        trend_other = None
        if other_tf_snapshot and all(
            other_tf_snapshot.get(k) is not None for k in ("ema_fast", "ema_slow", "atr")
        ):
            trend_other = self.classify_ema_trend(
                other_tf_snapshot["ema_fast"],
                other_tf_snapshot["ema_slow"],
                other_tf_snapshot["atr"],
            )
        mtf_agree = self.check_mtf_agreement(trend, trend_other)

        reasoning: list[str] = []
        score = 0

        # 1. EMA Trend factor
        if trend in (TrendState.STRONG_UP, TrendState.LEAN_UP):
            score += 2 if trend == TrendState.STRONG_UP else 1
            reasoning.append(f"Xu hướng EMA: {trend.value} (ủng hộ MUA)")
        elif trend in (TrendState.STRONG_DOWN, TrendState.LEAN_DOWN):
            score -= 2 if trend == TrendState.STRONG_DOWN else 1
            reasoning.append(f"Xu hướng EMA: {trend.value} (ủng hộ BÁN)")
        else:
            reasoning.append(f"Xu hướng EMA: {trend.value} (trung lập)")

        # 2. RSI Zone factor
        if rsi_zone == RsiZone.EXTREME_OVERBOUGHT:
            score -= 1
            reasoning.append("RSI quá mua sâu (cảnh báo rủi ro đảo chiều)")
        elif rsi_zone == RsiZone.EXTREME_OVERSOLD:
            score += 1
            reasoning.append("RSI quá bán sâu (cảnh báo rủi ro đảo chiều)")
        elif rsi_zone == RsiZone.LEAN_OVERBOUGHT:
            score += 1
            reasoning.append("RSI nghiêng mua, còn dư địa tăng")
        elif rsi_zone == RsiZone.LEAN_OVERSOLD:
            score -= 1
            reasoning.append("RSI nghiêng bán, còn dư địa giảm")
        else:
            reasoning.append("RSI cân bằng")

        # 3. Bollinger Band factor
        if bb_pos == BbPosition.BREAK_UPPER:
            reasoning.append("Giá vượt đỉnh dải Bollinger (biến động mạnh, cẩn trọng mua đuổi)")
        elif bb_pos == BbPosition.BREAK_LOWER:
            reasoning.append("Giá thủng đáy dải Bollinger (biến động mạnh, cẩn trọng bán đuổi)")
        elif bb_pos == BbPosition.NEAR_UPPER:
            score += 1
            reasoning.append("Giá áp sát biên trên (ủng hộ xu hướng tăng)")
        elif bb_pos == BbPosition.NEAR_LOWER:
            score -= 1
            reasoning.append("Giá áp sát biên dưới (ủng hộ xu hướng giảm)")
        else:
            reasoning.append("Giá trong vùng dao động bình thường")

        # 4. Conflict detection factor
        if counter_move_detected:
            direction = "tăng" if counter_move_magnitude > 0 else "giảm"
            reasoning.append(
                f"⚠️ Phát hiện biến động giá {direction} mạnh bất thường "
                f"trong {self.cfg.get('COUNTER_MOVE_LOOKBACK_CANDLES', 3)} nến gần nhất "
                f"(~{abs(counter_move_magnitude):.1f}x ATR) — ngược chiều với "
                f"xu hướng EMA hiện tại, cần thận trọng"
            )
        elif conflict_from_signals:
            reasoning.append("⚠️ Phát hiện tín hiệu MÂU THUẪN gần đây trên chart — cần thận trọng")
        else:
            reasoning.append("Không có tín hiệu mâu thuẫn gần đây")

        # 5. Multi-timeframe agreement factor
        if mtf_agree is not None:
            tf_label = self._get_relative_tf_label(timeframe, other_timeframe)
            if mtf_agree:
                score += 1 if score > 0 else (-1 if score < 0 else 0)
                reasoning.append(f"{tf_label} cũng ĐỒNG THUẬN xu hướng")
            else:
                reasoning.append(f"⚠️ {tf_label} KHÔNG đồng thuận xu hướng")

        # Decision Matrix evaluation
        is_sideway = (trend == TrendState.NEUTRAL and bb_pos == BbPosition.MIDDLE)
        is_extreme_overextended = (
            (bb_pos == BbPosition.BREAK_LOWER and rsi_zone != RsiZone.EXTREME_OVERSOLD and score <= -3)
            or (bb_pos == BbPosition.BREAK_UPPER and rsi_zone != RsiZone.EXTREME_OVERBOUGHT and score >= 3)
        )

        if conflict or is_sideway:
            action = Action.WAIT
        elif is_extreme_overextended:
            action = Action.WAIT
        elif score >= 2:
            action = Action.BUY
        elif score <= -2:
            action = Action.SELL
        else:
            action = Action.WAIT

        if mtf_agree is False or mtf_agree is None:
            confidence_score = max(0, abs(score) - 1)
        else:
            confidence_score = abs(score)

        if confidence_score >= 4:
            confidence = Confidence.HIGH
        elif confidence_score >= 2:
            confidence = Confidence.MEDIUM
        else:
            confidence = Confidence.LOW

        entry_type, entry_price, entry_zone = "none", None, None
        sl = tp1 = tp2 = None
        tp2_rule = ""
        swing_mode = False
        tp_levels_result = []
        sl_margin_loss_pct = 0.0
        dca_trigger_price = None
        liquidation_proxy_price = None
        sl_rule = ""
        target_feasibility = ""
        estimated_holding_time = ""

        if action in (Action.BUY, Action.SELL):
            ema20 = snapshot["ema_fast"]
            distance_atr = abs(close - ema20) / atr if atr > 0 else 0.0
            pullback_threshold = self.cfg["ENTRY_PULLBACK_ATR_THRESHOLD"]

            # Q-B: Side-validated wait_pullback check
            # BUY limit pullback only valid when ema20 <= close and (close - ema20)/atr >= threshold
            # SELL limit pullback only valid when ema20 >= close and (ema20 - close)/atr >= threshold
            if action == Action.BUY:
                pullback_dist_atr = (close - ema20) / atr if atr > 0 else 0.0
                if ema20 <= close and pullback_dist_atr >= pullback_threshold:
                    entry_type = "wait_pullback"
                    entry_zone = ema20
                    entry_price = None
                else:
                    entry_type = "now"
                    entry_price = close
                    entry_zone = None
            else:
                pullback_dist_atr = (ema20 - close) / atr if atr > 0 else 0.0
                if ema20 >= close and pullback_dist_atr >= pullback_threshold:
                    entry_type = "wait_pullback"
                    entry_zone = ema20
                    entry_price = None
                else:
                    entry_type = "now"
                    entry_price = close
                    entry_zone = None

            ref_price = entry_price if entry_price is not None else ema20

            # X5-DCA + TP1 Breakeven SL geometry (Single Source of Truth với x5dca_simulation.py)
            # Loại bỏ hoàn toàn SL cố định 1.5 x ATR ban đầu trên tất cả timeframe.
            sim_cfg = build_x5dca_sim_config(self.cfg)
            leverage = sim_cfg.LEVERAGE
            sl = None
            sl_margin_loss_pct = 0.0
            dca_trigger_price, liquidation_proxy_price = calc_x5dca_reference_levels(
                ref_price, action.value, sim_cfg
            )
            sl_rule = (
                "Không đặt SL cố định ban đầu (X5-DCA -80% margin). "
                "Tự động kích hoạt Breakeven SL tại avg_entry sau khi chốt TP1."
            )

            tp_labels = ("TP1 - Chốt lời sớm", "TP2 - Mục tiêu chính", "TP3 - Mục tiêu tối đa")
            base_tp_levels = calc_x5dca_tp_levels(ref_price, action.value, sim_cfg)
            for idx, (delta, tpl) in enumerate(zip(sim_cfg.TP_TIERS, base_tp_levels)):
                price_distance = ref_price * float(delta)
                holding = self.estimate_holding_period(price_distance, atr, timeframe)
                label = tp_labels[idx] if idx < len(tp_labels) else f"TP{idx + 1}"

                tp_levels_result.append({
                    "label": label,
                    "price": tpl["price"],
                    "price_move_pct": round(float(delta) * 100.0, 2),
                    "margin_profit_pct": tpl["margin_profit_pct"],
                    "rr_ratio": 0.0,
                    "close_pct": int(round(float(tpl["close_pct"]) * 100)),
                    "holding_estimate": holding["time_label"],
                })

            farthest_price_move = (tp_levels_result[-1]["price_move_pct"] / 100.0) if tp_levels_result else 0.0
            max_feasible = self.cfg.get("PRICE_MOVE_FEASIBLE_MAX_PCT", 0.03)
            if farthest_price_move <= max_feasible:
                target_feasibility = (
                    f"✅ Hoàn toàn khả thi — biến động giá cần thiết nằm trong biên độ dao động thông thường của khung {timeframe}"
                )
            else:
                target_feasibility = (
                    "⚠️ Cần biến động giá lớn hơn bình thường — có thể mất nhiều thời gian hơn ước tính hoặc không đạt nếu thị trường đi ngang"
                )

            swing_mode = (timeframe in ("1h", "4h"))
            estimated_holding_time = tp_levels_result[-1]["holding_estimate"] if tp_levels_result else ""

            if tp_levels_result:
                tp1 = tp_levels_result[0]["price"]
                tp2 = tp_levels_result[1]["price"] if len(tp_levels_result) > 1 else tp_levels_result[0]["price"]
                tp2_rule = (
                    f"Chốt lời từng phần: {tp_levels_result[0]['label']} ({tp_levels_result[0]['close_pct']}%), "
                    f"{tp_levels_result[1]['label']} ({tp_levels_result[1]['close_pct']}%), "
                    f"{tp_levels_result[2]['label']} ({tp_levels_result[2]['close_pct']}%)"
                )

        # ============================================================
        # [PROMPT 5 — STAGE A] Diagnostic-only logging. Zero behavior change.
        # Không ảnh hưởng action/score/entry — chỉ quan sát để thu thập bằng chứng.
        # Chạy 1 lần/nến đóng (cùng vòng đời với decide()), KHÔNG theo nhịp poll 3s.
        # ============================================================

        # --- [REGIME_DIAGNOSTIC] — giả thuyết whipsaw / thiếu regime filter ---
        ema_diff_atr = (snapshot["ema_fast"] - snapshot["ema_slow"]) / atr if atr > 0 else 0.0

        relevant_signals = [
            s for s in recent_signals
            if (s.get("asset") if isinstance(s, dict) else getattr(s, "asset", None)) == asset
            and (s.get("timeframe") if isinstance(s, dict) else getattr(s, "timeframe", None)) == timeframe
        ]
        if relevant_signals:
            last_signal_ts = max(
                (s.get("ts") if isinstance(s, dict) else getattr(s, "ts", 0)) or 0
                for s in relevant_signals
            )
            tf_sec = TF_SECONDS.get(timeframe, 3600)
            bars_since_last_signal = max(0, round((snapshot.get("ts", 0) - last_signal_ts) / tf_sec))
        else:
            bars_since_last_signal = -1  # chưa có tín hiệu nào trong lịch sử gần đây

        logger.info(
            "[REGIME_DIAGNOSTIC] asset=%s tf=%s ts=%s action=%s score=%d confidence_score=%d "
            "trend=%s ema_diff_atr=%.3f rsi_zone=%s bb_pos=%s "
            "is_sideway=%s is_extreme_overextended=%s conflict=%s mtf_agree=%s "
            "bars_since_last_signal=%d close=%.4f atr=%.4f",
            asset, timeframe, snapshot.get("ts"), action.value, score, confidence_score,
            trend.value, ema_diff_atr, rsi_zone.value, bb_pos.value,
            is_sideway, is_extreme_overextended, conflict, mtf_agree,
            bars_since_last_signal, close, atr,
        )

        # --- [ENTRY_DIAGNOSTIC] — giả thuyết riêng: OIL wait_pullback 0% fill ---
        if action in (Action.BUY, Action.SELL):
            logger.info(
                "[ENTRY_DIAGNOSTIC] asset=%s tf=%s ts=%s action=%s entry_type=%s "
                "distance_atr=%.3f pullback_threshold=%.3f close=%.4f ema20=%.4f",
                asset, timeframe, snapshot.get("ts"), action.value, entry_type,
                distance_atr, pullback_threshold, close, ema20,
            )

        return TradeAdvice(
            action=action.value,
            confidence=confidence.value,
            confidence_score=confidence_score,
            entry_type=entry_type,
            entry_price=round(entry_price, 4) if entry_price is not None else None,
            entry_zone=round(entry_zone, 4) if entry_zone is not None else None,
            stop_loss=round(sl, 4) if sl is not None else None,
            take_profit_1=round(tp1, 4) if tp1 is not None else None,
            take_profit_2=round(tp2, 4) if tp2 is not None else None,
            tp2_rule=tp2_rule,
            reasoning=reasoning,
            conflict_detected=conflict,
            mtf_agreement=mtf_agree,
            counter_move_detected=counter_move_detected,
            counter_move_magnitude_atr=round(counter_move_magnitude, 4),
            swing_mode=swing_mode,
            tp_levels=tp_levels_result,
            sl_margin_loss_pct=round(sl_margin_loss_pct, 2),
            dca_trigger_price=dca_trigger_price,
            liquidation_proxy_price=liquidation_proxy_price,
            sl_rule=sl_rule,
            target_feasibility=target_feasibility,
            estimated_holding_time=estimated_holding_time,
        )


# =============================================================================
# SECTION 4.6: SIGNAL OUTCOME TRACKER (Paper-tracking / Forward-testing)
# =============================================================================

class TrackStatus(str, Enum):
    PENDING_ENTRY = "pending_entry"
    OPEN = "open"
    PARTIAL_TP1 = "partial_tp1"
    PARTIAL_TP2 = "partial_tp2"
    CLOSED_TP3 = "closed_tp3"
    CLOSED_SL = "closed_sl"
    LIQUIDATED = "liquidated"
    EXPIRED = "expired"
    INVALIDATED = "invalidated"
    AMBIGUOUS = "ambiguous"


@dataclass
class SignalTrack:
    track_id: str
    created_at_ts: int
    created_at_str: str

    asset: str
    timeframe: str
    direction: str                 # BUY / SELL
    confidence: str
    confidence_score: int

    status: str                    # TrackStatus
    entry_type: str                # now / wait_pullback
    planned_entry: float
    actual_entry: float | None
    entry_filled_at_ts: int | None

    stop_loss: Optional[float] = None
    tp_levels: list = field(default_factory=list)  # copy immutable từ advice.tp_levels

    initial_advice_validity: str = "fresh"
    advice_reasoning: list[str] = field(default_factory=list)

    tp1_hit_at_ts: int | None = None
    tp2_hit_at_ts: int | None = None
    tp3_hit_at_ts: int | None = None
    sl_hit_at_ts: int | None = None
    closed_at_ts: int | None = None

    realized_r: float = 0.0
    realized_margin_pnl_pct: float = 0.0

    max_favorable_excursion_r: float = 0.0
    max_adverse_excursion_r: float = 0.0

    expiry_at_ts: int = 0
    result_note: str = ""

    # WP-2 / D1 / D2 / D3 / D5 / T3 tracking metadata
    signal_candle_ts: Optional[int] = None
    last_evaluated_candle_ts: Optional[int] = None
    pending_bars_elapsed: int = 0
    open_bars_elapsed: int = 0
    data_quality: str = "clean"
    same_bar_ambiguous: int = 0
    conservative_r: Optional[float] = None
    optimistic_r: Optional[float] = None

    # X5-DCA + TP1 Breakeven SL Ledger & State fields
    avg_entry: Optional[float] = None
    qty: float = 0.0
    ladder_base_qty: float = 0.0
    initial_notional: float = 0.0
    current_notional: float = 0.0
    initial_margin: float = 0.0
    margin_balance: float = 0.0
    total_dca_margin_added: float = 0.0
    dca_count: int = 0
    last_dca_candle_ts: Optional[int] = None
    dca_trigger_reset: bool = True
    sl_active: bool = False
    sl_price: Optional[float] = None
    tp_hit_flags: list[bool] = field(default_factory=lambda: [False, False, False])
    gross_realized_pnl: float = 0.0
    fees_paid: float = 0.0
    forfeited_margin: float = 0.0
    margin_refund: float = 0.0
    insurance_deficit: float = 0.0
    net_pnl_usdt: float = 0.0
    roi_margin_pct: float = 0.0
    funding_net: float = 0.0
    dca_trigger_price: Optional[float] = None
    liquidation_proxy_price: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "track_id": self.track_id,
            "created_at_ts": self.created_at_ts,
            "created_at_str": self.created_at_str,
            "asset": self.asset,
            "timeframe": self.timeframe,
            "direction": self.direction,
            "confidence": self.confidence,
            "confidence_score": self.confidence_score,
            "status": self.status,
            "entry_type": self.entry_type,
            "planned_entry": self.planned_entry,
            "actual_entry": self.actual_entry,
            "entry_filled_at_ts": self.entry_filled_at_ts,
            "stop_loss": self.stop_loss,
            "tp_levels": self.tp_levels,
            "tp1": self.tp_levels[0]["price"] if len(self.tp_levels) > 0 else None,
            "tp2": self.tp_levels[1]["price"] if len(self.tp_levels) > 1 else None,
            "tp3": self.tp_levels[2]["price"] if len(self.tp_levels) > 2 else None,
            "initial_advice_validity": self.initial_advice_validity,
            "advice_reasoning": self.advice_reasoning,
            "tp1_hit_at_ts": self.tp1_hit_at_ts,
            "tp2_hit_at_ts": self.tp2_hit_at_ts,
            "tp3_hit_at_ts": self.tp3_hit_at_ts,
            "sl_hit_at_ts": self.sl_hit_at_ts,
            "closed_at_ts": self.closed_at_ts,
            "realized_r": round(self.realized_r, 4),
            "realized_margin_pnl_pct": round(self.realized_margin_pnl_pct, 2),
            "expiry_at_ts": self.expiry_at_ts,
            "result_note": self.result_note,
            "signal_candle_ts": self.signal_candle_ts,
            "last_evaluated_candle_ts": self.last_evaluated_candle_ts,
            "pending_bars_elapsed": self.pending_bars_elapsed,
            "open_bars_elapsed": self.open_bars_elapsed,
            "data_quality": self.data_quality,
            "same_bar_ambiguous": self.same_bar_ambiguous,
            "conservative_r": round(self.conservative_r, 4) if self.conservative_r is not None else None,
            "optimistic_r": round(self.optimistic_r, 4) if self.optimistic_r is not None else None,
            "avg_entry": self.avg_entry,
            "qty": self.qty,
            "ladder_base_qty": self.ladder_base_qty,
            "initial_notional": self.initial_notional,
            "current_notional": self.current_notional,
            "initial_margin": self.initial_margin,
            "margin_balance": self.margin_balance,
            "total_dca_margin_added": self.total_dca_margin_added,
            "dca_count": self.dca_count,
            "last_dca_candle_ts": self.last_dca_candle_ts,
            "dca_trigger_reset": self.dca_trigger_reset,
            "sl_active": self.sl_active,
            "sl_price": self.sl_price,
            "tp_hit_flags": list(self.tp_hit_flags),
            "gross_realized_pnl": self.gross_realized_pnl,
            "fees_paid": self.fees_paid,
            "forfeited_margin": self.forfeited_margin,
            "margin_refund": self.margin_refund,
            "insurance_deficit": self.insurance_deficit,
            "net_pnl_usdt": round(self.net_pnl_usdt, 6),
            "roi_margin_pct": round(self.roi_margin_pct, 4),
            "funding_net": self.funding_net,
            "dca_trigger_price": self.dca_trigger_price,
            "liquidation_proxy_price": self.liquidation_proxy_price,
        }


def _normalize_pct(val: float | int) -> float:
    """Helper to convert close_pct (e.g. 40 or 0.40) to fraction 0..1."""
    v = float(val)
    return v / 100.0 if v > 1.0 else v


def _normalize_legacy_binance_ts(asset: str, timeframe: str, ts: Optional[int]) -> Optional[int]:
    """
    D1/D2/D5: Normalize legacy Binance close_ms // 1000 timestamps (e.g. 3599 -> 3600, 7199 -> 7200)
    to exact UTC candle-close boundaries so upgrades from baseline never double-evaluate or duplicate keys.
    """
    if ts is None:
        return None
    asset_cfg = CONFIG.get("assets", {}).get(asset, {})
    is_binance = asset_cfg.get("source") == "binance" or asset in ("BTC", "ETH")
    if not is_binance:
        return int(ts)
    tf_sec = TF_SECONDS.get(timeframe, 3600)
    ts_int = int(ts)
    if tf_sec > 1 and (ts_int % tf_sec) == (tf_sec - 1):
        return ts_int + 1
    return ts_int


class SignalOutcomeTracker:
    """
    Paper-tracking & Forward-testing engine for TradeAdvice.
    Evaluates outcomes strictly based on closed OHLC bars (zero look-ahead bias).
    Bounded SQLite persistence with WAL mode & automated cleanup.
    """

    def __init__(self, db_path: str = None, config: dict = None) -> None:
        self.config = config or CONFIG
        raw_db = db_path or self.config.get("TRACKER_DB_PATH", os.path.join(BASE_DIR, "data", "signal_tracker.db"))
        self.db_path = os.path.abspath(raw_db)
        self._sim_cfg = build_x5dca_sim_config(self.config)
        self.free_cash: float = float(self._sim_cfg.INITIAL_EQUITY)
        self._active_tracks: dict[str, SignalTrack] = {}  # key: f"{asset}_{timeframe}"
        self._last_vacuum_ts: float = 0.0
        self._cached_metrics: Optional[dict] = None
        self._cached_metrics_ts: float = 0.0
        self._last_write_failed: bool = False
        self.last_backfill_ok: bool = True
        self._pending_persist_free_cash: Optional[bool] = None
        self._stream_write_failed: dict[tuple[str, str], bool] = {}
        self._stream_create_status: dict[tuple[str, str], str] = {}
        self._stream_create_reject_reason: dict[tuple[str, str], str] = {}
        self._init_ok: bool = False
        self._latest_mark_prices: dict[str, float] = {}
        self._latest_mark_ts: dict[str, int] = {}
        self._open_bar_snapshots_by_ts: dict[int, dict[str, Any]] = {}
        self._cached_metrics_key: Optional[tuple] = None
        self._last_lifecycle_events: list[dict] = []
        self._ensure_initialized()

    def consume_lifecycle_events(self) -> list[dict]:
        """Return and clear X5-DCA lifecycle events committed during recent candle evaluation."""
        events = list(self._last_lifecycle_events)
        self._last_lifecycle_events = []
        return events

    @contextlib.contextmanager
    def _get_connection(self, isolation_level: Any = ""):
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=isolation_level)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_initialized(self) -> bool:
        """Retry full DB initialization + active track recovery until cleanly initialized."""
        if self._init_ok:
            return True
        init_ok = bool(self._init_db())
        if not init_ok:
            self._init_ok = False
            return False
        assets_cfg = self.config.get("assets") if isinstance(self.config, dict) else None
        if isinstance(assets_cfg, dict) and assets_cfg:
            active_assets = [
                k for k, v in assets_cfg.items()
                if isinstance(v, dict) and v.get("enabled", True)
            ]
            if active_assets:
                try:
                    migrate_orphaned_asset_tracks(self.db_path, active_assets=active_assets)
                except Exception as exc:
                    logger.error(f"[Tracker] Orphaned asset track migration failed: {exc}")
                    self._init_ok = False
                    return False
        load_ok = bool(self._load_active_tracks())
        self._init_ok = bool(init_ok and load_ok)
        return self._init_ok

    def _init_db(self) -> bool:
        db_dir = os.path.dirname(self.db_path)
        if db_dir and not os.path.exists(db_dir):
            try:
                os.makedirs(db_dir, exist_ok=True)
            except Exception as e:
                logger.error(f"[Tracker] Could not create directory for SQLite: {e}")

        try:
            with self._get_connection(isolation_level=None) as conn:
                cursor = conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA synchronous=NORMAL;")
                cursor.execute("BEGIN IMMEDIATE;")
                try:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS tracker_meta (
                            key TEXT PRIMARY KEY,
                            value TEXT NOT NULL
                        );
                    """)

                    # R4: One-time idempotent reset migration eliminating legacy 1.5x ATR SL rows & NOT NULL constraint
                    v2_meta = cursor.execute(
                        "SELECT value FROM tracker_meta WHERE key = 'x5dca_v2_migration_done'"
                    ).fetchone()
                    if v2_meta is None:
                        cursor.execute("DROP TABLE IF EXISTS signal_tracks;")

                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS signal_tracks (
                        track_id TEXT PRIMARY KEY,
                        created_at_ts INTEGER NOT NULL,
                        asset TEXT NOT NULL,
                        timeframe TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        confidence TEXT NOT NULL,
                        confidence_score INTEGER NOT NULL,
                        status TEXT NOT NULL,

                        entry_type TEXT NOT NULL,
                        planned_entry REAL NOT NULL,
                        actual_entry REAL,

                        stop_loss REAL,
                        tp1 REAL,
                        tp2 REAL,
                        tp3 REAL,

                        realized_r REAL DEFAULT 0,
                        realized_margin_pnl_pct REAL DEFAULT 0,

                        entry_filled_at_ts INTEGER,
                        closed_at_ts INTEGER,
                        expiry_at_ts INTEGER NOT NULL,

                        result_note TEXT,
                        payload_json TEXT NOT NULL,

                        data_quality TEXT NOT NULL DEFAULT 'clean',
                        signal_candle_ts INTEGER,
                        last_evaluated_candle_ts INTEGER,
                        pending_bars_elapsed INTEGER DEFAULT 0,
                        open_bars_elapsed INTEGER DEFAULT 0,
                        same_bar_ambiguous INTEGER DEFAULT 0,
                        conservative_r REAL,
                        optimistic_r REAL,

                        avg_entry REAL,
                        qty REAL DEFAULT 0,
                        ladder_base_qty REAL DEFAULT 0,
                        initial_notional REAL DEFAULT 0,
                        current_notional REAL DEFAULT 0,
                        initial_margin REAL DEFAULT 0,
                        margin_balance REAL DEFAULT 0,
                        total_dca_margin_added REAL DEFAULT 0,
                        dca_count INTEGER DEFAULT 0,
                        last_dca_candle_ts INTEGER,
                        dca_trigger_reset INTEGER DEFAULT 1,
                        sl_active INTEGER DEFAULT 0,
                        sl_price REAL,
                        gross_realized_pnl REAL DEFAULT 0,
                        fees_paid REAL DEFAULT 0,
                        forfeited_margin REAL DEFAULT 0,
                        margin_refund REAL DEFAULT 0,
                        insurance_deficit REAL DEFAULT 0,
                        net_pnl_usdt REAL DEFAULT 0,
                        roi_margin_pct REAL DEFAULT 0,
                        funding_net REAL DEFAULT 0,
                        dca_trigger_price REAL,
                        liquidation_proxy_price REAL
                    );
                """)

                    # Idempotent column migrations for pre-existing databases
                    existing_cols = {
                        row["name"]
                        for row in cursor.execute("PRAGMA table_info(signal_tracks)").fetchall()
                    }
                    migrations = [
                        ("data_quality", "TEXT NOT NULL DEFAULT 'clean'"),
                        ("signal_candle_ts", "INTEGER"),
                        ("last_evaluated_candle_ts", "INTEGER"),
                        ("pending_bars_elapsed", "INTEGER DEFAULT 0"),
                        ("open_bars_elapsed", "INTEGER DEFAULT 0"),
                        ("same_bar_ambiguous", "INTEGER DEFAULT 0"),
                        ("conservative_r", "REAL"),
                        ("optimistic_r", "REAL"),
                        ("avg_entry", "REAL"),
                        ("qty", "REAL DEFAULT 0"),
                        ("ladder_base_qty", "REAL DEFAULT 0"),
                        ("initial_notional", "REAL DEFAULT 0"),
                        ("current_notional", "REAL DEFAULT 0"),
                        ("initial_margin", "REAL DEFAULT 0"),
                        ("margin_balance", "REAL DEFAULT 0"),
                        ("total_dca_margin_added", "REAL DEFAULT 0"),
                        ("dca_count", "INTEGER DEFAULT 0"),
                        ("last_dca_candle_ts", "INTEGER"),
                        ("dca_trigger_reset", "INTEGER DEFAULT 1"),
                        ("sl_active", "INTEGER DEFAULT 0"),
                        ("sl_price", "REAL"),
                        ("gross_realized_pnl", "REAL DEFAULT 0"),
                        ("fees_paid", "REAL DEFAULT 0"),
                        ("forfeited_margin", "REAL DEFAULT 0"),
                        ("margin_refund", "REAL DEFAULT 0"),
                        ("insurance_deficit", "REAL DEFAULT 0"),
                        ("net_pnl_usdt", "REAL DEFAULT 0"),
                        ("roi_margin_pct", "REAL DEFAULT 0"),
                        ("funding_net", "REAL DEFAULT 0"),
                        ("dca_trigger_price", "REAL"),
                        ("liquidation_proxy_price", "REAL"),
                    ]
                    for col_name, col_def in migrations:
                        if col_name not in existing_cols:
                            cursor.execute(f"ALTER TABLE signal_tracks ADD COLUMN {col_name} {col_def};")

                    cursor.execute("""
                        CREATE INDEX IF NOT EXISTS idx_signal_tracks_asset_tf
                        ON signal_tracks(asset, timeframe);
                    """)
                    cursor.execute("""
                        CREATE INDEX IF NOT EXISTS idx_signal_tracks_status
                        ON signal_tracks(status);
                    """)
                    cursor.execute("""
                        CREATE INDEX IF NOT EXISTS idx_signal_tracks_created
                        ON signal_tracks(created_at_ts);
                    """)
                    # One-time idempotent TZ-suspect marking for pre-WP-2 XAU/OIL historical records
                    meta_row = cursor.execute(
                        "SELECT value FROM tracker_meta WHERE key = 'wp2_tz_migration_ts'"
                    ).fetchone()
                    if meta_row is None:
                        cutoff_ts = int(time.time())
                        cursor.execute(
                            """
                            UPDATE signal_tracks
                            SET data_quality = 'suspect_tz'
                            WHERE asset IN ('XAU', 'OIL')
                              AND created_at_ts < ?
                              AND (data_quality IS NULL OR data_quality = 'clean')
                            """,
                            (cutoff_ts,),
                        )
                        cursor.execute(
                            "INSERT OR REPLACE INTO tracker_meta(key, value) VALUES ('wp2_tz_migration_ts', ?)",
                            (str(cutoff_ts),),
                        )

                    # Normalize legacy Binance close_ms//1000 timestamps (-1s offset, e.g. 3599 -> 3600, 7199 -> 7200)
                    # in both SQL columns and payload_json BEFORE backfilling unique keys & checkpoints.
                    legacy_rows = cursor.execute(
                        """
                        SELECT track_id, asset, timeframe, created_at_ts, entry_filled_at_ts,
                               closed_at_ts, signal_candle_ts, last_evaluated_candle_ts, payload_json
                        FROM signal_tracks
                        """
                    ).fetchall()
                    for lr in legacy_rows:
                        a_name = lr["asset"]
                        tf_name = lr["timeframe"]
                        n_created = _normalize_legacy_binance_ts(a_name, tf_name, lr["created_at_ts"])
                        n_filled = _normalize_legacy_binance_ts(a_name, tf_name, lr["entry_filled_at_ts"])
                        n_closed = _normalize_legacy_binance_ts(a_name, tf_name, lr["closed_at_ts"])
                        n_sig = _normalize_legacy_binance_ts(a_name, tf_name, lr["signal_candle_ts"])
                        n_eval = _normalize_legacy_binance_ts(a_name, tf_name, lr["last_evaluated_candle_ts"])

                        payload_changed = False
                        raw_pj = lr["payload_json"]
                        try:
                            pj = json.loads(raw_pj) if raw_pj else {}
                            if isinstance(pj, dict):
                                for ts_k in (
                                    "created_at_ts", "entry_filled_at_ts", "tp1_hit_at_ts",
                                    "tp2_hit_at_ts", "tp3_hit_at_ts", "sl_hit_at_ts",
                                    "closed_at_ts", "signal_candle_ts", "last_evaluated_candle_ts",
                                ):
                                    if pj.get(ts_k) is not None:
                                        nv = _normalize_legacy_binance_ts(a_name, tf_name, pj[ts_k])
                                        if nv != pj[ts_k]:
                                            pj[ts_k] = nv
                                            payload_changed = True
                                if payload_changed:
                                    raw_pj = json.dumps(pj, ensure_ascii=False)
                        except Exception:
                            pass

                        if (
                            n_created != lr["created_at_ts"]
                            or n_filled != lr["entry_filled_at_ts"]
                            or n_closed != lr["closed_at_ts"]
                            or n_sig != lr["signal_candle_ts"]
                            or n_eval != lr["last_evaluated_candle_ts"]
                            or payload_changed
                        ):
                            # Avoid unique conflict if normalized signal_candle_ts already exists on another row
                            if n_sig is not None and n_sig != lr["signal_candle_ts"]:
                                dup = cursor.execute(
                                    """
                                    SELECT 1 FROM signal_tracks
                                    WHERE asset = ? AND timeframe = ? AND signal_candle_ts = ? AND track_id != ?
                                    """,
                                    (a_name, tf_name, n_sig, lr["track_id"]),
                                ).fetchone()
                                if dup is not None:
                                    n_sig = None
                            cursor.execute(
                                """
                                UPDATE signal_tracks
                                SET created_at_ts = ?,
                                    entry_filled_at_ts = ?,
                                    closed_at_ts = ?,
                                    signal_candle_ts = ?,
                                    last_evaluated_candle_ts = ?,
                                    payload_json = ?
                                WHERE track_id = ?
                                """,
                                (n_created, n_filled, n_closed, n_sig, n_eval, raw_pj, lr["track_id"]),
                            )

                    # Backfill signal_candle_ts for reliable clean legacy rows (deduplicating before unique index)
                    cursor.execute(
                        """
                        UPDATE signal_tracks
                        SET signal_candle_ts = created_at_ts
                        WHERE signal_candle_ts IS NULL
                          AND (data_quality IS NULL OR data_quality = 'clean')
                          AND rowid IN (
                              SELECT MIN(rowid)
                              FROM signal_tracks
                              WHERE (data_quality IS NULL OR data_quality = 'clean')
                              GROUP BY asset, timeframe, COALESCE(signal_candle_ts, created_at_ts)
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM signal_tracks s2
                              WHERE s2.asset = signal_tracks.asset
                                AND s2.timeframe = signal_tracks.timeframe
                                AND s2.signal_candle_ts = signal_tracks.created_at_ts
                          );
                        """
                    )
                    # Backfill minimum safe last_evaluated_candle_ts for legacy rows missing checkpoint
                    cursor.execute(
                        """
                        UPDATE signal_tracks
                        SET last_evaluated_candle_ts = MAX(
                            COALESCE(closed_at_ts, 0),
                            COALESCE(entry_filled_at_ts, 0),
                            created_at_ts
                        )
                        WHERE last_evaluated_candle_ts IS NULL;
                        """
                    )

                    cursor.execute("""
                        CREATE UNIQUE INDEX IF NOT EXISTS idx_signal_tracks_unique_candle
                        ON signal_tracks(asset, timeframe, signal_candle_ts)
                        WHERE signal_candle_ts IS NOT NULL;
                    """)
                    if v2_meta is None:
                        loaded_free_cash = float(self._sim_cfg.INITIAL_EQUITY)
                        cursor.execute(
                            "INSERT OR REPLACE INTO tracker_meta(key, value) VALUES ('x5dca_free_cash', ?)",
                            (repr(loaded_free_cash),),
                        )
                        cursor.execute(
                            "INSERT OR REPLACE INTO tracker_meta(key, value) VALUES ('x5dca_v2_migration_done', ?)",
                            (str(int(time.time())),),
                        )
                    else:
                        cash_row = cursor.execute(
                            "SELECT value FROM tracker_meta WHERE key = 'x5dca_free_cash'"
                        ).fetchone()
                        if cash_row is not None:
                            loaded_free_cash = float(cash_row["value"])
                        else:
                            loaded_free_cash = float(self._sim_cfg.INITIAL_EQUITY)
                            cursor.execute(
                                "INSERT OR REPLACE INTO tracker_meta(key, value) VALUES ('x5dca_free_cash', ?)",
                                (repr(loaded_free_cash),),
                            )
                    cursor.execute("""
                        UPDATE signal_tracks
                        SET status = 'expired',
                            result_note = 'timeframe_deprecated_migration'
                        WHERE timeframe IN ('15m', '15min')
                          AND status IN ('pending_entry', 'open', 'partial_tp1', 'partial_tp2');
                    """)
                    cursor.execute("COMMIT;")
                    self.free_cash = loaded_free_cash
                except Exception:
                    try:
                        if conn.in_transaction:
                            cursor.execute("ROLLBACK;")
                    except Exception:
                        pass
                    raise
            logger.info(f"[Tracker] SQLite initialized successfully at {self.db_path} (free_cash={self.free_cash:.4f})")
            return True
        except Exception as exc:
            logger.error(f"[Tracker] Database initialization failed: {exc}")
            return False

    def mark_historical_tz_suspect(self, cutoff_ts: int) -> int:
        """Explicitly mark XAU/OIL tracks created before cutoff_ts as data_quality='suspect_tz'."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE signal_tracks
                SET data_quality = 'suspect_tz'
                WHERE asset IN ('XAU', 'OIL')
                  AND created_at_ts < ?
                  AND (data_quality IS NULL OR data_quality = 'clean')
                """,
                (int(cutoff_ts),),
            )
            updated = cursor.rowcount
            conn.commit()
            self._cached_metrics = None
            return updated

    def _load_active_tracks(self) -> bool:
        """Load pending and open tracks from database into memory upon startup."""
        active_statuses = (
            TrackStatus.PENDING_ENTRY.value,
            TrackStatus.OPEN.value,
            TrackStatus.PARTIAL_TP1.value,
            TrackStatus.PARTIAL_TP2.value,
        )
        loaded_tracks: dict[str, SignalTrack] = {}
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                q = (
                    "SELECT * FROM signal_tracks "
                    f"WHERE status IN ({','.join(['?']*len(active_statuses))})"
                )
                cursor.execute(q, active_statuses)
                rows = cursor.fetchall()
                row_keys_cache = None
                for r in rows:
                    r_keys = r.keys() if row_keys_cache is None else row_keys_cache
                    if row_keys_cache is None:
                        row_keys_cache = r_keys

                    raw_pj = r["payload_json"]
                    try:
                        p = json.loads(raw_pj) if raw_pj else {}
                    except Exception as parse_err:
                        logger.error(f"[Tracker] Failed to parse track payload_json for {r['track_id'] if 'track_id' in r_keys else '?'}: {parse_err}")
                        return False
                    if not isinstance(p, dict):
                        logger.error(f"[Tracker] Corrupt non-dict payload_json for track {r['track_id'] if 'track_id' in r_keys else '?'}")
                        return False

                    def _col_or_payload(name: str, default=None):
                        if name in r_keys and r[name] is not None:
                            return r[name]
                        return p.get(name, default)

                    has_x5_cols = ("avg_entry" in r_keys and r["avg_entry"] is not None)

                    def _x5_col_or_payload(name: str, default=None):
                        if has_x5_cols and name in r_keys and r[name] is not None:
                            return r[name]
                        return p.get(name, default)

                    t_id = _col_or_payload("track_id", None)
                    t_created_at_ts = _col_or_payload("created_at_ts", None)
                    a_name = _col_or_payload("asset", None)
                    tf_name = _col_or_payload("timeframe", None)
                    t_direction = _col_or_payload("direction", None)
                    t_confidence = _col_or_payload("confidence", None)
                    t_confidence_score = _col_or_payload("confidence_score", None)
                    t_status = _col_or_payload("status", None)
                    t_entry_type = _col_or_payload("entry_type", None)
                    t_planned_entry = _col_or_payload("planned_entry", None)
                    if not all(
                        v is not None
                        for v in (
                            t_id, t_created_at_ts, a_name, tf_name,
                            t_direction, t_confidence, t_confidence_score,
                            t_status, t_entry_type, t_planned_entry,
                        )
                    ):
                        logger.error(f"[Tracker] Active row {t_id!r} missing required core columns/payload fields.")
                        return False

                    sql_dq = r["data_quality"] if "data_quality" in r_keys and r["data_quality"] else None
                    effective_dq = sql_dq or p.get("data_quality") or "clean"
                    checkpoint_candidates = [
                        _normalize_legacy_binance_ts(a_name, tf_name, val)
                        for val in (
                            r["last_evaluated_candle_ts"] if "last_evaluated_candle_ts" in r_keys else None,
                            p.get("last_evaluated_candle_ts"),
                            p.get("tp2_hit_at_ts"),
                            p.get("tp1_hit_at_ts"),
                            r["entry_filled_at_ts"] if "entry_filled_at_ts" in r_keys else None,
                            p.get("entry_filled_at_ts"),
                            t_created_at_ts,
                        )
                        if val is not None
                    ]
                    safe_last_eval = int(max(checkpoint_candidates)) if checkpoint_candidates else int(_normalize_legacy_binance_ts(a_name, tf_name, t_created_at_ts))
                    sql_sig_ts = r["signal_candle_ts"] if "signal_candle_ts" in r_keys else None
                    effective_sig_ts = _normalize_legacy_binance_ts(
                        a_name, tf_name, sql_sig_ts if sql_sig_ts is not None else p.get("signal_candle_ts")
                    )
                    loaded_pending_bars = int(_col_or_payload("pending_bars_elapsed", 0))
                    loaded_open_bars = int(_col_or_payload("open_bars_elapsed", 0))
                    eff_filled_ts = _col_or_payload("entry_filled_at_ts", None)
                    if (
                        t_status in (TrackStatus.OPEN.value, TrackStatus.PARTIAL_TP1.value, TrackStatus.PARTIAL_TP2.value)
                        and loaded_open_bars == 0
                        and eff_filled_ts is not None
                        and int(safe_last_eval) > int(eff_filled_ts)
                    ):
                        loaded_open_bars = _count_session_bars_between(
                            a_name, tf_name, int(eff_filled_ts), int(safe_last_eval)
                        )
                    elif (
                        t_status == TrackStatus.PENDING_ENTRY.value
                        and loaded_pending_bars == 0
                        and int(safe_last_eval) > int(t_created_at_ts)
                    ):
                        loaded_pending_bars = _count_session_bars_between(
                            a_name, tf_name, int(t_created_at_ts), int(safe_last_eval)
                        )
                    raw_tp_flags = p.get("tp_hit_flags")
                    if not isinstance(raw_tp_flags, list) or len(raw_tp_flags) != 3:
                        raw_tp_flags = [
                            bool(p.get("tp1_hit_at_ts")) or t_status in (
                                TrackStatus.PARTIAL_TP1.value,
                                TrackStatus.PARTIAL_TP2.value,
                                TrackStatus.CLOSED_TP3.value,
                            ),
                            bool(p.get("tp2_hit_at_ts")) or t_status in (
                                TrackStatus.PARTIAL_TP2.value,
                                TrackStatus.CLOSED_TP3.value,
                            ),
                            bool(p.get("tp3_hit_at_ts")) or (t_status == TrackStatus.CLOSED_TP3.value),
                        ]
                    else:
                        raw_tp_flags = [bool(x) for x in raw_tp_flags]
                        if t_status == TrackStatus.PARTIAL_TP1.value:
                            raw_tp_flags[0] = True
                        elif t_status == TrackStatus.PARTIAL_TP2.value:
                            raw_tp_flags[0] = True
                            raw_tp_flags[1] = True

                    loaded_qty = float(_x5_col_or_payload("qty", 0.0))
                    loaded_actual = _col_or_payload("actual_entry", None)
                    if t_status in (TrackStatus.OPEN.value, TrackStatus.PARTIAL_TP1.value, TrackStatus.PARTIAL_TP2.value):
                        if loaded_qty <= 0.0 and (loaded_actual is None or float(loaded_actual) <= 0.0):
                            logger.error(f"[Tracker] Active row {t_id!r} ({t_status}) has zero qty and invalid entry; failing closed.")
                            return False
                        if t_status in (TrackStatus.PARTIAL_TP1.value, TrackStatus.PARTIAL_TP2.value) and loaded_qty <= 0.0:
                            logger.error(f"[Tracker] Partial-TP row {t_id!r} ({t_status}) missing valid qty; failing closed.")
                            return False

                    loaded_sl_active = bool(
                        _x5_col_or_payload(
                            "sl_active",
                            1 if (raw_tp_flags[0] and self._sim_cfg.ENABLE_TP1_BREAKEVEN_SL) else 0,
                        )
                    )
                    if raw_tp_flags[0] and self._sim_cfg.ENABLE_TP1_BREAKEVEN_SL:
                        loaded_sl_active = True
                    loaded_sl_price = _x5_col_or_payload("sl_price", None)
                    if loaded_sl_active and loaded_sl_price is None:
                        loaded_sl_price = _x5_col_or_payload("avg_entry", loaded_actual)

                    tp_levels_val = p.get("tp_levels")
                    if not isinstance(tp_levels_val, list) or not tp_levels_val:
                        eff_avg_for_tp = _x5_col_or_payload("avg_entry", loaded_actual if loaded_actual is not None else t_planned_entry)
                        tp_levels_val = self._build_track_tp_levels(float(eff_avg_for_tp or t_planned_entry), str(t_direction))

                    created_str_val = p.get("created_at_str") or time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(int(t_created_at_ts)))
                    track = SignalTrack(
                        track_id=str(t_id),
                        created_at_ts=int(t_created_at_ts),
                        created_at_str=str(created_str_val),
                        asset=str(a_name),
                        timeframe=str(tf_name),
                        direction=str(t_direction),
                        confidence=str(t_confidence),
                        confidence_score=int(t_confidence_score),
                        status=str(t_status),
                        entry_type=str(t_entry_type),
                        planned_entry=float(t_planned_entry),
                        actual_entry=loaded_actual,
                        entry_filled_at_ts=eff_filled_ts,
                        stop_loss=_col_or_payload("stop_loss", None),
                        tp_levels=tp_levels_val,
                        initial_advice_validity=p.get("initial_advice_validity", "fresh"),
                        advice_reasoning=p.get("advice_reasoning", []),
                        tp1_hit_at_ts=p.get("tp1_hit_at_ts"),
                        tp2_hit_at_ts=p.get("tp2_hit_at_ts"),
                        tp3_hit_at_ts=p.get("tp3_hit_at_ts"),
                        sl_hit_at_ts=p.get("sl_hit_at_ts"),
                        closed_at_ts=_col_or_payload("closed_at_ts", None),
                        realized_r=float(_col_or_payload("realized_r", 0.0)),
                        realized_margin_pnl_pct=float(_col_or_payload("realized_margin_pnl_pct", 0.0)),
                        expiry_at_ts=int(_col_or_payload("expiry_at_ts", 0) or 0),
                        result_note=str(_col_or_payload("result_note", "") or ""),
                        signal_candle_ts=effective_sig_ts,
                        last_evaluated_candle_ts=safe_last_eval,
                        pending_bars_elapsed=loaded_pending_bars,
                        open_bars_elapsed=loaded_open_bars,
                        data_quality=effective_dq,
                        same_bar_ambiguous=int(_col_or_payload("same_bar_ambiguous", 0)),
                        conservative_r=_col_or_payload("conservative_r", None),
                        optimistic_r=_col_or_payload("optimistic_r", None),
                        avg_entry=_x5_col_or_payload("avg_entry", None),
                        qty=loaded_qty,
                        ladder_base_qty=float(_x5_col_or_payload("ladder_base_qty", 0.0)),
                        initial_notional=float(_x5_col_or_payload("initial_notional", 0.0)),
                        current_notional=float(_x5_col_or_payload("current_notional", 0.0)),
                        initial_margin=float(_x5_col_or_payload("initial_margin", 0.0)),
                        margin_balance=float(_x5_col_or_payload("margin_balance", 0.0)),
                        total_dca_margin_added=float(_x5_col_or_payload("total_dca_margin_added", 0.0)),
                        dca_count=int(_x5_col_or_payload("dca_count", 0)),
                        last_dca_candle_ts=_x5_col_or_payload("last_dca_candle_ts", None),
                        dca_trigger_reset=bool(_x5_col_or_payload("dca_trigger_reset", 1)),
                        sl_active=loaded_sl_active,
                        sl_price=loaded_sl_price,
                        tp_hit_flags=raw_tp_flags,
                        gross_realized_pnl=float(_x5_col_or_payload("gross_realized_pnl", 0.0)),
                        fees_paid=float(_x5_col_or_payload("fees_paid", 0.0)),
                        forfeited_margin=float(_x5_col_or_payload("forfeited_margin", 0.0)),
                        margin_refund=float(_x5_col_or_payload("margin_refund", 0.0)),
                        insurance_deficit=float(_x5_col_or_payload("insurance_deficit", 0.0)),
                        net_pnl_usdt=float(_x5_col_or_payload("net_pnl_usdt", 0.0)),
                        roi_margin_pct=float(_x5_col_or_payload("roi_margin_pct", 0.0)),
                        funding_net=float(_x5_col_or_payload("funding_net", 0.0)),
                        dca_trigger_price=_x5_col_or_payload("dca_trigger_price", None),
                        liquidation_proxy_price=_x5_col_or_payload("liquidation_proxy_price", None),
                    )
                    key = f"{track.asset}_{track.timeframe}"
                    loaded_tracks[key] = track
            self._active_tracks = loaded_tracks
            logger.info(f"[Tracker] Loaded {len(self._active_tracks)} active tracks from DB.")
            return True
        except Exception as exc:
            logger.error(f"[Tracker] Failed to load active tracks: {exc}")
            return False

    def quarantine_suspect_tz_track(self, asset: str, timeframe: str, reason: str) -> bool:
        """
        WP-2/D1: Quarantine an active legacy suspect_tz track whose checkpoint is off the canonical UTC grid
        so it never blocks historical backfill or live polling after restart.
        Rolls back in-memory track fields if SQLite persistence fails.
        """
        key = f"{asset}_{timeframe}"
        track = self._active_tracks.get(key)
        if track is None or track.data_quality != "suspect_tz":
            return False
        prev_status = track.status
        prev_closed_at_ts = track.closed_at_ts
        prev_result_note = track.result_note
        track.status = TrackStatus.EXPIRED.value
        track.closed_at_ts = int(track.last_evaluated_candle_ts or track.created_at_ts)
        track.result_note = reason
        try:
            if not self._save_track(track):
                track.status = prev_status
                track.closed_at_ts = prev_closed_at_ts
                track.result_note = prev_result_note
                return False
            self._active_tracks.pop(key, None)
            self._cached_metrics = None
            logger.warning(f"[Tracker] Quarantined off-grid suspect_tz track {track.track_id[:8]} ({key}): {reason}")
            return True
        except Exception as exc:
            track.status = prev_status
            track.closed_at_ts = prev_closed_at_ts
            track.result_note = prev_result_note
            logger.error(f"[Tracker] Failed to quarantine suspect_tz track {key}: {exc}")
            return False

    def _save_track_status(
        self,
        track: SignalTrack,
        insert_or_ignore: bool = False,
    ) -> str:
        """
        Upsert (or INSERT OR IGNORE on creation) a track record into SQLite.
        When self._pending_persist_free_cash is True, persists tracker_meta('x5dca_free_cash')
        in the same SQLite transaction. Preserves 2-arg signature for monkeypatched callers.
        Returns explicit status: 'ok', 'duplicate', or 'error'.
        """
        persist_free_cash = (
            (track.actual_entry is not None)
            if self._pending_persist_free_cash is None
            else bool(self._pending_persist_free_cash)
        )
        try:
            tp1 = track.tp_levels[0]["price"] if len(track.tp_levels) > 0 else None
            tp2 = track.tp_levels[1]["price"] if len(track.tp_levels) > 1 else None
            tp3 = track.tp_levels[2]["price"] if len(track.tp_levels) > 2 else None
            payload_json = json.dumps(track.to_dict(), ensure_ascii=False)

            params = (
                track.track_id, track.created_at_ts, track.asset, track.timeframe, track.direction,
                track.confidence, track.confidence_score, track.status, track.entry_type,
                track.planned_entry, track.actual_entry, track.stop_loss, tp1, tp2, tp3,
                track.realized_r, track.realized_margin_pnl_pct, track.entry_filled_at_ts,
                track.closed_at_ts, track.expiry_at_ts, track.result_note, payload_json,
                track.data_quality, track.signal_candle_ts, track.last_evaluated_candle_ts,
                track.pending_bars_elapsed, track.open_bars_elapsed,
                track.same_bar_ambiguous, track.conservative_r, track.optimistic_r,
                track.avg_entry, track.qty, track.ladder_base_qty,
                track.initial_notional, track.current_notional, track.initial_margin,
                track.margin_balance, track.total_dca_margin_added, track.dca_count,
                track.last_dca_candle_ts, 1 if track.dca_trigger_reset else 0,
                1 if track.sl_active else 0, track.sl_price,
                track.gross_realized_pnl, track.fees_paid, track.forfeited_margin,
                track.margin_refund, track.insurance_deficit, track.net_pnl_usdt,
                track.roi_margin_pct, track.funding_net,
                track.dca_trigger_price, track.liquidation_proxy_price,
            )

            col_names = (
                "track_id, created_at_ts, asset, timeframe, direction, "
                "confidence, confidence_score, status, entry_type, "
                "planned_entry, actual_entry, stop_loss, tp1, tp2, tp3, "
                "realized_r, realized_margin_pnl_pct, entry_filled_at_ts, "
                "closed_at_ts, expiry_at_ts, result_note, payload_json, "
                "data_quality, signal_candle_ts, last_evaluated_candle_ts, "
                "pending_bars_elapsed, open_bars_elapsed, "
                "same_bar_ambiguous, conservative_r, optimistic_r, "
                "avg_entry, qty, ladder_base_qty, "
                "initial_notional, current_notional, initial_margin, "
                "margin_balance, total_dca_margin_added, dca_count, "
                "last_dca_candle_ts, dca_trigger_reset, "
                "sl_active, sl_price, "
                "gross_realized_pnl, fees_paid, forfeited_margin, "
                "margin_refund, insurance_deficit, net_pnl_usdt, "
                "roi_margin_pct, funding_net, "
                "dca_trigger_price, liquidation_proxy_price"
            )
            placeholders = ", ".join(["?"] * 53)

            with self._get_connection() as conn:
                cursor = conn.cursor()
                if insert_or_ignore:
                    cursor.execute(
                        f"INSERT OR IGNORE INTO signal_tracks ({col_names}) VALUES ({placeholders});",
                        params,
                    )
                    inserted = cursor.rowcount > 0
                    if inserted and persist_free_cash:
                        cursor.execute(
                            "INSERT OR REPLACE INTO tracker_meta(key, value) VALUES ('x5dca_free_cash', ?)",
                            (repr(float(self.free_cash)),),
                        )
                    conn.commit()
                    return "ok" if inserted else "duplicate"

                cursor.execute(
                    f"""
                    INSERT INTO signal_tracks ({col_names}) VALUES ({placeholders})
                    ON CONFLICT(track_id) DO UPDATE SET
                        status = excluded.status,
                        actual_entry = excluded.actual_entry,
                        stop_loss = excluded.stop_loss,
                        tp1 = excluded.tp1,
                        tp2 = excluded.tp2,
                        tp3 = excluded.tp3,
                        realized_r = excluded.realized_r,
                        realized_margin_pnl_pct = excluded.realized_margin_pnl_pct,
                        entry_filled_at_ts = excluded.entry_filled_at_ts,
                        closed_at_ts = excluded.closed_at_ts,
                        expiry_at_ts = excluded.expiry_at_ts,
                        result_note = excluded.result_note,
                        payload_json = excluded.payload_json,
                        data_quality = excluded.data_quality,
                        signal_candle_ts = excluded.signal_candle_ts,
                        last_evaluated_candle_ts = excluded.last_evaluated_candle_ts,
                        pending_bars_elapsed = excluded.pending_bars_elapsed,
                        open_bars_elapsed = excluded.open_bars_elapsed,
                        same_bar_ambiguous = excluded.same_bar_ambiguous,
                        conservative_r = excluded.conservative_r,
                        optimistic_r = excluded.optimistic_r,
                        avg_entry = excluded.avg_entry,
                        qty = excluded.qty,
                        ladder_base_qty = excluded.ladder_base_qty,
                        initial_notional = excluded.initial_notional,
                        current_notional = excluded.current_notional,
                        initial_margin = excluded.initial_margin,
                        margin_balance = excluded.margin_balance,
                        total_dca_margin_added = excluded.total_dca_margin_added,
                        dca_count = excluded.dca_count,
                        last_dca_candle_ts = excluded.last_dca_candle_ts,
                        dca_trigger_reset = excluded.dca_trigger_reset,
                        sl_active = excluded.sl_active,
                        sl_price = excluded.sl_price,
                        gross_realized_pnl = excluded.gross_realized_pnl,
                        fees_paid = excluded.fees_paid,
                        forfeited_margin = excluded.forfeited_margin,
                        margin_refund = excluded.margin_refund,
                        insurance_deficit = excluded.insurance_deficit,
                        net_pnl_usdt = excluded.net_pnl_usdt,
                        roi_margin_pct = excluded.roi_margin_pct,
                        funding_net = excluded.funding_net,
                        dca_trigger_price = excluded.dca_trigger_price,
                        liquidation_proxy_price = excluded.liquidation_proxy_price;
                    """,
                    params,
                )
                if persist_free_cash:
                    cursor.execute(
                        "INSERT OR REPLACE INTO tracker_meta(key, value) VALUES ('x5dca_free_cash', ?)",
                        (repr(float(self.free_cash)),),
                    )
                conn.commit()
                self._cached_metrics = None
                return "ok"
        except sqlite3.Error as e:
            logger.error(f"[Tracker] Database write error (SQLite): {e}", exc_info=True)
            return "error"
        except Exception as exc:
            logger.error(f"[Tracker] Database write error for track {track.track_id}: {exc}", exc_info=True)
            return "error"

    def _save_track(
        self,
        track: SignalTrack,
        insert_or_ignore: bool = False,
    ) -> bool:
        """Upsert (or INSERT OR IGNORE on creation) a track record into SQLite. Returns True if written."""
        return self._save_track_status(track, insert_or_ignore=insert_or_ignore) == "ok"

    def _trim_database_if_needed(self) -> None:
        """Keep database bounded within TRACKER_MAX_HISTORY_RECORDS and TRACKER_MAX_DB_SIZE_MB."""
        max_records = self.config.get("TRACKER_MAX_HISTORY_RECORDS", 500)
        max_mb = self.config.get("TRACKER_MAX_DB_SIZE_MB", 20)

        terminal_statuses = (
            TrackStatus.CLOSED_TP3.value,
            "closed_tp",
            TrackStatus.CLOSED_SL.value,
            TrackStatus.LIQUIDATED.value,
            TrackStatus.EXPIRED.value,
            TrackStatus.INVALIDATED.value,
            TrackStatus.AMBIGUOUS.value,
        )

        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) as cnt FROM signal_tracks")
                total_cnt = cursor.fetchone()["cnt"]

                if total_cnt > max_records:
                    delete_count = total_cnt - max_records
                    cursor.execute(f"""
                        DELETE FROM signal_tracks
                        WHERE track_id IN (
                            SELECT track_id FROM signal_tracks
                            WHERE status IN ({','.join(['?']*len(terminal_statuses))})
                            ORDER BY created_at_ts ASC
                            LIMIT ?
                        )
                    """, (*terminal_statuses, delete_count))
                    conn.commit()
                    logger.info(f"[Tracker] Trimmed {delete_count} old terminal tracks from database.")

            # Check DB file size
            if os.path.exists(self.db_path):
                db_size_mb = os.path.getsize(self.db_path) / (1024 * 1024)
                now = time.time()
                if db_size_mb > max_mb and (now - self._last_vacuum_ts) > 86400:
                    with self._get_connection() as conn:
                        conn.execute("VACUUM;")
                    self._last_vacuum_ts = now
                    logger.info(f"[Tracker] DB size {db_size_mb:.2f}MB exceeded {max_mb}MB. VACUUM executed.")
        except Exception as exc:
            logger.warning(f"[Tracker] Database trim error: {exc}")

    _ACTIVE_TRACK_STATUSES = (
        TrackStatus.PENDING_ENTRY.value,
        TrackStatus.OPEN.value,
        TrackStatus.PARTIAL_TP1.value,
        TrackStatus.PARTIAL_TP2.value,
    )

    def _get_or_create_open_bar_snapshot(self, candle_ts: int) -> dict[str, Any]:
        """Capture pre-bar valuation state (marks, free_cash, open positions) once per candle timestamp."""
        c_ts = int(candle_ts)
        existing = self._open_bar_snapshots_by_ts.get(c_ts)
        if existing is not None:
            return existing
        later_ts = min((k for k in self._open_bar_snapshots_by_ts if k > c_ts), default=None)
        if later_ts is not None:
            src = self._open_bar_snapshots_by_ts[later_ts]
            snap: dict[str, Any] = {
                "free_cash": float(src["free_cash"]),
                "last_known_free_cash": float(self.free_cash),
                "marks": dict(src["marks"]),
                "open_positions": {k: dict(v) for k, v in src["open_positions"].items()},
                "filled_entries": {},
                "entry_fees_paid": 0.0,
            }
        else:
            open_statuses = (
                TrackStatus.OPEN.value,
                TrackStatus.PARTIAL_TP1.value,
                TrackStatus.PARTIAL_TP2.value,
            )
            open_positions: dict[str, dict[str, Any]] = {}
            for tr in self._active_tracks.values():
                if tr.status not in open_statuses:
                    continue
                open_positions[str(tr.track_id)] = {
                    "asset": str(tr.asset).upper(),
                    "direction": str(tr.direction),
                    "margin_balance": float(tr.margin_balance or 0.0),
                    "qty": float(tr.qty or 0.0),
                    "avg_entry": float(tr.avg_entry or tr.actual_entry or 0.0),
                }
            snap = {
                "free_cash": float(self.free_cash),
                "last_known_free_cash": float(self.free_cash),
                "marks": dict(self._latest_mark_prices),
                "open_positions": open_positions,
                "filled_entries": {},
                "entry_fees_paid": 0.0,
            }
        self._open_bar_snapshots_by_ts[c_ts] = snap
        while len(self._open_bar_snapshots_by_ts) > 512:
            oldest_ts = min(self._open_bar_snapshots_by_ts.keys())
            self._open_bar_snapshots_by_ts.pop(oldest_ts, None)
        return snap

    def _compute_open_bar_snapshot_equity(
        self,
        snap: dict[str, Any],
        mark_prices_override: Optional[Mapping[str, float]] = None,
    ) -> float:
        """Compute zero-lookahead open-bar equity from snapshot, syncing only external free_cash overrides."""
        if abs(float(self.free_cash) - float(snap["last_known_free_cash"])) > 1e-12:
            snap["free_cash"] = float(self.free_cash)
            snap["last_known_free_cash"] = float(self.free_cash)
            snap["entry_fees_paid"] = 0.0
            snap["filled_entries"] = {}
            open_statuses = (
                TrackStatus.OPEN.value,
                TrackStatus.PARTIAL_TP1.value,
                TrackStatus.PARTIAL_TP2.value,
            )
            snap["open_positions"] = {
                str(tr.track_id): {
                    "asset": str(tr.asset).upper(),
                    "direction": str(tr.direction),
                    "margin_balance": float(tr.margin_balance or 0.0),
                    "qty": float(tr.qty or 0.0),
                    "avg_entry": float(tr.avg_entry or tr.actual_entry or 0.0),
                }
                for tr in self._active_tracks.values()
                if tr.status in open_statuses
            }
        marks = snap["marks"] if mark_prices_override is None else mark_prices_override
        total_eq = float(snap["free_cash"]) - float(snap["entry_fees_paid"])
        for pos_snap in snap["open_positions"].values():
            m_bal = float(pos_snap["margin_balance"])
            q_val = float(pos_snap["qty"])
            avg_e = float(pos_snap["avg_entry"])
            total_eq += m_bal
            if q_val > 0.0 and avg_e > 0.0:
                raw_mp = marks.get(pos_snap["asset"], avg_e)
                try:
                    mp = float(raw_mp)
                    if not math.isfinite(mp) or mp <= 0.0:
                        mp = avg_e
                except (TypeError, ValueError):
                    mp = avg_e
                if pos_snap["direction"] == "BUY":
                    total_eq += q_val * (mp - avg_e)
                else:
                    total_eq += q_val * (avg_e - mp)
        if not math.isfinite(total_eq) or total_eq <= 0.0:
            return 0.0
        return total_eq

    def _compute_current_paper_equity(self, mark_prices_override: Optional[Mapping[str, float]] = None) -> float:
        """Compute current Paper total equity = free_cash + locked_margin + unrealized_pnl across open tracks."""
        marks = self._latest_mark_prices if mark_prices_override is None else mark_prices_override
        total_eq = float(self.free_cash)
        open_statuses = (
            TrackStatus.OPEN.value,
            TrackStatus.PARTIAL_TP1.value,
            TrackStatus.PARTIAL_TP2.value,
        )
        for tr in self._active_tracks.values():
            if tr.status not in open_statuses:
                continue
            m_bal = float(tr.margin_balance or 0.0)
            q_val = float(tr.qty or 0.0)
            avg_e = float(tr.avg_entry or tr.actual_entry or 0.0)
            total_eq += m_bal
            if q_val > 0.0 and avg_e > 0.0:
                raw_mp = marks.get(str(tr.asset).upper(), avg_e)
                try:
                    mp = float(raw_mp)
                    if not math.isfinite(mp) or mp <= 0.0:
                        mp = avg_e
                except (TypeError, ValueError):
                    mp = avg_e
                if tr.direction == "BUY":
                    total_eq += q_val * (mp - avg_e)
                else:
                    total_eq += q_val * (avg_e - mp)
        if not math.isfinite(total_eq) or total_eq <= 0.0:
            return 0.0
        return total_eq

    def _compute_entry_margin(self, mark_prices_override: Optional[Mapping[str, float]] = None) -> float:
        """SSOT Paper entry margin: compounding (equity * INITIAL_MARGIN_PCT) or fixed baseline."""
        margin_pct = float(self._sim_cfg.INITIAL_MARGIN_PCT)
        if margin_pct <= 0.0:
            return 0.0
        if bool(self.config.get("X5DCA_COMPOUNDING_ENABLED", True)):
            eq = self._compute_current_paper_equity(mark_prices_override=mark_prices_override)
            margin = eq * margin_pct
        else:
            margin = float(self._sim_cfg.INITIAL_EQUITY) * margin_pct
        if not math.isfinite(margin) or margin <= 0.0:
            return 0.0
        return margin

    def _check_portfolio_eligibility(self, asset: str, timeframe: str, direction: str) -> Optional[str]:
        """Single Source of Truth portfolio pre-check mirroring X5DCASimulator.open_position()."""
        for other in self._active_tracks.values():
            if other.status not in self._ACTIVE_TRACK_STATUSES:
                continue
            if other.asset == asset and other.direction == direction:
                return "REJECTED_CONCURRENT_SAME_ASSET"

        reserved_slots = sum(
            1 for tr in self._active_tracks.values() if tr.status in self._ACTIVE_TRACK_STATUSES
        )
        if reserved_slots >= int(self._sim_cfg.MAX_ACTIVE_POSITIONS):
            return "REJECTED_SLOT_LIMIT"

        entry_margin = self._compute_entry_margin()
        if entry_margin <= 0.0:
            return "REJECTED_INSUFFICIENT_FUNDS"
        req_cash = entry_margin + entry_margin * float(self._sim_cfg.LEVERAGE) * float(self._sim_cfg.TAKER_FEE)
        pending_cnt = sum(
            1 for tr in self._active_tracks.values() if tr.status == TrackStatus.PENDING_ENTRY.value
        )
        available_cash = float(self.free_cash) - pending_cnt * req_cash
        if available_cash < req_cash:
            return "REJECTED_INSUFFICIENT_FUNDS"

        return None

    def is_stream_signal_eligible(self, advice: TradeAdvice, asset: str, timeframe: str) -> tuple[bool, str]:
        """
        Check signal qualification & stream-level dedup separately from paper portfolio slot gating.
        Returns `(True, "")` if eligible, else `(False, reason_tag)`.
        """
        enabled_tfs = self.config.get("TRACKER_ENABLED_TIMEFRAMES", ["1h", "4h"])
        if timeframe not in enabled_tfs:
            return False, "signal_ineligible"

        if advice.action not in ("BUY", "SELL"):
            return False, "signal_ineligible"

        if advice.confidence not in ("Cao", "Trung bình"):
            return False, "signal_ineligible"

        validity = getattr(advice, "validity", {})
        val_status = validity.get("status") if isinstance(validity, dict) else str(validity)
        if val_status == AdviceValidityStatus.INVALIDATED.value:
            return False, "signal_ineligible"

        entry = advice.entry_price or advice.entry_zone
        if not entry:
            return False, "signal_ineligible"

        tp1 = advice.take_profit_1 or (advice.tp_levels[0]["price"] if advice.tp_levels else None)
        if not tp1:
            return False, "signal_ineligible"

        # Stream deduplication check
        stream_key = f"{asset}_{timeframe}"
        active = self._active_tracks.get(stream_key)
        if active:
            if active.status in self._ACTIVE_TRACK_STATUSES:
                if active.direction != advice.action:
                    logger.warning(
                        f"[Tracker] [{asset} {timeframe}] Opposite advice {advice.action} received while "
                        f"track {active.track_id} ({active.direction}) is active ({active.status}). "
                        f"Preserving existing track until resolution."
                    )
                return False, "stream_active"

        return True, ""

    def should_create_track(self, advice: TradeAdvice, asset: str, timeframe: str) -> bool:
        """Deduplication & eligibility rules for creating a new SignalTrack."""
        stream_ok, _ = self.is_stream_signal_eligible(advice, asset, timeframe)
        if not stream_ok:
            return False

        reject_reason = self._check_portfolio_eligibility(asset, timeframe, advice.action)
        if reject_reason is not None:
            logger.info(
                f"[Tracker] Skipping [{asset} {timeframe} {advice.action}] at eligibility gate: {reject_reason}"
            )
            return False

        return True

    def maybe_create_track(
        self,
        asset: str,
        timeframe: str,
        advice: TradeAdvice,
        candle_ts: int,
    ) -> Optional[SignalTrack]:
        """Conditionally create a new SignalTrack if advice passes criteria."""
        self._stream_create_status[(asset, timeframe)] = "skipped"
        self._stream_create_reject_reason[(asset, timeframe)] = ""
        self._stream_write_failed[(asset, timeframe)] = False
        if not self._ensure_initialized():
            self._stream_create_status[(asset, timeframe)] = "error"
            self._stream_create_reject_reason[(asset, timeframe)] = "error"
            self._stream_write_failed[(asset, timeframe)] = True
            self._last_write_failed = True
            logger.error(f"[Tracker] Refusing maybe_create_track for [{asset} {timeframe}] while DB initialization is unhealthy.")
            return None
        stream_ok, stream_reason = self.is_stream_signal_eligible(advice, asset, timeframe)
        portfolio_reject = self._check_portfolio_eligibility(asset, timeframe, advice.action) if stream_ok else None
        is_candidate = stream_ok and (portfolio_reject is None)
        if portfolio_reject is not None:
            logger.info(
                f"[Tracker] Skipping [{asset} {timeframe} {advice.action}] at eligibility gate: {portfolio_reject}"
            )

        # [OUTCOME_TRACKER_DEBUG] Prompt 1 / Check 1.6 — diagnostic only.
        # Read-only snapshot of the same fields should_create_track() inspects.
        # Does NOT alter the gating decision; is_candidate is unchanged source of truth.
        _validity = getattr(advice, "validity", {})
        _val_status = _validity.get("status") if isinstance(_validity, dict) else str(_validity)
        _has_entry = bool(advice.entry_price or advice.entry_zone)
        _has_sl = bool(advice.stop_loss)
        _has_tp1 = bool(
            advice.take_profit_1 or (advice.tp_levels[0]["price"] if advice.tp_levels else None)
        )
        logger.info(
            "[OUTCOME_TRACKER_DEBUG] candidate_check asset=%s tf=%s action=%s confidence=%s "
            "validity=%s has_entry=%s has_sl=%s has_tp1=%s is_candidate=%s",
            asset, timeframe, advice.action, advice.confidence, _val_status,
            _has_entry, _has_sl, _has_tp1, is_candidate,
        )

        if not is_candidate:
            if not stream_ok:
                self._stream_create_reject_reason[(asset, timeframe)] = stream_reason
            else:
                self._stream_create_reject_reason[(asset, timeframe)] = "portfolio_gate"
            return None

        # D1/D2: Reject retroactive or overlapping track creation:
        # 1) Never create a track older than or equal to any already-recorded track on the same stream
        #    (e.g. startup trimmed advice to T+3h when DB already holds a track at T+4h..T+5h).
        # 2) Never create a track inside an active/overlapping lifetime of an earlier track.
        # 3) Defense-in-depth SQLite check for active same-(asset, direction) across any timeframe.
        try:
            with self._get_connection() as conn:
                overlap_row = conn.execute(
                    """
                    SELECT track_id, created_at_ts, closed_at_ts FROM signal_tracks
                    WHERE asset = ? AND timeframe = ?
                      AND (
                          COALESCE(signal_candle_ts, created_at_ts) >= ?
                          OR closed_at_ts IS NULL
                          OR closed_at_ts > ?
                      )
                    LIMIT 1
                    """,
                    (asset, timeframe, int(candle_ts), int(candle_ts)),
                ).fetchone()
                concurrent_row = None
                if overlap_row is None:
                    placeholders = ",".join("?" for _ in self._ACTIVE_TRACK_STATUSES)
                    concurrent_row = conn.execute(
                        f"""
                        SELECT track_id, timeframe, status FROM signal_tracks
                        WHERE asset = ? AND direction = ?
                          AND status IN ({placeholders})
                        LIMIT 1
                        """,
                        (asset, advice.action, *self._ACTIVE_TRACK_STATUSES),
                    ).fetchone()
            if overlap_row is not None:
                self._stream_create_reject_reason[(asset, timeframe)] = "overlap"
                logger.info(
                    f"[Tracker] Skipping retroactive/overlapping track at {candle_ts} for [{asset} {timeframe}]: "
                    f"conflicts with recorded track {overlap_row['track_id'][:8]}."
                )
                return None
            if concurrent_row is not None:
                self._stream_create_reject_reason[(asset, timeframe)] = "concurrent_same_asset"
                logger.info(
                    f"[Tracker] Skipping concurrent same-asset track at {candle_ts} for [{asset} {timeframe} {advice.action}]: "
                    f"DB holds active {concurrent_row['timeframe']} track {concurrent_row['track_id'][:8]} ({concurrent_row['status']})."
                )
                return None
        except Exception as exc:
            logger.error(f"[Tracker] Overlap check failed for [{asset} {timeframe}]: {exc}")
            self._stream_create_status[(asset, timeframe)] = "error"
            self._stream_create_reject_reason[(asset, timeframe)] = "error"
            return None

        planned_entry = float(advice.entry_price or advice.entry_zone)
        if not math.isfinite(planned_entry) or planned_entry <= 0.0:
            logger.warning(f"[Tracker] Rejecting track with non-positive/non-finite planned_entry={planned_entry} for [{asset} {timeframe}].")
            return None
        stop_loss = float(advice.stop_loss) if advice.stop_loss is not None else None
        dca_trig = getattr(advice, "dca_trigger_price", None)
        liq_proxy = getattr(advice, "liquidation_proxy_price", None)
        if dca_trig is None or liq_proxy is None:
            auto_dca, auto_liq = calc_x5dca_reference_levels(planned_entry, advice.action, self._sim_cfg)
            if dca_trig is None:
                dca_trig = auto_dca
            if liq_proxy is None:
                liq_proxy = auto_liq

        # Build clean immutable tp_levels (maximum 3 levels)
        tp_levels: list[dict] = []
        if advice.tp_levels:
            for item in advice.tp_levels[:3]:
                tp_levels.append({
                    "label": item.get("label", "TP"),
                    "price": float(item.get("price", 0.0)),
                    "close_pct": _normalize_pct(item.get("close_pct", 0.4)),
                    "margin_profit_pct": float(item.get("margin_profit_pct", 5.0)),
                })
        else:
            tp_levels = self._build_track_tp_levels(planned_entry, advice.action)

        tf_sec = TF_SECONDS.get(timeframe, 3600)
        pending_candles = self.config.get("TRACK_PENDING_EXPIRY_CANDLES", {}).get(timeframe, 5)
        expiry_at_ts = int(candle_ts + pending_candles * tf_sec)

        val = getattr(advice, "validity", {})
        val_status = val.get("status", "fresh") if isinstance(val, dict) else str(val)

        created_str = datetime.datetime.fromtimestamp(candle_ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        track = SignalTrack(
            track_id=uuid.uuid4().hex,
            created_at_ts=int(candle_ts),
            created_at_str=created_str,
            asset=asset,
            timeframe=timeframe,
            direction=advice.action,
            confidence=advice.confidence,
            confidence_score=int(advice.confidence_score),
            status=TrackStatus.PENDING_ENTRY.value,
            entry_type=advice.entry_type or "now",
            planned_entry=round(planned_entry, 4),
            actual_entry=None,
            entry_filled_at_ts=None,
            stop_loss=round(stop_loss, 4) if stop_loss is not None else None,
            tp_levels=tp_levels,
            initial_advice_validity=val_status,
            advice_reasoning=list(advice.reasoning) if advice.reasoning else [],
            expiry_at_ts=expiry_at_ts,
            result_note="Đang chờ khớp điểm vào lệnh (Pending Entry).",
            signal_candle_ts=int(candle_ts),
            last_evaluated_candle_ts=int(candle_ts),
            pending_bars_elapsed=0,
            open_bars_elapsed=0,
            data_quality="clean",
            dca_trigger_price=dca_trig,
            liquidation_proxy_price=liq_proxy,
        )

        # D5: INSERT OR IGNORE with UNIQUE(asset, timeframe, signal_candle_ts) prevents duplicate tracks on same candle/restart
        # Distinguish 'ok', 'duplicate', and 'error' so DB write failures can be retried on next poll.
        save_status = self._save_track_status(track, insert_or_ignore=True)
        self._stream_create_status[(asset, timeframe)] = save_status
        if save_status == "duplicate":
            self._stream_write_failed[(asset, timeframe)] = False
            logger.info(
                f"[Tracker] Duplicate track ignored for [{asset} {timeframe}] signal_candle_ts={int(candle_ts)}"
            )
            return None
        if save_status == "error":
            self._last_write_failed = True
            self._stream_write_failed[(asset, timeframe)] = True
            logger.error(
                f"[Tracker] Failed to persist new track for [{asset} {timeframe}] signal_candle_ts={int(candle_ts)}"
            )
            return None

        self._stream_write_failed[(asset, timeframe)] = False
        stream_key = f"{asset}_{timeframe}"
        self._active_tracks[stream_key] = track
        self._cached_metrics = None  # invalidate metrics cache
        logger.info(f"[Tracker] Created track {track.track_id[:8]} [{asset} {timeframe} {track.direction}] @ {track.planned_entry}")
        return track

    def record_advice(
        self,
        asset: str,
        timeframe: str,
        advice: TradeAdvice,
        candle_ts: int,
    ) -> Optional[SignalTrack]:
        """Alias for maybe_create_track() matching TASK specification."""
        return self.maybe_create_track(asset=asset, timeframe=timeframe, advice=advice, candle_ts=candle_ts)

    def get_stream_last_ts(
        self,
        asset: str,
        timeframe: str,
        clean_only_when_closed: bool = False,
    ) -> Optional[int]:
        """Return latest recorded candle/track timestamp in signal_tracks for (asset, timeframe), or None if empty."""
        active_tr = self._active_tracks.get(f"{asset}_{timeframe}")
        if active_tr is not None:
            return int(
                active_tr.last_evaluated_candle_ts
                if active_tr.last_evaluated_candle_ts is not None
                else active_tr.created_at_ts
            )
        try:
            with self._get_connection() as conn:
                sql = """
                    SELECT MAX(COALESCE(last_evaluated_candle_ts, closed_at_ts, signal_candle_ts, created_at_ts)) AS max_ts
                    FROM signal_tracks
                    WHERE asset = ? AND timeframe = ?
                """
                if clean_only_when_closed:
                    sql += " AND (data_quality IS NULL OR data_quality != 'suspect_tz')"
                row = conn.execute(sql, (asset, timeframe)).fetchone()
                if row and row["max_ts"] is not None:
                    return int(row["max_ts"])
        except Exception as exc:
            logger.error(f"[Tracker] Failed to query stream last ts for [{asset} {timeframe}]: {exc}")
        return None

    def backfill_active_tracks(
        self,
        asset: str,
        timeframe: str,
        closed_candles: list[Candle],
        stop_on_unsynced_unfilled_limit: bool = False,
    ) -> list[SignalTrack]:
        """
        D1/D2: Sequentially evaluate any missed closed candles (close_ts_utc > last_evaluated_candle_ts)
        for active tracks after reboot or delayed poll. Never re-evaluates previously processed candles.
        Stops immediately on SQLite write failure so no later candle can skip past a failed candle.
        When `stop_on_unsynced_unfilled_limit=True`, stops before any unsynced candle that does NOT
        touch a pending limit order's planned_entry so delayed MTF advice is applied before advancing.
        """
        self.last_backfill_ok = True
        if not self._ensure_initialized():
            self.last_backfill_ok = False
            self._last_write_failed = True
            self._stream_write_failed[(asset, timeframe)] = True
            return []
        stream_key = f"{asset}_{timeframe}"
        if stream_key not in self._active_tracks or not closed_candles:
            return []

        ordered = sorted(closed_candles, key=lambda c: int(c.ts))
        updated_tracks: list[SignalTrack] = []
        committed_events: list[dict] = []
        for candle in ordered:
            track = self._active_tracks.get(stream_key)
            if not track:
                break
            last_eval = (
                track.last_evaluated_candle_ts
                if track.last_evaluated_candle_ts is not None
                else track.created_at_ts
            )
            if int(candle.ts) <= int(last_eval):
                continue
            if (
                stop_on_unsynced_unfilled_limit
                and track.status == TrackStatus.PENDING_ENTRY.value
                and track.entry_type != "now"
            ):
                touches_entry = (
                    (track.direction == "BUY" and float(candle.low) <= float(track.planned_entry))
                    or (track.direction == "SELL" and float(candle.high) >= float(track.planned_entry))
                )
                if not touches_entry:
                    logger.info(
                        f"[Tracker] Deferring unfilled limit track {track.track_id[:8]} [{asset} {timeframe}] "
                        f"at unsynced ts={int(candle.ts)} pending peer MTF advice."
                    )
                    break
            res = self.process_closed_candle(asset=asset, timeframe=timeframe, candle=candle)
            if res is None and self._last_write_failed:
                self.last_backfill_ok = False
                logger.error(
                    f"[Tracker] Stopping backfill for [{asset} {timeframe}] at ts={int(candle.ts)} due to SQLite write failure."
                )
                break
            if res is not None:
                updated_tracks.append(res)
                committed_events.extend(self.consume_lifecycle_events())
        self._last_lifecycle_events = committed_events
        return updated_tracks

    def _build_track_tp_levels(self, base_price: float, direction: str) -> list[dict]:
        """Build 3-tier TP ladder from X5SimConfig relative to base_price (avg_entry or planned_entry)."""
        return calc_x5dca_tp_levels(base_price, direction, self._sim_cfg)

    def _track_to_x5_position(self, track: SignalTrack) -> X5Position:
        """Convert persisted SignalTrack fields into an X5Position for X5DCASimulator."""
        sc = self._sim_cfg
        entry_px = float(track.actual_entry or track.planned_entry or 0.0)
        qty = float(track.qty or 0.0)
        initial_margin = float(track.initial_margin or 0.0)
        margin_balance = float(track.margin_balance or 0.0)
        initial_notional = float(track.initial_notional or 0.0)
        current_notional = float(track.current_notional or 0.0)
        ladder_base_qty = float(track.ladder_base_qty or 0.0)
        if qty <= 0.0 and entry_px > 0.0 and track.status in (
            TrackStatus.OPEN.value,
            TrackStatus.PARTIAL_TP1.value,
            TrackStatus.PARTIAL_TP2.value,
        ):
            initial_margin = sc.INITIAL_EQUITY * sc.INITIAL_MARGIN_PCT
            margin_balance = initial_margin
            initial_notional = initial_margin * sc.LEVERAGE
            qty = initial_notional / entry_px
            current_notional = initial_notional
            ladder_base_qty = qty
        elif current_notional <= 0.0 and qty > 0.0 and track.avg_entry:
            current_notional = qty * float(track.avg_entry)
        if ladder_base_qty <= 0.0 and qty > 0.0:
            ladder_base_qty = qty

        tp_flags = list(track.tp_hit_flags) if isinstance(track.tp_hit_flags, list) and len(track.tp_hit_flags) == 3 else [
            bool(track.tp1_hit_at_ts),
            bool(track.tp2_hit_at_ts),
            bool(track.tp3_hit_at_ts),
        ]

        ledger = X5PositionLedger(
            initial_margin=initial_margin,
            total_dca_margin_added=float(track.total_dca_margin_added or 0.0),
            margin_balance=margin_balance,
            gross_realized_pnl=float(track.gross_realized_pnl or 0.0),
            fees_paid_by_account=float(track.fees_paid or 0.0),
            funding_net=float(track.funding_net or 0.0),
            forfeited_margin=float(track.forfeited_margin or 0.0),
            margin_refund=float(track.margin_refund or 0.0),
            insurance_deficit=float(track.insurance_deficit or 0.0),
        )
        return X5Position(
            pos_id=track.track_id,
            asset=track.asset,
            timeframe=track.timeframe,
            direction=X5Direction.BUY if track.direction == "BUY" else X5Direction.SELL,
            entry_ts=int(track.entry_filled_at_ts or track.created_at_ts),
            entry_price=entry_px,
            planned_entry=float(track.planned_entry or entry_px),
            qty=qty,
            current_notional=current_notional,
            initial_notional=initial_notional,
            ladder_base_qty=ladder_base_qty,
            tp_hit_flags=[bool(x) for x in tp_flags],
            sl_active=bool(track.sl_active),
            sl_price=float(track.sl_price) if track.sl_price is not None else None,
            dca_count=int(track.dca_count or 0),
            last_dca_candle_ts=track.last_dca_candle_ts,
            dca_trigger_reset=bool(track.dca_trigger_reset),
            ledger=ledger,
            status=X5PositionStatus.OPEN,
        )

    def _apply_x5_position_to_track(
        self,
        track: SignalTrack,
        pos: X5Position,
        sim: X5DCASimulator,
        candle_ts: int,
        prev_tp_flags: list[bool],
    ) -> None:
        """Synchronize X5Position and PositionLedger back onto SignalTrack."""
        if pos.qty > 0:
            effective_avg = float(pos.avg_entry)
        elif pos.last_avg_entry is not None and float(pos.last_avg_entry) > 0.0:
            effective_avg = float(pos.last_avg_entry)
        elif track.avg_entry is not None and float(track.avg_entry) > 0.0:
            effective_avg = float(track.avg_entry)
        else:
            effective_avg = float(pos.entry_price)
        track.avg_entry = effective_avg

        track.qty = float(pos.qty)
        track.ladder_base_qty = float(pos.ladder_base_qty)
        track.initial_notional = float(pos.initial_notional)
        track.current_notional = float(pos.current_notional)
        track.initial_margin = float(pos.ledger.initial_margin)
        track.margin_balance = float(pos.ledger.margin_balance)
        track.total_dca_margin_added = float(pos.ledger.total_dca_margin_added)
        track.dca_count = int(pos.dca_count)
        track.last_dca_candle_ts = pos.last_dca_candle_ts
        track.dca_trigger_reset = bool(pos.dca_trigger_reset)
        track.sl_active = bool(pos.sl_active)
        track.sl_price = float(pos.sl_price) if pos.sl_price is not None else None
        track.tp_hit_flags = [bool(x) for x in pos.tp_hit_flags]

        if pos.tp_hit_flags[0] and not prev_tp_flags[0] and track.tp1_hit_at_ts is None:
            track.tp1_hit_at_ts = int(candle_ts)
        if pos.tp_hit_flags[1] and not prev_tp_flags[1] and track.tp2_hit_at_ts is None:
            track.tp2_hit_at_ts = int(candle_ts)
        if pos.tp_hit_flags[2] and not prev_tp_flags[2] and track.tp3_hit_at_ts is None:
            track.tp3_hit_at_ts = int(candle_ts)

        track.gross_realized_pnl = float(pos.ledger.gross_realized_pnl)
        track.fees_paid = float(pos.ledger.fees_paid_by_account)
        track.forfeited_margin = float(pos.ledger.forfeited_margin)
        track.margin_refund = float(pos.ledger.margin_refund)
        track.insurance_deficit = float(pos.ledger.insurance_deficit)
        track.funding_net = float(pos.ledger.funding_net)

        net_pnl = (
            pos.ledger.gross_realized_pnl
            - pos.ledger.forfeited_margin
            - pos.ledger.fees_paid_by_account
            + pos.ledger.funding_net
        )
        track.net_pnl_usdt = float(net_pnl)
        committed_margin = pos.ledger.initial_margin + pos.ledger.total_dca_margin_added
        roi_pct = (net_pnl / committed_margin * 100.0) if committed_margin > 0 else 0.0
        track.roi_margin_pct = float(roi_pct)
        track.realized_margin_pnl_pct = round(roi_pct, 2)
        track.realized_r = round(net_pnl / pos.ledger.initial_margin, 4) if pos.ledger.initial_margin > 0 else 0.0

        if effective_avg > 0.0:
            track.tp_levels = self._build_track_tp_levels(effective_avg, track.direction)

        if pos.is_open:
            track.dca_trigger_price = (
                None if (pos.sl_active or not sim.config.ENABLE_X5_DCA) else round(sim.calc_dca_trigger(pos), 4)
            )
            track.liquidation_proxy_price = round(sim.calc_liquidation_proxy(pos), 4)
        else:
            track.dca_trigger_price = None
            track.liquidation_proxy_price = None

    def process_closed_candle(
        self,
        asset: str,
        timeframe: str,
        candle: Candle,
        latest_advice: Optional[TradeAdvice] = None,
        entry_marks_override: Optional[Mapping[str, float]] = None,
    ) -> Optional[SignalTrack]:
        """
        Evaluate existing track on closed candle using X5DCASimulator mechanics:
        - PENDING_ENTRY fills at open/limit with slot, duplicate-(asset,direction) & free_cash gating
        - Entry-bar suppression: zero DCA/SL/Liq/TP on entry fill bar
        - Open lifecycle via step_candle (DCA -80% margin, TP1 Breakeven SL, Liquidation proxy, NO time expiry)
        - Atomic persistence + rollback of both SignalTrack and free_cash on SQLite write error
        """
        self._last_write_failed = False
        self._stream_write_failed[(asset, timeframe)] = False
        self._last_lifecycle_events = []

        if not self._ensure_initialized():
            self._last_write_failed = True
            self._stream_write_failed[(asset, timeframe)] = True
            logger.error(f"[Tracker] Refusing process_closed_candle for [{asset} {timeframe}] while DB initialization is unhealthy.")
            return None

        enabled_tfs = self.config.get("TRACKER_ENABLED_TIMEFRAMES", ["1h", "4h"])
        if timeframe not in enabled_tfs:
            return None

        # Validate positive finite OHLC before touching checkpoints, marks, or free_cash
        try:
            ohlc_vals = (float(candle.open), float(candle.high), float(candle.low), float(candle.close))
            valid_ohlc = all(math.isfinite(v) and v > 0.0 for v in ohlc_vals)
        except Exception:
            valid_ohlc = False
        if not valid_ohlc:
            logger.warning(
                f"[Tracker] Invalid non-positive/non-finite candle OHLC for [{asset} {timeframe}] "
                f"ts={getattr(candle, 'ts', None)}: O={getattr(candle, 'open', None)} "
                f"H={getattr(candle, 'high', None)} L={getattr(candle, 'low', None)} C={getattr(candle, 'close', None)}. Skipping without advancing checkpoint."
            )
            self._last_write_failed = True
            self._stream_write_failed[(asset, timeframe)] = True
            return None

        # Snapshot open-bar state (marks, free_cash, open positions) BEFORE updating candle.close
        open_bar_snap = self._get_or_create_open_bar_snapshot(int(candle.ts))
        if int(candle.ts) >= self._latest_mark_ts.get(asset, -1):
            prev_mark = self._latest_mark_prices.get(asset)
            new_mark = float(candle.close)
            self._latest_mark_prices[asset] = new_mark
            self._latest_mark_ts[asset] = int(candle.ts)
            if prev_mark is None or abs(prev_mark - new_mark) > 1e-12:
                self._cached_metrics = None

        stream_key = f"{asset}_{timeframe}"
        track = self._active_tracks.get(stream_key)
        if not track:
            return None

        # Guard against re-evaluating an already processed candle (D1/D2 idempotency)
        last_eval = (
            track.last_evaluated_candle_ts
            if track.last_evaluated_candle_ts is not None
            else track.created_at_ts
        )
        if int(candle.ts) <= int(last_eval):
            return track

        # Snapshot pre-bar state so SQLite write failure rolls back BOTH track and free_cash
        prev_state = dict(track.__dict__)
        prev_tp_flags = list(track.tp_hit_flags)
        prev_tp_levels = [dict(x) for x in track.tp_levels]
        prev_free_cash = float(self.free_cash)

        def _commit_or_rollback(finish: bool = False, persist_free_cash: bool = False) -> Optional[SignalTrack]:
            prev_flag = self._pending_persist_free_cash
            self._pending_persist_free_cash = bool(persist_free_cash)
            try:
                if finish:
                    ok = self._finish_track(track)
                else:
                    ok = self._save_track(track)
            finally:
                self._pending_persist_free_cash = prev_flag
            if not ok:
                track.__dict__.update(prev_state)
                track.tp_hit_flags = prev_tp_flags
                track.tp_levels = prev_tp_levels
                self.free_cash = prev_free_cash
                self._last_write_failed = True
                self._stream_write_failed[(asset, timeframe)] = True
                return None
            return track

        track.last_evaluated_candle_ts = int(candle.ts)

        # ---------------------------------------------------------------------
        # 1. Track is in PENDING_ENTRY
        # ---------------------------------------------------------------------
        if track.status == TrackStatus.PENDING_ENTRY.value:
            track.pending_bars_elapsed += 1

            filled = False
            actual_entry = track.planned_entry

            if track.entry_type == "now":
                actual_entry = float(candle.open)
                filled = True
            elif track.entry_type == "wait_pullback":
                if track.direction == "BUY" and candle.low <= track.planned_entry:
                    filled = True
                    actual_entry = min(track.planned_entry, float(candle.open))
                elif track.direction == "SELL" and candle.high >= track.planned_entry:
                    filled = True
                    actual_entry = max(track.planned_entry, float(candle.open))

            def _commit_pending_expired() -> Optional[SignalTrack]:
                res = _commit_or_rollback(finish=True, persist_free_cash=False)
                if res is not None:
                    self._last_lifecycle_events = [{
                        "event_type": "ORDER_EXPIRED",
                        "asset": track.asset,
                        "timeframe": track.timeframe,
                        "direction": track.direction,
                        "candle_ts": int(candle.ts),
                        "price": round(float(track.planned_entry), 4),
                        "planned_entry": round(float(track.planned_entry), 4),
                    }]
                return res

            if filled:
                if not math.isfinite(float(actual_entry)) or float(actual_entry) <= 0.0:
                    track.__dict__.update(prev_state)
                    track.tp_hit_flags = prev_tp_flags
                    track.tp_levels = prev_tp_levels
                    self.free_cash = prev_free_cash
                    self._last_write_failed = True
                    self._stream_write_failed[(asset, timeframe)] = True
                    logger.warning(
                        f"[Tracker] Invalid fill price {actual_entry} for [{asset} {timeframe}] at ts={int(candle.ts)}; checkpoint preserved."
                    )
                    return None
                sim = X5DCASimulator(self._sim_cfg)
                sim.free_cash = float(self.free_cash)
                for other_tr in self._active_tracks.values():
                    if other_tr.track_id == track.track_id:
                        continue
                    if other_tr.status in (
                        TrackStatus.OPEN.value,
                        TrackStatus.PARTIAL_TP1.value,
                        TrackStatus.PARTIAL_TP2.value,
                    ):
                        sim.positions[other_tr.track_id] = self._track_to_x5_position(other_tr)

                if bool(self.config.get("X5DCA_COMPOUNDING_ENABLED", True)):
                    margin_pct = float(self._sim_cfg.INITIAL_MARGIN_PCT)
                    if margin_pct > 0.0:
                        eq_open = self._compute_open_bar_snapshot_equity(
                            open_bar_snap,
                            mark_prices_override=entry_marks_override,
                        )
                        raw_margin = eq_open * margin_pct
                        entry_margin = raw_margin if (math.isfinite(raw_margin) and raw_margin > 0.0) else 0.0
                    else:
                        entry_margin = 0.0
                else:
                    entry_margin = self._compute_entry_margin()
                if entry_margin <= 0.0:
                    track.actual_entry = None
                    track.status = TrackStatus.EXPIRED.value
                    track.closed_at_ts = int(candle.ts)
                    track.result_note = "Từ chối mở vị thế khi khớp Entry (REJECTED_INSUFFICIENT_FUNDS)."
                    self._last_lifecycle_events = []
                    return _commit_or_rollback(finish=True, persist_free_cash=False)

                pos = sim.open_position(
                    pos_id=track.track_id,
                    asset=track.asset,
                    timeframe=track.timeframe,
                    direction=X5Direction.BUY if track.direction == "BUY" else X5Direction.SELL,
                    planned_entry=float(track.planned_entry),
                    actual_entry=float(actual_entry),
                    entry_ts=int(candle.ts),
                    fixed_margin=entry_margin,
                )
                if pos is None:
                    reason_code = sim.audit_logs[-1] if sim.audit_logs else "REJECTED_SLOT_OR_FUNDS"
                    track.actual_entry = None
                    track.status = TrackStatus.EXPIRED.value
                    track.closed_at_ts = int(candle.ts)
                    track.result_note = f"Từ chối mở vị thế khi khớp Entry ({reason_code})."
                    self._last_lifecycle_events = []
                    return _commit_or_rollback(finish=True, persist_free_cash=False)

                self.free_cash = float(sim.free_cash)
                track.status = TrackStatus.OPEN.value
                track.actual_entry = round(float(actual_entry), 4)
                track.entry_filled_at_ts = int(candle.ts)
                track.open_bars_elapsed = 0
                track.expiry_at_ts = 0
                track.stop_loss = None
                self._apply_x5_position_to_track(track, pos, sim, int(candle.ts), [False, False, False])
                track.result_note = (
                    f"Đã khớp Entry X5 tại {track.actual_entry:.4f} "
                    f"(margin={pos.ledger.initial_margin:.2f} USDT, fee={pos.ledger.fees_paid_by_account:.4f})."
                )
                # Entry-bar suppression: never evaluate DCA/SL/Liq/TP on the same bar as entry fill
                res = _commit_or_rollback(finish=False, persist_free_cash=True)
                if res is not None:
                    open_bar_snap["filled_entries"][str(track.track_id)] = {
                        "asset": str(asset).upper(),
                        "actual_entry": float(actual_entry),
                        "entry_fee": float(pos.ledger.fees_paid_by_account),
                    }
                    open_bar_snap["entry_fees_paid"] = float(open_bar_snap["entry_fees_paid"]) + float(pos.ledger.fees_paid_by_account)
                    open_bar_snap["last_known_free_cash"] = float(self.free_cash)
                    logger.info(f"[Tracker] Track {track.track_id[:8]} filled Entry @ {track.actual_entry}")
                return res

            # Unfilled PENDING_ENTRY: close-bar advice invalidation, then 5-bar pending expiry
            if latest_advice and track.entry_type != "now":
                val = getattr(latest_advice, "validity", {})
                val_status = val.get("status") if isinstance(val, dict) else str(val)
                if val_status == AdviceValidityStatus.INVALIDATED.value:
                    track.status = TrackStatus.INVALIDATED.value
                    track.closed_at_ts = int(candle.ts)
                    track.result_note = "Khuyến nghị bị vô hiệu hóa trước khi giá khớp Entry."
                    return _commit_pending_expired()

            pending_limit = self.config.get("TRACK_PENDING_EXPIRY_CANDLES", {}).get(timeframe, 5)
            if track.pending_bars_elapsed >= pending_limit:
                track.status = TrackStatus.EXPIRED.value
                track.closed_at_ts = int(candle.ts)
                track.result_note = "Lệnh chờ hết hạn theo dõi do không khớp Entry trong số nến quy định."
                return _commit_pending_expired()

            return _commit_or_rollback(finish=False, persist_free_cash=False)

        # ---------------------------------------------------------------------
        # 2. Track is OPEN, PARTIAL_TP1, or PARTIAL_TP2 (NO 72/18-bar time expiry)
        # ---------------------------------------------------------------------
        if track.status in (TrackStatus.OPEN.value, TrackStatus.PARTIAL_TP1.value, TrackStatus.PARTIAL_TP2.value):
            if track.entry_filled_at_ts is not None and int(candle.ts) == int(track.entry_filled_at_ts):
                return _commit_or_rollback(finish=False, persist_free_cash=False)

            track.open_bars_elapsed += 1

            pos = self._track_to_x5_position(track)
            pre_tp_flags = list(pos.tp_hit_flags)
            pre_dca_count = int(pos.dca_count)
            pre_sl_active = bool(pos.sl_active)
            pre_margin_balance = float(pos.ledger.margin_balance)
            pre_total_dca_margin = float(pos.ledger.total_dca_margin_added)

            sim = X5DCASimulator(self._sim_cfg)
            sim.free_cash = float(self.free_cash)
            sim.positions = {pos.pos_id: pos}
            x5_bar = X5Candle(
                ts=int(candle.ts),
                open=float(candle.open),
                high=float(candle.high),
                low=float(candle.low),
                close=float(candle.close),
                asset=track.asset,
                timeframe=track.timeframe,
            )
            sim.step_candle(x5_bar)

            self.free_cash = float(sim.free_cash)
            self._apply_x5_position_to_track(track, pos, sim, int(candle.ts), pre_tp_flags)

            dca_reject_logs = [
                lg for lg in sim.audit_logs if lg.startswith("DCA_REJECTED_INSUFFICIENT_FUNDS")
            ]
            for lg in dca_reject_logs:
                logger.warning(
                    f"[Tracker] Track {track.track_id[:8]} [{track.asset} {track.timeframe}] "
                    f"ts={int(candle.ts)}: {lg} (free_cash={self.free_cash:.4f})"
                )

            def _extract_audit_float(prefix: str, pattern: str, fallback_val: float) -> float:
                for lg in sim.audit_logs:
                    if lg.startswith(prefix):
                        m = re.search(pattern, lg)
                        if m:
                            try:
                                val = float(m.group(1))
                                if math.isfinite(val) and val > 0.0:
                                    return val
                            except ValueError:
                                pass
                return float(fallback_val)

            pending_events: list[dict] = []
            if pos.dca_count > pre_dca_count:
                dca_fill_px = _extract_audit_float(
                    "DCA_FILLED:", r"at\s+([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)", float(candle.close)
                )
                dca_avg_at_fill = _extract_audit_float(
                    "DCA_FILLED:", r"NewAvg=([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)", float(track.avg_entry or pos.avg_entry)
                )
                dca_margin_added = max(0.0, float(pos.ledger.total_dca_margin_added) - pre_total_dca_margin)
                dca_margin_balance = pre_margin_balance + dca_margin_added
                pending_events.append({
                    "event_type": "DCA_FILLED",
                    "asset": track.asset,
                    "timeframe": track.timeframe,
                    "direction": track.direction,
                    "candle_ts": int(candle.ts),
                    "price": round(dca_fill_px, 4),
                    "dca_fill_price": round(dca_fill_px, 4),
                    "dca_count": int(pos.dca_count),
                    "dca_pct": round(float(self._sim_cfg.DCA_NOTIONAL_PCT) * 100.0, 2),
                    "avg_entry": round(dca_avg_at_fill, 4),
                    "margin_balance": round(dca_margin_balance, 4),
                    "dca_trigger_price": track.dca_trigger_price,
                    "tp_levels": [dict(x) for x in (track.tp_levels or [])],
                })
            if pos.sl_active and not pre_sl_active:
                remaining_tps = [
                    dict(lvl)
                    for idx, lvl in enumerate(track.tp_levels or [])
                    if idx < len(track.tp_hit_flags) and not track.tp_hit_flags[idx]
                ]
                pending_events.append({
                    "event_type": "BREAKEVEN_SL_ACTIVATED",
                    "asset": track.asset,
                    "timeframe": track.timeframe,
                    "direction": track.direction,
                    "candle_ts": int(candle.ts),
                    "price": round(float(track.sl_price or track.avg_entry or candle.close), 4),
                    "sl_price": round(float(track.sl_price or track.avg_entry or 0.0), 4),
                    "avg_entry": round(float(track.avg_entry or pos.avg_entry), 4),
                    "dca_locked": True,
                    "tp_levels": remaining_tps,
                })
            if not pos.is_open and pos.status == X5PositionStatus.LIQUIDATED:
                liq_px = _extract_audit_float(
                    "LIQUIDATED:", r"at\s+([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)", float(candle.close)
                )
                pending_events.append({
                    "event_type": "LIQUIDATED",
                    "asset": track.asset,
                    "timeframe": track.timeframe,
                    "direction": track.direction,
                    "candle_ts": int(candle.ts),
                    "price": round(liq_px, 4),
                    "liquidation_price": round(liq_px, 4),
                    "forfeited_margin": round(float(track.forfeited_margin), 4),
                    "margin_refund": round(float(track.margin_refund), 4),
                    "insurance_deficit": round(float(track.insurance_deficit), 4),
                    "net_pnl_usdt": round(float(track.net_pnl_usdt), 4),
                })

            def _commit_with_events(finish: bool) -> Optional[SignalTrack]:
                res = _commit_or_rollback(finish=finish, persist_free_cash=True)
                if res is not None:
                    open_bar_snap["last_known_free_cash"] = float(self.free_cash)
                    self._last_lifecycle_events = pending_events
                return res

            if not pos.is_open:
                track.closed_at_ts = int(candle.ts)
                if pos.status == X5PositionStatus.CLOSED_TP:
                    track.status = TrackStatus.CLOSED_TP3.value
                    track.result_note = (
                        f"Đạt toàn bộ mục tiêu TP3, đóng 100% vị thế "
                        f"(Net={track.net_pnl_usdt:+.4f} USDT, ROI={track.roi_margin_pct:+.2f}%)."
                    )
                elif pos.status == X5PositionStatus.CLOSED_SL:
                    track.status = TrackStatus.CLOSED_SL.value
                    track.sl_hit_at_ts = int(candle.ts)
                    track.result_note = (
                        f"Đóng Breakeven SL tại {track.sl_price:.4f} sau TP1 "
                        f"(Net={track.net_pnl_usdt:+.4f} USDT, ROI={track.roi_margin_pct:+.2f}%)."
                    )
                elif pos.status == X5PositionStatus.LIQUIDATED:
                    track.status = TrackStatus.LIQUIDATED.value
                    track.sl_hit_at_ts = int(candle.ts)
                    track.result_note = (
                        f"Thanh lý vị thế (Liquidated; refund={track.margin_refund:.4f}, "
                        f"deficit={track.insurance_deficit:.4f}, Net={track.net_pnl_usdt:+.4f} USDT)."
                    )
                if dca_reject_logs:
                    track.result_note = f"{track.result_note} | DCA bị từ chối ({dca_reject_logs[-1]})"
                return _commit_with_events(finish=True)

            if pos.tp_hit_flags[1]:
                track.status = TrackStatus.PARTIAL_TP2.value
            elif pos.tp_hit_flags[0]:
                track.status = TrackStatus.PARTIAL_TP1.value
            else:
                track.status = TrackStatus.OPEN.value

            notes: list[str] = []
            if pos.dca_count > pre_dca_count:
                notes.append(f"DCA #{pos.dca_count} (avg={pos.avg_entry:.4f})")
            if dca_reject_logs:
                notes.append(f"DCA bị từ chối do thiếu vốn ({dca_reject_logs[-1]}, free_cash={self.free_cash:.4f})")
            if pos.sl_active and not pre_sl_active:
                notes.append(f"TP1 kích hoạt Breakeven SL @ {pos.sl_price:.4f}")
            elif pos.tp_hit_flags[1] and not pre_tp_flags[1]:
                notes.append("Đạt TP2")
            if notes:
                track.result_note = " | ".join(notes)

            return _commit_with_events(finish=False)

        return track

    def _close_remaining_at_price(
        self,
        track: SignalTrack,
        price: float,
        leverage: int,
        closed_ts: int,
        note: str,
    ) -> None:
        """Close whatever remains of an open X5-DCA track at mark-to-market price (e.g. end-of-fixture)."""
        if track.qty > 0.0 and track.actual_entry:
            pos = self._track_to_x5_position(track)
            if pos.is_open:
                sim = X5DCASimulator(self._sim_cfg)
                sim.free_cash = float(self.free_cash)
                sim.positions = {pos.pos_id: pos}
                # Close without extra slippage at exact mark price using taker fee
                close_px = float(price)
                pnl = (
                    pos.qty * (close_px - pos.avg_entry)
                    if pos.direction == X5Direction.BUY
                    else pos.qty * (pos.avg_entry - close_px)
                )
                fee = pos.qty * close_px * sim.config.TAKER_FEE
                released_margin = pos.ledger.margin_balance
                pos.ledger.margin_balance = 0.0
                self.free_cash += (released_margin + pnl - fee)
                pos.ledger.gross_realized_pnl += pnl
                pos.ledger.fees_paid_by_account += fee
                pos.qty = 0.0
                pos.current_notional = 0.0
                pos.status = X5PositionStatus.CLOSED_SL
                self._apply_x5_position_to_track(track, pos, sim, int(closed_ts), list(track.tp_hit_flags))

        track.closed_at_ts = int(closed_ts)
        track.result_note = note

    def _finish_track(self, track: SignalTrack) -> bool:
        """Move track from active state to terminal state ONLY after SQLite commit succeeds."""
        stream_key = f"{track.asset}_{track.timeframe}"
        track.realized_r = round(track.realized_r, 4)
        track.realized_margin_pnl_pct = round(track.realized_margin_pnl_pct, 2)
        if not self._save_track(track):
            logger.error(f"[Tracker] Failed to persist terminal track {track.track_id[:8]}; keeping active for retry.")
            return False
        self._active_tracks.pop(stream_key, None)
        self._cached_metrics = None
        self._trim_database_if_needed()
        logger.info(
            f"[Tracker] Finished track {track.track_id[:8]} [{track.asset} {track.timeframe}] "
            f"Status={track.status} Net={track.net_pnl_usdt:+.4f} USDT"
        )
        return True

    def get_metrics(
        self,
        asset: str = "ALL",
        timeframe: str = "ALL",
        confidence: str = "ALL",
        include_suspect: bool = False,
        mark_prices: Optional[dict[str, float]] = None,
        mark_price_timestamps: Optional[dict[str, int]] = None,
    ) -> dict:
        """
        Compute X5-DCA + TP1 Breakeven SL portfolio & outcome metrics from SQLite.
        Defaults to data_quality='clean' only. Separates pending_expired_count from closed_count.
        Reads rows, free_cash, and portfolio open positions within a single SQLite read transaction.
        """
        now = time.time()
        effective_marks: dict[str, float] = {
            k: float(v) for k, v in self._latest_mark_prices.items() if math.isfinite(float(v)) and float(v) > 0.0
        }
        if mark_prices:
            for mk_k, mk_v in mark_prices.items():
                if mk_v is not None and math.isfinite(float(mk_v)) and float(mk_v) > 0.0:
                    asset_u = str(mk_k).strip().upper()
                    if mark_price_timestamps is not None:
                        buf_ts = int(mark_price_timestamps.get(asset_u, -1))
                        tr_ts = int(self._latest_mark_ts.get(asset_u, -1))
                        if buf_ts < tr_ts:
                            continue
                    effective_marks[asset_u] = float(mk_v)
        marks_key = tuple(sorted((k, round(v, 8)) for k, v in effective_marks.items()))

        is_default = (
            asset == "ALL"
            and timeframe == "ALL"
            and confidence == "ALL"
            and not include_suspect
            and mark_prices is None
        )
        if (
            is_default
            and self._cached_metrics
            and self._cached_metrics_key == marks_key
            and (now - self._cached_metrics_ts) < 900
        ):
            return self._cached_metrics

        try:
            with self._get_connection(isolation_level=None) as conn:
                cursor = conn.cursor()
                cursor.execute("BEGIN;")
                try:
                    query = "SELECT * FROM signal_tracks WHERE 1=1"
                    params: list = []
                    if not include_suspect:
                        query += " AND (data_quality IS NULL OR data_quality = 'clean')"
                    if asset and str(asset).strip().upper() != "ALL":
                        query += " AND asset = ?"
                        params.append(str(asset).strip().upper())
                    if timeframe and str(timeframe).strip().upper() != "ALL":
                        query += " AND timeframe = ?"
                        params.append(str(timeframe).strip().lower())
                    if confidence and str(confidence).strip().upper() != "ALL":
                        query += " AND confidence = ?"
                        params.append(str(confidence).strip())

                    query += " ORDER BY created_at_ts ASC"
                    cursor.execute(query, params)
                    rows = cursor.fetchall()

                    open_statuses = (
                        TrackStatus.OPEN.value,
                        TrackStatus.PARTIAL_TP1.value,
                        TrackStatus.PARTIAL_TP2.value,
                    )
                    active_statuses = (TrackStatus.PENDING_ENTRY.value,) + open_statuses
                    closed_terminal_statuses = (
                        TrackStatus.CLOSED_TP3.value,
                        "closed_tp",
                        TrackStatus.CLOSED_SL.value,
                        TrackStatus.LIQUIDATED.value,
                    )

                    cash_row = cursor.execute(
                        "SELECT value FROM tracker_meta WHERE key = 'x5dca_free_cash'"
                    ).fetchone()
                    db_free_cash = float(cash_row["value"]) if cash_row is not None else float(self.free_cash)

                    # Invariant 2: Account wallet fields (locked_margin, unrealized_pnl, total_equity)
                    # MUST come from ALL open positions in the same SQLite snapshot regardless of trade filters.
                    wallet_open_rows = cursor.execute(
                        f"""
                        SELECT asset, direction, actual_entry, avg_entry, qty, margin_balance, payload_json
                        FROM signal_tracks
                        WHERE status IN ({','.join(['?']*len(open_statuses))})
                        """,
                        open_statuses,
                    ).fetchall()
                finally:
                    try:
                        if conn.in_transaction:
                            cursor.execute("COMMIT;")
                    except Exception:
                        pass
                portfolio_locked_margin = 0.0
                portfolio_unrealized_pnl = 0.0
                for wr in wallet_open_rows:
                    w_keys = wr.keys()
                    w_payload = {}
                    try:
                        w_payload = json.loads(wr["payload_json"]) if wr["payload_json"] else {}
                    except Exception:
                        pass
                    m_bal = float(wr["margin_balance"] if ("margin_balance" in w_keys and wr["margin_balance"] is not None) else w_payload.get("margin_balance", 0.0) or 0.0)
                    q_val = float(wr["qty"] if ("qty" in w_keys and wr["qty"] is not None) else w_payload.get("qty", 0.0) or 0.0)
                    avg_e = float(wr["avg_entry"] if ("avg_entry" in w_keys and wr["avg_entry"] is not None) else w_payload.get("avg_entry", wr["actual_entry"] or 0.0) or 0.0)
                    portfolio_locked_margin += m_bal
                    if q_val > 0.0 and avg_e > 0.0:
                        mp = effective_marks.get(str(wr["asset"]).upper(), avg_e)
                        if wr["direction"] == "BUY":
                            portfolio_unrealized_pnl += q_val * (float(mp) - avg_e)
                        else:
                            portfolio_unrealized_pnl += q_val * (avg_e - float(mp))

                total_tracks = len(rows)

                active_count = 0
                pending_count = 0
                open_count = 0
                non_ambiguous_closed_count = 0
                closed_count = 0
                win_count = 0
                loss_count = 0
                breakeven_count = 0
                expired_count = 0
                pending_expired_count = 0
                filled_expired_count = 0
                invalidated_count = 0
                ambiguous_count = 0
                liquidated_count = 0

                sum_win_r = 0.0
                sum_loss_r = 0.0
                total_realized_r = 0.0
                total_net_pnl_usdt = 0.0
                total_fees_paid = 0.0
                sum_roi_margin_pct = 0.0

                dca_triggered_trades = 0
                total_dca_count = 0
                tp1_breakeven_sl_count = 0

                cons_amb_r = 0.0
                cons_amb_wins = 0
                cons_amb_losses = 0
                opt_amb_r = 0.0
                opt_amb_wins = 0
                opt_amb_losses = 0
                bounds_ambiguous_count = 0
                ambiguous_missing_bounds_count = 0

                filled_tracks = 0
                tp1_hit_count = 0
                tp2_hit_count = 0
                tp3_hit_count = 0

                equity_curve: list[dict] = []
                cumulative_r = 0.0
                peak_r = 0.0
                max_drawdown = 0.0

                for r in rows:
                    r_keys = r.keys()
                    st = r["status"]
                    rr = float(r["realized_r"] or 0.0)
                    actual_entry = r["actual_entry"]

                    payload = {}
                    try:
                        payload = json.loads(r["payload_json"])
                        if payload.get("tp1_hit_at_ts"):
                            tp1_hit_count += 1
                        if payload.get("tp2_hit_at_ts"):
                            tp2_hit_count += 1
                        if payload.get("tp3_hit_at_ts"):
                            tp3_hit_count += 1
                    except Exception:
                        pass

                    def _r_or_p(name: str, default=0.0):
                        if name in r_keys and r[name] is not None:
                            return r[name]
                        return payload.get(name, default)

                    row_dca_cnt = int(_r_or_p("dca_count", 0) or 0)
                    row_fees = float(_r_or_p("fees_paid", 0.0) or 0.0)
                    row_net_pnl = float(_r_or_p("net_pnl_usdt", 0.0) or 0.0)
                    row_roi = float(_r_or_p("roi_margin_pct", r["realized_margin_pnl_pct"] or 0.0) or 0.0)
                    row_sl_active = bool(_r_or_p("sl_active", 0))

                    if st in active_statuses:
                        active_count += 1
                        if st == TrackStatus.PENDING_ENTRY.value:
                            pending_count += 1
                        else:
                            open_count += 1

                    if actual_entry is not None:
                        filled_tracks += 1
                        total_fees_paid += row_fees
                        total_net_pnl_usdt += row_net_pnl
                        total_dca_count += row_dca_cnt
                        if row_dca_cnt > 0:
                            dca_triggered_trades += 1

                    # Separate pending_expired, filled_expired (fixture closes), and ambiguous from terminal closed_count (R5)
                    if st == TrackStatus.EXPIRED.value and actual_entry is None:
                        pending_expired_count += 1
                        expired_count += 1
                    elif st == TrackStatus.EXPIRED.value and actual_entry is not None:
                        filled_expired_count += 1
                        expired_count += 1
                    elif st == TrackStatus.INVALIDATED.value:
                        invalidated_count += 1
                    elif actual_entry is not None and st in closed_terminal_statuses:
                        if st == TrackStatus.LIQUIDATED.value:
                            liquidated_count += 1
                        if st == TrackStatus.CLOSED_SL.value and (row_sl_active or payload.get("tp1_hit_at_ts")):
                            tp1_breakeven_sl_count += 1

                        non_ambiguous_closed_count += 1
                        closed_count += 1
                        total_realized_r += rr
                        sum_roi_margin_pct += row_roi

                        win_metric = row_net_pnl if abs(row_net_pnl) > 1e-12 else rr
                        if win_metric > 0:
                            win_count += 1
                            sum_win_r += max(rr, 0.0)
                        elif win_metric < 0:
                            loss_count += 1
                            sum_loss_r += abs(min(rr, 0.0))
                        else:
                            breakeven_count += 1

                        cumulative_r += rr
                        if cumulative_r > peak_r:
                            peak_r = cumulative_r
                        dd = cumulative_r - peak_r
                        if dd < max_drawdown:
                            max_drawdown = dd

                        equity_curve.append({
                            "track_id": r["track_id"][:8],
                            "closed_at_ts": r["closed_at_ts"] or r["created_at_ts"],
                            "realized_r": round(rr, 2),
                            "cumulative_r": round(cumulative_r, 2),
                            "net_pnl_usdt": round(row_net_pnl, 4),
                        })

                    elif actual_entry is not None and st == TrackStatus.AMBIGUOUS.value:
                        ambiguous_count += 1
                        raw_c = r["conservative_r"] if "conservative_r" in r_keys and r["conservative_r"] is not None else payload.get("conservative_r")
                        raw_o = r["optimistic_r"] if "optimistic_r" in r_keys and r["optimistic_r"] is not None else payload.get("optimistic_r")
                        if raw_c is not None and raw_o is not None:
                            bounds_ambiguous_count += 1
                            c_r = float(raw_c)
                            o_r = float(raw_o)
                            cons_amb_r += c_r
                            if c_r > 0:
                                cons_amb_wins += 1
                            elif c_r < 0:
                                cons_amb_losses += 1
                            opt_amb_r += o_r
                            if o_r > 0:
                                opt_amb_wins += 1
                            elif o_r < 0:
                                opt_amb_losses += 1
                        else:
                            ambiguous_missing_bounds_count += 1

                entry_fill_rate = round((filled_tracks / total_tracks * 100.0), 1) if total_tracks > 0 else 0.0
                tp1_rate = round((tp1_hit_count / filled_tracks * 100.0), 1) if filled_tracks > 0 else 0.0
                tp2_rate = round((tp2_hit_count / filled_tracks * 100.0), 1) if filled_tracks > 0 else 0.0
                tp3_rate = round((tp3_hit_count / filled_tracks * 100.0), 1) if filled_tracks > 0 else 0.0

                win_rate = round((win_count / non_ambiguous_closed_count * 100.0), 1) if non_ambiguous_closed_count > 0 else 0.0
                profit_factor = round(sum_win_r / sum_loss_r, 2) if sum_loss_r > 0 else None
                expectancy_r = round(total_realized_r / non_ambiguous_closed_count, 2) if non_ambiguous_closed_count > 0 else 0.0
                avg_roi_margin_pct = round(sum_roi_margin_pct / non_ambiguous_closed_count, 2) if non_ambiguous_closed_count > 0 else 0.0
                total_equity = db_free_cash + portfolio_locked_margin + portfolio_unrealized_pnl

                bounds_sample_count = non_ambiguous_closed_count + bounds_ambiguous_count
                conservative_win_rate = round(((win_count + cons_amb_wins) / bounds_sample_count * 100.0), 1) if bounds_sample_count > 0 else 0.0
                conservative_expectancy_r = round((total_realized_r + cons_amb_r) / bounds_sample_count, 2) if bounds_sample_count > 0 else 0.0
                optimistic_win_rate = round(((win_count + opt_amb_wins) / bounds_sample_count * 100.0), 1) if bounds_sample_count > 0 else 0.0
                optimistic_expectancy_r = round((total_realized_r + opt_amb_r) / bounds_sample_count, 2) if bounds_sample_count > 0 else 0.0
                ambig_denom = closed_count + ambiguous_count
                ambiguous_rate_pct = round((ambiguous_count / ambig_denom * 100.0), 1) if ambig_denom > 0 else 0.0

                warning = None
                if closed_count < 30:
                    warning = "Chưa đủ mẫu thống kê — cần tối thiểu 30 lệnh đã đóng hợp lệ."

                metrics = {
                    "total_tracks": total_tracks,
                    "active_tracks": active_count,
                    "pending_count": pending_count,
                    "open_count": open_count,
                    "closed_count": closed_count,
                    "raw_sample_count": non_ambiguous_closed_count,
                    "bounds_sample_count": bounds_sample_count,
                    "ambiguous_missing_bounds_count": ambiguous_missing_bounds_count,
                    "win_count": win_count,
                    "loss_count": loss_count,
                    "breakeven_count": breakeven_count,
                    "expired_count": expired_count,
                    "pending_expired_count": pending_expired_count,
                    "filled_expired_count": filled_expired_count,
                    "invalidated_count": invalidated_count,
                    "ambiguous_count": ambiguous_count,
                    "ambiguous_rate_pct": ambiguous_rate_pct,
                    "liquidated_count": liquidated_count,
                    "entry_fill_rate_pct": entry_fill_rate,
                    "tp1_hit_rate_pct": tp1_rate,
                    "tp2_hit_rate_pct": tp2_rate,
                    "tp3_hit_rate_pct": tp3_rate,
                    "win_rate": win_rate,
                    "win_rate_pct": win_rate,
                    "raw_win_rate": win_rate,
                    "raw_expectancy_r": expectancy_r,
                    "conservative_win_rate": conservative_win_rate,
                    "conservative_expectancy_r": conservative_expectancy_r,
                    "optimistic_win_rate": optimistic_win_rate,
                    "optimistic_expectancy_r": optimistic_expectancy_r,
                    "profit_factor": profit_factor,
                    "expectancy_r": expectancy_r,
                    "average_r": expectancy_r,
                    "total_r": round(total_realized_r, 2),
                    "max_drawdown_r": round(max_drawdown, 2),
                    "equity_curve_r": equity_curve[-500:],
                    "free_cash": round(db_free_cash, 4),
                    "locked_margin": round(portfolio_locked_margin, 4),
                    "unrealized_pnl": round(portfolio_unrealized_pnl, 4),
                    "total_equity": round(total_equity, 4),
                    "net_pnl_usdt": round(total_net_pnl_usdt, 4),
                    "total_fees_paid": round(total_fees_paid, 4),
                    "avg_roi_margin_pct": avg_roi_margin_pct,
                    "dca_triggered_trades": dca_triggered_trades,
                    "total_dca_count": total_dca_count,
                    "tp1_breakeven_sl_count": tp1_breakeven_sl_count,
                    "sample_size_warning": warning,
                }

                if is_default:
                    self._cached_metrics = metrics
                    self._cached_metrics_key = marks_key
                    self._cached_metrics_ts = now

                return metrics
        except Exception as exc:
            logger.error(f"[Tracker] Error calculating metrics: {exc}")
            return {
                "total_tracks": 0, "active_tracks": 0, "closed_count": 0,
                "win_count": 0, "loss_count": 0, "pending_expired_count": 0, "filled_expired_count": 0,
                "ambiguous_count": 0, "ambiguous_rate_pct": 0.0,
                "liquidated_count": 0,
                "entry_fill_rate_pct": 0.0,
                "win_rate": 0.0, "win_rate_pct": 0.0, "raw_win_rate": 0.0, "raw_expectancy_r": 0.0,
                "conservative_win_rate": 0.0, "conservative_expectancy_r": 0.0,
                "optimistic_win_rate": 0.0, "optimistic_expectancy_r": 0.0,
                "profit_factor": None, "expectancy_r": 0.0,
                "total_r": 0.0, "max_drawdown_r": 0.0, "equity_curve_r": [],
                "free_cash": round(float(self.free_cash), 4), "locked_margin": 0.0, "unrealized_pnl": 0.0,
                "total_equity": round(float(self.free_cash), 4),
                "net_pnl_usdt": 0.0, "total_fees_paid": 0.0, "avg_roi_margin_pct": 0.0,
                "dca_triggered_trades": 0, "total_dca_count": 0, "tp1_breakeven_sl_count": 0,
                "sample_size_warning": "Lỗi truy vấn cơ sở dữ liệu.",
            }

    def get_performance_summary(
        self,
        asset: str = "ALL",
        timeframe: str = "ALL",
        confidence: str = "ALL",
        include_suspect: bool = False,
        mark_prices: Optional[dict[str, float]] = None,
        mark_price_timestamps: Optional[dict[str, int]] = None,
    ) -> dict:
        """Standardized performance summary alias for get_metrics()."""
        return self.get_metrics(
            asset=asset,
            timeframe=timeframe,
            confidence=confidence,
            include_suspect=include_suspect,
            mark_prices=mark_prices,
            mark_price_timestamps=mark_price_timestamps,
        )

    def get_recent_tracks(
        self,
        asset: str = "ALL",
        timeframe: str = "ALL",
        confidence: str = "ALL",
        limit: int = 20,
    ) -> list[dict]:
        """Fetch latest tracks from database ordered by creation date descending."""
        limit = min(max(int(limit), 5), 100)
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                query = "SELECT payload_json FROM signal_tracks WHERE 1=1"
                params: list = []
                if asset and str(asset).strip().upper() != "ALL":
                    query += " AND asset = ?"
                    params.append(str(asset).strip().upper())
                if timeframe and str(timeframe).strip().upper() != "ALL":
                    query += " AND timeframe = ?"
                    params.append(str(timeframe).strip().lower())
                if confidence and str(confidence).strip().upper() != "ALL":
                    query += " AND confidence = ?"
                    params.append(str(confidence).strip())

                query += " ORDER BY created_at_ts DESC LIMIT ?"
                params.append(limit)

                cursor.execute(query, params)
                rows = cursor.fetchall()
                results = []
                for r in rows:
                    try:
                        results.append(json.loads(r["payload_json"]))
                    except Exception:
                        pass
                return results
        except Exception as exc:
            logger.error(f"[Tracker] Error retrieving recent tracks: {exc}")
            return []

    def get_summary(
        self,
        mark_prices: Optional[dict[str, float]] = None,
        mark_price_timestamps: Optional[dict[str, int]] = None,
    ) -> dict:
        """Lightweight summary to embed inside /api/snapshot without extra query overhead."""
        m = self.get_metrics(
            "ALL", "ALL", "ALL",
            mark_prices=mark_prices,
            mark_price_timestamps=mark_price_timestamps,
        )
        return {
            "active_tracks": m.get("active_tracks", 0),
            "closed_count": m.get("closed_count", 0),
            "profit_factor": m.get("profit_factor"),
            "expectancy_r": m.get("expectancy_r", 0.0),
            "win_rate_pct": m.get("win_rate_pct", 0.0),
            "win_rate": m.get("win_rate", 0.0),
            "free_cash": m.get("free_cash", 0.0),
            "locked_margin": m.get("locked_margin", 0.0),
            "unrealized_pnl": m.get("unrealized_pnl", 0.0),
            "total_equity": m.get("total_equity", 0.0),
            "net_pnl_usdt": m.get("net_pnl_usdt", 0.0),
            "avg_roi_margin_pct": m.get("avg_roi_margin_pct", 0.0),
            "liquidated_count": m.get("liquidated_count", 0),
            "pending_expired_count": m.get("pending_expired_count", 0),
            "total_dca_count": m.get("total_dca_count", 0),
            "tp1_breakeven_sl_count": m.get("tp1_breakeven_sl_count", 0),
            "sample_size_warning": m.get("sample_size_warning"),
        }


# =============================================================================
# SECTION 5: TELEGRAM DISPATCHER (with graceful offline / web fallback)
# =============================================================================

class TelegramDispatcher:
    """
    Async Telegram message sender.
    Reuses one aiohttp session (persistent keep-alive connection).
    Retries up to 3 times with exponential backoff on failure.
    If no valid token is provided, gracefully switches to Web & Console mode.
    """

    _API_URL = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(self, token: str, chat_id: str) -> None:
        token_str = (token or "").strip()
        chat_id_str = (chat_id or "").strip()
        self._token   = token_str
        self._chat_id = chat_id_str
        self._session: Optional[aiohttp.ClientSession] = None
        self._is_enabled = bool(
            token_str
            and not token_str.startswith("YOUR_")
            and not token_str.startswith("your_")
            and chat_id_str
            and not chat_id_str.startswith("YOUR_")
            and not chat_id_str.startswith("your_")
        )
        if self._is_enabled:
            logger.info("Telegram notification is ENABLED.")
        else:
            logger.info("Telegram bot not configured -> Running in Web UI & Console mode.")

    @property
    def is_enabled(self) -> bool:
        return self._is_enabled

    async def _session_get(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=10),
                timeout=aiohttp.ClientTimeout(total=10),
            )
        return self._session

    async def send(self, text: str, retries: int = 3) -> bool:
        """Send a Markdown message. Returns True on success."""
        if not self._is_enabled:
            return True
        url     = self._API_URL.format(token=self._token)
        payload = {"chat_id": self._chat_id, "text": text, "parse_mode": "Markdown"}
        for attempt in range(retries):
            try:
                session = await self._session_get()
                async with session.post(url, json=payload) as resp:
                    if resp.status == 200:
                        return True
                    body_preview = redact((await resp.text())[:200])
                    logger.warning(f"Telegram HTTP {resp.status}: {body_preview}")
            except Exception as exc:
                logger.warning(f"Telegram attempt {attempt + 1} failed: {redact(exc)}")
            await asyncio.sleep(2 ** attempt)   # backoff: 1s, 2s, 4s
        return False

    async def dispatch_signal(self, sig: Signal) -> None:
        if not self._is_enabled:
            logger.info(f">> [SIGNAL DETECTED] [{sig.asset} {sig.timeframe}] {sig.signal_type} @ {sig.price:.4f}")
            return
        ok = await self.send(sig.message)
        logger.info(f"[SIGNAL {'SENT' if ok else 'FAIL'}] {sig.asset} {sig.timeframe} {sig.signal_type}")

    def update_config(self, token: str, chat_id: str) -> None:
        token_str = (token or "").strip()
        chat_id_str = (chat_id or "").strip()
        self._token   = token_str
        self._chat_id = chat_id_str
        self._is_enabled = bool(
            token_str
            and not token_str.startswith("YOUR_")
            and not token_str.startswith("your_")
            and chat_id_str
            and not chat_id_str.startswith("YOUR_")
            and not chat_id_str.startswith("your_")
        )
        if self._is_enabled:
            logger.info("Telegram notification ENABLED dynamically via UI!")
        else:
            logger.info("Telegram bot disabled or incomplete token.")

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


_ALLOWED_DISCORD_WEBHOOK_HOSTS: frozenset[str] = frozenset({
    "discord.com",
    "discordapp.com",
    "ptb.discord.com",
    "canary.discord.com",
    "ptb.discordapp.com",
    "canary.discordapp.com",
})
_RE_DISCORD_WEBHOOK_PATH = re.compile(r"^/api/webhooks/\d+/[A-Za-z0-9_-]{10,}$")


def _is_valid_discord_webhook_url(url: str, allow_loopback_for_test: bool = False) -> bool:
    """
    Validate Discord Webhook URL strictly to prevent SSRF:
    - HTTPS only (unless allow_loopback_for_test=True for local TestServer)
    - Allowed Discord hostnames only, no explicit port, no userinfo/query/fragment
    - Path must match /api/webhooks/<numeric_id>/<token>
    """
    clean = (url or "").strip()
    if not clean or clean.startswith(("YOUR_", "your_")):
        return False
    try:
        parsed = urllib.parse.urlparse(clean)
        port = parsed.port
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    except Exception:
        return False
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    if allow_loopback_for_test and host in ("127.0.0.1", "localhost"):
        if parsed.scheme not in ("http", "https"):
            return False
    else:
        if parsed.scheme != "https" or host not in _ALLOWED_DISCORD_WEBHOOK_HOSTS or port is not None or ":" in parsed.netloc:
            return False
    return bool(_RE_DISCORD_WEBHOOK_PATH.match(parsed.path or ""))


X5DCA_LIFECYCLE_EVENT_TYPES = frozenset({"DCA_FILLED", "BREAKEVEN_SL_ACTIVATED", "ORDER_EXPIRED", "LIQUIDATED"})
X5DCA_ALERT_SIGNAL_TYPES = X5DCA_LIFECYCLE_EVENT_TYPES | frozenset({"ADVICE_BUY", "ADVICE_SELL"})


def _redact_discord_embed(embed: dict) -> dict:
    """Recursively redact sensitive tokens/URLs inside a Discord embed dict."""
    cleaned: dict[str, Any] = {}
    for k, v in embed.items():
        if isinstance(v, str):
            cleaned[k] = redact(v)
        elif isinstance(v, list):
            new_list = []
            for item in v:
                if isinstance(item, dict):
                    new_list.append(_redact_discord_embed(item))
                elif isinstance(item, str):
                    new_list.append(redact(item))
                else:
                    new_list.append(item)
            cleaned[k] = new_list
        elif isinstance(v, dict):
            cleaned[k] = _redact_discord_embed(v)
        else:
            cleaned[k] = v
    return cleaned


class DiscordNotifier:
    """
    WP-DISCORD: Async Discord Webhook notifier replacing Telegram as primary alert channel.
    - Validates Discord webhook URL strictly against SSRF (HTTPS + Discord host/path, allow_redirects=False).
    - Sends HTTP POST JSON payload to DISCORD_WEBHOOK_URL (accepts 200/204).
    - Handles HTTP 429 Too Many Requests by sleeping for retry_after and retrying.
    - Enforces 10s request timeout and strict redaction in all logs/exceptions.
    - Preserves anti-spam controls (alert_cooldown_minutes, dedup_window_seconds) with concurrent in-flight lock.
    """

    def __init__(
        self,
        webhook_url: str,
        alert_cooldown_minutes: float = 15.0,
        dedup_window_seconds: float = 300.0,
        timeout_seconds: float = 10.0,
        allow_loopback_for_test: bool = False,
    ) -> None:
        self._webhook_url: str = ""
        self._is_enabled: bool = False
        self._allow_loopback_for_test: bool = bool(allow_loopback_for_test)
        self._session: Optional[aiohttp.ClientSession] = None
        self._cooldown_seconds: float = max(0.0, float(alert_cooldown_minutes) * 60.0)
        self._dedup_window_seconds: float = max(0.0, float(dedup_window_seconds))
        self._timeout_seconds: float = float(timeout_seconds)
        self.alert_history: deque[dict] = deque(maxlen=200)
        self._last_sent_by_key: dict[tuple[str, str, str], float] = {}
        self._last_sent_by_stream: dict[tuple[str, str], float] = {}
        self._inflight_keys: set[tuple[str, str, str]] = set()
        self._inflight_streams: set[tuple[str, str]] = set()
        self._sent_lifecycle_candle_keys: dict[tuple[str, str, str, int], float] = {}
        self._inflight_lifecycle_keys: set[tuple[str, str, str, int]] = set()
        self._rate_limit_until_by_url: dict[str, float] = {}
        self._rate_limit_scope_by_url: dict[str, str] = {}
        self.last_retry_after_seconds: Optional[float] = None
        self.last_rate_limit_scope: Optional[str] = None
        self.last_rate_limit_url: Optional[str] = None
        self._on_config_changed = None
        self._url_change_futures: set[asyncio.Future] = set()
        self.update_config(webhook_url)

    @staticmethod
    def _advice_dict(advice: Any) -> dict:
        if hasattr(advice, "to_dict"):
            return advice.to_dict()
        if isinstance(advice, dict):
            return dict(advice)
        return {}

    @staticmethod
    def _fmt_price(val: Any) -> str:
        if val is None:
            return "--"
        try:
            fval = float(val)
        except (TypeError, ValueError):
            return "--"
        if not math.isfinite(fval):
            return "--"
        return f"${fval:,.4f}"

    @staticmethod
    def format_advice_embed(asset: str, timeframe: str, advice: Any) -> dict:
        """Build Discord embed for an X5-DCA TradeAdvice (SSOT, zero legacy 1.5x ATR SL)."""
        adv = DiscordNotifier._advice_dict(advice)
        action = str(adv.get("action", "WAIT")).upper()
        conf = adv.get("confidence", "")
        conf_score = adv.get("confidence_score", 0)
        entry_px = adv.get("entry_price") if adv.get("entry_price") is not None else adv.get("entry_zone")
        entry_mode = "Now" if adv.get("entry_type") == "now" else "Pullback"
        dca_px = adv.get("dca_trigger_price")
        liq_px = adv.get("liquidation_proxy_price")
        sl_rule = adv.get("sl_rule") or (
            "Breakeven sau TP1 — Chưa đặt SL cứng trước TP1 · Tự động dời SL về giá vốn bình quân khi chốt TP1"
        )
        tp_levels = adv.get("tp_levels") or []
        tp_lines: list[str] = []
        for lvl in tp_levels[:3]:
            if not isinstance(lvl, dict):
                continue
            raw_pct = float(lvl.get("close_pct", 0) or 0)
            pct_disp = int(round(raw_pct * 100)) if 0 < raw_pct <= 1 else int(round(raw_pct))
            tp_lines.append(
                f"{lvl.get('label', 'TP')}: {DiscordNotifier._fmt_price(lvl.get('price'))} "
                f"(+{lvl.get('margin_profit_pct', 0)}% margin · {pct_disp}%)"
            )
        color = 0x10B981 if action == "BUY" else (0xEF4444 if action == "SELL" else 0xF59E0B)
        embed = {
            "title": f"[X5-DCA ADVICE] {asset} {timeframe} · {action} ({conf} {conf_score}/5)",
            "color": color,
            "fields": [
                {"name": f"Entry ({entry_mode})", "value": DiscordNotifier._fmt_price(entry_px), "inline": True},
                {"name": "DCA Trigger (-80% margin)", "value": DiscordNotifier._fmt_price(dca_px), "inline": True},
                {"name": "Liq Proxy (-97.5% margin)", "value": DiscordNotifier._fmt_price(liq_px), "inline": True},
                {"name": "SL Rule", "value": f"Breakeven sau TP1 · {sl_rule}", "inline": False},
                {"name": "Take Profit (x5)", "value": "\n".join(tp_lines) if tp_lines else "--", "inline": False},
            ],
        }
        return _redact_discord_embed(embed)

    @staticmethod
    def _format_tp_line(tp_levels: Any) -> str:
        """Format compact TP levels string (`TP1 $... | TP2 $... | TP3 $...`)."""
        parts: list[str] = []
        for idx, lvl in enumerate(tp_levels or [], start=1):
            if not isinstance(lvl, dict) or lvl.get("price") is None:
                continue
            raw_label = str(lvl.get("label", f"TP{idx}")).strip()
            short_label = raw_label.split()[0] if raw_label else f"TP{idx}"
            parts.append(f"{short_label} {DiscordNotifier._fmt_price(lvl.get('price'))}")
        return " | ".join(parts)

    @staticmethod
    def format_advice_alert(asset: str, timeframe: str, advice: Any) -> str:
        """Build minimal redacted text alert for opening an order (symbol/tf, BUY/SELL, Entry, TP)."""
        adv = DiscordNotifier._advice_dict(advice)
        action = str(adv.get("action", "WAIT")).upper()
        emoji = "🟢" if action == "BUY" else ("🔴" if action == "SELL" else "⏸")
        entry_px = adv.get("entry_price") if adv.get("entry_price") is not None else adv.get("entry_zone")
        tp_levels = adv.get("tp_levels") or []
        if not tp_levels:
            fallback_tps: list[dict] = []
            if adv.get("take_profit_1") is not None:
                fallback_tps.append({"label": "TP1", "price": adv.get("take_profit_1")})
            if adv.get("take_profit_2") is not None:
                fallback_tps.append({"label": "TP2", "price": adv.get("take_profit_2")})
            tp_levels = fallback_tps
        tp_line = DiscordNotifier._format_tp_line(tp_levels)
        lines = [
            f"{emoji} MỞ LỆNH | {asset} {timeframe} | {action}",
            f"Entry: {DiscordNotifier._fmt_price(entry_px)}",
        ]
        if tp_line:
            lines.append(f"TP: {tp_line}")
        return redact("\n".join(lines))

    @staticmethod
    def format_lifecycle_embed(event: dict) -> dict:
        """Build Discord embed for X5-DCA lifecycle events (DCA_FILLED / BREAKEVEN_SL_ACTIVATED / LIQUIDATED)."""
        ev_type = str(event.get("event_type", "")).upper()
        asset = str(event.get("asset", ""))
        tf = str(event.get("timeframe", ""))
        direction = str(event.get("direction", ""))
        if ev_type == "DCA_FILLED":
            embed = {
                "title": f"[DCA FILLED] {asset} {tf} · {direction} (DCA #{event.get('dca_count', 1)})",
                "color": 0x3B82F6,
                "fields": [
                    {"name": "DCA Count", "value": str(event.get("dca_count", 1)), "inline": True},
                    {"name": "DCA Fill Price", "value": DiscordNotifier._fmt_price(event.get("dca_fill_price")), "inline": True},
                    {"name": "New Avg Entry", "value": DiscordNotifier._fmt_price(event.get("avg_entry")), "inline": True},
                    {"name": "Margin Balance", "value": f"${float(event.get('margin_balance', 0.0)):.4f} USDT", "inline": True},
                ],
            }
        elif ev_type == "BREAKEVEN_SL_ACTIVATED":
            sl_px = event.get("sl_price") if event.get("sl_price") is not None else event.get("avg_entry")
            embed = {
                "title": f"[BREAKEVEN SL ACTIVATED] {asset} {tf} · {direction} (TP1 Hit)",
                "color": 0x10B981,
                "fields": [
                    {"name": "Breakeven SL (sl_price = avg_entry)", "value": DiscordNotifier._fmt_price(sl_px), "inline": True},
                    {"name": "Avg Entry", "value": DiscordNotifier._fmt_price(event.get("avg_entry")), "inline": True},
                    {"name": "DCA Status", "value": "DCA đã khóa (DCA Locked)", "inline": True},
                ],
            }
        else:
            embed = {
                "title": f"[LIQUIDATED] {asset} {tf} · {direction}",
                "color": 0xDC2626,
                "fields": [
                    {"name": "Liquidation Price", "value": DiscordNotifier._fmt_price(event.get("liquidation_price")), "inline": True},
                    {"name": "Forfeited Margin", "value": f"${float(event.get('forfeited_margin', 0.0)):.4f} USDT", "inline": True},
                    {"name": "Margin Refund", "value": f"${float(event.get('margin_refund', 0.0)):.4f} USDT", "inline": True},
                ],
            }
        return _redact_discord_embed(embed)

    @staticmethod
    def format_lifecycle_event(event: dict) -> str:
        """Build minimal redacted text message for allowed Discord position events."""
        ev_type = str(event.get("event_type", "")).upper()
        asset = str(event.get("asset", ""))
        tf = str(event.get("timeframe", ""))
        direction = str(event.get("direction", ""))
        if ev_type == "DCA_FILLED":
            dca_pct_raw = event.get("dca_pct")
            if dca_pct_raw is None:
                dca_pct_raw = float(CONFIG.get("X5DCA_DCA_NOTIONAL_PCT", 0.25)) * 100.0
            dca_pct_val = float(dca_pct_raw)
            dca_pct_str = f"{int(round(dca_pct_val))}%" if abs(dca_pct_val - round(dca_pct_val)) < 1e-6 else f"{dca_pct_val:g}%"
            lines = [
                f"🔄 DCA #{event.get('dca_count', 1)} | {asset} {tf} | {direction}",
                f"Entry: {DiscordNotifier._fmt_price(event.get('avg_entry'))}",
                f"Mức DCA: {DiscordNotifier._fmt_price(event.get('dca_fill_price'))} (+{dca_pct_str} lệnh)",
            ]
            tp_line = DiscordNotifier._format_tp_line(event.get("tp_levels") or [])
            if tp_line:
                lines.append(f"TP mới: {tp_line}")
            return redact("\n".join(lines))
        if ev_type == "BREAKEVEN_SL_ACTIVATED":
            sl_px = event.get("sl_price") if event.get("sl_price") is not None else event.get("avg_entry")
            lines = [
                f"🛡️ ĐẶT SL | {asset} {tf} | {direction}",
                f"Entry: {DiscordNotifier._fmt_price(event.get('avg_entry'))}",
                f"SL: {DiscordNotifier._fmt_price(sl_px)}",
            ]
            tp_line = DiscordNotifier._format_tp_line(event.get("tp_levels") or [])
            if tp_line:
                lines.append(f"TP: {tp_line}")
            return redact("\n".join(lines))
        if ev_type == "ORDER_EXPIRED":
            entry_px = event.get("planned_entry") if event.get("planned_entry") is not None else event.get("price")
            lines = [
                f"⌛ HẾT HẠN | {asset} {tf} | {direction}",
                f"Entry: {DiscordNotifier._fmt_price(entry_px)}",
            ]
            return redact("\n".join(lines))
        return redact(f"ℹ️ {ev_type} | {asset} {tf} | {direction} | Giá: {DiscordNotifier._fmt_price(event.get('price'))}")

    @staticmethod
    def format_telegram_advice_alert(asset: str, timeframe: str, advice: Any) -> str:
        """Build detailed redacted Telegram alert for X5-DCA TradeAdvice (preserving full risk fields)."""
        adv = DiscordNotifier._advice_dict(advice)
        action = str(adv.get("action", "WAIT")).upper()
        conf = adv.get("confidence", "")
        conf_score = adv.get("confidence_score", 0)
        entry_px = adv.get("entry_price") if adv.get("entry_price") is not None else adv.get("entry_zone")
        dca_px = adv.get("dca_trigger_price")
        liq_px = adv.get("liquidation_proxy_price")
        sl_rule = adv.get("sl_rule") or (
            "Chưa đặt SL cứng trước TP1 · Tự động dời SL về giá vốn bình quân khi chốt TP1"
        )
        tp_levels = adv.get("tp_levels") or []
        tp_parts = []
        for lvl in tp_levels[:3]:
            if not isinstance(lvl, dict):
                continue
            raw_pct = float(lvl.get("close_pct", 0) or 0)
            pct_disp = int(round(raw_pct * 100)) if 0 < raw_pct <= 1 else int(round(raw_pct))
            tp_parts.append(
                f"{lvl.get('label', 'TP')}={DiscordNotifier._fmt_price(lvl.get('price'))} "
                f"(+{lvl.get('margin_profit_pct', 0)}%/{pct_disp}%)"
            )
        msg = (
            f"**[X5-DCA ADVICE] {asset} {timeframe} · {action}** ({conf} {conf_score}/5)\n"
            f"Entry: `{DiscordNotifier._fmt_price(entry_px)}` ({adv.get('entry_type', 'now')})\n"
            f"DCA Trigger (-80% margin): `{DiscordNotifier._fmt_price(dca_px)}`\n"
            f"Liq Proxy (-97.5% margin): `{DiscordNotifier._fmt_price(liq_px)}`\n"
            f"SL Rule: Breakeven sau TP1 — {sl_rule}\n"
            f"Targets: {' | '.join(tp_parts) if tp_parts else '--'}"
        )
        return redact(msg)

    @staticmethod
    def format_telegram_lifecycle_event(event: dict) -> str:
        """Build detailed redacted Telegram message for X5-DCA position lifecycle events."""
        ev_type = str(event.get("event_type", "")).upper()
        asset = str(event.get("asset", ""))
        tf = str(event.get("timeframe", ""))
        direction = str(event.get("direction", ""))
        if ev_type == "DCA_FILLED":
            msg = (
                f"**[DCA_FILLED] {asset} {tf} ({direction})**\n"
                f"DCA Count: `#{event.get('dca_count', 1)}` | "
                f"DCA Fill Price: `{DiscordNotifier._fmt_price(event.get('dca_fill_price'))}`\n"
                f"Avg Entry mới: `{DiscordNotifier._fmt_price(event.get('avg_entry'))}` | "
                f"Margin Balance: `${float(event.get('margin_balance', 0.0)):.4f} USDT`"
            )
        elif ev_type == "BREAKEVEN_SL_ACTIVATED":
            sl_px = event.get("sl_price") if event.get("sl_price") is not None else event.get("avg_entry")
            msg = (
                f"**[BREAKEVEN_SL_ACTIVATED] {asset} {tf} ({direction}) · TP1 Hit**\n"
                f"SL Hòa vốn (`sl_price = avg_entry`): `{DiscordNotifier._fmt_price(sl_px)}` "
                f"(avg_entry=`{DiscordNotifier._fmt_price(event.get('avg_entry'))}`)\n"
                f"Trạng thái: DCA đã khóa (DCA Locked)"
            )
        elif ev_type == "ORDER_EXPIRED":
            entry_px = event.get("planned_entry") if event.get("planned_entry") is not None else event.get("price")
            msg = (
                f"**[ORDER_EXPIRED] {asset} {tf} ({direction})**\n"
                f"Entry: `{DiscordNotifier._fmt_price(entry_px)}`"
            )
        elif ev_type == "LIQUIDATED":
            msg = (
                f"**[LIQUIDATED] {asset} {tf} ({direction})**\n"
                f"Liquidation Price: `{DiscordNotifier._fmt_price(event.get('liquidation_price'))}`\n"
                f"forfeited_margin=`${float(event.get('forfeited_margin', 0.0)):.4f}` | "
                f"margin_refund=`${float(event.get('margin_refund', 0.0)):.4f}`"
            )
        else:
            msg = (
                f"**[{ev_type}] {asset} {tf} ({direction})**\n"
                f"Price: `{DiscordNotifier._fmt_price(event.get('price'))}`"
            )
        return redact(msg)

    def get_rate_limit_until(self) -> float:
        """Return epoch timestamp until which current webhook URL is rate-limited (0.0 if none)."""
        if not self._webhook_url:
            return 0.0
        return float(self._rate_limit_until_by_url.get(self._webhook_url, 0.0))

    def get_rate_limit_remaining(self, now_ts: Optional[float] = None) -> float:
        """Return remaining seconds before the active webhook rate-limit expires."""
        until = self.get_rate_limit_until()
        if until <= 0.0:
            return 0.0
        now = time.time() if now_ts is None else float(now_ts)
        return max(0.0, until - now)

    @property
    def is_enabled(self) -> bool:
        return self._is_enabled

    @property
    def is_configured(self) -> bool:
        return self._is_enabled

    def _wake_url_change_waiters(self) -> None:
        for fut in list(self._url_change_futures):
            if not fut.done():
                fut.set_result(True)

    def update_config(self, webhook_url: str) -> None:
        prev_url = self._webhook_url
        clean = (webhook_url or "").strip()
        if clean and not _is_valid_discord_webhook_url(clean, allow_loopback_for_test=self._allow_loopback_for_test):
            logger.warning("Rejected invalid Discord Webhook URL (invalid scheme, host, port, or path format).")
            self._webhook_url = ""
            self._is_enabled = False
            self.last_rate_limit_scope = None
            if prev_url:
                self._wake_url_change_waiters()
            cb = getattr(self, "_on_config_changed", None)
            if cb is not None:
                cb()
            return
        self._webhook_url = clean
        self._is_enabled = bool(clean)
        self.last_rate_limit_scope = self._rate_limit_scope_by_url.get(clean) if clean else None
        if self._is_enabled:
            logger.info("Discord Webhook notification is ENABLED.")
        else:
            logger.info("Discord Webhook not configured -> Running in Web UI & Console mode.")
        if clean != prev_url:
            self._wake_url_change_waiters()
        cb = getattr(self, "_on_config_changed", None)
        if cb is not None:
            cb()

    async def _sleep_until_or_url_change(self, wait_s: float) -> bool:
        """Sleep `wait_s` unless webhook URL changes; resolves separate Future so external task cancellation is never swallowed."""
        loop = asyncio.get_running_loop()
        wake_fut = loop.create_future()
        self._url_change_futures.add(wake_fut)
        sleep_task = asyncio.create_task(asyncio.sleep(wait_s))

        def _on_sleep_done(t: asyncio.Task) -> None:
            if wake_fut.done():
                return
            if t.cancelled():
                wake_fut.cancel()
            elif t.exception() is not None:
                wake_fut.set_exception(t.exception())
            else:
                wake_fut.set_result(False)

        sleep_task.add_done_callback(_on_sleep_done)
        try:
            woken = await wake_fut
            return bool(woken)
        finally:
            self._url_change_futures.discard(wake_fut)
            if not sleep_task.done():
                sleep_task.cancel()

    async def _session_get(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=10),
                timeout=aiohttp.ClientTimeout(total=self._timeout_seconds),
            )
        return self._session

    async def send(self, text: str, retries: int = 3, embed: Optional[dict] = None) -> bool:
        """Send a JSON payload to Discord Webhook (redirects disabled). Returns True on HTTP 200/204."""
        self.last_retry_after_seconds = None
        self.last_rate_limit_url = None
        if not self._is_enabled:
            return True
        payload: dict[str, Any] = {"content": redact(str(text))[:2000]}
        if embed is not None:
            payload["embeds"] = [_redact_discord_embed(embed)]
        waited_for_429_by_url: dict[str, float] = {}
        for attempt in range(max(1, int(retries))):
            target_url = self._webhook_url
            if not target_url or not self._is_enabled:
                return True
            until_ts = float(self._rate_limit_until_by_url.get(target_url, 0.0))
            if until_ts > waited_for_429_by_url.get(target_url, 0.0):
                rem = max(0.0, until_ts - time.time())
                if rem > 0.0:
                    self.last_retry_after_seconds = float(rem)
                    self.last_rate_limit_url = target_url
                    scope_label = self._rate_limit_scope_by_url.get(target_url, "webhook")
                    logger.warning(
                        f"Discord Webhook rate-limit active (scope={scope_label}, "
                        f"remaining={rem:.2f}s); aborting POST without early retry."
                    )
                    return False
            try:
                session = await self._session_get()
                async with session.post(
                    target_url,
                    json=payload,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=self._timeout_seconds),
                ) as resp:
                    if resp.status in (200, 204):
                        now_resp = time.time()
                        existing_until = self._rate_limit_until_by_url.get(target_url, 0.0)
                        if existing_until <= now_resp:
                            self._rate_limit_until_by_url.pop(target_url, None)
                            self._rate_limit_scope_by_url.pop(target_url, None)
                            if target_url == self._webhook_url:
                                self.last_rate_limit_scope = None
                        return True
                    if resp.status == 429:
                        retry_after: Optional[float] = None
                        try:
                            body_json = await resp.json(content_type=None)
                            if isinstance(body_json, dict) and body_json.get("retry_after") is not None:
                                cand = float(body_json["retry_after"])
                                if math.isfinite(cand) and cand >= 0.0:
                                    retry_after = cand
                        except Exception:
                            pass
                        if retry_after is None:
                            hdr_val = resp.headers.get("Retry-After")
                            if hdr_val is not None:
                                try:
                                    cand = float(hdr_val)
                                    if math.isfinite(cand) and cand >= 0.0:
                                        retry_after = cand
                                except ValueError:
                                    pass
                        if retry_after is None:
                            retry_after = 1.0
                        scope = resp.headers.get("X-RateLimit-Scope")
                        if scope is not None:
                            self._rate_limit_scope_by_url[target_url] = str(scope)
                        rl_until = time.time() + float(retry_after)
                        prev_until = self._rate_limit_until_by_url.get(target_url, 0.0)
                        if rl_until > prev_until:
                            self._rate_limit_until_by_url[target_url] = rl_until
                        if target_url == self._webhook_url:
                            self.last_rate_limit_scope = self._rate_limit_scope_by_url.get(target_url)
                        max_wait = float(getattr(self, "_max_retry_after_seconds", 60.0))
                        if retry_after > max_wait:
                            if target_url == self._webhook_url:
                                self.last_retry_after_seconds = float(retry_after)
                                self.last_rate_limit_url = target_url
                            else:
                                rem_cur = self.get_rate_limit_remaining()
                                self.last_retry_after_seconds = float(rem_cur) if rem_cur > 0.0 else None
                                self.last_rate_limit_url = self._webhook_url if rem_cur > 0.0 else None
                            logger.warning(
                                f"Discord Webhook HTTP 429 retry_after={retry_after:.2f}s exceeds budget ({max_wait:.1f}s); "
                                f"aborting delivery without early retry."
                            )
                            return False
                        wait_s = max(0.01, retry_after)
                        logger.warning(f"Discord Webhook HTTP 429 rate-limited; retrying after {wait_s:.2f}s")
                        if attempt + 1 < retries:
                            waited_for_429_by_url[target_url] = max(
                                waited_for_429_by_url.get(target_url, 0.0), rl_until
                            )
                            await self._sleep_until_or_url_change(wait_s)
                            continue
                        if target_url == self._webhook_url:
                            self.last_retry_after_seconds = float(retry_after)
                            self.last_rate_limit_url = target_url
                        else:
                            rem_cur = self.get_rate_limit_remaining()
                            self.last_retry_after_seconds = float(rem_cur) if rem_cur > 0.0 else None
                            self.last_rate_limit_url = self._webhook_url if rem_cur > 0.0 else None
                        return False
                    logger.warning(f"Discord Webhook HTTP {resp.status} delivery failed.")
            except asyncio.TimeoutError:
                logger.warning(f"Discord Webhook attempt {attempt + 1} timed out after {self._timeout_seconds}s")
            except Exception as exc:
                logger.warning(f"Discord Webhook attempt {attempt + 1} failed ({type(exc).__name__}).")
            if attempt + 1 < retries:
                await self._sleep_until_or_url_change(min(2 ** attempt, 4))
        return False

    def _is_suppressed(self, sig: Signal, now_ts: float) -> Optional[str]:
        if sig.signal_type in X5DCA_ALERT_SIGNAL_TYPES:
            lc_key = (sig.asset, sig.timeframe, sig.signal_type, int(getattr(sig, "ts", 0)))
            if lc_key in getattr(self, "_inflight_lifecycle_keys", ()):
                return "inflight_dedup"
            if lc_key in getattr(self, "_sent_lifecycle_candle_keys", ()):
                return "dedup_candle"
            return None

        dedup_key = (sig.asset, sig.timeframe, sig.signal_type)
        stream_key = (sig.asset, sig.timeframe)
        if dedup_key in self._inflight_keys:
            return "inflight_dedup"
        if stream_key in self._inflight_streams and self._cooldown_seconds > 0:
            return "inflight_cooldown"
        last_dedup = self._last_sent_by_key.get(dedup_key)
        if last_dedup is not None and (now_ts - last_dedup) < self._dedup_window_seconds:
            return "dedup_window"
        last_stream = self._last_sent_by_stream.get(stream_key)
        if last_stream is not None and (now_ts - last_stream) < self._cooldown_seconds:
            return "cooldown"
        return None

    def _record_outcome(self, sig: Signal, outcome: str) -> None:
        if not hasattr(self, "_last_outcome_by_key"):
            self._last_outcome_by_key: dict[tuple[str, str, str, int], str] = {}
        k = (sig.asset, sig.timeframe, sig.signal_type, int(getattr(sig, "ts", 0)))
        self._last_outcome_by_key[k] = outcome
        if len(self._last_outcome_by_key) > 2000:
            oldest = next(iter(self._last_outcome_by_key))
            self._last_outcome_by_key.pop(oldest, None)

    def get_last_outcome(self, sig: Signal) -> Optional[str]:
        outcomes = getattr(self, "_last_outcome_by_key", None)
        if not outcomes:
            return None
        return outcomes.get((sig.asset, sig.timeframe, sig.signal_type, int(getattr(sig, "ts", 0))))

    async def dispatch_signal(self, sig: Signal, now_ts: Optional[float] = None) -> bool:
        ts_now = time.time() if now_ts is None else float(now_ts)
        is_rule = str(sig.signal_type) in _RULE_ENGINE_SIGNAL_TYPES
        if not _is_discord_signal_allowed(
            sig.signal_type,
            flag_key=("DISCORD_RULE_SIGNALS_ENABLED" if is_rule else None),
        ):
            self._record_outcome(sig, "suppressed")
            logger.debug(
                f"[DiscordNotifier] Blocked {sig.asset} {sig.timeframe} {sig.signal_type} by Discord alert whitelist/policy"
            )
            return False
        reason = self._is_suppressed(sig, ts_now)
        if reason is not None:
            outcome_label = "inflight" if reason in ("inflight_dedup", "inflight_cooldown") else "suppressed"
            self._record_outcome(sig, outcome_label)
            logger.debug(
                f"[DiscordNotifier] Suppressed {sig.asset} {sig.timeframe} {sig.signal_type} ({reason})"
            )
            return False

        is_x5_alert = sig.signal_type in X5DCA_ALERT_SIGNAL_TYPES
        dedup_key = (sig.asset, sig.timeframe, sig.signal_type)
        stream_key = (sig.asset, sig.timeframe)
        lc_key = (sig.asset, sig.timeframe, sig.signal_type, int(getattr(sig, "ts", 0)))

        if not self._is_enabled:
            logger.info(f">> [SIGNAL DETECTED] [{sig.asset} {sig.timeframe}] {sig.signal_type} @ {sig.price:.4f}")
            if is_x5_alert:
                self._sent_lifecycle_candle_keys[lc_key] = ts_now
                if len(self._sent_lifecycle_candle_keys) > 2000:
                    oldest_lc = next(iter(self._sent_lifecycle_candle_keys))
                    self._sent_lifecycle_candle_keys.pop(oldest_lc, None)
            else:
                self._last_sent_by_key[dedup_key] = ts_now
                self._last_sent_by_stream[stream_key] = ts_now
            self._record_outcome(sig, "delivered")
            self.alert_history.appendleft({
                "asset": sig.asset,
                "timeframe": sig.timeframe,
                "signal_type": sig.signal_type,
                "price": sig.price,
                "ts": int(ts_now),
                "delivered": True,
                "channel": "console",
            })
            return True

        # Synchronously reserve in-flight slots BEFORE awaiting HTTP to prevent concurrent bypass
        if is_x5_alert:
            self._inflight_lifecycle_keys.add(lc_key)
        else:
            self._inflight_keys.add(dedup_key)
            self._inflight_streams.add(stream_key)
        try:
            sig_embed = getattr(sig, "embed", None)
            ok = await (self.send(sig.message, embed=sig_embed) if sig_embed is not None else self.send(sig.message))
            sent_ts = time.time() if now_ts is None else float(now_ts)
            if ok:
                if is_x5_alert:
                    self._sent_lifecycle_candle_keys[lc_key] = sent_ts
                    if len(self._sent_lifecycle_candle_keys) > 2000:
                        oldest_lc = next(iter(self._sent_lifecycle_candle_keys))
                        self._sent_lifecycle_candle_keys.pop(oldest_lc, None)
                else:
                    self._last_sent_by_key[dedup_key] = sent_ts
                    self._last_sent_by_stream[stream_key] = sent_ts
            self._record_outcome(sig, "delivered" if ok else "failed")
            self.alert_history.appendleft({
                "asset": sig.asset,
                "timeframe": sig.timeframe,
                "signal_type": sig.signal_type,
                "price": sig.price,
                "ts": int(sent_ts),
                "delivered": ok,
                "channel": "discord",
            })
            logger.info(f"[DISCORD SIGNAL {'SENT' if ok else 'FAIL'}] {sig.asset} {sig.timeframe} {sig.signal_type}")
            return ok
        finally:
            if is_x5_alert:
                self._inflight_lifecycle_keys.discard(lc_key)
            else:
                self._inflight_keys.discard(dedup_key)
                self._inflight_streams.discard(stream_key)

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


def _simulate_fixed_atr_geometry_entry(
    candles_utc: list[Candle],
    sig_idx: int,
    spec: dict,
    sl_mult: float,
    tp1_mult: float,
    tp2_mult: float,
    pct1: float,
    pct2: float,
    timeframe: str = "1h",
) -> Optional[dict]:
    """
    Isolated Q1 fixed-ATR evaluator for legacy comparison baselines in compare_tp_sl_geometries().
    Evaluates strict SL/TP1/TP2 distances, gap fills, same-bar ambiguity bounds, and fixture-end close.
    """
    direction = spec["direction"]
    entry_type = spec.get("entry_type", "now")
    planned = float(spec["planned_entry"])
    atr_val = float(spec["atr"])
    pending_limit = int(CONFIG.get("TRACK_PENDING_EXPIRY_CANDLES", {}).get(timeframe, 5))

    pending_bars = 0
    filled_entry: Optional[float] = None
    entry_bar_ts: Optional[int] = None
    start_fut_idx = sig_idx + 1

    # Step 1: Resolve entry fill
    eval_start_idx = start_fut_idx
    for idx in range(start_fut_idx, len(candles_utc)):
        c = candles_utc[idx]
        pending_bars += 1
        if entry_type == "now":
            filled_entry = float(c.open)
            entry_bar_ts = int(c.ts)
            eval_start_idx = idx + 1  # entry-bar suppression
            break
        elif entry_type == "wait_pullback":
            if direction == "BUY" and float(c.low) <= planned:
                filled_entry = min(planned, float(c.open))
                entry_bar_ts = int(c.ts)
                eval_start_idx = idx + 1
                break
            elif direction == "SELL" and float(c.high) >= planned:
                filled_entry = max(planned, float(c.open))
                entry_bar_ts = int(c.ts)
                eval_start_idx = idx + 1
                break
        if pending_bars >= pending_limit:
            return {"status": TrackStatus.EXPIRED.value, "filled": False, "pending_expired": True, "realized_r": 0.0, "conservative_r": None, "optimistic_r": None}

    if filled_entry is None:
        return {"status": TrackStatus.PENDING_ENTRY.value, "filled": False, "pending_expired": False, "realized_r": 0.0, "conservative_r": None, "optimistic_r": None}

    risk = max(sl_mult * atr_val, 1e-12)
    if direction == "BUY":
        sl_p = filled_entry - sl_mult * atr_val
        tp1_p = filled_entry + tp1_mult * atr_val
        tp2_p = filled_entry + tp2_mult * atr_val
    else:
        sl_p = filled_entry + sl_mult * atr_val
        tp1_p = filled_entry - tp1_mult * atr_val
        tp2_p = filled_entry - tp2_mult * atr_val

    tp1_hit = False
    remaining = 1.0
    realized_r = 0.0
    norm_pct1 = pct1 / (pct1 + pct2) if (pct1 + pct2) > 0 else 0.5
    norm_pct2 = 1.0 - norm_pct1

    for idx in range(eval_start_idx, len(candles_utc)):
        c = candles_utc[idx]
        if int(c.ts) == entry_bar_ts:
            continue
        o, h, l = float(c.open), float(c.high), float(c.low)
        is_buy = (direction == "BUY")

        sl_gap = (o <= sl_p) if is_buy else (o >= sl_p)
        tp1_gap = (not tp1_hit) and ((o >= tp1_p) if is_buy else (o <= tp1_p))
        tp2_gap = (o >= tp2_p) if is_buy else (o <= tp2_p)

        if sl_gap:
            sl_exit_r = ((o - filled_entry) / risk) if is_buy else ((filled_entry - o) / risk)
            realized_r += remaining * sl_exit_r
            return {"status": TrackStatus.CLOSED_SL.value, "filled": True, "realized_r": realized_r, "conservative_r": None, "optimistic_r": None}
        if tp2_gap:
            if not tp1_hit:
                tp1_r = ((o - filled_entry) / risk) if is_buy else ((filled_entry - o) / risk)
                realized_r += norm_pct1 * tp1_r
                remaining -= norm_pct1
            tp2_r = ((o - filled_entry) / risk) if is_buy else ((filled_entry - o) / risk)
            realized_r += remaining * tp2_r
            return {"status": TrackStatus.CLOSED_TP3.value, "filled": True, "realized_r": realized_r, "conservative_r": None, "optimistic_r": None}
        if tp1_gap and not tp1_hit:
            tp1_r = ((o - filled_entry) / risk) if is_buy else ((filled_entry - o) / risk)
            realized_r += norm_pct1 * tp1_r
            remaining -= norm_pct1
            tp1_hit = True

        sl_touch = (l <= sl_p) if is_buy else (h >= sl_p)
        tp1_touch = (not tp1_hit) and ((h >= tp1_p) if is_buy else (l <= tp1_p))
        tp2_touch = (h >= tp2_p) if is_buy else (l <= tp2_p)

        if sl_touch and (tp1_touch or tp2_touch):
            cons_r = realized_r + remaining * (-1.0)
            if not tp1_hit and tp2_touch:
                opt_r = realized_r + norm_pct1 * (tp1_mult / sl_mult) + norm_pct2 * (tp2_mult / sl_mult)
            elif not tp1_hit and tp1_touch:
                opt_r = realized_r + norm_pct1 * (tp1_mult / sl_mult) + (remaining - norm_pct1) * (-1.0)
            else:
                opt_r = realized_r + remaining * (tp2_mult / sl_mult)
            return {
                "status": TrackStatus.AMBIGUOUS.value,
                "filled": True,
                "realized_r": 0.0,
                "conservative_r": round(cons_r, 4),
                "optimistic_r": round(opt_r, 4),
            }

        if sl_touch:
            realized_r += remaining * (-1.0)
            return {"status": TrackStatus.CLOSED_SL.value, "filled": True, "realized_r": realized_r, "conservative_r": None, "optimistic_r": None}
        if tp1_touch and not tp1_hit:
            realized_r += norm_pct1 * (tp1_mult / sl_mult)
            remaining = max(0.0, remaining - norm_pct1)
            tp1_hit = True
        if tp2_touch:
            realized_r += remaining * (tp2_mult / sl_mult)
            return {"status": TrackStatus.CLOSED_TP3.value, "filled": True, "realized_r": realized_r, "conservative_r": None, "optimistic_r": None}

    # End-of-fixture mark-to-market close (tracked separately from terminal closed_count)
    final_close = float(candles_utc[-1].close) if candles_utc else filled_entry
    mtm_r = ((final_close - filled_entry) / risk) if direction == "BUY" else ((filled_entry - final_close) / risk)
    realized_r += remaining * mtm_r
    return {"status": TrackStatus.EXPIRED.value, "filled": True, "realized_r": round(realized_r, 4), "conservative_r": None, "optimistic_r": None}


def compare_tp_sl_geometries(
    candles_utc: list[Candle],
    entries: list[dict],
    geometries: Optional[list[dict]] = None,
    timeframe: str = "1h",
    leverage: int = 5,
) -> dict[str, dict]:
    """
    Q1: Fair comparison of TP/SL geometries using identical UTC closed-candle fixtures,
    identical fill/gap/expiry/ambiguous policies, and separated terminal vs fixture-MTM counters.

    Each geometry supports either:
      - mode='live_decide': evaluates actual ConfluenceDecisionEngine + X5DCASimulator lifecycle (entry_type='now' only)
      - mode='fixed_atr' (default): evaluates specified sl_atr/tp1_atr/tp2_atr ratios distinctly
    """
    if geometries is None:
        geometries = [
            {"name": "baseline_1.5_2.0_3.0", "sl_atr": 1.5, "tp1_atr": 2.0, "tp2_atr": 3.0, "tp1_close_pct": 0.5, "tp2_close_pct": 0.5},
            {"name": "tight_1.5_1.5_2.5",    "sl_atr": 1.5, "tp1_atr": 1.5, "tp2_atr": 2.5, "tp1_close_pct": 0.5, "tp2_close_pct": 0.5},
            {"name": "wide_2.0_2.5_4.0",     "sl_atr": 2.0, "tp1_atr": 2.5, "tp2_atr": 4.0, "tp1_close_pct": 0.5, "tp2_close_pct": 0.5},
        ]

    results: dict[str, dict] = {}
    per_signal_records: dict[str, dict[int, tuple[str, float]]] = {}
    for geom in geometries:
        name = geom["name"]
        mode = geom.get("mode", "fixed_atr")
        sl_mult = float(geom.get("sl_atr", 1.5))
        tp1_mult = float(geom.get("tp1_atr", 2.0))
        tp2_mult = float(geom.get("tp2_atr", 3.0))
        pct1 = float(geom.get("tp1_close_pct", 0.5))
        pct2 = float(geom.get("tp2_close_pct", 1.0 - pct1))
        per_signal_records[name] = {}

        if mode != "live_decide":
            # Evaluate per-geometry ATR rules faithfully without mutating production X5-DCA tracker defaults
            closed_cnt = 0
            raw_cnt = 0
            pending_exp_cnt = 0
            fixture_exp_cnt = 0
            ambig_cnt = 0
            bounds_ambig_cnt = 0
            win_cnt = 0
            sum_win_r = 0.0
            sum_loss_r = 0.0
            total_r = 0.0
            cons_amb_r = 0.0
            cons_amb_wins = 0
            opt_amb_r = 0.0
            opt_amb_wins = 0

            for idx, spec in enumerate(entries):
                c_idx = int(spec["candle_index"])
                if c_idx < 0 or c_idx >= len(candles_utc):
                    continue
                outcome = _simulate_fixed_atr_geometry_entry(
                    candles_utc, c_idx, spec, sl_mult, tp1_mult, tp2_mult, pct1, pct2, timeframe=timeframe
                )
                if not outcome or not outcome["filled"]:
                    if outcome and outcome.get("pending_expired"):
                        pending_exp_cnt += 1
                    continue
                st = outcome["status"]
                rr = float(outcome["realized_r"])
                per_signal_records[name][idx] = (st, rr)
                if st == TrackStatus.AMBIGUOUS.value:
                    ambig_cnt += 1
                    if outcome["conservative_r"] is not None and outcome["optimistic_r"] is not None:
                        bounds_ambig_cnt += 1
                        cr = float(outcome["conservative_r"])
                        or_ = float(outcome["optimistic_r"])
                        cons_amb_r += cr
                        if cr > 0:
                            cons_amb_wins += 1
                        opt_amb_r += or_
                        if or_ > 0:
                            opt_amb_wins += 1
                    continue
                if st == TrackStatus.EXPIRED.value:
                    fixture_exp_cnt += 1
                    continue
                closed_cnt += 1
                raw_cnt += 1
                total_r += rr
                if rr > 0:
                    win_cnt += 1
                    sum_win_r += rr
                elif rr < 0:
                    sum_loss_r += abs(rr)

            bounds_cnt = raw_cnt + bounds_ambig_cnt
            raw_wr = round((win_cnt / raw_cnt * 100.0), 1) if raw_cnt > 0 else 0.0
            raw_exp = round(total_r / raw_cnt, 2) if raw_cnt > 0 else 0.0
            cons_wr = round(((win_cnt + cons_amb_wins) / bounds_cnt * 100.0), 1) if bounds_cnt > 0 else 0.0
            cons_exp = round((total_r + cons_amb_r) / bounds_cnt, 2) if bounds_cnt > 0 else 0.0
            opt_wr = round(((win_cnt + opt_amb_wins) / bounds_cnt * 100.0), 1) if bounds_cnt > 0 else 0.0
            opt_exp = round((total_r + opt_amb_r) / bounds_cnt, 2) if bounds_cnt > 0 else 0.0
            pf = round(sum_win_r / sum_loss_r, 2) if sum_loss_r > 0 else None
            amb_denom = closed_cnt + ambig_cnt
            results[name] = {
                "geometry": geom,
                "closed_count": closed_cnt,
                "fixture_expired_count": fixture_exp_cnt,
                "evaluated_sample_count": closed_cnt + fixture_exp_cnt,
                "raw_sample_count": raw_cnt,
                "bounds_sample_count": bounds_cnt,
                "pending_expired_count": pending_exp_cnt,
                "ambiguous_count": ambig_cnt,
                "ambiguous_rate_pct": round((ambig_cnt / amb_denom * 100.0), 1) if amb_denom > 0 else 0.0,
                "raw_win_rate": raw_wr,
                "raw_expectancy_r": raw_exp,
                "conservative_win_rate": cons_wr,
                "conservative_expectancy_r": cons_exp,
                "optimistic_win_rate": opt_wr,
                "optimistic_expectancy_r": opt_exp,
                "profit_factor": pf,
            }
            continue

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, f"q1_{name}.db")
            cfg = dict(CONFIG)
            cfg["TRACKER_DEFAULT_LEVERAGE"] = leverage
            tracker = SignalOutcomeTracker(db_path=db_path, config=cfg)
            cde_live = ConfluenceDecisionEngine(cfg)

            for idx, spec in enumerate(entries):
                c_idx = int(spec["candle_index"])
                if c_idx < 0 or c_idx >= len(candles_utc):
                    continue
                sig_candle = candles_utc[c_idx]
                direction = spec["direction"]
                planned = float(spec["planned_entry"])
                atr_val = float(spec["atr"])
                sim_asset = f"SIM_{idx}"
                req_entry_type = spec.get("entry_type", "now")
                if req_entry_type != "now":
                    raise ValueError(
                        f"compare_tp_sl_geometries mode='live_decide' only supports entry_type='now', got {req_entry_type!r}."
                    )
                snap = {
                    "asset": sim_asset,
                    "timeframe": timeframe,
                    "ts": int(sig_candle.ts),
                    "close": planned,
                    "ema_fast": planned + 2.0 if direction == "BUY" else planned - 2.0,
                    "ema_slow": planned - 1.0 if direction == "BUY" else planned + 1.0,
                    "rsi": 55.0 if direction == "BUY" else 45.0,
                    "atr": atr_val,
                    "atr_ma": atr_val,
                    "bb_upper": planned + 3.0 * atr_val,
                    "bb_lower": planned - 2.0 * atr_val if direction == "BUY" else planned - 3.0 * atr_val,
                    "recent_candles": candles_utc[: c_idx + 1],
                }
                other_snap = {
                    "ema_fast": snap["ema_fast"],
                    "ema_slow": snap["ema_slow"],
                    "atr": atr_val,
                }
                adv = cde_live.decide(sim_asset, timeframe, snap, other_tf_snapshot=other_snap, recent_signals=[])
                # Use unique synthetic asset tag per signal so overlapping entries evaluate independently
                tr = tracker.maybe_create_track(sim_asset, timeframe, adv, candle_ts=int(sig_candle.ts))
                if not tr:
                    continue
                for fut_c in candles_utc[c_idx + 1:]:
                    if f"{sim_asset}_{timeframe}" not in tracker._active_tracks:
                        break
                    tracker.process_closed_candle(sim_asset, timeframe, fut_c)

                # Uniform end-of-fixture mark-to-market close tracked cleanly as filled fixture expiry
                rem_track = tracker._active_tracks.get(f"{sim_asset}_{timeframe}")
                if rem_track is not None and rem_track.actual_entry is not None and candles_utc:
                    final_c = candles_utc[-1]
                    tracker._close_remaining_at_price(
                        rem_track,
                        final_c.close,
                        leverage,
                        int(final_c.ts),
                        "End-of-fixture uniform close for Q1 geometry comparison.",
                    )
                    rem_track.status = TrackStatus.EXPIRED.value
                    tracker._finish_track(rem_track)

                with tracker._get_connection() as c_sig:
                    row_sig = c_sig.execute(
                        "SELECT status, realized_r, actual_entry FROM signal_tracks WHERE asset = ? LIMIT 1",
                        (sim_asset,),
                    ).fetchone()
                    if row_sig is not None and row_sig["actual_entry"] is not None:
                        per_signal_records[name][idx] = (str(row_sig["status"]), float(row_sig["realized_r"] or 0.0))

            summary = tracker.get_performance_summary()
            results[name] = {
                "geometry": geom,
                "closed_count": summary["closed_count"],
                "fixture_expired_count": summary.get("filled_expired_count", 0),
                "evaluated_sample_count": summary["closed_count"] + summary.get("filled_expired_count", 0),
                "raw_sample_count": summary["raw_sample_count"],
                "bounds_sample_count": summary["bounds_sample_count"],
                "pending_expired_count": summary["pending_expired_count"],
                "ambiguous_count": summary["ambiguous_count"],
                "ambiguous_rate_pct": summary["ambiguous_rate_pct"],
                "raw_win_rate": summary["raw_win_rate"],
                "raw_expectancy_r": summary["raw_expectancy_r"],
                "conservative_win_rate": summary["conservative_win_rate"],
                "conservative_expectancy_r": summary["conservative_expectancy_r"],
                "optimistic_win_rate": summary["optimistic_win_rate"],
                "optimistic_expectancy_r": summary["optimistic_expectancy_r"],
                "profit_factor": summary["profit_factor"],
            }

    # Q1/T3: Pairwise common non-ambiguous signal subset across all compared geometries so raw comparisons never mix denominators
    if results:
        geom_names = list(results.keys())
        common_clean_idxs = set.intersection(*[
            {
                idx for idx, (st, _) in per_signal_records[g].items()
                if st != TrackStatus.AMBIGUOUS.value
            }
            for g in geom_names
        ])
        for g in geom_names:
            paired_rs = [per_signal_records[g][idx][1] for idx in sorted(common_clean_idxs)]
            p_cnt = len(paired_rs)
            p_wins = sum(1 for r in paired_rs if r > 0.0)
            results[g]["paired_clean_sample_count"] = p_cnt
            results[g]["paired_clean_win_rate"] = round((p_wins / p_cnt * 100.0), 1) if p_cnt > 0 else 0.0
            results[g]["paired_clean_expectancy_r"] = round((sum(paired_rs) / p_cnt), 2) if p_cnt > 0 else 0.0
    return results


# =============================================================================
# SECTION 6: DATA FETCHERS
# =============================================================================

class BinanceFetcher:
    """
    Public Binance REST API -- no API key required.
    GET /api/v3/klines returns the current (open) candle as the last element;
    we always discard it to ensure we only process fully closed bars.
    """

    INTERVAL_MAP: dict[str, str] = {
        "1h": "1h",
        "4h": "4h",
    }

    _BASE = "https://api.binance.com"

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def fetch_candles(
        self,
        symbol: str,
        interval: str,
        limit: int = 300,
        observed_at_utc: Optional[int] = None,
        start_ts_utc: Optional[int] = None,
    ) -> list[Candle]:
        url    = f"{self._BASE}/api/v3/klines"
        params: dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": limit + 1}
        if start_ts_utc is not None:
            params["startTime"] = int(start_ts_utc) * 1000
        try:
            async with self._session.get(
                url, params=params,
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    logger.warning(f"Binance {symbol}/{interval}: HTTP {resp.status}")
                    return []
                rows = await resp.json(content_type=None)
                obs_ts = int(time.time()) if observed_at_utc is None else int(observed_at_utc)
                tf_sec = TF_SECONDS.get(interval, 3600)
                candles: list[Candle] = []
                for r in rows:
                    open_ts_utc = int(r[0]) // 1000
                    close_ts_utc = open_ts_utc + tf_sec
                    if close_ts_utc > obs_ts:
                        continue
                    candles.append(Candle(
                        ts=close_ts_utc,
                        open=float(r[1]), high=float(r[2]),
                        low=float(r[3]),  close=float(r[4]),
                        volume=float(r[5]),
                        open_ts_utc=open_ts_utc,
                    ))
                if limit > 0:
                    return candles[:limit] if start_ts_utc is not None else candles[-limit:]
                return candles
        except Exception as exc:
            logger.error(f"BinanceFetcher ({symbol}): {redact(exc)}")
            return []


class TwelveDataFetcher:
    """
    TwelveData REST API -- free tier: 800 req/day, 8 req/min.
    Used for XAU/USD (Gold) and USO (Crude Oil ETF).
    Built-in throttle enforces >= 8 seconds between requests.
    """

    INTERVAL_MAP: dict[str, str] = {
        "1h": "1h",
        "4h": "4h",
    }

    _BASE = "https://api.twelvedata.com"

    def __init__(self, session: aiohttp.ClientSession, api_key: str, min_gap: float = 8.0) -> None:
        self._session      = session
        self._api_key      = (api_key or "").strip()
        self._last_call    = 0.0
        self._min_gap      = min_gap   # seconds -- stays within 8 req/min
        self._lock: Optional[asyncio.Lock] = None
        self.is_configured = bool(
            self._api_key
            and not self._api_key.startswith("YOUR_")
            and not self._api_key.startswith("your_")
        )
        if not self.is_configured:
            logger.info("TwelveData API key not set -> Skipping Gold & Oil requests (Zero-ENV standalone mode).")

    @property
    def lock(self) -> asyncio.Lock:
        """Lazy-initialized asyncio.Lock attached to the currently running event loop."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def update_key(self, new_key: str) -> None:
        clean = (new_key or "").strip()
        self._api_key = clean
        self.is_configured = bool(
            clean
            and not clean.startswith("YOUR_")
            and not clean.startswith("your_")
        )
        if self.is_configured:
            logger.info("TwelveData API key configured dynamically via Web UI!")

    @staticmethod
    def _is_synthetic_weekend_candle(
        symbol: str,
        open_ts_utc: int,
        o: float,
        h: float,
        l: float,
        c: float,
        v: float,
        tf_sec: int = 3600,
    ) -> bool:
        """
        WP-2: Filter out flat synthetic weekend candles for XAU/USD and USO
        when Metals / NYSE markets are closed (entire [open, close) interval has zero session overlap).
        """
        sym_upper = (symbol or "").upper()
        if sym_upper not in ("XAU/USD", "USO"):
            return False
        dt_utc = datetime.datetime.fromtimestamp(open_ts_utc, datetime.timezone.utc)
        wd = dt_utc.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
        is_flat = (o == h == l == c) and (v == 0.0)
        if sym_upper == "USO":
            # NYSE closed all Saturday & Sunday UTC — drop synthetic flat weekend bars
            if wd in (5, 6) and is_flat:
                return True
        elif sym_upper == "XAU/USD":
            # Spot metals closed Fri 22:00 UTC -> Sun 22:00 UTC; keep any bar overlapping active hours
            close_ts_utc = int(open_ts_utc) + max(1, int(tf_sec))
            in_weekend_closed = not _xau_interval_intersects_session(open_ts_utc, close_ts_utc)
            if in_weekend_closed and is_flat:
                return True
        return False

    async def fetch_candles(
        self,
        symbol: str,
        interval: str,
        limit: int = 300,
        observed_at_utc: Optional[int] = None,
        start_ts_utc: Optional[int] = None,
    ) -> list[Candle]:
        if not self.is_configured:
            return []
        async with self.lock:
            # Throttle: wait until min_gap has elapsed since last request
            gap = time.time() - self._last_call
            if gap < self._min_gap:
                await asyncio.sleep(self._min_gap - gap)
            url    = f"{self._BASE}/time_series"
            params: dict[str, Any] = {
                "symbol":     symbol,
                "interval":   interval,
                "outputsize": limit,
                "apikey":     self._api_key,
                "format":     "JSON",
                "order":      "ASC",   # oldest -> newest
                "timezone":   "UTC",   # WP-2: explicit UTC regardless of OS TZ
            }
            obs_ts = int(time.time()) if observed_at_utc is None else int(observed_at_utc)
            tf_sec = TF_SECONDS.get(interval, 3600)
            if start_ts_utc is not None:
                start_dt = datetime.datetime.fromtimestamp(int(start_ts_utc), datetime.timezone.utc)
                params["start_date"] = start_dt.strftime("%Y-%m-%d %H:%M:%S")
                end_ts_window = min(obs_ts, int(start_ts_utc) + max(1, int(limit)) * tf_sec)
                end_dt = datetime.datetime.fromtimestamp(end_ts_window, datetime.timezone.utc)
                params["end_date"] = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            try:
                async with self._session.get(
                    url, params=params,
                    timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    self._last_call = time.time()
                    if resp.status != 200:
                        logger.warning(f"TwelveData {symbol}/{interval}: HTTP {resp.status}")
                        return []
                    data = await resp.json(content_type=None)
                    if data.get("status") == "error":
                        logger.error(f"TwelveData API error: {redact(data.get('message'))}")
                        return []
                    candles: list[Candle] = []
                    for row in data.get("values", []):
                        try:
                            raw_dt = str(row["datetime"]).strip()
                            dt = datetime.datetime.fromisoformat(raw_dt)
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=datetime.timezone.utc)
                            else:
                                dt = dt.astimezone(datetime.timezone.utc)
                            open_ts_utc = int(dt.timestamp())
                            close_ts_utc = _compute_candle_close_ts_utc(symbol, interval, open_ts_utc)

                            # WP-2: strictly drop unclosed bars (close_ts_utc > observed_at_utc)
                            if close_ts_utc > obs_ts:
                                continue

                            o_val = float(row["open"])
                            h_val = float(row["high"])
                            l_val = float(row["low"])
                            c_val = float(row["close"])
                            v_val = float(row.get("volume", 0) or 0)

                            if self._is_synthetic_weekend_candle(symbol, open_ts_utc, o_val, h_val, l_val, c_val, v_val, tf_sec=tf_sec):
                                continue

                            candles.append(Candle(
                                ts=close_ts_utc,
                                open=o_val,
                                high=h_val,
                                low=l_val,
                                close=c_val,
                                volume=v_val,
                                open_ts_utc=open_ts_utc,
                            ))
                        except (KeyError, ValueError) as exc:
                            logger.debug(f"TwelveData row parse skip: {redact(exc)}")
                        except Exception as exc:
                            logger.debug(f"TwelveData row error: {redact(exc)}")
                    if limit > 0:
                        return candles[:limit] if start_ts_utc is not None else candles[-limit:]
                    return candles
            except Exception as exc:
                self._last_call = time.time()
                logger.error(f"TwelveDataFetcher ({symbol}): {redact(exc)}")
                return []


_CME_WEEKEND_CLOSED_ASSETS = frozenset({"XAU", "XAG", "WTI", "BRENT"})


def _poll_offset_for_cfg(cfg: dict) -> int:
    """Return configured candle settle delay (seconds) for an asset data source."""
    src = cfg.get("source")
    if src == "twelvedata":
        return int(CONFIG.get("twelvedata_poll_offset_seconds", 20))
    if src == "yahoo":
        return int(CONFIG.get("yahoo_poll_offset_seconds", 20))
    return int(CONFIG.get("poll_offset_seconds", 5))


class YahooFinanceFetcher:
    """
    Yahoo Finance Chart v8 API -- free commodities futures feed (SI=F, CL=F, BZ=F).
    Uses pure aiohttp with async lock throttling, host fallback (query1 -> query2),
    strict closed-bar UTC alignment, and 1h -> 4h UTC resampling.
    """

    INTERVAL_MAP: dict[str, str] = {
        "1h": "60m",
        "4h": "60m",
    }

    _HOSTS: tuple[str, ...] = (
        "https://query1.finance.yahoo.com",
        "https://query2.finance.yahoo.com",
    )

    def __init__(
        self,
        session: aiohttp.ClientSession,
        min_gap: float = 1.0,
        base_urls: Optional[tuple[str, ...]] = None,
    ) -> None:
        self._session = session
        self._min_gap = float(min_gap)
        self._last_call = 0.0
        self._lock: Optional[asyncio.Lock] = None
        self._base_urls = tuple(u.rstrip("/") for u in base_urls) if base_urls else self._HOSTS
        self.is_configured = True

    @property
    def lock(self) -> asyncio.Lock:
        """Lazy-initialized asyncio.Lock attached to the currently running event loop."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    @staticmethod
    def _parse_and_filter_1h_bars(payload: dict, obs_ts: int) -> list[Candle]:
        """Parse Chart v8 response into sorted closed UTC 1h candles (filtering malformed/null/unclosed/:30/flat-weekend)."""
        if not isinstance(payload, dict):
            return []
        chart = payload.get("chart")
        if not isinstance(chart, dict) or chart.get("error"):
            return []
        results = chart.get("result")
        if not isinstance(results, list) or not results or not isinstance(results[0], dict):
            return []
        res0 = results[0]
        timestamps = res0.get("timestamp")
        indicators = res0.get("indicators")
        if not isinstance(timestamps, list) or not isinstance(indicators, dict):
            return []
        quote_list = indicators.get("quote")
        if not isinstance(quote_list, list) or not quote_list or not isinstance(quote_list[0], dict):
            return []
        quotes = quote_list[0]
        opens = quotes.get("open")
        highs = quotes.get("high")
        lows = quotes.get("low")
        closes = quotes.get("close")
        vols = quotes.get("volume")
        if not all(isinstance(col, list) for col in (opens, highs, lows, closes, vols)):
            return []

        by_open_ts: dict[int, Candle] = {}
        n_rows = min(len(timestamps), len(opens), len(highs), len(lows), len(closes))
        for i in range(n_rows):
            raw_ts = timestamps[i]
            if raw_ts is None or isinstance(raw_ts, bool):
                continue
            try:
                ts_f = float(raw_ts)
                if not math.isfinite(ts_f) or not ts_f.is_integer():
                    continue
                open_ts = int(ts_f)
                if (open_ts % 3600) != 0:
                    continue
                if any(
                    x is None or isinstance(x, bool)
                    for x in (opens[i], highs[i], lows[i], closes[i])
                ):
                    continue
                if i >= len(vols) or vols[i] is None or isinstance(vols[i], bool):
                    continue
                o = float(opens[i])
                h = float(highs[i])
                l = float(lows[i])
                c = float(closes[i])
                v = float(vols[i])
            except (TypeError, ValueError, OverflowError):
                continue

            if not (all(math.isfinite(x) and x > 0.0 for x in (o, h, l, c)) and math.isfinite(v) and v >= 0.0):
                continue
            if h < l:
                continue

            close_ts = open_ts + 3600
            if close_ts > obs_ts:
                continue
            if not _xau_interval_intersects_session(open_ts, close_ts) and (o == h == l == c) and (v == 0.0):
                continue

            by_open_ts[open_ts] = Candle(
                ts=close_ts,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=v,
                open_ts_utc=open_ts,
            )

        return [by_open_ts[k] for k in sorted(by_open_ts.keys())]

    @staticmethod
    def _resample_1h_to_4h(bars_1h: list[Candle], obs_ts: int) -> list[Candle]:
        """Aggregate closed UTC 1h candles into closed 4h UTC boundary candles."""
        if not bars_1h:
            return []
        buckets: dict[int, list[Candle]] = {}
        for b in bars_1h:
            o_ts = int(b.open_ts_utc if b.open_ts_utc is not None else (b.ts - 3600))
            b_open = (o_ts // 14400) * 14400
            buckets.setdefault(b_open, []).append(b)

        out: list[Candle] = []
        for b_open in sorted(buckets.keys()):
            b_close = b_open + 14400
            if b_close > obs_ts:
                continue
            group = sorted(buckets[b_open], key=lambda x: x.ts)
            out.append(Candle(
                ts=b_close,
                open=group[0].open,
                high=max(x.high for x in group),
                low=min(x.low for x in group),
                close=group[-1].close,
                volume=sum(float(x.volume) for x in group),
                open_ts_utc=b_open,
            ))
        return out

    async def fetch_candles(
        self,
        symbol: str,
        interval: str,
        limit: int = 300,
        observed_at_utc: Optional[int] = None,
        start_ts_utc: Optional[int] = None,
    ) -> list[Candle]:
        yahoo_interval = self.INTERVAL_MAP.get(interval)
        if not yahoo_interval:
            return []

        obs_ts = int(observed_at_utc) if observed_at_utc is not None else int(time.time())
        tf_sec = TF_SECONDS.get(interval, 3600)
        params: dict[str, Any] = {
            "interval": yahoo_interval,
            "includePrePost": "false",
        }
        if start_ts_utc is not None:
            raw_start = int(start_ts_utc)
            if (obs_ts - raw_start) <= 58 * 86400:
                aligned_p1 = max(1, ((raw_start - 1) // tf_sec) * tf_sec)
                p2 = max(aligned_p1 + tf_sec, obs_ts + 3600)
                params["period1"] = str(aligned_p1)
                params["period2"] = str(p2)
            else:
                params["range"] = "60d"
        elif interval == "4h" or limit > 80:
            params["range"] = "60d"
        else:
            params["range"] = "5d"

        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; QuantIndicatorEngine/1.0)",
            "Accept": "application/json",
        }
        req_timeout = aiohttp.ClientTimeout(total=float(CONFIG.get("yahoo_request_timeout_seconds", 10.0)))

        async with self.lock:
            payload: Optional[dict] = None
            for host in self._base_urls:
                gap = time.time() - self._last_call
                if gap < self._min_gap:
                    await asyncio.sleep(self._min_gap - gap)
                url = f"{host}/v8/finance/chart/{symbol}"
                try:
                    async with self._session.get(url, params=params, headers=headers, timeout=req_timeout) as resp:
                        self._last_call = time.time()
                        if resp.status != 200:
                            logger.warning(f"YahooFinance {symbol}/{interval} ({host}): HTTP {resp.status}")
                            continue
                        data = await resp.json(content_type=None)
                        chart = (data or {}).get("chart") or {}
                        if chart.get("error"):
                            logger.warning(f"YahooFinance {symbol}/{interval} ({host}): {redact(chart.get('error'))}")
                            continue
                        payload = data
                        break
                except Exception as exc:
                    self._last_call = time.time()
                    logger.warning(f"YahooFinanceFetcher ({symbol}, {host}): {redact(exc)}")

        if payload is None:
            return []

        try:
            bars_1h = self._parse_and_filter_1h_bars(payload, obs_ts=obs_ts)
            candles = self._resample_1h_to_4h(bars_1h, obs_ts=obs_ts) if interval == "4h" else bars_1h
        except Exception as exc:
            logger.warning(f"YahooFinanceFetcher parse error ({symbol}/{interval}): {redact(exc)}")
            return []

        if start_ts_utc is not None:
            candles = [c for c in candles if int(c.ts) >= int(start_ts_utc)]
            return candles[:limit] if limit > 0 else candles
        return candles[-limit:] if limit > 0 else candles


# =============================================================================
# SECTION 7: STATE PERSISTENCE  (atomic JSON write)
# =============================================================================

class StatePersistence:
    """
    Persists the last-known indicator snapshot as a JSON file.
    Uses write-to-temp + os.replace for atomicity on POSIX.
    Enforces a byte-size ceiling to prevent disk bloat.
    """

    def __init__(self, filepath: str, max_bytes: int) -> None:
        self._path      = filepath
        self._max_bytes = max_bytes
        dir_name = os.path.dirname(filepath)
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)

    def save(self, state: dict) -> None:
        try:
            payload   = json.dumps(state, indent=2)
            byte_size = len(payload.encode())
            if byte_size > self._max_bytes:
                logger.warning(f"State {byte_size}B > {self._max_bytes}B ceiling -- trimming")
                payload = json.dumps(self._trim(state), indent=2)
            dir_path = os.path.dirname(self._path) or "."
            fd, tmp  = tempfile.mkstemp(dir=dir_path, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                os.replace(tmp, self._path)   # atomic on POSIX
            except Exception:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
            logger.debug(f"State saved {len(payload)}B -> {self._path}")
        except Exception as exc:
            logger.error(f"StatePersistence.save: {exc}")

    def load(self) -> dict:
        if not os.path.exists(self._path):
            return {}
        try:
            with open(self._path, encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.warning(f"StatePersistence.load: {exc}")
            return {}

    @staticmethod
    def _trim(state: dict) -> dict:
        """Keep only scalar fields per asset to reduce size."""
        out: dict = {"_trimmed_at": int(time.time()), "assets": {}}
        for asset, tfs in state.get("assets", {}).items():
            out["assets"][asset] = {
                tf: {k: v for k, v in data.items() if not isinstance(v, (list, dict))}
                for tf, data in tfs.items()
            }
        return out


# =============================================================================
# SECTION 8: DISK WATCHDOG
# =============================================================================

class DiskWatchdog:
    """
    Periodically checks disk usage.
    Sends a notification alert via the active dispatcher (`DiscordNotifier` / `TelegramDispatcher`) once when usage exceeds threshold.
    Resets the alert flag when disk usage falls back below threshold.
    """

    def __init__(
        self,
        dispatcher: DiscordNotifier | TelegramDispatcher | None,
        threshold_pct: int,
        interval_seconds: int,
    ) -> None:
        self._notifier  = dispatcher
        self._threshold = threshold_pct
        self._interval  = interval_seconds
        self._alerted   = False

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                path_to_check = "." if os.path.exists(".") else "/"
                st       = os.statvfs(path_to_check)
                total    = st.f_blocks * st.f_frsize
                free     = st.f_bfree * st.f_frsize
                used_pct = (total - free) / total * 100 if total else 0
                if used_pct >= self._threshold and not self._alerted:
                    msg = (
                        f"*[DISK ALERT]*\n"
                        f"Usage: `{used_pct:.1f}%` (>{self._threshold}%)\n"
                        f"Free: `{free // 1024**3:.2f} GB`\n"
                        f"Clean logs immediately!"
                    )
                    logger.critical(f"DISK: {used_pct:.1f}% used")
                    if self._notifier is not None:
                        is_tg = isinstance(self._notifier, TelegramDispatcher)
                        if is_tg or _is_discord_signal_allowed("DISK_ALERT", flag_key="DISCORD_DISK_ALERT_ENABLED"):
                            sent_ok = await self._notifier.send(msg)
                            self._alerted = bool(sent_ok)
                        else:
                            self._alerted = True
                    else:
                        self._alerted = True
                elif used_pct < self._threshold:
                    self._alerted = False
            except AttributeError:
                pass   # os.statvfs unavailable on Windows -- skip silently
            except Exception as exc:
                logger.error(f"DiskWatchdog: {exc}")


# =============================================================================
# SECTION 9: CANDLE-CLOSE SCHEDULER  (timer arithmetic)
# =============================================================================

_WEEK_SECONDS = 7 * 86400
_MON_EPOCH_OFFSET = 4 * 86400  # 1970-01-05 00:00:00 UTC is Monday


def _xau_interval_intersects_session(open_ts_utc: int, close_ts_utc: int) -> bool:
    """True when [open_ts_utc, close_ts_utc) overlaps Spot Metals active trading hours (outside [Fri 22:00, Sun 22:00] UTC)."""
    start = int(open_ts_utc)
    end = int(close_ts_utc)
    if end <= start:
        return False
    week_idx = (start - _MON_EPOCH_OFFSET) // _WEEK_SECONDS
    mon_start = _MON_EPOCH_OFFSET + week_idx * _WEEK_SECONDS
    fri_close = mon_start + 4 * 86400 + 22 * 3600
    sun_open = mon_start + 6 * 86400 + 22 * 3600
    return not (start >= fri_close and end <= sun_open)


def _is_xau_weekend_closed_close_ts(close_ts_utc: int, tf_sec: int = 3600) -> bool:
    """
    WP-2: Spot Metals (XAU/USD) are closed from Friday 22:00 UTC to Sunday 22:00 UTC.
    Returns True only when the entire candle [close_ts_utc - tf_sec, close_ts_utc) has ZERO overlap with trading hours.
    """
    c_ts = int(close_ts_utc)
    o_ts = c_ts - max(1, int(tf_sec))
    return not _xau_interval_intersects_session(o_ts, c_ts)


class _USEasternTZ(datetime.tzinfo):
    """
    Built-in US Eastern (America/New_York) tzinfo implementing official US DST rules
    (Energy Policy Act of 2005: EDT UTC-4 from 2nd Sunday in March 02:00 EST to 1st Sunday in November 02:00 EDT;
    EST UTC-5 otherwise). Used when OS IANA tzdata / pip tzdata package is unavailable.
    """
    _STD_OFFSET = datetime.timedelta(hours=-5)
    _DST_OFFSET = datetime.timedelta(hours=-4)
    _DST_DIFF = datetime.timedelta(hours=1)
    _ZERO = datetime.timedelta(0)

    @staticmethod
    def _dst_bounds_utc(year: int) -> tuple[datetime.datetime, datetime.datetime]:
        # 2nd Sunday in March 02:00 EST = 07:00 UTC
        mar1 = datetime.date(year, 3, 1)
        mar_sun2 = mar1 + datetime.timedelta(days=((6 - mar1.weekday()) % 7) + 7)
        start_utc = datetime.datetime(mar_sun2.year, mar_sun2.month, mar_sun2.day, 7, 0, 0, tzinfo=datetime.timezone.utc)
        # 1st Sunday in November 02:00 EDT = 06:00 UTC
        nov1 = datetime.date(year, 11, 1)
        nov_sun1 = nov1 + datetime.timedelta(days=(6 - nov1.weekday()) % 7)
        end_utc = datetime.datetime(nov_sun1.year, nov_sun1.month, nov_sun1.day, 6, 0, 0, tzinfo=datetime.timezone.utc)
        return start_utc, end_utc

    def _is_dst(self, dt: Optional[datetime.datetime]) -> bool:
        if dt is None:
            return False
        # Wall-clock evaluation: 2nd Sunday March 02:00 <= naive_wall < 1st Sunday Nov 02:00
        mar1 = datetime.date(dt.year, 3, 1)
        mar_sun2 = mar1 + datetime.timedelta(days=((6 - mar1.weekday()) % 7) + 7)
        nov1 = datetime.date(dt.year, 11, 1)
        nov_sun1 = nov1 + datetime.timedelta(days=(6 - nov1.weekday()) % 7)
        dst_start = datetime.datetime(mar_sun2.year, mar_sun2.month, mar_sun2.day, 2, 0, 0)
        dst_end = datetime.datetime(nov_sun1.year, nov_sun1.month, nov_sun1.day, 2, 0, 0)
        naive = dt.replace(tzinfo=None)
        if dst_start <= naive < dst_end:
            # Handle fall-back ambiguous hour 01:00..02:00 via fold
            if (dst_end - datetime.timedelta(hours=1)) <= naive < dst_end and getattr(dt, "fold", 0) == 1:
                return False
            return True
        return False

    def utcoffset(self, dt: Optional[datetime.datetime]) -> datetime.timedelta:
        return self._DST_OFFSET if self._is_dst(dt) else self._STD_OFFSET

    def dst(self, dt: Optional[datetime.datetime]) -> datetime.timedelta:
        return self._DST_DIFF if self._is_dst(dt) else self._ZERO

    def tzname(self, dt: Optional[datetime.datetime]) -> str:
        return "EDT" if self._is_dst(dt) else "EST"

    def fromutc(self, dt: datetime.datetime) -> datetime.datetime:
        utc_dt = dt.replace(tzinfo=datetime.timezone.utc)
        start_utc, end_utc = self._dst_bounds_utc(utc_dt.year)
        if start_utc <= utc_dt < end_utc:
            return (utc_dt + self._DST_OFFSET).replace(tzinfo=self)
        res = (utc_dt + self._STD_OFFSET).replace(tzinfo=self)
        # Set fold=1 during repeated 01:00..02:00 EST hour
        if end_utc <= utc_dt < (end_utc + datetime.timedelta(hours=1)):
            res = res.replace(fold=1)
        return res


_US_EASTERN_FALLBACK_TZ = _USEasternTZ()
_NYSE_TZ_FALLBACK_WARNED = False


def _get_nyse_tz() -> datetime.tzinfo:
    """Return America/New_York tzinfo via stdlib zoneinfo, or DST-aware _USEasternTZ if IANA tzdata is missing."""
    global _NYSE_TZ_FALLBACK_WARNED
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")
    except Exception as exc:
        if not _NYSE_TZ_FALLBACK_WARNED:
            _NYSE_TZ_FALLBACK_WARNED = True
            logger.warning(
                f"IANA tzdata unavailable for America/New_York ({type(exc).__name__}); "
                f"falling back to built-in US Eastern DST rules (EST/EDT)."
            )
        return _US_EASTERN_FALLBACK_TZ


def _count_session_bars_between(asset: str, tf: str, start_ts: int, end_ts: int) -> int:
    """
    D1/D3: Count actual closed trading session candles in (start_ts, end_ts] for migrating
    legacy DB tracks that lacked open_bars_elapsed / pending_bars_elapsed counters.
    """
    s_ts = int(start_ts)
    e_ts = int(end_ts)
    if e_ts <= s_ts:
        return 0
    tf_sec = TF_SECONDS.get(tf, 3600)
    if asset in _CME_WEEKEND_CLOSED_ASSETS:
        count = 0
        cur = s_ts
        for _ in range(5000):
            nxt = cur + tf_sec
            while _is_xau_weekend_closed_close_ts(nxt, tf_sec=tf_sec):
                nxt += tf_sec
            if nxt <= cur or nxt > e_ts:
                break
            count += 1
            cur = nxt
        return count
    if asset == "OIL":
        count = 0
        cur = s_ts
        for _ in range(5000):
            _, nxt, _ = next_oil_nyse_poll_schedule([tf], offset=0, now_ts=float(cur))
            nxt = int(nxt)
            if nxt <= cur or nxt > e_ts:
                break
            count += 1
            cur = nxt
        return count
    return max(0, (e_ts - s_ts) // tf_sec)


def _compute_candle_close_ts_utc(symbol: str, interval: str, open_ts_utc: int) -> int:
    """
    WP-2: Unified close boundary convention strictly matching TASK.md:
    close_ts_utc = open_ts_utc + TF_SECONDS[interval] across all sources (Binance & TwelveData).
    """
    tf_sec = TF_SECONDS.get(interval, 3600)
    return int(open_ts_utc) + tf_sec


def _easter_sunday(year: int) -> datetime.date:
    """Anonymous Gregorian algorithm (Meeus/Jones/Butcher) for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return datetime.date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> datetime.date:
    """Return the n-th occurrence (1-indexed) of weekday (Mon=0..Sun=6) in year/month."""
    first = datetime.date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + datetime.timedelta(days=delta + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> datetime.date:
    """Return the last occurrence of weekday (Mon=0..Sun=6) in year/month."""
    if month == 12:
        last_day = datetime.date(year, 12, 31)
    else:
        last_day = datetime.date(year, month + 1, 1) - datetime.timedelta(days=1)
    delta = (last_day.weekday() - weekday) % 7
    return last_day - datetime.timedelta(days=delta)


def _nyse_observed_date(d: datetime.date, observe_saturday_prev_friday: bool = True) -> Optional[datetime.date]:
    """NYSE holiday observance rule: Sat -> Fri (except New Year's Day), Sun -> Mon."""
    if d.weekday() == 5:
        return (d - datetime.timedelta(days=1)) if observe_saturday_prev_friday else None
    if d.weekday() == 6:
        return d + datetime.timedelta(days=1)
    return d


def _nyse_holidays(year: int) -> set[datetime.date]:
    """Official NYSE full-day market closure holidays for a given calendar year."""
    holidays: set[datetime.date] = set()
    # New Year's Day (Jan 1; NYSE does NOT close on Dec 31 if Jan 1 is Saturday)
    nyd = _nyse_observed_date(datetime.date(year, 1, 1), observe_saturday_prev_friday=False)
    if nyd is not None:
        holidays.add(nyd)
    # MLK Jr. Day (3rd Monday in Jan)
    holidays.add(_nth_weekday(year, 1, 0, 3))
    # Washington's Birthday (3rd Monday in Feb)
    holidays.add(_nth_weekday(year, 2, 0, 3))
    # Good Friday (2 days before Easter Sunday)
    holidays.add(_easter_sunday(year) - datetime.timedelta(days=2))
    # Memorial Day (last Monday in May)
    holidays.add(_last_weekday(year, 5, 0))
    # Juneteenth National Independence Day (since 2022)
    if year >= 2022:
        j19 = _nyse_observed_date(datetime.date(year, 6, 19))
        if j19 is not None:
            holidays.add(j19)
    # Independence Day (July 4)
    jul4 = _nyse_observed_date(datetime.date(year, 7, 4))
    if jul4 is not None:
        holidays.add(jul4)
    # Labor Day (1st Monday in Sep)
    holidays.add(_nth_weekday(year, 9, 0, 1))
    # Thanksgiving Day (4th Thursday in Nov)
    holidays.add(_nth_weekday(year, 11, 3, 4))
    # Christmas Day (Dec 25)
    xmas = _nyse_observed_date(datetime.date(year, 12, 25))
    if xmas is not None:
        holidays.add(xmas)
    return holidays


def _nyse_early_close_dates(year: int) -> set[datetime.date]:
    """Official NYSE 13:00 ET early-close trading sessions for a given calendar year."""
    holidays = _nyse_holidays(year)
    early: set[datetime.date] = set()
    # Day after Thanksgiving (Friday after 4th Thursday in Nov)
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    early.add(thanksgiving + datetime.timedelta(days=1))
    # July 3 (if Mon-Thu and not a full holiday)
    jul3 = datetime.date(year, 7, 3)
    if jul3.weekday() in (0, 1, 2, 3) and jul3 not in holidays:
        early.add(jul3)
    # Christmas Eve Dec 24 (if Mon-Thu and not a full holiday)
    dec24 = datetime.date(year, 12, 24)
    if dec24.weekday() in (0, 1, 2, 3) and dec24 not in holidays:
        early.add(dec24)
    return early


def _nyse_session_close_times_et(day_date: datetime.date, tf: str) -> list[tuple[int, int]]:
    """
    Return expected bar close_ts_utc times in America/New_York (ET) for USO on day_date
    under close_ts_utc = open_ts_utc + TF_SECONDS[tf], respecting NYSE holidays & 13:00 ET early closes:
    - Closed weekends & NYSE holidays: []
    - Early close (09:30..13:00 ET): 1h -> 10:30, 11:30, 12:30, 13:30 ET; 4h -> 13:30 ET
    - Regular session (09:30..16:00 ET): 1h -> 10:30..16:30 ET; 4h -> 13:30, 17:30 ET
    """
    if day_date.weekday() >= 5:
        return []
    if day_date in _nyse_holidays(day_date.year):
        return []
    is_early = day_date in _nyse_early_close_dates(day_date.year)
    if tf == "1h":
        if is_early:
            return [(10, 30), (11, 30), (12, 30), (13, 30)]
        return [(10, 30), (11, 30), (12, 30), (13, 30), (14, 30), (15, 30), (16, 30)]
    if tf == "4h":
        if is_early:
            return [(13, 30)]
        return [(13, 30), (17, 30)]
    return []


def next_oil_nyse_poll_schedule(
    timeframes: list[str],
    offset: int = 20,
    now_ts: Optional[float] = None,
) -> tuple[float, int, list[str]]:
    """
    WP-2: Compute next NYSE-anchored poll wait for OIL (USO) respecting weekends,
    NYSE holidays, and 13:00 ET early-close sessions under close_ts_utc = open_ts_utc + TF_SECONDS[tf].
    Returns (wait_seconds, target_close_ts_utc, due_timeframes).
    """
    now = time.time() if now_ts is None else float(now_ts)
    ny_tz = _get_nyse_tz()
    dt_now_ny = datetime.datetime.fromtimestamp(now, tz=ny_tz)

    supported = [tf for tf in timeframes if tf in ("1h", "4h")]
    if not supported:
        wait = seconds_until_next_close(3600, offset=offset, phase_offset_seconds=1800, now_ts=now)
        return wait, int(now + wait - offset), list(timeframes)

    candidates: dict[int, list[str]] = {}
    for day_delta in range(0, 10):
        day_date = (dt_now_ny + datetime.timedelta(days=day_delta)).date()
        for tf in supported:
            for hh, mm in _nyse_session_close_times_et(day_date, tf):
                close_dt_ny = datetime.datetime(day_date.year, day_date.month, day_date.day, hh, mm, 0, tzinfo=ny_tz)
                close_ts_utc = int(close_dt_ny.astimezone(datetime.timezone.utc).timestamp())
                poll_ts = close_ts_utc + offset
                if poll_ts > now:
                    candidates.setdefault(close_ts_utc, []).append(tf)

    if not candidates:
        wait = seconds_until_next_close(3600, offset=offset, phase_offset_seconds=1800, now_ts=now)
        return wait, int(now + wait - offset), supported

    next_close_ts = min(candidates.keys())
    wait_sec = max(0.0, (next_close_ts + offset) - now)
    return wait_sec, next_close_ts, sorted(set(candidates[next_close_ts]), key=lambda x: TF_SECONDS.get(x, 3600))


def seconds_until_next_close(
    tf_seconds: int,
    offset: int = 5,
    phase_offset_seconds: int = 0,
    now_ts: Optional[float] = None,
) -> float:
    """
    Returns seconds to sleep until the next candle boundary + offset.
    If now_ts is inside the [last_boundary, last_boundary + offset) settle window
    (elapsed < offset), returns (offset - elapsed) so the due poll is NEVER skipped.
    Supports phase_offset_seconds (e.g., 1800s for :30 offset grids).
    """
    now = time.time() if now_ts is None else float(now_ts)
    elapsed = (now - phase_offset_seconds) % tf_seconds
    if elapsed < offset:
        return offset - elapsed
    remaining = tf_seconds - elapsed
    return remaining + offset


# =============================================================================
# SECTION 10: WEB DASHBOARD & EMBEDDED SERVER (aiohttp.web)
# =============================================================================

HTML_DASHBOARD = r"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Bảng Chỉ Báo Tài Chính Tự Động - Quant Dashboard</title>
  <!-- TradingView Lightweight Charts v4 (Canvas 60fps, ~45KB gzipped, Apache 2.0) -->
  <script src="https://unpkg.com/lightweight-charts@4.1.3/dist/lightweight-charts.standalone.production.js"></script>
  <style>
    :root {
      --bg: #090d16;
      --card-bg: #111827;
      --card-border: #1f293d;
      --text: #f8fafc;
      --text-muted: #94a3b8;
      --accent: #3b82f6;
      --green: #10b981;
      --green-glow: rgba(16, 185, 129, 0.2);
      --red: #ef4444;
      --red-glow: rgba(239, 68, 68, 0.2);
      --gold: #f59e0b;
      --purple: #8b5cf6;
      --cyan: #06b6d4;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background-color: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      padding: 16px 20px;
      line-height: 1.5;
    }
    .container { max-width: 1320px; margin: 0 auto; }

    /* Header */
    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 16px;
      border-bottom: 1px solid var(--card-border);
      margin-bottom: 18px;
      gap: 12px;
    }
    .brand { display: flex; align-items: center; gap: 12px; }
    .brand-icon {
      width: 40px; height: 40px;
      background: linear-gradient(135deg, #2563eb, #7c3aed);
      border-radius: 10px;
      display: flex; align-items: center; justify-content: center;
      font-size: 1.25rem;
    }
    .brand-title h1 { font-size: 1.25rem; font-weight: 700; letter-spacing: -0.01em; }
    .brand-title p { font-size: 0.8rem; color: var(--text-muted); }
    .header-actions { display: flex; align-items: center; gap: 12px; }
    .status-badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 12px;
      border-radius: 9999px;
      font-size: 0.75rem;
      font-weight: 600;
      background: rgba(16, 185, 129, 0.12);
      color: var(--green);
      border: 1px solid rgba(16, 185, 129, 0.3);
    }
    .pulse-dot {
      width: 8px; height: 8px;
      border-radius: 50%;
      background: var(--green);
      box-shadow: 0 0 8px var(--green);
      animation: pulse 2s infinite;
    }
    @keyframes pulse {
      0% { opacity: 1; transform: scale(1); }
      50% { opacity: 0.3; transform: scale(0.9); }
      100% { opacity: 1; transform: scale(1); }
    }
    .btn-config {
      background: #1e293b;
      color: var(--text);
      border: 1px solid var(--card-border);
      padding: 6px 14px;
      border-radius: 8px;
      font-size: 0.8rem;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      transition: background 0.2s;
    }
    .btn-config:hover { background: #334155; }

    /* Control Tabs */
    .controls-bar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      padding: 10px 16px;
      border-radius: 12px;
      margin-bottom: 18px;
      gap: 12px;
    }
    .tabs-group { display: flex; align-items: center; gap: 8px; }
    .group-label { font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-muted); font-weight: 600; margin-right: 4px; }
    .tab-btn {
      background: rgba(255, 255, 255, 0.04);
      color: var(--text-muted);
      border: 1px solid transparent;
      padding: 6px 14px;
      border-radius: 8px;
      font-size: 0.85rem;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      transition: all 0.2s;
    }
    .tab-btn:hover { color: var(--text); background: rgba(255, 255, 255, 0.08); }
    .tab-btn.active {
      background: #2563eb;
      color: #fff;
      border-color: #3b82f6;
      box-shadow: 0 0 12px rgba(37, 99, 235, 0.4);
    }

    /* Main Grid: Chart & Composite Gauge */
    .main-grid {
      display: grid;
      grid-template-columns: 2fr 1fr;
      gap: 18px;
      margin-bottom: 20px;
    }
    @media (max-width: 1024px) {
      .main-grid { grid-template-columns: 1fr; }
    }

    .card {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }
    .card-header {
      padding: 14px 18px;
      border-bottom: 1px solid var(--card-border);
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .card-title {
      font-size: 0.95rem;
      font-weight: 700;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .card-body { padding: 16px 18px; flex: 1; position: relative; }

    /* Chart Container */
    #chartContainer {
      width: 100%;
      height: 380px;
      position: relative;
    }
    .chart-legend {
      position: absolute;
      top: 10px;
      left: 14px;
      z-index: 10;
      font-size: 0.78rem;
      background: rgba(15, 23, 42, 0.85);
      backdrop-filter: blur(4px);
      padding: 6px 12px;
      border-radius: 6px;
      border: 1px solid rgba(255, 255, 255, 0.08);
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
    }
    .legend-val { font-weight: 700; color: #fff; }

    /* Composite Gauge */
    .gauge-card-body {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      text-align: center;
      padding: 20px 16px;
    }
    .gauge-score-display {
      font-size: 3.2rem;
      font-weight: 800;
      line-height: 1;
      margin-bottom: 6px;
      letter-spacing: -0.02em;
    }
    .gauge-badge {
      display: inline-block;
      padding: 6px 16px;
      border-radius: 9999px;
      font-size: 0.95rem;
      font-weight: 700;
      margin-bottom: 14px;
      letter-spacing: 0.02em;
    }
    .gauge-bar-track {
      width: 100%;
      height: 14px;
      background: #1e293b;
      border-radius: 9999px;
      position: relative;
      margin: 12px 0 18px 0;
      overflow: hidden;
    }
    .gauge-bar-gradient {
      width: 100%;
      height: 100%;
      background: linear-gradient(to right, #ef4444 0%, #f97316 25%, #eab308 50%, #10b981 75%, #06b6d4 100%);
    }
    .gauge-needle {
      position: absolute;
      top: -3px;
      bottom: -3px;
      width: 4px;
      background: #ffffff;
      box-shadow: 0 0 8px #ffffff;
      border-radius: 2px;
      transition: left 0.4s ease;
    }
    .gauge-explanation {
      font-size: 0.88rem;
      color: var(--text-muted);
      line-height: 1.5;
      margin-bottom: 18px;
      padding: 10px 14px;
      background: rgba(255, 255, 255, 0.02);
      border-radius: 8px;
      border: 1px solid rgba(255, 255, 255, 0.04);
      width: 100%;
    }
    .gauge-components {
      width: 100%;
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
      text-align: center;
      border-top: 1px solid var(--card-border);
      padding-top: 14px;
    }
    .component-item small { font-size: 0.7rem; color: var(--text-muted); display: block; }
    .component-item span { font-size: 0.82rem; font-weight: 700; }

    /* Trade Advice Card Styles */
    .advice-card-body {
      padding: 16px 18px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .advice-header-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px;
    }
    .advice-action-badge {
      font-size: 1.35rem;
      font-weight: 800;
      letter-spacing: 0.05em;
      padding: 6px 20px;
      border-radius: 8px;
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }
    .action-buy {
      background: #10b981;
      color: #ffffff;
      box-shadow: 0 0 16px rgba(16, 185, 129, 0.4);
    }
    .action-sell {
      background: #ef4444;
      color: #ffffff;
      box-shadow: 0 0 16px rgba(239, 68, 68, 0.4);
    }
    .action-wait {
      background: #f59e0b;
      color: #0f172a;
      box-shadow: 0 0 16px rgba(245, 158, 11, 0.4);
    }
    .advice-conf-box {
      display: flex;
      flex-direction: column;
      align-items: flex-end;
      gap: 4px;
    }
    .advice-conf-label {
      font-size: 0.8rem;
      font-weight: 700;
      color: var(--text-muted);
    }
    .advice-conf-bar-track {
      width: 100px;
      height: 6px;
      background: #1e293b;
      border-radius: 9999px;
      overflow: hidden;
    }
    .advice-conf-bar-fill {
      height: 100%;
      background: linear-gradient(90deg, #3b82f6, #10b981);
      border-radius: 9999px;
      transition: width 0.3s ease;
    }
    .trade-levels-grid {
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 10px;
    }
    @media (max-width: 640px) {
      .trade-levels-grid { grid-template-columns: 1fr; }
    }
    .level-card {
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .level-title {
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--text-muted);
      font-weight: 700;
    }
    .level-value-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }
    .level-value {
      font-size: 0.95rem;
      font-weight: 700;
      color: #fff;
    }
    .btn-copy-mini {
      background: rgba(255, 255, 255, 0.08);
      border: 1px solid rgba(255, 255, 255, 0.12);
      color: var(--text-muted);
      border-radius: 4px;
      padding: 2px 6px;
      font-size: 0.7rem;
      cursor: pointer;
      transition: all 0.2s;
    }
    .btn-copy-mini:hover {
      background: var(--accent);
      color: #fff;
      border-color: var(--accent);
    }
    .level-sub {
      font-size: 0.72rem;
      color: var(--text-muted);
      line-height: 1.3;
    }
    .wait-box {
      background: rgba(245, 158, 11, 0.08);
      border: 1px dashed rgba(245, 158, 11, 0.3);
      border-radius: 8px;
      padding: 14px 16px;
      color: #f59e0b;
      font-size: 0.85rem;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .sl-rule-box {
      background: rgba(16, 185, 129, 0.08);
      border: 1px solid rgba(16, 185, 129, 0.25);
      border-radius: 8px;
      padding: 10px 12px;
      font-size: 0.78rem;
      color: #d1fae5;
      line-height: 1.4;
      display: flex;
      align-items: flex-start;
      gap: 8px;
    }
    .reasoning-box {
      background: rgba(15, 23, 42, 0.6);
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 12px 14px;
    }
    .reasoning-title {
      font-size: 0.78rem;
      font-weight: 700;
      color: var(--text-muted);
      margin-bottom: 8px;
      text-transform: uppercase;
      letter-spacing: 0.03em;
    }
    .reasoning-list {
      list-style: none;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .reasoning-item {
      font-size: 0.82rem;
      line-height: 1.4;
      display: flex;
      align-items: flex-start;
      gap: 6px;
    }
    .reasoning-item.warn {
      color: #f59e0b;
    }
    .reasoning-item.ok {
      color: #10b981;
    }
    .reasoning-item.info {
      color: var(--text);
    }
    .advice-disclaimer {
      font-size: 0.72rem;
      color: #94a3b8;
      border-top: 1px solid rgba(255, 255, 255, 0.06);
      padding-top: 8px;
      line-height: 1.4;
    }
    /* Multi-tier TP Container for Swing Mode */
    .swing-tp-container {
      background: rgba(15, 23, 42, 0.7);
      border: 1px solid rgba(59, 130, 246, 0.25);
      border-radius: 8px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .swing-tp-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 0.8rem;
      font-weight: 700;
      color: #93c5fd;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      padding-bottom: 6px;
    }
    .leverage-badge {
      background: rgba(59, 130, 246, 0.15);
      border: 1px solid rgba(59, 130, 246, 0.3);
      color: #60a5fa;
      font-size: 0.72rem;
      padding: 2px 8px;
      border-radius: 9999px;
    }
    .tp-table {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .tp-row {
      display: grid;
      grid-template-columns: 1.4fr 1.3fr 1.3fr 0.7fr auto;
      align-items: center;
      gap: 6px;
      padding: 8px 10px;
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.05);
      border-radius: 6px;
      font-size: 0.8rem;
    }
    @media (max-width: 640px) {
      .tp-row {
        grid-template-columns: 1fr 1fr;
        gap: 8px;
      }
    }
    .tp-row .tp-label { font-weight: 700; color: #f1f5f9; }
    .tp-row .tp-price { font-weight: 700; color: #34d399; font-family: monospace; }
    .tp-row .tp-price small { color: var(--text-muted); font-size: 0.72rem; margin-left: 2px; }
    .tp-row .tp-margin-profit { color: #60a5fa; font-weight: 700; }
    .tp-row .tp-holding { color: var(--text-muted); font-size: 0.72rem; }
    .feasibility-box {
      font-size: 0.78rem;
      line-height: 1.4;
      padding: 8px 10px;
      background: rgba(16, 185, 129, 0.08);
      border-left: 3px solid #10b981;
      border-radius: 4px;
      color: #d1fae5;
    }
    .feasibility-box.warn {
      background: rgba(245, 158, 11, 0.08);
      border-left-color: #f59e0b;
      color: #fef3c7;
    }
    .tp-explanation-note {
      font-size: 0.72rem;
      color: #94a3b8;
      line-height: 1.4;
      background: rgba(255, 255, 255, 0.02);
      border-radius: 4px;
      padding: 6px 8px;
    }
    .copy-toast {
      position: fixed;
      bottom: 24px;
      right: 24px;
      background: #10b981;
      color: #fff;
      padding: 8px 16px;
      border-radius: 6px;
      font-size: 0.82rem;
      font-weight: 600;
      box-shadow: 0 4px 12px rgba(0,0,0,0.3);
      z-index: 999;
      opacity: 0;
      transform: translateY(10px);
      transition: all 0.2s ease;
      pointer-events: none;
    }
    .copy-toast.show {
      opacity: 1;
      transform: translateY(0);
    }

    /* Tables & Plain Language Badges */
    .table-responsive { width: 100%; overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; text-align: left; }
    th {
      background: rgba(255, 255, 255, 0.02);
      color: var(--text-muted);
      font-size: 0.75rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      padding: 12px 16px;
      border-bottom: 1px solid var(--card-border);
    }
    td {
      padding: 12px 16px;
      font-size: 0.88rem;
      border-bottom: 1px solid rgba(255, 255, 255, 0.04);
    }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: rgba(255, 255, 255, 0.02); }

    .tag-status {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 6px;
      font-size: 0.8rem;
      font-weight: 600;
    }
    .status-safe { background: rgba(16, 185, 129, 0.15); color: var(--green); border: 1px solid rgba(16, 185, 129, 0.3); }
    .status-warning { background: rgba(239, 68, 68, 0.15); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.3); }
    .status-neutral { background: rgba(245, 158, 11, 0.15); color: var(--gold); border: 1px solid rgba(245, 158, 11, 0.3); }
    .status-calm { background: rgba(148, 163, 184, 0.15); color: var(--text-muted); border: 1px solid rgba(148, 163, 184, 0.2); }

    /* Tooltip Glossary */
    .has-tip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      cursor: help;
      position: relative;
    }
    .tip-icon {
      font-size: 0.75rem;
      color: var(--text-muted);
      border-radius: 50%;
      border: 1px solid var(--text-muted);
      width: 13px; height: 13px;
      display: inline-flex; align-items: center; justify-content: center;
    }
    .tip-box {
      display: none;
      position: absolute;
      bottom: calc(100% + 8px);
      left: 50%;
      transform: translateX(-50%);
      width: 240px;
      background: #1e293b;
      color: #f1f5f9;
      font-size: 0.75rem;
      font-weight: normal;
      line-height: 1.4;
      padding: 10px 12px;
      border-radius: 8px;
      border: 1px solid rgba(255, 255, 255, 0.1);
      box-shadow: 0 10px 25px rgba(0,0,0,0.5);
      z-index: 100;
      pointer-events: none;
      text-transform: none;
    }
    .has-tip:hover .tip-box { display: block; }

    /* Signals Story Feed */
    .signals-box {
      max-height: 380px;
      overflow-y: auto;
      padding: 12px 16px;
    }
    .story-item {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      padding: 12px 14px;
      border-radius: 8px;
      margin-bottom: 8px;
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.05);
      gap: 10px;
      transition: background 0.15s;
    }
    .story-item:hover { background: rgba(255, 255, 255, 0.04); }
    .story-left { display: flex; align-items: center; gap: 10px; flex: 1; min-width: 260px; }
    .story-icon { font-size: 1.25rem; }
    .story-text { font-size: 0.88rem; line-height: 1.4; }
    .story-meta { display: flex; align-items: center; gap: 12px; font-size: 0.8rem; color: var(--text-muted); }
    .conf-tag {
      padding: 2px 8px;
      border-radius: 4px;
      font-size: 0.72rem;
      font-weight: 700;
      letter-spacing: 0.02em;
    }
    .conf-high { background: rgba(16, 185, 129, 0.15); color: var(--green); border: 1px solid rgba(16, 185, 129, 0.3); }
    .conf-mid { background: rgba(245, 158, 11, 0.15); color: var(--gold); border: 1px solid rgba(245, 158, 11, 0.3); }
    .conf-alert { background: rgba(239, 68, 68, 0.15); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.3); }

    /* Modal */
    .modal-backdrop {
      display: none;
      position: fixed;
      top: 0; left: 0; right: 0; bottom: 0;
      background: rgba(0, 0, 0, 0.75);
      z-index: 200;
      align-items: center;
      justify-content: center;
    }
    .modal-card {
      background: #111827;
      border: 1px solid var(--card-border);
      border-radius: 12px;
      width: 90%;
      max-width: 480px;
      padding: 24px;
      box-shadow: 0 20px 40px rgba(0,0,0,0.6);
    }
    .modal-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 18px; }
    .modal-title { font-size: 1.1rem; font-weight: 700; }
    .modal-close { background: none; border: none; color: var(--text-muted); font-size: 1.25rem; cursor: pointer; }
    .form-group { margin-bottom: 14px; }
    .form-group label { display: block; font-size: 0.8rem; color: var(--text-muted); margin-bottom: 6px; }
    .form-input {
      width: 100%;
      background: #1e293b;
      border: 1px solid #334155;
      padding: 8px 12px;
      border-radius: 6px;
      color: #fff;
      font-size: 0.85rem;
    }
    /* Performance Tracker Styles */
    .perf-disclaimer {
      background: rgba(245, 158, 11, 0.08);
      border-left: 4px solid var(--gold);
      padding: 10px 14px;
      border-radius: 6px;
      font-size: 0.8rem;
      color: #fef3c7;
      margin-bottom: 16px;
      line-height: 1.5;
    }
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 12px;
      margin-bottom: 20px;
    }
    .kpi-card {
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid var(--card-border);
      border-radius: 10px;
      padding: 14px 16px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .kpi-label {
      font-size: 0.75rem;
      color: var(--text-muted);
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }
    .kpi-val {
      font-size: 1.45rem;
      font-weight: 700;
      color: var(--text);
    }
    .kpi-sub {
      font-size: 0.72rem;
      color: var(--text-muted);
    }
    .val-green { color: var(--green) !important; }
    .val-yellow { color: var(--gold) !important; }
    .val-red { color: var(--red) !important; }
    .val-muted { color: var(--text-muted) !important; }

    .perf-filter-bar {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      margin-bottom: 14px;
      padding: 8px 12px;
      background: rgba(255, 255, 255, 0.02);
      border-radius: 8px;
    }
    .perf-filter-label {
      font-size: 0.75rem;
      color: var(--text-muted);
      margin-right: 4px;
    }
    .perf-filter-btn {
      background: #1e293b;
      color: var(--text-muted);
      border: 1px solid var(--card-border);
      padding: 4px 10px;
      border-radius: 6px;
      font-size: 0.75rem;
      cursor: pointer;
      transition: all 0.2s;
    }
    .perf-filter-btn.active, .perf-filter-btn:hover {
      background: var(--accent);
      color: #fff;
      border-color: var(--accent);
    }

    .svg-equity-container {
      width: 100%;
      height: 220px;
      background: rgba(0, 0, 0, 0.2);
      border-radius: 8px;
      border: 1px solid var(--card-border);
      position: relative;
      margin-bottom: 20px;
      overflow: hidden;
    }
    .svg-equity-container svg {
      width: 100%;
      height: 100%;
      display: block;
    }
    .status-badge-track {
      padding: 3px 8px;
      border-radius: 4px;
      font-size: 0.72rem;
      font-weight: 600;
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }
  </style>
</head>
<body>
  <div class="container">
    <!-- Header -->
    <header>
      <div class="brand">
        <div class="brand-icon">📈</div>
        <div class="brand-title">
          <h1>Chỉ Báo Thị Trường Tự Động</h1>
          <p>Hệ thống giám sát định lượng thời gian thực — Dành cho mọi nhà đầu tư</p>
        </div>
      </div>
      <div class="header-actions">
        <div class="status-badge">
          <div class="pulse-dot"></div>
          <span id="systemStatusLabel">HỆ THỐNG ONLINE</span>
        </div>
        <button class="btn-config" onclick="openConfigModal()">⚙️ Cấu hình</button>
      </div>
    </header>

    <!-- Controls Bar -->
    <div class="controls-bar">
      <div class="tabs-group">
        <span class="group-label">Tài sản:</span>
        <button class="tab-btn active" id="btnAssetBTC" onclick="selectAsset('BTC')">₿ Bitcoin (BTC)</button>
        <button class="tab-btn" id="btnAssetETH" onclick="selectAsset('ETH')">🔷 Ethereum (ETH)</button>
        <button class="tab-btn" id="btnAssetXAU" onclick="selectAsset('XAU')">🟡 Vàng (XAU)</button>
        <button class="tab-btn" id="btnAssetXAG" onclick="selectAsset('XAG')">⚪ Bạc (XAG)</button>
        <button class="tab-btn" id="btnAssetWTI" onclick="selectAsset('WTI')">🛢️ Dầu WTI (WTI)</button>
        <button class="tab-btn" id="btnAssetBRENT" onclick="selectAsset('BRENT')">🛢️ Dầu Brent (BRENT)</button>
      </div>
      <div class="tabs-group">
        <span class="group-label">Khung giờ:</span>
        <button class="tab-btn" id="btnTf15m" style="display:none;" onclick="selectTimeframe('15m')">15 Phút (Ngắn hạn)</button>
        <button class="tab-btn active" id="btnTf1h" onclick="selectTimeframe('1h')">1 Giờ (Trung hạn)</button>
        <button class="tab-btn" id="btnTf4h" onclick="selectTimeframe('4h')">4 Giờ (Swing)</button>
      </div>
    </div>

    <!-- Main Grid: Chart & Composite Signal Gauge -->
    <div class="main-grid">
      <!-- Candlestick Chart -->
      <div class="card">
        <div class="card-header">
          <div class="card-title">
            <span>📊 Biểu Đồ Nến Trực Quan</span>
            <span id="activeChartTitle" style="color:var(--accent);font-size:0.85rem;">[BTC · 15m]</span>
          </div>
          <div style="font-size:0.75rem;color:var(--text-muted);">
            🟡 EMA 20 &nbsp;|&nbsp; 🔵 EMA 50 &nbsp;|&nbsp; 🟣 Bollinger
          </div>
        </div>
        <div class="card-body">
          <div class="chart-legend" id="chartLegend">
            <span>Giá: <span class="legend-val" id="legPrice">--</span></span>
            <span>Mở: <span class="legend-val" id="legOpen">--</span></span>
            <span>Cao: <span class="legend-val" id="legHigh">--</span></span>
            <span>Thấp: <span class="legend-val" id="legLow">--</span></span>
          </div>
          <div id="chartContainer"></div>
        </div>
      </div>

      <!-- Right Column: Gauge & Trade Advice -->
      <div style="display:flex; flex-direction:column; gap:18px;">
        <!-- Composite Signal Gauge -->
        <div class="card">
          <div class="card-header">
            <div class="card-title">
              <span>🧭 Thước Đo Tâm Lý Thị Trường</span>
            </div>
            <div class="has-tip">
              <span class="tip-icon">ℹ</span>
              <div class="tip-box">
                Chỉ số tổng hợp từ 3 tín hiệu kỹ thuật (Xu hướng 40%, Sức mua 35%, Biên độ 25%). Điểm càng cao phe mua càng áp đảo, điểm càng thấp phe bán càng chiếm ưu thế.
              </div>
            </div>
          </div>
          <div class="gauge-card-body">
            <div class="gauge-score-display" id="gaugeScore">50</div>
            <div class="gauge-badge" id="gaugeBadge" style="background:rgba(234,179,8,0.15);color:#eab308;border:1px solid rgba(234,179,8,0.3);">
              ⚖️ TRUNG LẬP
            </div>
            <p style="font-size:0.75rem; color:var(--text-muted); margin: 6px 0 10px 0; text-align:center; line-height:1.4;">
              ℹ️ Đây là chỉ số tâm lý thị trường tổng quát. Xem khuyến nghị hành động cụ thể kèm độ tin cậy riêng ở khung <strong>"Khuyến Nghị Giao Dịch"</strong> bên dưới.
            </p>
            <div class="gauge-bar-track">
              <div class="gauge-bar-gradient"></div>
              <div class="gauge-needle" id="gaugeNeedle" style="left:50%;"></div>
            </div>
            <div class="gauge-explanation" id="gaugeExplanation">
              Thị trường đang ở trạng thái cân bằng. Lực mua và lực bán giằng co, chưa rõ xu hướng bứt phá.
            </div>
            <div class="gauge-components">
              <div class="component-item">
                <small>Xu Hướng (EMA)</small>
                <span id="compEma">--</span>
              </div>
              <div class="component-item">
                <small>Sức Mua (RSI)</small>
                <span id="compRsi">--</span>
              </div>
              <div class="component-item">
                <small>Vị Trí Dải (BB)</small>
                <span id="compBb">--</span>
              </div>
            </div>
          </div>
        </div>

        <!-- 🎯 Khuyến Nghị Giao Dịch (Card Mới) -->
        <div class="card" id="cardTradeAdvice">
          <div class="card-header">
            <div class="card-title">
              <span>🎯 Khuyến Nghị Giao Dịch</span>
              <span id="adviceAssetBadge" style="color:var(--accent);font-size:0.8rem;">[BTC · 15m]</span>
            </div>
            <div class="has-tip">
              <span class="tip-icon">ℹ</span>
              <div class="tip-box">
                Hệ thống tự động đối chiếu đa khung thời gian (Confluence Engine) giữa EMA Trend, RSI, Bollinger Bands và tín hiệu cảnh báo để gợi ý hành động cụ thể.
              </div>
            </div>
          </div>
          <div class="advice-card-body">
            <!-- Action & Confidence -->
            <div class="advice-header-row">
              <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
                <div id="adviceActionBadge" class="advice-action-badge action-wait">
                  <span id="adviceActionText">WAIT</span>
                </div>
                <span id="adviceMetaBadge" class="leverage-badge" style="display:none;">⚡ Đòn bẩy x5 · Ký quỹ 15% (X5-DCA)</span>
              </div>
              <div class="advice-conf-box">
                <div class="advice-conf-label" style="display:flex; align-items:center; justify-content:flex-end; gap:4px;">
                  <span id="adviceConfLabel">Độ tin cậy: Thấp (0/5)</span>
                  <span class="has-tip" style="cursor:help;">
                    <span class="tip-icon" style="width:13px; height:13px; font-size:0.7rem;">ℹ</span>
                    <div class="tip-box" style="right:0; left:auto; transform:none; width:250px;">
                      Độ tin cậy được tính từ số lượng yếu tố kỹ thuật (Xu hướng, RSI, Vị trí dải giá, Tín hiệu mâu thuẫn, Đa khung thời gian) đang đồng thuận với nhau. Đây là thang đo RIÊNG, khác với Thước Đo Tâm Lý Thị Trường ở trên, nhưng cả hai đều phản ánh cùng một xu hướng thị trường.
                    </div>
                  </span>
                </div>
                <div class="advice-conf-bar-track">
                  <div class="advice-conf-bar-fill" id="adviceConfBar" style="width: 20%;"></div>
                </div>
              </div>
            </div>

            <!-- Entry / DCA Trigger / Liq Proxy / Take Profit (Ẩn nếu WAIT) -->
            <div id="adviceLevelsGrid" class="trade-levels-grid" style="display:none;">
              <div class="level-card">
                <span class="level-title">📍 Điểm Vào (Entry)</span>
                <div class="level-value-row">
                  <span class="level-value" id="adviceEntryVal">--</span>
                  <button class="btn-copy-mini" onclick="copyValue('adviceEntryVal')">📋 Copy</button>
                </div>
                <span class="level-sub" id="adviceEntrySub">Vào ngay</span>
              </div>
              <div class="level-card">
                <span class="level-title" style="color:#60a5fa;">🔄 Ngưỡng DCA (-80% Margin)</span>
                <div class="level-value-row">
                  <span class="level-value" id="adviceDcaVal">--</span>
                  <button class="btn-copy-mini" onclick="copyValue('adviceDcaVal')">📋 Copy</button>
                </div>
                <span class="level-sub" id="adviceDcaSub">Nhồi +25% notional khi lỗ -80% ký quỹ</span>
              </div>
              <div class="level-card">
                <span class="level-title" style="color:#f87171;">⚠️ Thanh Lý Proxy (-97.5%)</span>
                <div class="level-value-row">
                  <span class="level-value" id="adviceLiqVal">--</span>
                  <button class="btn-copy-mini" onclick="copyValue('adviceLiqVal')">📋 Copy</button>
                </div>
                <span class="level-sub" id="adviceLiqSub">Ngưỡng thanh lý tham chiếu (-97.5% ký quỹ)</span>
              </div>
              <div class="level-card">
                <span class="level-title" style="color:#34d399;">🎯 Chốt Lời (TP1 / TP2 / TP3)</span>
                <div class="level-value-row">
                  <span class="level-value" id="adviceTp1Val">--</span>
                  <button class="btn-copy-mini" onclick="copyValue('adviceTp1Val')">📋 Copy</button>
                </div>
                <span class="level-sub" id="adviceTp2Sub">TP1 +5% · TP2 +7.5% · TP3 +10% (x5)</span>
              </div>
            </div>

            <!-- Cơ chế SL X5-DCA: Breakeven sau TP1 -->
            <div id="adviceSlRuleBox" class="sl-rule-box" style="display:none;">
              <span>🛡️</span>
              <div>
                <strong>Cơ chế SL:</strong>
                <span id="adviceSlRuleText">Chưa đặt SL cứng trước TP1 · Tự động dời SL về giá vốn bình quân khi chốt TP1</span>
              </div>
            </div>

            <!-- Multi-Tier TP Table cho Swing Mode (1h/4h) -->
            <div id="adviceSwingTpBox" class="swing-tp-container" style="display:none;">
              <div class="swing-tp-header">
                <span>🎯 Mục Tiêu Chốt Lời Đa Tầng (Multi-Tier TP)</span>
                <span class="leverage-badge">⚡ Lãi tính trên Vốn Ký Quỹ</span>
              </div>
              <div class="tp-table" id="adviceTpTable">
                <!-- Rendered dynamically -->
              </div>
              <div class="feasibility-box" id="adviceFeasibilityBox"></div>
              <div class="tp-explanation-note">
                ⚠️ <strong>Lưu ý quan trọng:</strong> Cột "% Lãi trên vốn ký quỹ" đã nhân đòn bẩy x5. Đây KHÔNG phải % biến động giá thực tế của tài sản (chỉ cần di chuyển 1%–2% là đạt mục tiêu 5%–10% lãi).
              </div>
            </div>

            <!-- Thông điệp khi WAIT -->
            <div id="adviceWaitMessage" class="wait-box">
              <span>⏸</span>
              <span>Chưa có điểm vào lệnh phù hợp lúc này — hệ thống đang chờ tín hiệu rõ ràng hơn.</span>
            </div>

            <!-- Reasoning Checklist -->
            <div class="reasoning-box">
              <div class="reasoning-title">📋 Vì sao có khuyến nghị này?</div>
              <ul class="reasoning-list" id="adviceReasoningList">
                <li class="reasoning-item info"><span>ℹ️</span><span>Đang tải phân tích định lượng...</span></li>
              </ul>
            </div>

            <!-- Disclaimer -->
            <div class="advice-disclaimer">
              ⚠️ Đây là khuyến nghị dựa trên thuật toán kỹ thuật, không phải lời khuyên đầu tư. Bạn tự chịu trách nhiệm với quyết định của mình.
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Table: Live Indicators Overview -->
    <div class="card" style="margin-bottom:20px;">
      <div class="card-header">
        <div class="card-title">
          <span>📋 Bảng Theo Dõi Sức Khỏe Thị Trường (Diễn giải ngôn ngữ đời thường)</span>
        </div>
        <div style="font-size:0.75rem;color:var(--text-muted);">
          Cập nhật tự động mỗi 3 giây
        </div>
      </div>
      <div class="table-responsive">
        <table>
          <thead>
            <tr>
              <th>Tài sản</th>
              <th>Khung giờ</th>
              <th>Giá hiện tại</th>
              <th>
                <span class="has-tip">
                  Sức Mua / Bán <span class="tip-icon">ℹ</span>
                  <div class="tip-box">Đo lường thị trường có đang bị mua quá đà (dễ đảo chiều giảm) hay bán tháo quá mức (dễ hồi phục).</div>
                </span>
              </th>
              <th>
                <span class="has-tip">
                  Xu Hướng Chính <span class="tip-icon">ℹ</span>
                  <div class="tip-box">Đánh giá phe nào đang làm chủ cuộc chơi: Phe mua (Tăng) hay Phe bán (Giảm).</div>
                </span>
              </th>
              <th>
                <span class="has-tip">
                  Dải Biến Động <span class="tip-icon">ℹ</span>
                  <div class="tip-box">Biên độ giá chạy thông thường. Vượt ra khỏi biên cảnh báo giá đang biến động dị thường.</div>
                </span>
              </th>
              <th>
                <span class="has-tip">
                  Mức Độ Rung Lắc <span class="tip-icon">ℹ</span>
                  <div class="tip-box">Biên độ giật sóng của giá. Cao là thị trường bão tố giật mạnh, Thấp là sóng êm đềm.</div>
                </span>
              </th>
            </tr>
          </thead>
          <tbody id="indicatorsTbody">
            <tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px;">Đang nạp dữ liệu thị trường...</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Live Signals Story Feed -->
    <div class="card">
      <div class="card-header">
        <div class="card-title">
          <span>🔔 Dòng Tín Hiệu & Câu Chuyện Thị Trường</span>
        </div>
        <span style="font-size:0.8rem;color:var(--text-muted);" id="signalsCountBadge">0 tín hiệu</span>
      </div>
      <div class="signals-box" id="signalsFeedBox">
        <div style="text-align:center;color:var(--text-muted);padding:30px;">
          Chưa có tín hiệu bất thường. Hệ thống đang theo dõi 24/7...
        </div>
      </div>
    </div>

    <!-- SECTION: HIỆU SUẤT ĐỀ XUẤT (PAPER-TRACKING) -->
    <div class="card" id="cardPerformanceTracker">
      <div class="card-header">
        <div class="card-title">
          <span id="perfCardTitle">📊 Hiệu Suất Đề Xuất (Paper-Tracking Forward-Test)</span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;">
          <span id="sampleWarningBadge" class="status-badge" style="background:rgba(245,158,11,0.12);color:var(--gold);border-color:rgba(245,158,11,0.3);display:none;">⚠️ Chưa đủ dữ liệu</span>
          <span style="font-size:0.8rem;color:var(--text-muted);" id="perfLastUpdated">--</span>
        </div>
      </div>

      <!-- 11.1 Disclaimer -->
      <div class="perf-disclaimer" id="paperDisclaimerBox">
        ⚠️ <strong>Lưu ý quan trọng:</strong> Đây là kết quả theo dõi giả lập dựa trên nến OHLC đã đóng. Chưa bao gồm spread, phí giao dịch, funding, swap và trượt giá thực tế. Không phải cam kết lợi nhuận hoặc lời khuyên đầu tư.
      </div>
      <div class="perf-disclaimer" id="liveExchangeInfoBar" style="display:none;border-color:rgba(16,185,129,0.35);background:rgba(16,185,129,0.08);color:#a7f3d0;">
        ✅ <strong>Dữ liệu thực tế OKX V5 Private API:</strong> Hiển thị trực tiếp vị thế đang mở, lệnh Limit/TP/SL đang treo, số dư ví và lịch sử đóng từ sàn OKX (tối đa 100 vị thế đã đóng gần nhất). Đã ẩn toàn bộ lệnh giả lập Paper Simulator.
      </div>
      <div class="perf-disclaimer" id="liveDriftAlert" style="display:none;margin-top:8px;border-color:rgba(239,68,68,0.45);background:rgba(239,68,68,0.12);color:#fca5a5;"></div>
      <div class="perf-disclaimer" id="livePerfErrorBanner" style="display:none;margin-top:8px;border-color:rgba(239,68,68,0.45);background:rgba(239,68,68,0.12);color:#fca5a5;"></div>
      <div id="executionSummaryBar" class="perf-disclaimer" style="display:none;margin-top:8px;border-color:rgba(56,189,248,0.3);background:rgba(56,189,248,0.06);">
        <strong>⚙️ Execution Gateway:</strong>
        <span id="execSumMode">--</span> ·
        <span id="execSumSlots">Slots: --</span> ·
        <span id="execSumCounts">Intents: --</span>
        <span id="execSumSync" style="color:var(--text-muted);"></span>
        <div id="execSumErr" style="margin-top:4px;color:var(--red);display:none;"></div>
      </div>

      <!-- Filters -->
      <div class="perf-filter-bar">
        <span class="perf-filter-label">Tài sản:</span>
        <button class="perf-filter-btn active" data-filter="asset" data-val="ALL" onclick="setPerfFilter('asset', 'ALL')">Tất cả</button>
        <button class="perf-filter-btn" data-filter="asset" data-val="BTC" onclick="setPerfFilter('asset', 'BTC')">BTC</button>
        <button class="perf-filter-btn" data-filter="asset" data-val="ETH" onclick="setPerfFilter('asset', 'ETH')">ETH</button>
        <button class="perf-filter-btn" data-filter="asset" data-val="XAU" onclick="setPerfFilter('asset', 'XAU')">XAU</button>
        <button class="perf-filter-btn" data-filter="asset" data-val="XAG" onclick="setPerfFilter('asset', 'XAG')">XAG</button>
        <button class="perf-filter-btn" data-filter="asset" data-val="WTI" onclick="setPerfFilter('asset', 'WTI')">WTI</button>
        <button class="perf-filter-btn" data-filter="asset" data-val="BRENT" onclick="setPerfFilter('asset', 'BRENT')">BRENT</button>

        <span class="perf-filter-label" style="margin-left:10px;">Khung:</span>
        <button class="perf-filter-btn active" data-filter="tf" data-val="ALL" onclick="setPerfFilter('tf', 'ALL')">Tất cả</button>
        <button class="perf-filter-btn" data-filter="tf" data-val="1h" onclick="setPerfFilter('tf', '1h')">1h</button>
        <button class="perf-filter-btn" data-filter="tf" data-val="4h" onclick="setPerfFilter('tf', '4h')">4h</button>

        <span id="perfConfFilterGroup" style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <span class="perf-filter-label" style="margin-left:10px;">Độ tin cậy:</span>
          <button class="perf-filter-btn active" data-filter="conf" data-val="ALL" onclick="setPerfFilter('conf', 'ALL')">Tất cả</button>
          <button class="perf-filter-btn" data-filter="conf" data-val="Cao" onclick="setPerfFilter('conf', 'Cao')">Cao</button>
          <button class="perf-filter-btn" data-filter="conf" data-val="Trung bình" onclick="setPerfFilter('conf', 'Trung bình')">Trung bình</button>
        </span>

        <span class="perf-filter-label" style="margin-left:10px;">Hướng:</span>
        <button class="perf-filter-btn active" data-filter="dir" data-val="ALL" onclick="setPerfFilter('dir', 'ALL')">Tất cả</button>
        <button class="perf-filter-btn" data-filter="dir" data-val="BUY" onclick="setPerfFilter('dir', 'BUY')">BUY</button>
        <button class="perf-filter-btn" data-filter="dir" data-val="SELL" onclick="setPerfFilter('dir', 'SELL')">SELL</button>
      </div>

      <!-- 11.2 KPI Cards -->
      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">Total Equity (USDT)</div>
          <div class="kpi-val" id="kpiTotalEquity">--</div>
          <div class="kpi-sub" id="kpiTotalEquitySub">Locked: $0.00 · Unrealized: $0.00</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Free Cash (USDT)</div>
          <div class="kpi-val" id="kpiFreeCash">--</div>
          <div class="kpi-sub" id="kpiFreeCashSub">Vốn khả dụng mô phỏng (x5 · 15%)</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Net PnL (USDT)</div>
          <div class="kpi-val" id="kpiNetPnlUsdt">--</div>
          <div class="kpi-sub" id="kpiNetPnlSub">Lãi/lỗ ròng đã trừ phí</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Avg ROI Margin (%)</div>
          <div class="kpi-val" id="kpiAvgRoiMargin">--</div>
          <div class="kpi-sub">ROI trung bình trên vốn ký quỹ</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Liquidated Count</div>
          <div class="kpi-val val-red" id="kpiLiquidatedCount">--</div>
          <div class="kpi-sub" id="kpiPendingExpiredSub">Pending Expired: 0</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Profit Factor</div>
          <div class="kpi-val" id="kpiProfitFactor">--</div>
          <div class="kpi-sub" id="kpiProfitFactorSub">Tổng lời R / Tổng lỗ R</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Expectancy (Kỳ vọng)</div>
          <div class="kpi-val" id="kpiExpectancy">--</div>
          <div class="kpi-sub">Kỳ vọng lợi nhuận / lệnh</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Max Drawdown</div>
          <div class="kpi-val val-red" id="kpiMaxDrawdown">--</div>
          <div class="kpi-sub">Sụt giảm lớn nhất từ đỉnh</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Win Rate</div>
          <div class="kpi-val" id="kpiWinRate">--</div>
          <div class="kpi-sub" id="kpiWinCountSub">0 thắng / 0 lệnh</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Entry Fill Rate</div>
          <div class="kpi-val" id="kpiFillRate">--</div>
          <div class="kpi-sub">Tỉ lệ tín hiệu khớp điểm vào</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Mẫu Đã Đóng Hợp Lệ</div>
          <div class="kpi-val" id="kpiSampleSize">--</div>
          <div class="kpi-sub" id="kpiSampleSizeSub">Yêu cầu tối thiểu 30 lệnh</div>
        </div>
      </div>

      <!-- 11.3 Equity Curve Chart (Pure SVG) -->
      <div style="margin-bottom:8px;font-size:0.85rem;font-weight:600;display:flex;justify-content:space-between;align-items:center;">
        <span id="equityChartTitle">📈 Biểu Đồ Tăng Trưởng Vốn (Equity Curve theo R-Multiple)</span>
        <span id="equityChartAxisHint" style="font-size:0.75rem;color:var(--text-muted);">Trục X: Số lệnh | Trục Y: Tổng R tích lũy</span>
      </div>
      <div class="svg-equity-container" id="equityChartContainer">
        <svg id="equitySvg" viewBox="0 0 800 220" preserveAspectRatio="none">
          <text x="400" y="110" fill="#94a3b8" font-size="14" text-anchor="middle">Đang tải dữ liệu tăng trưởng...</text>
        </svg>
      </div>

      <!-- 11.4 Live OKX Exchange Tables (shown only in LIVE / TESTNET mode) -->
      <div id="liveOpenPositionsSection" style="display:none;margin-bottom:18px;">
        <div style="margin-bottom:8px;font-size:0.85rem;font-weight:600;display:flex;justify-content:space-between;align-items:center;">
          <span>🟢 Vị Thế Đang Mở Thực Tế Trên OKX (API)</span>
          <span id="liveOpenPositionsCount" style="font-size:0.78rem;color:var(--text-muted);">0 vị thế</span>
        </div>
        <div class="table-responsive">
          <table>
            <thead>
              <tr>
                <th>Mã OKX</th>
                <th>Khung</th>
                <th>Chiều</th>
                <th style="text-align:right;">Size / Đòn bẩy</th>
                <th style="text-align:right;">Entry</th>
                <th style="text-align:right;">Mark</th>
                <th style="text-align:right;">Est. Liq</th>
                <th style="text-align:right;">Margin</th>
                <th style="text-align:center;">DCA</th>
                <th>SL Hòa Vốn</th>
                <th>Lệnh TP Treo</th>
                <th style="text-align:right;">Floating PnL / ROI</th>
                <th>Trạng thái</th>
              </tr>
            </thead>
            <tbody id="liveOpenPositionsTbody">
              <tr><td colspan="13" style="text-align:center;color:var(--text-muted);padding:20px;">Đang đồng bộ vị thế từ OKX...</td></tr>
            </tbody>
          </table>
        </div>
        <div id="liveNonUsdtNotice" style="display:none;margin-top:8px;padding:8px 12px;border-radius:6px;border:1px solid rgba(245,158,11,0.45);background:rgba(245,158,11,0.1);color:#fde68a;font-size:0.8rem;"></div>
      </div>

      <div id="liveOpenOrdersSection" style="display:none;margin-bottom:18px;">
        <div style="margin-bottom:8px;font-size:0.85rem;font-weight:600;display:flex;justify-content:space-between;align-items:center;">
          <span>📌 Lệnh Chờ & TP/SL Đang Treo Trên OKX (API)</span>
          <span id="liveOpenOrdersCount" style="font-size:0.78rem;color:var(--text-muted);">0 lệnh</span>
        </div>
        <div class="table-responsive">
          <table>
            <thead>
              <tr>
                <th>Thời gian (UTC)</th>
                <th>Mã OKX</th>
                <th>Loại</th>
                <th>Role</th>
                <th>Chiều</th>
                <th style="text-align:right;">Giá đặt / Trigger</th>
                <th style="text-align:right;">Khối lượng</th>
                <th style="text-align:center;">Reduce-only</th>
                <th>Trạng thái</th>
              </tr>
            </thead>
            <tbody id="liveOpenOrdersTbody">
              <tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:20px;">Đang đồng bộ lệnh chờ từ OKX...</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <div id="liveClosedPositionsSection" style="display:none;">
        <div style="margin-bottom:8px;font-size:0.85rem;font-weight:600;display:flex;justify-content:space-between;align-items:center;">
          <span>📋 Lịch Sử Vị Thế Đã Đóng Thực Tế Trên OKX (API)</span>
          <span id="liveClosedPositionsCount" style="font-size:0.78rem;color:var(--text-muted);">0 vị thế</span>
        </div>
        <div class="table-responsive">
          <table>
            <thead>
              <tr>
                <th>Thời gian đóng (UTC)</th>
                <th>Mã OKX</th>
                <th>Khung</th>
                <th>Chiều</th>
                <th style="text-align:right;">Size</th>
                <th style="text-align:right;">Entry → Close</th>
                <th style="text-align:right;">Phí / Funding</th>
                <th style="text-align:right;">Net Realized PnL / ROI</th>
                <th>Loại đóng</th>
              </tr>
            </thead>
            <tbody id="liveClosedPositionsTbody">
              <tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:20px;">Chưa có vị thế đã đóng trên OKX.</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- 11.5 Recent Tracks Table (Paper Simulator fallback for OFF/SHADOW mode only) -->
      <div id="paperTracksSection">
        <div style="margin-bottom:8px;font-size:0.85rem;font-weight:600;">
          <span>📋 Lịch Sử Khuyến Nghị Gần Đây (SignalTracker X5-DCA)</span>
        </div>
        <div class="table-responsive">
          <table>
            <thead>
              <tr>
                <th>Thời gian</th>
                <th>Tài sản</th>
                <th>Khung</th>
                <th>Hướng</th>
                <th>Độ tin cậy</th>
                <th style="text-align:right;">Avg Entry</th>
                <th style="text-align:center;">DCA</th>
                <th>SL Hòa Vốn</th>
                <th>Kết quả / Ghi chú</th>
                <th style="text-align:right;">Net PnL / ROI</th>
                <th>Trạng thái</th>
              </tr>
            </thead>
            <tbody id="recentTracksTbody">
              <tr><td colspan="11" style="text-align:center;color:var(--text-muted);padding:24px;">Đang tải danh sách theo dõi...</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>

  <!-- Modal Cấu hình -->
  <div class="modal-backdrop" id="configModal">
    <div class="modal-card">
      <div class="modal-header">
        <div class="modal-title">⚙️ Cấu Hình Kết Nối API</div>
        <button class="modal-close" onclick="closeConfigModal()">✕</button>
      </div>
      <div id="cfgModalStatus" style="display:none;margin-bottom:12px;padding:8px 10px;border-radius:6px;font-size:0.82rem;"></div>
      <div class="form-group">
        <label>Admin Token (Bắt buộc để lưu cấu hình)</label>
        <input type="password" id="cfgAdminToken" class="form-input" placeholder="Nhập ADMIN_TOKEN">
      </div>
      <div class="form-group">
        <label>TwelveData API Key (Cho Vàng XAU)</label>
        <input type="password" id="cfgTwelveKey" class="form-input" placeholder="Nhập API key TwelveData">
      </div>
      <div class="form-group">
        <label>Discord Webhook URL (Cảnh báo tín hiệu — Tùy chọn)</label>
        <input type="password" id="cfgDiscordWebhook" class="form-input" placeholder="https://discord.com/api/webhooks/...">
        <small id="cfgDiscordStatus" style="color:var(--text-muted);font-size:0.75rem;"></small>
      </div>
      <div class="modal-footer">
        <button class="btn-secondary" onclick="closeConfigModal()">Đóng</button>
        <button class="btn-primary" onclick="saveConfig()">Lưu cấu hình</button>
      </div>
    </div>
  </div>

  <script>
    // --- BIẾN TRẠNG THÁI CLIENT ---
    let currentAsset = 'BTC';
    let currentTimeframe = '1h';
    let chartInstance = null;
    let candleSeries = null;
    let ema20Series = null;
    let ema50Series = null;
    let bbUpperSeries = null;
    let bbLowerSeries = null;
    let cachedSnapshot = null;

    // --- KHỞI TẠO LIGHTWEIGHT CHARTS (CANVAS 60FPS) ---
    function initChart() {
      const container = document.getElementById('chartContainer');
      if (!container) return;

      chartInstance = LightweightCharts.createChart(container, {
        layout: {
          background: { color: '#111827' },
          textColor: '#94a3b8',
        },
        grid: {
          vertLines: { color: 'rgba(31, 41, 55, 0.6)' },
          horzLines: { color: 'rgba(31, 41, 55, 0.6)' },
        },
        crosshair: {
          mode: LightweightCharts.CrosshairMode.Normal,
        },
        rightPriceScale: {
          borderColor: '#1f2937',
        },
        timeScale: {
          borderColor: '#1f2937',
          timeVisible: true,
          secondsVisible: false,
        },
      });

      // Series nến
      candleSeries = chartInstance.addCandlestickSeries({
        upColor: '#10b981',
        downColor: '#ef4444',
        borderVisible: false,
        wickUpColor: '#10b981',
        wickDownColor: '#ef4444',
      });

      // Overlay EMA 20
      ema20Series = chartInstance.addLineSeries({
        color: '#eab308',
        lineWidth: 2,
        title: 'EMA 20',
      });

      // Overlay EMA 50
      ema50Series = chartInstance.addLineSeries({
        color: '#38bdf8',
        lineWidth: 2,
        title: 'EMA 50',
      });

      // Overlay Bollinger Upper & Lower
      bbUpperSeries = chartInstance.addLineSeries({
        color: 'rgba(168, 85, 247, 0.6)',
        lineWidth: 1,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: 'BB Upper',
      });
      bbLowerSeries = chartInstance.addLineSeries({
        color: 'rgba(168, 85, 247, 0.6)',
        lineWidth: 1,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: 'BB Lower',
      });

      // Lắng nghe di chuột để hiển thị legend O, H, L, C
      chartInstance.subscribeCrosshairMove(param => {
        if (!param || !param.time || !param.seriesData.get(candleSeries)) {
          return;
        }
        const data = param.seriesData.get(candleSeries);
        document.getElementById('legPrice').textContent = '$' + Number(data.close).toFixed(2);
        document.getElementById('legOpen').textContent  = '$' + Number(data.open).toFixed(2);
        document.getElementById('legHigh').textContent  = '$' + Number(data.high).toFixed(2);
        document.getElementById('legLow').textContent   = '$' + Number(data.low).toFixed(2);
      });

      window.addEventListener('resize', () => {
        if (chartInstance && container) {
          chartInstance.applyOptions({
            width: container.clientWidth,
            height: container.clientHeight,
          });
        }
      });
    }

    // --- TÍNH TOÁN OVERLAYS TẠI CLIENT (<1ms) ---
    function computeClientOverlays(candles) {
      const ema20 = [];
      const ema50 = [];
      const bbUp = [];
      const bbLow = [];

      const calcEma = (period) => {
        const k = 2 / (period + 1);
        let prev = null;
        const out = [];
        for (let i = 0; i < candles.length; i++) {
          const c = candles[i].close;
          if (prev === null) {
            if (i === period - 1) {
              let sum = 0;
              for (let j = 0; j < period; j++) sum += candles[j].close;
              prev = sum / period;
              out.push({ time: candles[i].time, value: prev });
            }
          } else {
            prev = c * k + prev * (1 - k);
            out.push({ time: candles[i].time, value: prev });
          }
        }
        return out;
      };

      // Bollinger Bands (20, 2)
      for (let i = 19; i < candles.length; i++) {
        let sum = 0;
        for (let j = i - 19; j <= i; j++) sum += candles[j].close;
        const mean = sum / 20;
        let sumSq = 0;
        for (let j = i - 19; j <= i; j++) sumSq += Math.pow(candles[j].close - mean, 2);
        const std = Math.sqrt(sumSq / 20);
        bbUp.push({ time: candles[i].time, value: mean + 2 * std });
        bbLow.push({ time: candles[i].time, value: mean - 2 * std });
      }

      return {
        ema20: calcEma(20),
        ema50: calcEma(50),
        bbUp,
        bbLow,
      };
    }

    // --- TẢI DỮ LIỆU NẾN CHO CHART ---
    async function fetchCandleData() {
      try {
        const res = await fetch(`/api/candles?asset=${currentAsset}&tf=${currentTimeframe}&limit=100`);
        if (!res.ok) return;
        const candles = await res.json();
        if (!candles || candles.length === 0) return;

        candleSeries.setData(candles);

        const overlays = computeClientOverlays(candles);
        ema20Series.setData(overlays.ema20);
        ema50Series.setData(overlays.ema50);
        bbUpperSeries.setData(overlays.bbUp);
        bbLowerSeries.setData(overlays.bbLow);

        // Cập nhật legend giá đóng cửa nến cuối
        const lastBar = candles[candles.length - 1];
        document.getElementById('legPrice').textContent = '$' + Number(lastBar.close).toFixed(2);
        document.getElementById('legOpen').textContent  = '$' + Number(lastBar.open).toFixed(2);
        document.getElementById('legHigh').textContent  = '$' + Number(lastBar.high).toFixed(2);
        document.getElementById('legLow').textContent   = '$' + Number(lastBar.low).toFixed(2);

        // Marker tín hiệu gần nhất nếu có trong feed (bỏ qua sự kiện vòng đời X5-DCA, ánh xạ tường minh BUY/SELL)
        if (cachedSnapshot && cachedSnapshot.signals) {
          const X5_LIFECYCLE_MARKERS = new Set(['DCA_FILLED', 'BREAKEVEN_SL_ACTIVATED', 'ORDER_EXPIRED', 'LIQUIDATED']);
          const sigs = cachedSnapshot.signals.filter(s => s.asset === currentAsset && !X5_LIFECYCLE_MARKERS.has(s.signal_type));
          if (sigs.length > 0) {
            const markers = [];
            sigs.slice(0, 3).forEach(s => {
              const isAdviceBuy = s.signal_type === 'ADVICE_BUY';
              const isAdviceSell = s.signal_type === 'ADVICE_SELL';
              const isBull = isAdviceBuy || (!isAdviceSell && (s.signal_type.includes('UP') || s.signal_type.includes('OVERSOLD')));
              markers.push({
                time: lastBar.time,
                position: isBull ? 'belowBar' : 'aboveBar',
                color: isBull ? '#10b981' : '#ef4444',
                shape: isBull ? 'arrowUp' : 'arrowDown',
                text: isAdviceBuy ? 'Khuyến nghị BUY' : (isAdviceSell ? 'Khuyến nghị SELL' : (isBull ? 'Tín hiệu Tăng' : 'Tín hiệu Giảm')),
              });
            });
            candleSeries.setMarkers(markers);
          } else {
            candleSeries.setMarkers([]);
          }
        }

        chartInstance.timeScale().fitContent();
      } catch (err) {
        console.warn('Lỗi tải dữ liệu nến:', err);
      }
    }

    // --- TÍNH TOÁN VÀ CẬP NHẬT COMPOSITE SIGNAL GAUGE ---
    function updateCompositeGauge(assetData) {
      if (!assetData) return;

      const rsi = assetData.rsi != null ? Number(assetData.rsi) : 50;
      const ef  = assetData.ema_fast != null ? Number(assetData.ema_fast) : 0;
      const es  = assetData.ema_slow != null ? Number(assetData.ema_slow) : 0;
      const close = assetData.close != null ? Number(assetData.close) : 0;
      const bLow  = assetData.bb_lower != null ? Number(assetData.bb_lower) : 0;
      const bUp   = assetData.bb_upper != null ? Number(assetData.bb_upper) : 0;

      // 1. Điểm Xu hướng EMA (40%)
      let scoreEma = 50;
      let textEma = '↔️ Đi ngang';
      if (ef > 0 && es > 0) {
        if (close > ef && ef > es) { scoreEma = 100; textEma = '📈 Tăng mạnh'; }
        else if (close < ef && ef < es) { scoreEma = 0; textEma = '📉 Giảm mạnh'; }
        else if (ef > es) { scoreEma = 75; textEma = '↗️ Nghiêng tăng'; }
        else { scoreEma = 25; textEma = '↘️ Nghiêng giảm'; }
      }

      // 2. Điểm Xung lực RSI (35%)
      const scoreRsi = Math.max(0, Math.min(100, rsi));
      // SSOT: zone đến từ backend classify_rsi_zone() qua assetData.rsi_zone.
      // JS KHÔNG tự phân loại ngưỡng số — chỉ ánh xạ enum -> wording hiển thị.
      const RSI_GAUGE_LABELS = {
        EXTREME_OVERBOUGHT: '🔥 Quá mua',
        LEAN_OVERBOUGHT:    '📈 Nghiêng mua',
        NEUTRAL:            '⚖️ Cân bằng',
        LEAN_OVERSOLD:      '📉 Nghiêng bán',
        EXTREME_OVERSOLD:   '❄️ Quá bán',
      };
      const textRsi = RSI_GAUGE_LABELS[assetData.rsi_zone] || '⚖️ Cân bằng';

      // 3. Điểm Vị trí Bollinger Bands (25%)
      let scoreBb = 50;
      let textBb = '🛡️ An toàn';
      if (bUp > bLow && bUp !== 0) {
        const rawBb = ((close - bLow) / (bUp - bLow)) * 100;
        scoreBb = Math.max(0, Math.min(100, rawBb));
        if (close > bUp) textBb = '⚠️ Vượt đỉnh';
        else if (close < bLow) textBb = '🔻 Thủng đáy';
      }

      // Điểm tổng hợp (0 - 100)
      const totalScore = Math.round((0.40 * scoreEma) + (0.35 * scoreRsi) + (0.25 * scoreBb));

      // Cập nhật giao diện Gauge
      document.getElementById('gaugeScore').textContent = totalScore;
      document.getElementById('gaugeNeedle').style.left = totalScore + '%';
      document.getElementById('compEma').textContent = textEma;
      document.getElementById('compRsi').textContent = `${textRsi} (${rsi.toFixed(1)})`;
      document.getElementById('compBb').textContent = textBb;

      const badge = document.getElementById('gaugeBadge');
      const desc = document.getElementById('gaugeExplanation');

      if (totalScore >= 76) {
        badge.textContent = '💎 MUA MẠNH';
        badge.style = 'background:rgba(6,182,212,0.15);color:#06b6d4;border:1px solid rgba(6,182,212,0.3);';
        desc.textContent = 'Thị trường hưng phấn tột độ! Phe mua kiểm soát hoàn toàn, đà tăng giá cực mạnh.';
      } else if (totalScore >= 56) {
        badge.textContent = '🟢 NGHIÊNG TĂNG';
        badge.style = 'background:rgba(16,185,129,0.15);color:#10b981;border:1px solid rgba(16,185,129,0.3);';
        desc.textContent = 'Phe mua đang thắng thế rõ rệt. Động lực tăng giá đang được duy trì tốt.';
      } else if (totalScore >= 45) {
        badge.textContent = '🟡 TRUNG LẬP';
        badge.style = 'background:rgba(234,179,8,0.15);color:#eab308;border:1px solid rgba(234,179,8,0.3);';
        desc.textContent = 'Thị trường đi ngang và giằng co. Hai bên mua bán cân bằng, chưa rõ hướng bứt phá.';
      } else if (totalScore >= 25) {
        badge.textContent = '🟠 NGHIÊNG GIẢM';
        badge.style = 'background:rgba(249,115,22,0.15);color:#f97316;border:1px solid rgba(249,115,22,0.3);';
        desc.textContent = 'Áp lực bán đang đè nặng. Thị trường trượt giá dần, phe bán chiếm ưu thế.';
      } else {
        badge.textContent = '🔴 BÁN MẠNH';
        badge.style = 'background:rgba(239,68,68,0.15);color:#ef4444;border:1px solid rgba(239,68,68,0.3);';
        desc.textContent = 'Tâm lý bi quan bao trùm! Áp lực bán tháo dữ dội, rủi ro cao, không nên mua bắt đáy vội.';
      }
    }

    // --- CẬP NHẬT TOÀN BỘ DASHBOARD TỪ SNAPSHOT ---
    async function updateDashboard() {
      try {
        const res = await fetch('/api/snapshot');
        if (!res.ok) return;
        const data = await res.json();
        cachedSnapshot = data;

        // 1. Cập nhật bảng chỉ báo với ngôn ngữ đời thường
        const tbody = document.getElementById('indicatorsTbody');
        const indMap = data.indicators || {};
        let rowsHtml = '';
        const assets = Object.keys(indMap).length > 0 ? Object.keys(indMap) : ['BTC', 'ETH', 'XAU', 'XAG', 'WTI', 'BRENT'];

        assets.forEach(asset => {
          const tfs = indMap[asset] || {};
          Object.keys(tfs).forEach(tf => {
            const item = tfs[tf];
            if (!item) return;

            const price = item.close != null ? Number(item.close).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4}) : '--';

            // Dịch RSI
            const RSI_TABLE_LABELS = {
              EXTREME_OVERBOUGHT: (r) => `<span class="tag-status status-warning">🔥 Tăng quá nóng (${r.toFixed(1)})</span>`,
              LEAN_OVERBOUGHT:    (r) => `<span class="tag-status status-warning">📈 Nghiêng mua (${r.toFixed(1)})</span>`,
              NEUTRAL:            (r) => `<span class="tag-status status-safe">⚖️ Cân bằng (${r.toFixed(1)})</span>`,
              LEAN_OVERSOLD:      (r) => `<span class="tag-status status-neutral">📉 Nghiêng bán (${r.toFixed(1)})</span>`,
              EXTREME_OVERSOLD:   (r) => `<span class="tag-status status-neutral">❄️ Bán tháo quá đà (${r.toFixed(1)})</span>`,
            };
            let rsiTag = '<span class="tag-status status-calm">--</span>';
            if (item.rsi != null) {
              const r = Number(item.rsi);
              const labelFn = RSI_TABLE_LABELS[item.rsi_zone] || RSI_TABLE_LABELS.NEUTRAL;
              rsiTag = labelFn(r);
            }

            // Dịch Xu hướng EMA
            let trendTag = '<span class="tag-status status-calm">--</span>';
            if (item.ema_fast != null && item.ema_slow != null) {
              const ef = Number(item.ema_fast);
              const es = Number(item.ema_slow);
              const cl = Number(item.close || 0);
              if (cl > ef && ef > es) {
                trendTag = `<span class="tag-status status-safe">📈 TĂNG RÕ RỆT</span>`;
              } else if (cl < ef && ef < es) {
                trendTag = `<span class="tag-status status-warning">📉 GIẢM RÕ RỆT</span>`;
              } else if (ef > es) {
                trendTag = `<span class="tag-status status-safe">↗️ Nghiêng Tăng</span>`;
              } else {
                trendTag = `<span class="tag-status status-warning">↘️ Nghiêng Giảm</span>`;
              }
            }

            // Dịch Bollinger Bands
            let bbTag = '<span class="tag-status status-calm">--</span>';
            if (item.bb_lower != null && item.bb_upper != null && item.close != null) {
              const cl = Number(item.close);
              const up = Number(item.bb_upper);
              const low = Number(item.bb_lower);
              if (cl > up) {
                bbTag = `<span class="tag-status status-warning">⚠️ Vượt đỉnh biên</span>`;
              } else if (cl < low) {
                bbTag = `<span class="tag-status status-neutral">🔻 Thủng đáy biên</span>`;
              } else {
                bbTag = `<span class="tag-status status-safe">🛡️ Vùng bình thường</span>`;
              }
            }

            // Dịch ATR (Biến động)
            let atrTag = '<span class="tag-status status-calm">--</span>';
            if (item.atr != null) {
              const a = Number(item.atr);
              atrTag = `<span class="tag-status status-safe">🍃 Sóng êm (${a.toFixed(2)})</span>`;
            }

            const ASSET_TABLE_NAMES = {
              'BTC': '₿ Bitcoin (BTC)',
              'ETH': '🔷 Ethereum (ETH)',
              'XAU': '🟡 Vàng (XAU)',
              'XAG': '⚪ Bạc (XAG)',
              'WTI': '🛢️ Dầu WTI (WTI)',
              'BRENT': '🛢️ Dầu Brent (BRENT)',
              'OIL': '🛢️ Dầu thô (USO)',
            };
            const assetName = escapeHtml(ASSET_TABLE_NAMES[asset] || asset || '');

            let tfName = tf.includes('15') ? '15 Phút' : (tf.includes('4') ? '4 Giờ' : '1 Giờ');

            rowsHtml += `
              <tr>
                <td style="font-weight:700;">${assetName}</td>
                <td><span class="tag-status status-calm">${tfName}</span></td>
                <td style="font-weight:700;color:#fff;">$${price}</td>
                <td>${rsiTag}</td>
                <td>${trendTag}</td>
                <td>${bbTag}</td>
                <td>${atrTag}</td>
              </tr>
            `;
          });
        });

        if (rowsHtml) tbody.innerHTML = rowsHtml;

        // 2. Cập nhật Gauge cho tài sản đang được chọn
        const activeAssetData = indMap[currentAsset]?.[currentTimeframe];
        if (activeAssetData) {
          updateCompositeGauge(activeAssetData);
        }

        // Cập nhật Khuyến nghị Giao dịch (Trade Advice) & Chỉ số ví dùng chung toàn tài khoản
        renderAdviceCard(data, currentAsset, currentTimeframe);
        const es = data.execution_summary || null;
        const isLiveExecMode = Boolean(
          es && es.enabled && (String(es.mode || '').toUpperCase() === 'TESTNET' || (String(es.mode || '').toUpperCase() === 'LIVE' && es.live_armed))
        );
        if (isLiveExecMode) {
          applyPerformanceViewMode(true, String(es.mode || 'LIVE').toUpperCase(), Array.isArray(es.halted_assets) ? es.halted_assets : []);
          renderAccountWalletSummary({
            total_equity: es.last_equity_usdt != null ? Number(es.last_equity_usdt) : null,
            free_cash: es.last_avail_usdt != null ? Number(es.last_avail_usdt) : null,
            locked_margin: es.in_use_margin_usdt != null ? Number(es.in_use_margin_usdt) : 0,
            unrealized_pnl: es.unrealized_pnl_usdt != null ? Number(es.unrealized_pnl_usdt) : 0,
            balance_stale: Boolean(es.balance_stale),
            last_balance_sync_ts: Number(es.last_balance_sync_ts || 0),
          }, true);
        } else {
          applyPerformanceViewMode(false, 'PAPER', []);
          if (data.tracker_summary) {
            renderAccountWalletSummary(data.tracker_summary, false);
          }
        }
        if (es) {
          renderExecutionSummary(es);
        }

        // 3. Dịch Signals Feed sang câu chuyện có ngữ cảnh
        const signals = data.signals || [];
        document.getElementById('signalsCountBadge').textContent = `${signals.length} tín hiệu ghi nhận`;
        const feedBox = document.getElementById('signalsFeedBox');

        if (signals.length === 0) {
          feedBox.innerHTML = '<div style="text-align:center;color:var(--text-muted);padding:30px;">Chưa có tín hiệu bất thường. Hệ thống đang theo dõi 24/7...</div>';
        } else {
          feedBox.innerHTML = signals.map(s => {
            let story = '';
            let icon = '🔔';
            let confHtml = '<span class="conf-tag conf-mid">🟡 ĐỘ TIN CẬY: VỪA</span>';

            const ASSET_LABELS = {
              'BTC': 'Bitcoin',
              'ETH': 'Ethereum',
              'XAU': 'Vàng',
              'XAG': 'Bạc',
              'WTI': 'Dầu WTI',
              'BRENT': 'Dầu Brent',
              'OIL': 'Dầu thô',
            };
            const assetLabel = escapeHtml(ASSET_LABELS[s.asset] || s.asset || '');
            const rawTf = String(s.timeframe || '');
            const tfLabel = rawTf.includes('15') ? '15 phút' : (rawTf.includes('4') ? '4 giờ' : '1 giờ');
            const priceNum = Number(s.price);
            const priceStr = Number.isFinite(priceNum) ? ('$' + priceNum.toFixed(2)) : '--';
            const sigTypeStr = String(s.signal_type || '');
            const msgSafe = escapeHtml(s.message || sigTypeStr);

            if (sigTypeStr.includes('BB_BREAKOUT_DOWN')) {
              icon = '🔻';
              story = `<strong>${assetLabel} (${tfLabel})</strong> vừa giảm mạnh xuyên qua vùng đáy biên quen thuộc, rớt về <strong>${priceStr}</strong>. Cần chú ý nhịp hồi phục kỹ thuật hoặc nguy cơ giảm sâu tiếp.`;
              confHtml = '<span class="conf-tag conf-mid">🟡 ĐỘ TIN CẬY: VỪA</span>';
            } else if (sigTypeStr.includes('BB_BREAKOUT_UP')) {
              icon = '⚠️';
              story = `<strong>${assetLabel} (${tfLabel})</strong> vừa bứt phá vượt qua đỉnh dải biên dao động tại mức <strong>${priceStr}</strong>. Động lực tăng mạnh nhưng rủi ro chốt lời đang tăng dần.`;
              confHtml = '<span class="conf-tag conf-mid">🟡 ĐỘ TIN CẬY: VỪA</span>';
            } else if (sigTypeStr.includes('EMA_CROSS') && sigTypeStr.includes('UP')) {
              icon = '🚀';
              story = `<strong>${assetLabel} (${tfLabel})</strong> vừa xác nhận mở ra chu kỳ TĂNG mới khi đường giá ngắn hạn vượt qua đường dài hạn tại mức <strong>${priceStr}</strong>.`;
              confHtml = '<span class="conf-tag conf-high">🟢 ĐỘ TIN CẬY: CAO</span>';
            } else if (sigTypeStr.includes('EMA_CROSS')) {
              icon = '📉';
              story = `<strong>${assetLabel} (${tfLabel})</strong> vừa xác nhận tín hiệu trượt dốc GIẢM khi xu hướng ngắn hạn cắt xuống đường dài hạn tại mức <strong>${priceStr}</strong>.`;
              confHtml = '<span class="conf-tag conf-high">🟢 ĐỘ TIN CẬY: CAO</span>';
            } else if (sigTypeStr.includes('OVERBOUGHT')) {
              icon = '🔥';
              story = `<strong>${assetLabel} (${tfLabel})</strong> đang tăng quá nóng ở mức <strong>${priceStr}</strong>. Lực mua bắt đầu đuối sức, cẩn trọng nhịp đảo chiều giảm.`;
              confHtml = '<span class="conf-tag conf-high">🟢 ĐỘ TIN CẬY: CAO</span>';
            } else if (sigTypeStr.includes('OVERSOLD')) {
              icon = '❄️';
              story = `<strong>${assetLabel} (${tfLabel})</strong> rơi vào vùng bán tháo quá mức tại giá <strong>${priceStr}</strong>. Áp lực xả hàng đang suy yếu, mở ra cơ hội phục hồi.`;
              confHtml = '<span class="conf-tag conf-high">🟢 ĐỘ TIN CẬY: CAO</span>';
            } else if (sigTypeStr.includes('SPIKE')) {
              icon = '⚡';
              story = `<strong>${assetLabel} (${tfLabel})</strong> ghi nhận biên độ biến động giật mạnh bất thường tại giá <strong>${priceStr}</strong>. Thị trường đang nhiều bão tố, nên thận trọng.`;
              confHtml = '<span class="conf-tag conf-alert">⚡ CẢNH BÁO RỦI RO</span>';
            } else if (sigTypeStr === 'DCA_FILLED') {
              icon = '🔄';
              story = `<strong>${assetLabel} (${tfLabel})</strong> vừa khớp lệnh nhồi <strong>DCA X5</strong> tại mức <strong>${priceStr}</strong>.`;
              confHtml = '<span class="conf-tag conf-mid">🔄 VỊ THẾ X5-DCA</span>';
            } else if (sigTypeStr === 'BREAKEVEN_SL_ACTIVATED') {
              icon = '🛡️';
              story = `<strong>${assetLabel} (${tfLabel})</strong> đã chạm <strong>TP1</strong> và bật <strong>SL Hòa vốn</strong> tại <strong>${priceStr}</strong>.`;
              confHtml = '<span class="conf-tag conf-high">🛡️ BẢO TOÀN VỐN</span>';
            } else if (sigTypeStr === 'LIQUIDATED') {
              icon = '💥';
              story = `<strong>${assetLabel} (${tfLabel})</strong> đã chạm ngưỡng <strong>Thanh lý (Liquidated)</strong> tại <strong>${priceStr}</strong>.`;
              confHtml = '<span class="conf-tag conf-alert">💥 THANH LÝ VỊ THẾ</span>';
            } else if (sigTypeStr === 'ORDER_EXPIRED') {
              icon = '⌛';
              story = `<strong>${assetLabel} (${tfLabel})</strong> hết hạn lệnh chờ quanh <strong>${priceStr}</strong>.`;
              confHtml = '<span class="conf-tag conf-mid">⌛ HẾT HẠN LỆNH CHỜ</span>';
            } else if (sigTypeStr === 'ADVICE_BUY' || sigTypeStr === 'ADVICE_SELL') {
              icon = '🎯';
              const msgStr = String(s.message || '');
              const confNorm = String(s.confidence || '').trim().toLowerCase();
              const actLabel = sigTypeStr === 'ADVICE_BUY' ? 'BUY' : 'SELL';
              story = `<strong>${assetLabel} (${tfLabel})</strong> phát sinh khuyến nghị mới <strong>${actLabel}</strong> quanh <strong>${priceStr}</strong>.`;
              if (confNorm === 'cao' || msgStr.includes('(Cao ')) {
                confHtml = '<span class="conf-tag conf-high">🟢 ĐỘ TIN CẬY: CAO</span>';
              } else if (confNorm === 'trung bình' || msgStr.includes('(Trung bình ')) {
                confHtml = '<span class="conf-tag conf-mid">🟡 ĐỘ TIN CẬY: TRUNG BÌNH</span>';
              } else {
                confHtml = '<span class="conf-tag conf-mid">🎯 KHUYẾN NGHỊ X5-DCA</span>';
              }
            } else {
              story = `<strong>${assetLabel} (${tfLabel})</strong>: ${msgSafe} tại mức ${priceStr}.`;
              confHtml = '';
            }

            return `
              <div class="story-item">
                <div class="story-left">
                  <div class="story-icon">${icon}</div>
                  <div class="story-text">${story}</div>
                </div>
                <div class="story-meta">
                  ${confHtml}
                  <span>${escapeHtml(s.time_str || '')}</span>
                </div>
              </div>
            `;
          }).join('');
        }

      } catch (err) {
        console.warn('Lỗi fetch snapshot:', err);
      }
    }

    // --- COPY TO CLIPBOARD HELPER ---
    function copyValue(elementId) {
      const el = document.getElementById(elementId);
      if (!el) return;
      const raw = el.getAttribute('data-raw');
      const val = raw || el.textContent.replace(/[^0-9.]/g, '');
      if (!val) return;
      copyToClipboard(val);
    }

    function copyToClipboard(text) {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(() => fallbackCopy(text));
      } else {
        fallbackCopy(text);
      }
      showToast('📋 Đã copy: ' + text);
    }

    function fallbackCopy(text) {
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); } catch (e) {}
      document.body.removeChild(ta);
    }

    function showToast(msg) {
      let toast = document.getElementById('copyToast');
      if (!toast) {
        toast = document.createElement('div');
        toast.id = 'copyToast';
        toast.className = 'copy-toast';
        document.body.appendChild(toast);
      }
      toast.textContent = msg;
      toast.classList.add('show');
      setTimeout(() => {
        toast.classList.remove('show');
      }, 1500);
    }

    function copyRaw(val) {
      if (!val) return;
      navigator.clipboard.writeText(val.toString()).then(() => {
        showToast('Đã copy: ' + val);
      }).catch(() => {
        const ta = document.createElement('textarea');
        ta.value = val;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
        showToast('Đã copy: ' + val);
      });
    }

    // --- RENDER TRADE ADVICE CARD ---
    function renderAdviceCard(snapshot, asset, tf) {
      if (!snapshot || !snapshot.advice) return;
      const advice = snapshot.advice?.[asset]?.[tf];

      const badgeAsset = document.getElementById('adviceAssetBadge');
      if (badgeAsset) badgeAsset.textContent = `[${asset} · ${tf}]`;

      const levelsGrid = document.getElementById('adviceLevelsGrid');
      const slRuleBox = document.getElementById('adviceSlRuleBox');
      const slRuleTextEl = document.getElementById('adviceSlRuleText');
      const swingTpBox = document.getElementById('adviceSwingTpBox');
      const waitMessage = document.getElementById('adviceWaitMessage');
      const metaBadge = document.getElementById('adviceMetaBadge');
      const cardEl = document.getElementById('cardTradeAdvice') || document.getElementById('advice-card');
      const bodyEl = cardEl ? cardEl.querySelector('.advice-card-body') : null;
      const targetContainer = bodyEl || cardEl;

      // Xóa banner cảnh báo cũ nếu có
      const oldBanner = document.getElementById('advice-stale-banner');
      if (oldBanner) oldBanner.remove();

      if (!advice) {
        if (waitMessage) {
          waitMessage.style.display = 'flex';
          waitMessage.innerHTML = '<span>⏳</span><span>Đang thu thập dữ liệu nến cho tài sản này...</span>';
        }
        if (levelsGrid) levelsGrid.style.display = 'none';
        if (slRuleBox) slRuleBox.style.display = 'none';
        if (swingTpBox) swingTpBox.style.display = 'none';
        if (metaBadge) metaBadge.style.display = 'none';
        return;
      }

      // Xử lý Validity Banner (Fresh / Stale / Invalidated)
      const validity = advice.validity || { status: 'fresh', reason: null, price_drift_atr: 0.0 };
      const setLevelsOpacity = (op) => {
        if (levelsGrid) levelsGrid.style.opacity = op;
        if (slRuleBox) slRuleBox.style.opacity = op;
        if (swingTpBox) swingTpBox.style.opacity = op;
      };

      if (validity.status === 'invalidated') {
        const banner = document.createElement('div');
        banner.id = 'advice-stale-banner';
        banner.style.cssText = 'background: rgba(153, 27, 27, 0.45); border: 2px solid #ef4444; border-radius: 8px; padding: 12px 14px; margin-bottom: 14px;';
        banner.innerHTML = `
          <div style="display:flex; align-items:center; gap:8px; margin-bottom:4px;">
            <span style="font-size:1.15rem;">🚫</span>
            <strong style="color:#fca5a5; font-size:0.95rem; text-transform:uppercase; letter-spacing:0.5px;">KHUYẾN NGHỊ ĐÃ VÔ HIỆU</strong>
          </div>
          <p style="color:#fee2e2; font-size:0.85rem; margin:0 0 6px 0; line-height:1.4;">${escapeHtml(validity.reason || 'Giá hiện tại đã vượt qua ngưỡng Thanh lý tham chiếu. Khuyến nghị này không còn hợp lệ.')}</p>
          <p style="color:#fca5a5; font-size:0.75rem; margin:0; opacity:0.9;">⏳ Vui lòng chờ nến tiếp theo đóng cửa để hệ thống cập nhật khuyến nghị mới.</p>
        `;
        if (targetContainer) {
          targetContainer.prepend(banner);
        }
        setLevelsOpacity('0.35');
      } else if (validity.status === 'zone_updated') {
        const banner = document.createElement('div');
        banner.id = 'advice-stale-banner';
        banner.style.cssText = 'background: rgba(6, 78, 59, 0.55); border: 2px solid #10b981; border-radius: 8px; padding: 12px 14px; margin-bottom: 14px;';
        const newZoneStr = validity.updated_entry_zone != null ? ('$' + Number(validity.updated_entry_zone).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4})) : '';
        banner.innerHTML = `
          <div style="display:flex; align-items:center; gap:8px; margin-bottom:4px;">
            <span style="font-size:1.15rem;">🎯</span>
            <strong style="color:#6ee7b7; font-size:0.95rem; text-transform:uppercase; letter-spacing:0.5px;">VÙNG ENTRY ĐÃ ĐẠT ${newZoneStr ? `(${escapeHtml(newZoneStr)})` : ''}</strong>
          </div>
          <p style="color:#d1fae5; font-size:0.85rem; margin:0 0 4px 0; line-height:1.4;">${escapeHtml(validity.reason || 'Vùng chờ Entry đã thay đổi theo chỉ báo mới nhất. Giá hiện tại đã nằm trong vùng này — có thể cân nhắc vào lệnh ngay.')}</p>
        `;
        if (targetContainer) {
          targetContainer.prepend(banner);
        }
        setLevelsOpacity('1');
      } else if (validity.status === 'zone_drifted') {
        const banner = document.createElement('div');
        banner.id = 'advice-stale-banner';
        banner.style.cssText = 'background: rgba(146, 64, 14, 0.4); border: 1px solid #f59e0b; border-radius: 8px; padding: 10px 12px; margin-bottom: 14px;';
        banner.innerHTML = `
          <div style="display:flex; align-items:center; gap:8px;">
            <span style="font-size:1rem;">⚠️</span>
            <span style="color:#fef08a; font-size:0.85rem; line-height:1.4;">${escapeHtml(validity.reason || 'Vùng chờ Entry đã dịch chuyển theo EMA20 mới.')}</span>
          </div>
        `;
        if (targetContainer) {
          targetContainer.prepend(banner);
        }
        setLevelsOpacity('0.9');
      } else if (validity.status === 'stale') {
        const banner = document.createElement('div');
        banner.id = 'advice-stale-banner';
        banner.style.cssText = 'background: rgba(146, 64, 14, 0.4); border: 1px solid #f59e0b; border-radius: 8px; padding: 10px 12px; margin-bottom: 14px;';
        banner.innerHTML = `
          <div style="display:flex; align-items:center; gap:8px;">
            <span style="font-size:1rem;">⚠️</span>
            <span style="color:#fef08a; font-size:0.85rem; line-height:1.4;">${escapeHtml(validity.reason || 'Giá đã trôi khá xa kể từ lúc tính khuyến nghị. Cân nhắc chờ cập nhật mới.')}</span>
          </div>
        `;
        if (targetContainer) {
          targetContainer.prepend(banner);
        }
        setLevelsOpacity('0.7');
      } else {
        setLevelsOpacity('1');
      }

      // Action Badge & Meta Profile
      const actionBadge = document.getElementById('adviceActionBadge');
      const actionText = document.getElementById('adviceActionText');
      if (actionBadge && actionText) {
        actionText.textContent = advice.action;
        actionBadge.className = 'advice-action-badge ' + (
          advice.action === 'BUY' ? 'action-buy' :
          advice.action === 'SELL' ? 'action-sell' : 'action-wait'
        );
      }
      if (metaBadge) {
        metaBadge.style.display = (advice.action !== 'WAIT') ? 'inline-block' : 'none';
      }

      // Confidence
      const confLabel = document.getElementById('adviceConfLabel');
      const confBar = document.getElementById('adviceConfBar');
      if (confLabel) {
        confLabel.textContent = `Độ tin cậy: ${advice.confidence} (${advice.confidence_score}/5)`;
      }
      if (confBar) {
        const pct = Math.min(Math.max((advice.confidence_score / 5) * 100, 15), 100);
        confBar.style.width = pct + '%';
        confBar.style.background = advice.confidence === 'Cao'
          ? '#10b981'
          : (advice.confidence === 'Trung bình' ? '#3b82f6' : '#f59e0b');
      }

      // Entry / DCA Trigger / Liq Proxy / TP
      if (advice.display_action === 'HIDDEN') {
        if (actionBadge && actionText) {
          actionText.textContent = 'TRUNG LẬP';
          actionBadge.className = 'advice-action-badge action-wait';
        }
        if (metaBadge) metaBadge.style.display = 'none';
        setLevelsOpacity('1');
        if (levelsGrid) levelsGrid.style.display = 'none';
        if (slRuleBox) slRuleBox.style.display = 'none';
        if (swingTpBox) swingTpBox.style.display = 'none';
        if (waitMessage) {
          waitMessage.style.display = 'flex';
          waitMessage.innerHTML = '<span>⏸</span><span>' + escapeHtml(advice.display_label || 'Tín hiệu yếu – chưa đủ điều kiện khuyến nghị') + '</span>';
        }
      } else if (advice.action === 'WAIT') {
        setLevelsOpacity('1');
        if (levelsGrid) levelsGrid.style.display = 'none';
        if (slRuleBox) slRuleBox.style.display = 'none';
        if (swingTpBox) swingTpBox.style.display = 'none';
        if (waitMessage) {
          waitMessage.style.display = 'flex';
          waitMessage.innerHTML = '<span>⏸</span><span>Chưa có điểm vào lệnh phù hợp lúc này — hệ thống đang chờ tín hiệu rõ ràng hơn.</span>';
        }
      } else {
        if (waitMessage) waitMessage.style.display = 'none';
        if (levelsGrid) levelsGrid.style.display = 'grid';
        if (slRuleBox) slRuleBox.style.display = 'flex';

        const liveClose = snapshot.indicators?.[asset]?.[tf]?.close;
        const livePriceStr = liveClose != null ? ('$' + Number(liveClose).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4})) : '--';
        const fmtUsd = (val) => (val != null && Number.isFinite(Number(val)))
          ? ('$' + Number(val).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4}))
          : '--';

        const entryValEl = document.getElementById('adviceEntryVal');
        const entrySubEl = document.getElementById('adviceEntrySub');
        if (advice.entry_type === 'now') {
          entryValEl.textContent = fmtUsd(advice.entry_price);
          entryValEl.setAttribute('data-raw', advice.entry_price != null ? advice.entry_price : '');
          entrySubEl.innerHTML = `📌 Entry tính tại nến đóng. Giá live: <span id="live-price-compare" style="color:var(--text-main); font-weight:600;">${livePriceStr}</span>`;
        } else {
          entryValEl.textContent = fmtUsd(advice.entry_zone);
          entryValEl.setAttribute('data-raw', advice.entry_zone != null ? advice.entry_zone : '');
          const liveEma = snapshot.indicators?.[asset]?.[tf]?.ema_fast;
          const liveEmaStr = (validity && validity.updated_entry_zone != null)
            ? fmtUsd(validity.updated_entry_zone)
            : (liveEma != null ? fmtUsd(liveEma) : '--');
          entrySubEl.innerHTML = `⏳ Chờ giá hồi về EMA20. Vùng EMA20 live: <span style="color:#6ee7b7; font-weight:600;">${liveEmaStr}</span> | Giá live: <span id="live-price-compare" style="color:var(--text-main); font-weight:600;">${livePriceStr}</span>`;
        }

        const dcaValEl = document.getElementById('adviceDcaVal');
        if (dcaValEl) {
          dcaValEl.textContent = fmtUsd(advice.dca_trigger_price);
          dcaValEl.setAttribute('data-raw', advice.dca_trigger_price != null ? advice.dca_trigger_price : '');
        }
        const liqValEl = document.getElementById('adviceLiqVal');
        if (liqValEl) {
          liqValEl.textContent = fmtUsd(advice.liquidation_proxy_price);
          liqValEl.setAttribute('data-raw', advice.liquidation_proxy_price != null ? advice.liquidation_proxy_price : '');
        }
        if (slRuleTextEl) {
          slRuleTextEl.textContent = advice.sl_rule || 'Chưa đặt SL cứng trước TP1 · Tự động dời SL về giá vốn bình quân khi chốt TP1';
        }

        const tp1ValEl = document.getElementById('adviceTp1Val');
        const tp2SubEl = document.getElementById('adviceTp2Sub');
        const tp1Raw = (advice.tp1_price != null) ? advice.tp1_price : advice.take_profit_1;
        if (tp1ValEl) {
          tp1ValEl.textContent = fmtUsd(tp1Raw);
          tp1ValEl.setAttribute('data-raw', tp1Raw != null ? tp1Raw : '');
        }
        if (tp2SubEl) {
          if (advice.tp_levels && advice.tp_levels.length > 0) {
            tp2SubEl.textContent = 'TP1 +5% · TP2 +7.5% · TP3 +10% (x5, bảng chi tiết bên dưới)';
          } else {
            const tp2Raw = (advice.tp2_price != null) ? advice.tp2_price : advice.take_profit_2;
            tp2SubEl.textContent = `TP2: ${fmtUsd(tp2Raw)} (${advice.tp2_rule || 'Multi-Tier X5'})`;
          }
        }

        // Render Multi-Tier TP Table (40% / 35% / 25% tại +5% / +7.5% / +10% margin x5)
        if (swingTpBox) {
          if (advice.tp_levels && advice.tp_levels.length > 0) {
            swingTpBox.style.display = 'flex';
            const tpTableEl = document.getElementById('adviceTpTable');
            if (tpTableEl) {
              const sign = (advice.action === 'SELL') ? '−' : '+';
              tpTableEl.innerHTML = advice.tp_levels.map(lvl => {
                const rawClose = Number(lvl.close_pct || 0);
                const closePctDisplay = (rawClose > 0 && rawClose <= 1) ? Math.round(rawClose * 100) : Math.round(rawClose);
                const moveStr = (lvl.price_move_pct != null) ? ` <small>(${sign}${Math.abs(lvl.price_move_pct)}% giá)</small>` : '';
                const rawPxJs = escapeHtml(String(lvl.price != null ? lvl.price : ''));
                const holdStr = lvl.holding_estimate ? `~${escapeHtml(lvl.holding_estimate)}` : '';
                return `
                <div class="tp-row">
                  <span class="tp-label">${escapeHtml(lvl.label)} (đóng ${closePctDisplay}%)</span>
                  <span class="tp-price">${fmtUsd(lvl.price)}${moveStr}</span>
                  <span class="tp-margin-profit">+${escapeHtml(lvl.margin_profit_pct)}% vốn ký quỹ</span>
                  <span class="tp-holding">${holdStr}</span>
                  <button class="btn-copy-mini" data-raw="${rawPxJs}" onclick="copyRaw(this.getAttribute('data-raw'))">📋 Copy</button>
                </div>
              `;
              }).join('');
            }
            const feasEl = document.getElementById('adviceFeasibilityBox');
            if (feasEl) {
              const feasMsg = advice.target_feasibility || '';
              feasEl.textContent = feasMsg;
              feasEl.style.display = feasMsg ? 'block' : 'none';
              feasEl.className = 'feasibility-box' + (feasMsg.includes('⚠️') ? ' warn' : '');
            }
          } else {
            swingTpBox.style.display = 'none';
          }
        }
      }

      // Reasoning Checklist
      const reasoningList = document.getElementById('adviceReasoningList');
      if (reasoningList && Array.isArray(advice.reasoning)) {
        reasoningList.innerHTML = advice.reasoning.map(r => {
          const isWarn = r.includes('⚠️');
          const isOk = r.includes('ủng hộ') || r.includes('ĐỒNG THUẬN') || r.includes('dư địa') || r.includes('Không có');
          const itemClass = isWarn ? 'warn' : (isOk ? 'ok' : 'info');
          const icon = isWarn ? '⚠️' : (isOk ? '✅' : 'ℹ️');
          const cleanText = String(r || '').replace(/^[⚠️✅ℹ️\s]+/, '');
          return `<li class="reasoning-item ${itemClass}"><span>${icon}</span><span>${escapeHtml(cleanText)}</span></li>`;
        }).join('');
      }
    }

    // --- CHUYỂN ĐỔI TÀI SẢN & KHUNG GIỜ ---
    function selectAsset(asset) {
      currentAsset = asset;
      document.querySelectorAll('[id^="btnAsset"]').forEach(btn => {
        btn.classList.toggle('active', btn.id === 'btnAsset' + asset);
      });
      document.getElementById('activeChartTitle').textContent = `[${asset} · ${currentTimeframe}]`;
      fetchCandleData();
      if (cachedSnapshot) {
        if (cachedSnapshot.indicators) {
          updateCompositeGauge(cachedSnapshot.indicators[asset]?.[currentTimeframe]);
        }
        renderAdviceCard(cachedSnapshot, asset, currentTimeframe);
      }
    }

    function selectTimeframe(tf) {
      currentTimeframe = tf;
      ['15m', '1h', '4h'].forEach(t => {
        const btn = document.getElementById('btnTf' + t);
        if (btn) btn.classList.toggle('active', t === tf);
      });
      document.getElementById('activeChartTitle').textContent = `[${currentAsset} · ${tf}]`;
      fetchCandleData();
      if (cachedSnapshot) {
        if (cachedSnapshot.indicators) {
          updateCompositeGauge(cachedSnapshot.indicators[currentAsset]?.[tf]);
        }
        renderAdviceCard(cachedSnapshot, currentAsset, tf);
      }
    }

    // --- MODAL CẤU HÌNH ---
    async function openConfigModal() {
      const tokenInput = document.getElementById('cfgAdminToken');
      if (tokenInput) {
        tokenInput.value = sessionStorage.getItem('admin_token') || '';
      }
      const statusBox = document.getElementById('cfgModalStatus');
      if (statusBox) {
        statusBox.style.display = 'none';
        statusBox.textContent = '';
      }
      const discordStatusEl = document.getElementById('cfgDiscordStatus');
      if (discordStatusEl) {
        discordStatusEl.textContent = 'Đang kiểm tra trạng thái Discord...';
        try {
          const r = await fetch('/api/config');
          if (r.ok) {
            const cfgData = await r.json();
            discordStatusEl.textContent = cfgData.discord_configured
              ? '✅ Discord Webhook: Đã cấu hình (URL được ẩn để bảo mật)'
              : '⚪ Discord Webhook: Chưa cấu hình';
          }
        } catch (e) {
          discordStatusEl.textContent = '';
        }
      }
      document.getElementById('configModal').style.display = 'flex';
    }
    function closeConfigModal() {
      document.getElementById('configModal').style.display = 'none';
    }
    async function saveConfig() {
      const adminToken     = (document.getElementById('cfgAdminToken')?.value || '').trim();
      const twelveKey      = (document.getElementById('cfgTwelveKey')?.value || '').trim();
      const discordWebhook = (document.getElementById('cfgDiscordWebhook')?.value || '').trim();
      const statusBox      = document.getElementById('cfgModalStatus');

      if (adminToken) {
        sessionStorage.setItem('admin_token', adminToken);
      } else {
        sessionStorage.removeItem('admin_token');
      }

      const headers = { 'Content-Type': 'application/json' };
      if (adminToken) {
        headers['Authorization'] = 'Bearer ' + adminToken;
      }

      try {
        const res = await fetch('/api/config', {
          method: 'POST',
          headers: headers,
          body: JSON.stringify({
            twelvedata_api_key: twelveKey,
            discord_webhook_url: discordWebhook
          })
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 403) {
          const msg = data.message || 'Cấu hình nóng đang bị tắt trên máy chủ (config disabled - ADMIN_TOKEN chưa được thiết lập).';
          if (statusBox) {
            statusBox.style.display = 'block';
            statusBox.style.background = 'rgba(239,68,68,0.15)';
            statusBox.style.color = '#fca5a5';
            statusBox.textContent = '🔒 ' + msg;
          }
          alert(msg);
          return;
        }
        if (!res.ok) {
          const msg = data.message || ('Lỗi xác thực hoặc cấu hình (HTTP ' + res.status + ')');
          if (statusBox) {
            statusBox.style.display = 'block';
            statusBox.style.background = 'rgba(239,68,68,0.15)';
            statusBox.style.color = '#fca5a5';
            statusBox.textContent = '⚠️ ' + msg;
          }
          alert(msg);
          return;
        }
        alert(data.message || 'Đã cập nhật cấu hình thành công!');
        closeConfigModal();
        updateDashboard();
      } catch (err) {
        alert('Lỗi lưu cấu hình: ' + err);
      }
    }

    // --- PERFORMANCE TRACKER (PAPER-TRACKING FORWARD-TEST) ---
    const perfFilters = {
      asset: 'ALL',
      tf: 'ALL',
      conf: 'ALL',
      dir: 'ALL'
    };
    let cachedPerfJsonStr = '';
    let perfFetchSeq = 0;

    function setPerfFilter(category, val) {
      perfFilters[category] = val;
      cachedPerfJsonStr = '';
      document.querySelectorAll(`.perf-filter-btn[data-filter="${category}"]`).forEach(btn => {
        btn.classList.toggle('active', btn.getAttribute('data-val') === val);
      });
      fetchPerformanceData();
    }

    function escapeHtml(val) {
      return String(val == null ? '' : val)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function applyPerformanceViewMode(isExchangeLive, modeLabel, haltedAssets) {
      const titleEl = document.getElementById('perfCardTitle');
      const paperDisc = document.getElementById('paperDisclaimerBox');
      const liveInfo = document.getElementById('liveExchangeInfoBar');
      const driftEl = document.getElementById('liveDriftAlert');
      const confGroup = document.getElementById('perfConfFilterGroup');
      const paperSec = document.getElementById('paperTracksSection');
      const livePosSec = document.getElementById('liveOpenPositionsSection');
      const liveOrdSec = document.getElementById('liveOpenOrdersSection');
      const liveClsSec = document.getElementById('liveClosedPositionsSection');
      const eqTitle = document.getElementById('equityChartTitle');
      const eqAxis = document.getElementById('equityChartAxisHint');

      if (titleEl) {
        titleEl.textContent = isExchangeLive
          ? `📊 Hiệu Suất & Vị Thế Thực Tế OKX (${String(modeLabel || 'LIVE').toUpperCase()} API)`
          : '📊 Hiệu Suất Đề Xuất (Paper-Tracking Forward-Test)';
      }
      if (paperDisc) paperDisc.style.display = isExchangeLive ? 'none' : 'block';
      if (liveInfo) liveInfo.style.display = isExchangeLive ? 'block' : 'none';
      if (confGroup) confGroup.style.display = isExchangeLive ? 'none' : 'inline-flex';
      if (paperSec) paperSec.style.display = isExchangeLive ? 'none' : 'block';
      if (livePosSec) livePosSec.style.display = isExchangeLive ? 'block' : 'none';
      if (liveOrdSec) liveOrdSec.style.display = isExchangeLive ? 'block' : 'none';
      if (liveClsSec) liveClsSec.style.display = isExchangeLive ? 'block' : 'none';
      if (driftEl) {
        const halted = Array.isArray(haltedAssets) ? haltedAssets : [];
        if (isExchangeLive && halted.length > 0) {
          driftEl.style.display = 'block';
          driftEl.textContent = `⚠️ Cảnh báo DRIFT: Phát hiện vị thế/lệnh không khớp DB trên OKX cho mã: ${halted.join(', ')}. Hệ thống đang tạm chặn mở lệnh mới các mã này.`;
        } else if (!isExchangeLive || halted.length === 0) {
          driftEl.style.display = 'none';
          driftEl.textContent = '';
        }
      }
      if (eqTitle) {
        eqTitle.textContent = isExchangeLive
          ? '📈 Biểu Đồ Lãi/Lỗ Thực Tế OKX (Realized PnL tích lũy theo USDT)'
          : '📈 Biểu Đồ Tăng Trưởng Vốn (Equity Curve theo R-Multiple)';
      }
      if (eqAxis) {
        eqAxis.textContent = isExchangeLive
          ? 'Trục X: Số vị thế đóng | Trục Y: Tổng Realized PnL (USDT)'
          : 'Trục X: Số lệnh | Trục Y: Tổng R tích lũy';
      }
    }

    function renderPerformanceUnavailable(errMsg, isExchangeLive, modeLabel) {
      applyPerformanceViewMode(
        isExchangeLive,
        modeLabel,
        (cachedSnapshot && cachedSnapshot.execution_summary && cachedSnapshot.execution_summary.halted_assets) || []
      );
      const safeErr = escapeHtml(errMsg || 'Tạm thời không tải được dữ liệu.');
      const perfErrEl = document.getElementById('livePerfErrorBanner');
      if (perfErrEl) {
        perfErrEl.style.display = 'block';
        perfErrEl.textContent = `⚠️ Không thể tải dữ liệu hiệu suất: ${errMsg || 'Lỗi máy chủ'}`;
      }
      // Clear stale filtered KPIs, SVG chart, and timestamp (never touch wallet KPIs owned by execution_summary)
      const setTxt = (id, val, cls) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.textContent = val;
        if (cls !== undefined) el.className = cls;
      };
      setTxt('kpiNetPnlUsdt', '--', 'kpi-val val-muted');
      setTxt('kpiNetPnlSub', 'Không có dữ liệu');
      setTxt('kpiAvgRoiMargin', '--', 'kpi-val val-muted');
      setTxt('kpiLiquidatedCount', '--', 'kpi-val val-muted');
      setTxt('kpiPendingExpiredSub', 'Pending Expired: --');
      setTxt('kpiProfitFactor', '--', 'kpi-val val-muted');
      setTxt('kpiProfitFactorSub', 'Không có dữ liệu');
      setTxt('kpiExpectancy', '--', 'kpi-val val-muted');
      setTxt('kpiMaxDrawdown', '--', 'kpi-val val-muted');
      setTxt('kpiWinRate', '--', 'kpi-val val-muted');
      setTxt('kpiWinCountSub', '--');
      setTxt('kpiFillRate', '--', 'kpi-val val-muted');
      setTxt('kpiSampleSize', '--', 'kpi-val val-muted');
      setTxt('kpiSampleSizeSub', 'Tạm thời không khả dụng');
      setTxt('perfLastUpdated', '--');
      const warnBadge = document.getElementById('sampleWarningBadge');
      if (warnBadge) warnBadge.style.display = 'none';
      const svg = document.getElementById('equitySvg');
      if (svg) {
        svg.innerHTML = `<line x1="0" y1="110" x2="800" y2="110" stroke="#334155" stroke-dasharray="4,4" /><text x="400" y="115" fill="#f87171" font-size="13" text-anchor="middle">${safeErr}</text>`;
      }
      const nonUsdtEl = document.getElementById('liveNonUsdtNotice');
      if (nonUsdtEl) {
        nonUsdtEl.style.display = 'none';
        nonUsdtEl.textContent = '';
      }
      const clearRow = (id, cols) => {
        const el = document.getElementById(id);
        if (el) el.innerHTML = `<tr><td colspan="${cols}" style="text-align:center;color:var(--red);padding:20px;">${safeErr}</td></tr>`;
      };
      if (isExchangeLive) {
        clearRow('liveOpenPositionsTbody', 13);
        clearRow('liveOpenOrdersTbody', 9);
        clearRow('liveClosedPositionsTbody', 9);
        setTxt('liveOpenPositionsCount', '--');
        setTxt('liveOpenOrdersCount', '--');
        setTxt('liveClosedPositionsCount', '--');
      } else {
        clearRow('recentTracksTbody', 11);
      }
    }

    async function fetchPerformanceData() {
      const reqSeq = ++perfFetchSeq;
      try {
        const query = new URLSearchParams({
          asset: perfFilters.asset,
          tf: perfFilters.tf,
          confidence: perfFilters.conf,
          limit: '50'
        });
        if (perfFilters.dir && perfFilters.dir !== 'ALL') {
          query.set('direction', perfFilters.dir);
        }
        const res = await fetch(`/api/performance?${query.toString()}`);
        if (reqSeq !== perfFetchSeq) return;
        const data = await res.json().catch(() => null);
        if (reqSeq !== perfFetchSeq) return;
        const es = cachedSnapshot && cachedSnapshot.execution_summary;
        const isSnapExchange = Boolean(
          es && es.enabled && (String(es.mode || '').toUpperCase() === 'TESTNET' || (String(es.mode || '').toUpperCase() === 'LIVE' && es.live_armed))
        );
        const isDataExchange = Boolean(
          data && (data.tracking_mode === 'exchange_live' || data.tracking_mode === 'exchange_testnet')
        );
        const isExMode = isDataExchange || isSnapExchange;
        const modeLabel = (data && data.mode) || (es && es.mode) || 'LIVE';
        if (!res.ok || !data || data.summary_available === false) {
          cachedPerfJsonStr = '';
          renderPerformanceUnavailable((data && (data.error || data.message)) || `HTTP ${res.status}`, isExMode, modeLabel);
          return;
        }
        const jsonStr = JSON.stringify(data);
        if (jsonStr === cachedPerfJsonStr) return; // Không redraw nếu dữ liệu không đổi
        cachedPerfJsonStr = jsonStr;
        renderPerformance(data);
      } catch (err) {
        if (reqSeq !== perfFetchSeq) return;
        cachedPerfJsonStr = '';
        console.error('Error fetching performance metrics:', err);
        const es = cachedSnapshot && cachedSnapshot.execution_summary;
        const isSnapExchange = Boolean(
          es && es.enabled && (String(es.mode || '').toUpperCase() === 'TESTNET' || (String(es.mode || '').toUpperCase() === 'LIVE' && es.live_armed))
        );
        renderPerformanceUnavailable(String(err), isSnapExchange, (es && es.mode) || 'LIVE');
      }
    }

    function renderAccountWalletSummary(w, isLiveExchange = false) {
      if (!w) return;
      const eqEl = document.getElementById('kpiTotalEquity');
      const eqSub = document.getElementById('kpiTotalEquitySub');
      if (eqEl && w.total_equity != null && Number.isFinite(Number(w.total_equity))) {
        const eq = Number(w.total_equity);
        eqEl.textContent = `$${eq.toFixed(2)}`;
        eqEl.className = 'kpi-val ' + (eq >= 100 ? 'val-green' : 'val-yellow');
        if (eqSub) {
          const locked = Number(w.locked_margin || 0);
          const unrl = Number(w.unrealized_pnl || 0);
          const unrlSign = unrl > 0 ? '+' : '';
          eqSub.textContent = isLiveExchange
            ? `In use: $${locked.toFixed(2)} · Floating PnL: ${unrlSign}$${unrl.toFixed(2)}`
            : `Locked: $${locked.toFixed(2)} · Unrealized: ${unrlSign}$${unrl.toFixed(2)}`;
        }
      }
      const fcEl = document.getElementById('kpiFreeCash');
      const fcSub = document.getElementById('kpiFreeCashSub');
      if (fcEl && w.free_cash != null && Number.isFinite(Number(w.free_cash))) {
        fcEl.textContent = `$${Number(w.free_cash).toFixed(2)}`;
      }
      if (fcSub) {
        if (isLiveExchange) {
          if (w.balance_stale) {
            const staleDt = w.last_balance_sync_ts && Number(w.last_balance_sync_ts) > 0
              ? ` (cập nhật ${new Date(Number(w.last_balance_sync_ts) * 1000).toISOString().replace('T', ' ').slice(11, 19)} UTC)`
              : '';
            fcSub.textContent = `⚠️ Số dư cũ — lỗi đồng bộ OKX${staleDt}`;
          } else {
            fcSub.textContent = 'Vốn khả dụng thực OKX (Available)';
          }
        } else {
          fcSub.textContent = 'Vốn khả dụng mô phỏng (x5 · 15%)';
        }
      }
    }

    function renderFilteredPerfWalletKpis(m) {
      if (!m) return;
      const pnlEl = document.getElementById('kpiNetPnlUsdt');
      const pnlSub = document.getElementById('kpiNetPnlSub');
      if (pnlEl && m.net_pnl_usdt != null) {
        const pnl = Number(m.net_pnl_usdt);
        const sign = pnl > 0 ? '+' : '';
        pnlEl.textContent = `${sign}$${pnl.toFixed(2)}`;
        pnlEl.className = 'kpi-val ' + (pnl > 0 ? 'val-green' : (pnl < 0 ? 'val-red' : 'val-muted'));
        if (pnlSub && m.total_fees_paid != null) {
          pnlSub.textContent = `Tổng phí đã trả: $${Number(m.total_fees_paid).toFixed(4)}`;
        }
      }
      const roiEl = document.getElementById('kpiAvgRoiMargin');
      if (roiEl && m.avg_roi_margin_pct != null) {
        const roi = Number(m.avg_roi_margin_pct);
        const sign = roi > 0 ? '+' : '';
        roiEl.textContent = `${sign}${roi.toFixed(2)}%`;
        roiEl.className = 'kpi-val ' + (roi > 0 ? 'val-green' : (roi < 0 ? 'val-red' : 'val-muted'));
      }
      const liqEl = document.getElementById('kpiLiquidatedCount');
      const peSub = document.getElementById('kpiPendingExpiredSub');
      if (liqEl && m.liquidated_count != null) {
        const lc = Number(m.liquidated_count);
        liqEl.textContent = `${lc}`;
        liqEl.className = 'kpi-val ' + (lc > 0 ? 'val-red' : 'val-green');
      }
      if (peSub && m.pending_expired_count != null) {
        peSub.textContent = `Pending Expired: ${Number(m.pending_expired_count)}`;
      }
    }

    function renderExecutionSummary(es) {
      const bar = document.getElementById('executionSummaryBar');
      if (!bar || !es) return;
      const modeEl = document.getElementById('execSumMode');
      const slotsEl = document.getElementById('execSumSlots');
      const countsEl = document.getElementById('execSumCounts');
      const errEl = document.getElementById('execSumErr');
      bar.style.display = 'block';
      if (modeEl) {
        const modeTxt = String(es.mode || 'OFF').toUpperCase();
        let reconTxt = 'Disabled';
        if (modeTxt === 'OFF' || !es.enabled) {
          reconTxt = 'Disabled';
        } else if (modeTxt === 'TESTNET') {
          reconTxt = es.startup_reconciled ? 'Reconciled' : 'Chưa Reconcile';
        } else if (modeTxt === 'LIVE') {
          if (es.live_armed) {
            reconTxt = es.startup_reconciled ? 'Armed · Reconciled' : 'Armed · Chưa Reconcile';
          } else {
            reconTxt = 'Chặn đặt lệnh (Fail-Closed)';
          }
        } else if (modeTxt === 'SHADOW') {
          reconTxt = 'Shadow';
        } else {
          reconTxt = 'Chặn đặt lệnh (Fail-Closed)';
        }
        const ksTxt = es.kill_switch ? ' · KILL_SWITCH ON' : '';
        const floorTxt = es.equity_floor_breached ? ' · EQUITY FLOOR TRIPPED' : '';
        modeEl.textContent = `${modeTxt} (${reconTxt}${ksTxt}${floorTxt})`;
      }
      if (!es.enabled) {
        if (slotsEl) slotsEl.textContent = 'Slots: Tắt';
        if (countsEl) countsEl.textContent = '';
        if (errEl) { errEl.style.display = 'none'; errEl.textContent = ''; }
        return;
      }
      if (es.summary_available === false) {
        if (slotsEl) slotsEl.textContent = 'Tạm thời chưa đọc được dữ liệu DB';
        if (countsEl) countsEl.textContent = '';
        if (errEl) {
          errEl.style.display = 'block';
          errEl.textContent = es.summary_error ? `Lỗi đọc trạng thái: ${String(es.summary_error)}` : 'Lỗi đọc trạng thái DB';
        }
        return;
      }
      if (slotsEl) {
        const maxSlots = es.max_active_positions != null ? ` / ${Number(es.max_active_positions)}` : '';
        slotsEl.textContent = `Slots active: ${es.active_slot_count ?? 0}${maxSlots}`;
      }
      const syncEl = document.getElementById('execSumSync');
      if (syncEl) {
        const parts = [];
        if (es.last_reconcile_ts && Number(es.last_reconcile_ts) > 0) {
          const dt = new Date(Number(es.last_reconcile_ts) * 1000);
          parts.push(`Đồng bộ OKX: ${dt.toISOString().replace('T', ' ').slice(0, 19)} UTC`);
        }
        if (es.balance_stale) {
          const bDt = es.last_balance_sync_ts && Number(es.last_balance_sync_ts) > 0
            ? new Date(Number(es.last_balance_sync_ts) * 1000).toISOString().replace('T', ' ').slice(0, 19) + ' UTC'
            : 'chưa có';
          parts.push(`⚠️ Số dư cũ (${bDt})`);
        }
        syncEl.textContent = parts.length > 0 ? ` · ${parts.join(' · ')}` : '';
      }
      if (countsEl) {
        const sc = es.status_counts || {};
        const pairs = Object.keys(sc).sort().map(k => `${k}: ${sc[k]}`);
        countsEl.textContent = pairs.length > 0 ? `Intents: ${pairs.join(', ')}` : 'Intents: 0';
      }
      if (errEl) {
        if (es.last_error) {
          const le = es.last_error;
          const parts = [
            le.signal_key || '',
            le.status || '',
            le.reason_code || '',
            le.okx_code ? `OKX ${le.okx_code}` : '',
            le.okx_msg || ''
          ].filter(Boolean);
          errEl.style.display = 'block';
          errEl.textContent = `Lỗi gần nhất: ${parts.join(' | ')}`;
        } else {
          errEl.style.display = 'none';
          errEl.textContent = '';
        }
      }
    }

    function renderPerformance(data) {
      if (!data || !data.metrics) return;
      const perfErrEl = document.getElementById('livePerfErrorBanner');
      if (perfErrEl) {
        perfErrEl.style.display = 'none';
        perfErrEl.textContent = '';
      }
      const m = data.metrics;
      const isExchangeLive = (data.tracking_mode === 'exchange_live' || data.tracking_mode === 'exchange_testnet');
      if (!isExchangeLive) {
        renderAccountWalletSummary(m, false);
      }
      renderFilteredPerfWalletKpis(m);
      applyPerformanceViewMode(isExchangeLive, data.mode || 'LIVE', data.halted_assets || []);

      // Update timestamp
      const timeEl = document.getElementById('perfLastUpdated');
      if (timeEl) timeEl.textContent = data.last_updated || '';

      // Sample size warning badge
      const warnBadge = document.getElementById('sampleWarningBadge');
      if (warnBadge) {
        if (m.sample_size_warning) {
          warnBadge.style.display = 'inline-flex';
          warnBadge.textContent = '⚠️ ' + m.sample_size_warning;
        } else {
          warnBadge.style.display = 'none';
        }
      }

      // 1. Profit Factor
      const pfEl = document.getElementById('kpiProfitFactor');
      const pfSub = document.getElementById('kpiProfitFactorSub');
      if (pfEl) {
        if (m.closed_count < 30) {
          pfEl.textContent = m.profit_factor !== null && m.profit_factor !== undefined ? Number(m.profit_factor).toFixed(2) : '--';
          pfEl.className = 'kpi-val val-muted';
          if (pfSub) pfSub.textContent = 'Chưa đủ 30 mẫu để khẳng định';
        } else if (m.profit_factor === null || m.profit_factor === undefined) {
          pfEl.textContent = 'N/A';
          pfEl.className = 'kpi-val val-muted';
          if (pfSub) pfSub.textContent = 'Không có lệnh lỗ';
        } else {
          pfEl.textContent = Number(m.profit_factor).toFixed(2);
          if (m.profit_factor > 1.2) pfEl.className = 'kpi-val val-green';
          else if (m.profit_factor >= 1.0) pfEl.className = 'kpi-val val-yellow';
          else pfEl.className = 'kpi-val val-red';
          if (pfSub) pfSub.textContent = m.profit_factor >= 1.0 ? 'Hệ thống có lợi thế thống kê' : 'Hệ thống đang âm vốn';
        }
      }

      // 2. Expectancy
      const expEl = document.getElementById('kpiExpectancy');
      if (expEl) {
        if (isExchangeLive) {
          const exU = Number(m.expectancy_usdt || 0);
          const sign = exU > 0 ? '+' : '';
          expEl.textContent = `${sign}$${exU.toFixed(2)} / lệnh`;
          expEl.className = 'kpi-val ' + (exU > 0 ? 'val-green' : (exU < 0 ? 'val-red' : 'val-muted'));
        } else {
          const sign = m.expectancy_r > 0 ? '+' : '';
          expEl.textContent = `${sign}${m.expectancy_r.toFixed(2)}R / lệnh`;
          expEl.className = 'kpi-val ' + (m.expectancy_r > 0 ? 'val-green' : (m.expectancy_r < 0 ? 'val-red' : 'val-muted'));
        }
      }

      // 3. Max Drawdown
      const ddEl = document.getElementById('kpiMaxDrawdown');
      if (ddEl) {
        ddEl.textContent = isExchangeLive
          ? `$${Number(m.max_drawdown_usdt || 0).toFixed(2)}`
          : `${m.max_drawdown_r.toFixed(2)}R`;
      }

      // 4. Win Rate
      const wrEl = document.getElementById('kpiWinRate');
      const wcSub = document.getElementById('kpiWinCountSub');
      if (wrEl) {
        wrEl.textContent = `${Number(m.win_rate_pct || 0).toFixed(1)}%`;
        const denom = isExchangeLive ? Number(m.closed_count || 0) : (Number(m.win_count || 0) + Number(m.loss_count || 0));
        if (wcSub) wcSub.textContent = `${m.win_count} thắng / ${denom} lệnh đóng`;
      }

      // 5. Entry Fill Rate
      const frEl = document.getElementById('kpiFillRate');
      if (frEl) {
        frEl.textContent = `${Number(m.entry_fill_rate_pct || 0).toFixed(1)}%`;
      }

      // 6. Sample Size
      const ssEl = document.getElementById('kpiSampleSize');
      const ssSub = document.getElementById('kpiSampleSizeSub');
      if (ssEl) {
        ssEl.textContent = `${m.closed_count} / 30`;
        if (m.closed_count >= 30) {
          ssEl.className = 'kpi-val val-green';
          if (ssSub) ssSub.textContent = 'Đủ điều kiện thống kê tin cậy';
        } else {
          ssEl.className = 'kpi-val val-yellow';
          if (ssSub) ssSub.textContent = `Cần thêm ${30 - m.closed_count} lệnh nữa`;
        }
      }

      if (isExchangeLive) {
        renderEquitySvgUsdt(m.equity_curve_usdt || []);
        renderLiveOpenPositions(data.open_positions || [], data.non_usdt_positions || []);
        renderLiveOpenOrders(data.open_orders || []);
        renderLiveClosedPositions(data.closed_positions || []);
      } else {
        renderEquitySvg(m.equity_curve_r || []);
        renderRecentTracks(data.recent_tracks || []);
      }
    }

    function renderEquitySvgUsdt(curve) {
      const svg = document.getElementById('equitySvg');
      if (!svg) return;
      if (!curve || curve.length === 0) {
        svg.innerHTML = `
          <line x1="0" y1="110" x2="800" y2="110" stroke="#334155" stroke-dasharray="4,4" />
          <text x="400" y="115" fill="#94a3b8" font-size="13" text-anchor="middle">Chưa có vị thế đóng trên OKX để vẽ biểu đồ lãi/lỗ thực tế.</text>
        `;
        return;
      }
      const points = [{ cumulative_usdt: 0.0 }, ...curve];
      let minV = 0.0;
      let maxV = 0.0;
      points.forEach(p => {
        const v = Number(p.cumulative_usdt || 0);
        if (v < minV) minV = v;
        if (v > maxV) maxV = v;
      });
      const range = (maxV - minV) || 1.0;
      const padY = range * 0.15;
      const yMin = minV - padY;
      const yMax = maxV + padY;
      const W = 800, H = 220, pL = 56, pR = 20, pT = 20, pB = 30;
      const toX = (idx) => points.length <= 1 ? pL : pL + (idx / (points.length - 1)) * (W - pL - pR);
      const toY = (val) => pT + (1 - (val - yMin) / (yMax - yMin)) * (H - pT - pB);
      const zeroY = toY(0.0);
      const coords = points.map((p, i) => `${toX(i).toFixed(1)},${toY(Number(p.cumulative_usdt || 0)).toFixed(1)}`).join(' ');
      const areaCoords = `${toX(0)},${zeroY} ${coords} ${toX(points.length - 1)},${zeroY}`;
      const lastVal = Number(points[points.length - 1].cumulative_usdt || 0);
      const strokeColor = lastVal >= 0 ? '#10b981' : '#ef4444';
      const gradId = lastVal >= 0 ? 'gradGreenU' : 'gradRedU';
      svg.innerHTML = `
        <defs>
          <linearGradient id="gradGreenU" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#10b981" stop-opacity="0.35"/>
            <stop offset="100%" stop-color="#10b981" stop-opacity="0.0"/>
          </linearGradient>
          <linearGradient id="gradRedU" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#ef4444" stop-opacity="0.35"/>
            <stop offset="100%" stop-color="#ef4444" stop-opacity="0.0"/>
          </linearGradient>
        </defs>
        <line x1="${pL}" y1="${toY(yMax - padY)}" x2="${W - pR}" y2="${toY(yMax - padY)}" stroke="#1e293b" stroke-width="1" />
        <line x1="${pL}" y1="${zeroY}" x2="${W - pR}" y2="${zeroY}" stroke="#475569" stroke-width="1.5" stroke-dasharray="3,3" />
        <line x1="${pL}" y1="${toY(yMin + padY)}" x2="${W - pR}" y2="${toY(yMin + padY)}" stroke="#1e293b" stroke-width="1" />
        <text x="${pL - 8}" y="${zeroY + 4}" fill="#94a3b8" font-size="11" text-anchor="end">$0</text>
        <text x="${pL - 8}" y="${toY(maxV) + 4}" fill="#10b981" font-size="11" text-anchor="end">+$${maxV.toFixed(2)}</text>
        ${minV < 0 ? `<text x="${pL - 8}" y="${toY(minV) + 4}" fill="#ef4444" font-size="11" text-anchor="end">$${minV.toFixed(2)}</text>` : ''}
        <polygon points="${areaCoords}" fill="url(#${gradId})" />
        <polyline fill="none" stroke="${strokeColor}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" points="${coords}" />
        ${points.map((p, i) => {
          const v = Number(p.cumulative_usdt || 0);
          const lbl = i === 0 ? 'Bắt đầu: $0.00' : `${escapeHtml(p.asset)} (${escapeHtml(p.closed_at_str)}): ${v >= 0 ? '+' : ''}$${v.toFixed(2)}`;
          return `<circle cx="${toX(i)}" cy="${toY(v)}" r="3" fill="${v >= 0 ? '#10b981' : '#ef4444'}" stroke="#090d16" stroke-width="1.5"><title>${lbl}</title></circle>`;
        }).join('')}
        <text x="${toX(points.length - 1)}" y="${H - 8}" fill="#94a3b8" font-size="11" text-anchor="middle">Lệnh #${points.length - 1}</text>
      `;
    }

    function _fmtPx(val) {
      if (val == null || val === '') return '--';
      if (val === 'MARKET') return 'MARKET';
      const n = Number(val);
      if (!Number.isFinite(n)) return escapeHtml(val);
      return '$' + n.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4});
    }

    function renderLiveOpenPositions(positions, nonUsdtPositions = []) {
      const tbody = document.getElementById('liveOpenPositionsTbody');
      const cntEl = document.getElementById('liveOpenPositionsCount');
      const nonUsdtEl = document.getElementById('liveNonUsdtNotice');
      const nonList = Array.isArray(nonUsdtPositions) ? nonUsdtPositions : [];
      if (cntEl) {
        cntEl.textContent = nonList.length > 0
          ? `${positions.length} vị thế USDT · ${nonList.length} ngoài USDT`
          : `${positions.length} vị thế`;
      }
      if (nonUsdtEl) {
        if (nonList.length > 0) {
          const itemsTxt = nonList.map(np => {
            const dTxt = String(np.direction).toUpperCase() === 'BUY' ? 'LONG' : 'SHORT';
            return `${np.inst_id} (${np.ccy || 'non-USDT'} · ${dTxt} ${np.size_contracts} · DRIFT/ngoài phạm vi USDT)`;
          }).join('; ');
          nonUsdtEl.style.display = 'block';
          nonUsdtEl.textContent = `⚠️ Có ${nonList.length} vị thế ngoài USDT đang mở trên OKX (không cộng vào KPI USDT): ${itemsTxt}`;
        } else {
          nonUsdtEl.style.display = 'none';
          nonUsdtEl.textContent = '';
        }
      }
      if (!tbody) return;
      if (!positions || positions.length === 0) {
        const emptyMsg = nonList.length > 0
          ? `Không có vị thế USDT-SWAP; có ${nonList.length} vị thế ngoài USDT (xem cảnh báo bên dưới).`
          : 'Hiện không có vị thế mở nào trên OKX.';
        tbody.innerHTML = `<tr><td colspan="13" style="text-align:center;color:var(--text-muted);padding:20px;">${escapeHtml(emptyMsg)}</td></tr>`;
        return;
      }
      tbody.innerHTML = positions.map(p => {
        const isBuy = String(p.direction).toUpperCase() === 'BUY';
        const dirCol = isBuy ? 'var(--green)' : 'var(--red)';
        const dirTxt = isBuy ? 'LONG' : 'SHORT';
        const upl = Number(p.upl || 0);
        const roi = p.upl_ratio_pct != null ? Number(p.upl_ratio_pct) : null;
        const uplCol = upl > 0 ? 'var(--green)' : (upl < 0 ? 'var(--red)' : 'var(--text-muted)');
        const uplStr = `${upl > 0 ? '+' : ''}$${upl.toFixed(2)}` + (roi != null ? ` (${roi > 0 ? '+' : ''}${roi.toFixed(2)}%)` : '');
        const slHtml = (p.be_sl_verified && p.be_sl_price)
          ? `<span style="color:var(--green);font-size:0.78rem;font-weight:600;">🛡️ ${_fmtPx(p.be_sl_price)}</span>`
          : (p.be_sl_planned_price
              ? `<span style="color:#fbbf24;font-size:0.75rem;font-weight:600;">⚠️ Chưa xác minh (DB: ${_fmtPx(p.be_sl_planned_price)})</span>`
              : '<span style="color:var(--text-muted);font-size:0.75rem;">Chưa bật</span>');
        const tpList = Array.isArray(p.tp_prices) ? p.tp_prices : [];
        const tpHtml = tpList.length > 0
          ? `<span style="font-size:0.75rem;color:#cbd5e1;">${tpList.length} lệnh (${tpList.map(x => _fmtPx(x)).join(' / ')})</span>`
          : '<span style="color:var(--text-muted);font-size:0.75rem;">--</span>';
        const stHtml = p.tracked
          ? '<span class="status-badge-track" style="background:rgba(16,185,129,0.15);color:#10b981;border:1px solid #10b98140;">✅ Tracked</span>'
          : '<span class="status-badge-track" style="background:rgba(239,68,68,0.18);color:#f87171;border:1px solid #ef444460;">⚠️ DRIFT</span>';
        const levTxt = p.lever ? `${escapeHtml(p.lever)}x` : '';
        return `
          <tr>
            <td><strong>${escapeHtml(p.inst_id)}</strong><div style="font-size:0.7rem;color:var(--text-muted);">${escapeHtml(p.asset)}</div></td>
            <td><span class="conf-tag conf-mid">${escapeHtml(p.timeframe || '--')}</span></td>
            <td><strong style="color:${dirCol};">${dirTxt}</strong></td>
            <td style="text-align:right;font-family:monospace;">${escapeHtml(p.size_contracts)} <span style="font-size:0.72rem;color:var(--text-muted);">${levTxt}</span></td>
            <td style="text-align:right;font-family:monospace;">${_fmtPx(p.avg_px)}</td>
            <td style="text-align:right;font-family:monospace;">${_fmtPx(p.mark_px)}</td>
            <td style="text-align:right;font-family:monospace;color:#fca5a5;">${_fmtPx(p.liq_px)}</td>
            <td style="text-align:right;font-family:monospace;">${p.margin != null ? '$' + Number(p.margin).toFixed(2) : '--'}</td>
            <td style="text-align:center;">${Number(p.dca_count || 0)}</td>
            <td>${slHtml}</td>
            <td>${tpHtml}</td>
            <td style="text-align:right;font-family:monospace;font-weight:700;color:${uplCol};white-space:nowrap;">${uplStr}</td>
            <td>${stHtml}</td>
          </tr>
        `;
      }).join('');
    }

    function renderLiveOpenOrders(orders) {
      const tbody = document.getElementById('liveOpenOrdersTbody');
      const cntEl = document.getElementById('liveOpenOrdersCount');
      if (cntEl) cntEl.textContent = `${orders.length} lệnh`;
      if (!tbody) return;
      if (!orders || orders.length === 0) {
        tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:20px;">Hiện không có lệnh chờ hoặc TP/SL nào trên OKX.</td></tr>';
        return;
      }
      tbody.innerHTML = orders.map(o => {
        const isBuy = String(o.side).toLowerCase() === 'buy';
        const sideCol = isBuy ? 'var(--green)' : 'var(--red)';
        const isCond = o.order_kind === 'conditional';
        const kindTxt = isCond ? 'Conditional' : escapeHtml(o.ord_type || 'limit');
        const pxTxt = isCond
          ? `Trigger ${_fmtPx(o.trigger_px)} → ${escapeHtml(o.px || 'MARKET')}`
          : _fmtPx(o.px);
        const roleCol = o.role === 'UNTRACKED' ? '#f87171' : '#38bdf8';
        return `
          <tr>
            <td style="font-size:0.78rem;color:var(--text-muted);white-space:nowrap;">${escapeHtml(o.created_at_str || '--')}</td>
            <td><strong>${escapeHtml(o.inst_id)}</strong></td>
            <td>${kindTxt}</td>
            <td><span class="conf-tag" style="color:${roleCol};border:1px solid ${roleCol}40;">${escapeHtml(o.role || '--')}</span></td>
            <td><strong style="color:${sideCol};">${escapeHtml(String(o.side || '').toUpperCase())}</strong></td>
            <td style="text-align:right;font-family:monospace;">${pxTxt}</td>
            <td style="text-align:right;font-family:monospace;">${escapeHtml(o.filled_sz || '0')} / ${escapeHtml(o.sz || '0')}</td>
            <td style="text-align:center;">${o.reduce_only ? 'Yes' : 'No'}</td>
            <td>${escapeHtml(o.state || 'live')}</td>
          </tr>
        `;
      }).join('');
    }

    function renderLiveClosedPositions(closed) {
      const tbody = document.getElementById('liveClosedPositionsTbody');
      const cntEl = document.getElementById('liveClosedPositionsCount');
      if (cntEl) cntEl.textContent = `${closed.length} vị thế`;
      if (!tbody) return;
      if (!closed || closed.length === 0) {
        tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:20px;">Chưa có vị thế đã đóng nào trong lịch sử OKX.</td></tr>';
        return;
      }
      const closeTypeMap = {
        'liquidated': { label: '💥 Thanh lý', col: '#f87171' },
        'adl': { label: '⚠️ ADL', col: '#f59e0b' },
        'partial': { label: 'Đóng 1 phần', col: '#94a3b8' },
        'close': { label: 'Đóng toàn phần', col: '#10b981' },
      };
      tbody.innerHTML = closed.map(c => {
        const isBuy = String(c.direction).toUpperCase() === 'BUY';
        const dirCol = isBuy ? 'var(--green)' : 'var(--red)';
        const net = Number(c.realized_pnl || 0);
        const netCol = net > 0 ? 'var(--green)' : (net < 0 ? 'var(--red)' : 'var(--text-muted)');
        const roi = c.pnl_ratio_pct != null ? Number(c.pnl_ratio_pct) : null;
        const netStr = `${net > 0 ? '+' : ''}$${net.toFixed(4)}` + (roi != null ? ` (${roi > 0 ? '+' : ''}${roi.toFixed(2)}%)` : '');
        const feeSum = Number(c.fee || 0) + Number(c.funding_fee || 0);
        const ct = closeTypeMap[c.close_type] || closeTypeMap.close;
        return `
          <tr>
            <td style="font-size:0.78rem;color:var(--text-muted);white-space:nowrap;">${escapeHtml(c.closed_at_str || '--')}</td>
            <td><strong>${escapeHtml(c.inst_id)}</strong></td>
            <td><span class="conf-tag conf-mid">${escapeHtml(c.timeframe || '--')}</span></td>
            <td><strong style="color:${dirCol};">${isBuy ? 'LONG' : 'SHORT'}</strong></td>
            <td style="text-align:right;font-family:monospace;">${escapeHtml(c.close_total_pos || '--')}</td>
            <td style="text-align:right;font-family:monospace;">${_fmtPx(c.open_avg_px)} → ${_fmtPx(c.close_avg_px)}</td>
            <td style="text-align:right;font-family:monospace;color:var(--text-muted);">${feeSum >= 0 ? '+' : ''}$${feeSum.toFixed(4)}</td>
            <td style="text-align:right;font-family:monospace;font-weight:700;color:${netCol};white-space:nowrap;">${netStr}</td>
            <td><span class="status-badge-track" style="color:${ct.col};border:1px solid ${ct.col}40;">${ct.label}</span></td>
          </tr>
        `;
      }).join('');
    }

    function renderEquitySvg(curve) {
      const svg = document.getElementById('equitySvg');
      if (!svg) return;

      if (!curve || curve.length === 0) {
        svg.innerHTML = `
          <line x1="0" y1="110" x2="800" y2="110" stroke="#334155" stroke-dasharray="4,4" />
          <text x="400" y="115" fill="#94a3b8" font-size="13" text-anchor="middle">Chưa có lệnh đóng để vẽ biểu đồ tăng trưởng (cần ít nhất 1 lệnh kết thúc)</text>
        `;
        return;
      }

      const points = [{ cumulative_r: 0.0, track_id: 'Start' }, ...curve];
      let minR = 0.0;
      let maxR = 0.0;
      points.forEach(p => {
        if (p.cumulative_r < minR) minR = p.cumulative_r;
        if (p.cumulative_r > maxR) maxR = p.cumulative_r;
      });

      const range = (maxR - minR) || 2.0;
      const padY = range * 0.15;
      const yMin = minR - padY;
      const yMax = maxR + padY;

      const W = 800;
      const H = 220;
      const pL = 50;
      const pR = 20;
      const pT = 20;
      const pB = 30;

      function toX(idx) {
        if (points.length <= 1) return pL;
        return pL + (idx / (points.length - 1)) * (W - pL - pR);
      }
      function toY(val) {
        return pT + (1 - (val - yMin) / (yMax - yMin)) * (H - pT - pB);
      }

      const zeroY = toY(0.0);
      const coords = points.map((p, i) => `${toX(i).toFixed(1)},${toY(p.cumulative_r).toFixed(1)}`).join(' ');
      const areaCoords = `${toX(0)},${zeroY} ` + coords + ` ${toX(points.length - 1)},${zeroY}`;

      const isProfit = points[points.length - 1].cumulative_r >= 0;
      const strokeColor = isProfit ? '#10b981' : '#ef4444';
      const gradId = isProfit ? 'gradGreen' : 'gradRed';

      svg.innerHTML = `
        <defs>
          <linearGradient id="gradGreen" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#10b981" stop-opacity="0.35"/>
            <stop offset="100%" stop-color="#10b981" stop-opacity="0.0"/>
          </linearGradient>
          <linearGradient id="gradRed" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#ef4444" stop-opacity="0.35"/>
            <stop offset="100%" stop-color="#ef4444" stop-opacity="0.0"/>
          </linearGradient>
        </defs>

        <line x1="${pL}" y1="${toY(yMax - padY)}" x2="${W - pR}" y2="${toY(yMax - padY)}" stroke="#1e293b" stroke-width="1" />
        <line x1="${pL}" y1="${zeroY}" x2="${W - pR}" y2="${zeroY}" stroke="#475569" stroke-width="1.5" stroke-dasharray="3,3" />
        <line x1="${pL}" y1="${toY(yMin + padY)}" x2="${W - pR}" y2="${toY(yMin + padY)}" stroke="#1e293b" stroke-width="1" />

        <text x="${pL - 8}" y="${zeroY + 4}" fill="#94a3b8" font-size="11" text-anchor="end">0.0R</text>
        <text x="${pL - 8}" y="${toY(maxR) + 4}" fill="#10b981" font-size="11" text-anchor="end">+${maxR.toFixed(1)}R</text>
        ${minR < 0 ? `<text x="${pL - 8}" y="${toY(minR) + 4}" fill="#ef4444" font-size="11" text-anchor="end">${minR.toFixed(1)}R</text>` : ''}

        <polygon points="${areaCoords}" fill="url(#${gradId})" />
        <polyline fill="none" stroke="${strokeColor}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" points="${coords}" />

        ${points.map((p, i) => {
          const rawR = Number(p.cumulative_r);
          const safeR = Number.isFinite(rawR) ? rawR : 0;
          return `
          <circle cx="${toX(i)}" cy="${toY(safeR)}" r="3" fill="${safeR >= 0 ? '#10b981' : '#ef4444'}" stroke="#090d16" stroke-width="1.5">
            <title>Lệnh ${i}: ${safeR >= 0 ? '+' : ''}${safeR.toFixed(2)}R</title>
          </circle>
        `;
        }).join('')}

        <text x="${toX(points.length - 1)}" y="${H - 8}" fill="#94a3b8" font-size="11" text-anchor="middle">Lệnh #${points.length - 1}</text>
      `;
    }

    function renderRecentTracks(tracks) {
      const tbody = document.getElementById('recentTracksTbody');
      if (!tbody) return;

      let filtered = tracks;
      if (perfFilters.dir !== 'ALL') {
        filtered = filtered.filter(t => t.direction === perfFilters.dir);
      }

      if (!filtered || filtered.length === 0) {
        tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;color:var(--text-muted);padding:24px;">Không có khuyến nghị nào phù hợp với bộ lọc.</td></tr>`;
        return;
      }

      const statusMap = {
        'pending_entry': { icon: '⏳', label: 'Chờ khớp entry', bg: 'rgba(245,158,11,0.15)', col: '#f59e0b' },
        'open':          { icon: '🔵', label: 'Đang mở',        bg: 'rgba(59,130,246,0.15)', col: '#3b82f6' },
        'partial_tp1':   { icon: '🟢', label: 'Đạt TP1, còn vị thế', bg: 'rgba(16,185,129,0.15)', col: '#10b981' },
        'partial_tp2':   { icon: '🟢', label: 'Đạt TP2, còn vị thế', bg: 'rgba(16,185,129,0.20)', col: '#10b981' },
        'closed_tp3':    { icon: '✅', label: 'Hoàn tất TP3',   bg: 'rgba(16,185,129,0.25)', col: '#10b981' },
        'closed_sl':     { icon: '🛡️', label: 'SL Hòa Vốn (TP1)', bg: 'rgba(59,130,246,0.18)', col: '#60a5fa' },
        'liquidated':    { icon: '💥', label: 'Thanh lý (Liquidated)', bg: 'rgba(220,38,38,0.22)', col: '#f87171' },
        'expired':       { icon: '⌛', label: 'Hết hạn chờ (Pending)', bg: 'rgba(148,163,184,0.15)', col: '#94a3b8' },
        'invalidated':   { icon: '🚫', label: 'Bị vô hiệu trước Entry', bg: 'rgba(239,68,68,0.1)', col: '#ef4444' },
        'ambiguous':     { icon: '⚠️', label: 'Không xác định TP/SL nến', bg: 'rgba(245,158,11,0.2)', col: '#f59e0b' },
      };

      tbody.innerHTML = filtered.map(t => {
        const st = statusMap[t.status] || { icon: '⚪', label: t.status, bg: 'rgba(255,255,255,0.05)', col: '#fff' };
        const dirCol = t.direction === 'BUY' ? 'var(--green)' : 'var(--red)';
        const avgPx = t.avg_entry != null ? t.avg_entry : t.actual_entry;
        const entryHtml = avgPx != null
          ? `$${Number(avgPx).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4})}`
          : (t.planned_entry != null
              ? `-- <div style="font-size:0.7rem;color:var(--text-muted);font-weight:400;">Dự kiến: $${Number(t.planned_entry).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4})}</div>`
              : '--');
        const dcaCnt = Number(t.dca_count || 0);
        const dcaHtml = dcaCnt > 0
          ? `<span class="conf-tag conf-mid">DCA #${dcaCnt}</span>`
          : `<span style="color:var(--text-muted);font-size:0.78rem;">0</span>`;
        const slHtml = (t.sl_active && t.sl_price != null)
          ? `<span style="color:var(--green);font-size:0.78rem;font-weight:600;">🛡️ $${Number(t.sl_price).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 4})}</span>`
          : `<span style="color:var(--text-muted);font-size:0.75rem;">Chưa bật</span>`;

        const hasUsdt = t.net_pnl_usdt != null;
        const netUsdt = hasUsdt ? Number(t.net_pnl_usdt) : 0.0;
        const roiPct = Number(t.roi_margin_pct != null ? t.roi_margin_pct : (t.realized_margin_pnl_pct || 0.0));
        const rVal = Number(t.realized_r || 0.0);
        const pnlSign = netUsdt > 0 ? '+' : '';
        const roiSign = roiPct > 0 ? '+' : '';
        const rCol = netUsdt > 0 ? 'var(--green)' : (netUsdt < 0 ? 'var(--red)' : 'var(--text-muted)');
        const pnlStr = `${pnlSign}$${netUsdt.toFixed(2)} (${roiSign}${roiPct.toFixed(1)}%)`;

        return `
          <tr>
            <td style="font-size:0.78rem;color:var(--text-muted);white-space:nowrap;">${escapeHtml(t.created_at_str || '')}</td>
            <td><strong>${escapeHtml(t.asset || '')}</strong></td>
            <td><span class="conf-tag conf-mid">${escapeHtml(t.timeframe || '')}</span></td>
            <td><strong style="color:${dirCol};">${escapeHtml(t.direction || '')}</strong></td>
            <td><span style="font-size:0.8rem;">${escapeHtml(t.confidence || '')} (${escapeHtml(t.confidence_score)}/5)</span></td>
            <td style="text-align:right;font-family:monospace;font-weight:600;">${entryHtml}</td>
            <td style="text-align:center;">${dcaHtml}</td>
            <td>${slHtml}</td>
            <td style="font-size:0.8rem;color:#cbd5e1;max-width:260px;">${escapeHtml(t.result_note || '--')}</td>
            <td style="text-align:right;font-family:monospace;font-weight:700;color:${rCol};white-space:nowrap;" title="Realized R: ${rVal.toFixed(2)}R">${pnlStr}</td>
            <td>
              <span class="status-badge-track" style="background:${st.bg};color:${st.col};border:1px solid ${st.col}40;">
                ${st.icon} ${escapeHtml(st.label)}
              </span>
            </td>
          </tr>
        `;
      }).join('');
    }

    // --- VÒNG LẶP CẬP NHẬT (PERFORMANCE GUARDRAILS) ---
    window.addEventListener('DOMContentLoaded', () => {
      initChart();
      updateDashboard();
      fetchCandleData();
      fetchPerformanceData();

      // Snapshot số liệu & tín hiệu: mỗi 3 giây
      setInterval(updateDashboard, 3000);

      // Biểu đồ nến: mỗi 15 giây (tiết kiệm băng thông & tải render canvas)
      setInterval(fetchCandleData, 15000);

      // Hiệu suất đề xuất (Paper-tracking): mỗi 30 giây (tiết kiệm CPU & I/O)
      setInterval(fetchPerformanceData, 30000);
    });
  </script>
</body>
</html>

"""


def render_dashboard_html() -> str:
    """Single Source of Truth helper returning the X5-DCA Web Dashboard HTML."""
    return HTML_DASHBOARD


class DashboardServer:
    """
    Lightweight web server embedded inside engine.py via aiohttp.web.
    Provides:
      GET /             -> Interactive Dark Mode Web Dashboard
      GET /api/snapshot -> Realtime JSON snapshot of indicators & signals
      GET /api/health   -> Lightweight health check
    Consumes < 5MB RAM and reuses the existing aiohttp library.
    """

    def __init__(self, orchestrator: IndicatorOrchestrator, host: str, port: int) -> None:
        self._orchestrator = orchestrator
        self._host         = host
        self._port         = port
        self._auth_failures: dict[str, deque[float]] = {}
        self._app          = web.Application()
        self._app.router.add_get("/",             self.handle_index)
        self._app.router.add_get("/health",       self.handle_health)
        self._app.router.add_get("/api/snapshot", self.handle_snapshot)
        self._app.router.add_get("/api/candles",  self.handle_candles)
        self._app.router.add_get("/api/performance", self.handle_performance)
        self._app.router.add_get("/api/health",   self.handle_health)
        self._app.router.add_get("/api/config",   self.handle_get_config)
        self._app.router.add_post("/api/config",  self.handle_save_config)
        self._runner: Optional[web.AppRunner] = None
        self._site:   Optional[web.TCPSite]   = None
        admin_tok = _get_admin_token()
        min_tok_len = int(CONFIG.get("CONFIG_MIN_ADMIN_TOKEN_LEN", 32))
        if not admin_tok:
            logger.warning(
                "[SECURITY] ADMIN_TOKEN is empty — hot configuration via POST /api/config is DISABLED (HTTP 403)."
            )
        elif len(admin_tok) < min_tok_len:
            logger.warning(
                f"[SECURITY] ADMIN_TOKEN length ({len(admin_tok)}) is less than {min_tok_len} characters; use at least {min_tok_len} random characters."
            )

    async def handle_index(self, request: web.Request) -> web.Response:
        return web.Response(text=render_dashboard_html(), content_type="text/html", charset="utf-8")

    async def handle_candles(self, request: web.Request) -> web.Response:
        """
        Lightweight read-only endpoint returning OHLC candle history for charting.
        Pulls directly from circular buffer in RAM without heavy computation.
        """
        asset = request.query.get("asset", "BTC").upper()
        tf = request.query.get("tf", "1h").lower()
        limit_str = request.query.get("limit", "100")
        try:
            limit = min(max(int(limit_str), 10), 300)
        except ValueError:
            limit = 100

        buf = None
        asset_bufs = self._orchestrator._bufs.get(asset, {})
        if tf in asset_bufs:
            buf = asset_bufs[tf]

        if not buf:
            return web.json_response([], status=200)

        candles = buf.last_n_candles(limit)
        data = [
            {
                "time": int(c.ts),
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
            }
            for c in candles
        ]
        return web.json_response(data)

    async def handle_snapshot(self, request: web.Request) -> web.Response:
        now = time.time()
        uptime_sec = int(now - self._orchestrator._start_time)

        advice_payload: dict = {}
        cfg = getattr(self._orchestrator, "cfg", CONFIG)
        for a, tfs in self._orchestrator._latest_advice.items():
            advice_payload[a] = {}
            for tf, adv in tfs.items():
                adv_dict = adv.to_dict() if hasattr(adv, "to_dict") else dict(adv)

                # Kiểm tra tính hợp lệ của Advice (O(1) nhẹ)
                ind_snap = self._orchestrator._latest_indicators.get(a, {}).get(tf, {})
                buf = self._orchestrator._bufs.get(a, {}).get(tf)
                current_price = None
                if buf and len(buf) > 0 and buf.latest:
                    current_price = buf.latest.close
                elif ind_snap and "close" in ind_snap:
                    current_price = ind_snap["close"]

                atr = ind_snap.get("atr", 0.0) if ind_snap else 0.0
                current_ema_fast = ind_snap.get("ema_fast") if ind_snap else None
                if current_price is not None and atr is not None:
                    target_adv = adv
                    if not isinstance(adv, TradeAdvice) and isinstance(adv, dict):
                        target_adv = TradeAdvice(
                            action=adv.get("action", "WAIT"),
                            confidence=adv.get("confidence", "Thấp"),
                            confidence_score=adv.get("confidence_score", 0),
                            entry_type=adv.get("entry_type", "none"),
                            entry_price=adv.get("entry_price"),
                            entry_zone=adv.get("entry_zone"),
                            stop_loss=adv.get("stop_loss"),
                            take_profit_1=adv.get("take_profit_1"),
                            take_profit_2=adv.get("take_profit_2"),
                            tp2_rule=adv.get("tp2_rule", ""),
                            tp_levels=adv.get("tp_levels", []),
                            dca_trigger_price=adv.get("dca_trigger_price"),
                            liquidation_proxy_price=adv.get("liquidation_proxy_price"),
                            sl_rule=adv.get("sl_rule", ""),
                            reasoning=adv.get("reasoning", []),
                            conflict_detected=adv.get("conflict_detected", False),
                            mtf_agreement=adv.get("mtf_agreement"),
                        )
                    if isinstance(target_adv, TradeAdvice):
                        validity = check_advice_validity(
                            target_adv,
                            current_price=float(current_price),
                            atr=float(atr),
                            cfg=cfg,
                            current_ema_fast=float(current_ema_fast) if current_ema_fast is not None else None,
                        )
                    else:
                        validity = {
                            "status": AdviceValidityStatus.FRESH.value,
                            "reason": None,
                            "price_drift_atr": 0.0,
                        }
                else:
                    validity = {
                        "status": AdviceValidityStatus.FRESH.value,
                        "reason": None,
                        "price_drift_atr": 0.0,
                    }

                adv_dict = build_advice_payload(adv)
                adv_dict["validity"] = validity
                advice_payload[a][tf] = adv_dict

        exec_mgr = getattr(self._orchestrator, "execution_manager", None)
        is_exchange_mode = bool(exec_mgr is not None and exec_mgr.is_exchange_mode)
        if is_exchange_mode:
            tracker_summary = None
            active_tracks: list[dict] = []
        else:
            tracker = getattr(self._orchestrator, "outcome_tracker", None)
            mark_prices, mark_ts = self._collect_latest_mark_prices_with_ts()
            tracker_summary = (
                tracker.get_summary(mark_prices=mark_prices, mark_price_timestamps=mark_ts)
                if tracker
                else None
            )
            active_tracks = []
            if tracker and hasattr(tracker, "_active_tracks"):
                active_tracks = [
                    tr.to_dict()
                    for tr in sorted(
                        tracker._active_tracks.values(),
                        key=lambda item: (str(item.asset), str(item.timeframe), int(item.created_at_ts)),
                    )
                ]

        execution_summary = (
            exec_mgr.get_status_summary()
            if exec_mgr is not None
            else {"mode": "OFF", "enabled": False}
        )
        data = {
            "status": "online",
            "uptime_seconds": uptime_sec,
            "uptime_formatted": str(datetime.timedelta(seconds=uptime_sec)),
            "server_time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "telegram_enabled": self._orchestrator._tg.is_enabled if self._orchestrator._tg else False,
            "discord_configured": bool(
                getattr(self._orchestrator, "_notifier", None)
                and self._orchestrator._notifier.is_configured
            ),
            "twelvedata_configured": bool(self._orchestrator._twelve and self._orchestrator._twelve.is_configured),
            "indicators": self._orchestrator._latest_indicators,
            "signals": list(self._orchestrator._recent_signals),
            "advice": advice_payload,
            "tracker_summary": tracker_summary,
            "active_tracks": active_tracks,
            "execution_summary": execution_summary,
        }
        for a in CONFIG.get("assets", {}):
            data[a] = {}
            for tf in ["15m", "1h", "4h"]:
                data[a][tf] = build_timeframe_payload(a, tf)
                if tf not in CONFIG.get("DEPRECATED_TIMEFRAMES", []):
                    data[a][tf]["indicators"] = self._orchestrator._latest_indicators.get(a, {}).get(tf)
                    data[a][tf]["advice"] = advice_payload.get(a, {}).get(tf)
        return web.json_response(data)

    def _collect_latest_mark_prices_with_ts(self) -> tuple[dict[str, float], dict[str, int]]:
        """Collect latest valid close prices and candle timestamps per asset from buffers/indicators."""
        marks: dict[str, float] = {}
        best_ts: dict[str, int] = {}
        bufs_by_asset = getattr(self._orchestrator, "_bufs", {}) or {}
        for a_name, tf_map in bufs_by_asset.items():
            for buf in (tf_map or {}).values():
                latest_c = getattr(buf, "latest", None)
                if latest_c is not None and math.isfinite(float(latest_c.close)) and float(latest_c.close) > 0.0:
                    c_ts = int(getattr(latest_c, "ts", 0) or 0)
                    key = str(a_name).upper()
                    if c_ts >= best_ts.get(key, -1):
                        best_ts[key] = c_ts
                        marks[key] = float(latest_c.close)
        inds_by_asset = getattr(self._orchestrator, "_latest_indicators", {}) or {}
        for a_name, tf_map in inds_by_asset.items():
            for ind in (tf_map or {}).values():
                if not isinstance(ind, dict):
                    continue
                px = ind.get("close")
                if px is not None and math.isfinite(float(px)) and float(px) > 0.0:
                    c_ts = int(ind.get("ts") or 0)
                    key = str(a_name).upper()
                    if c_ts >= best_ts.get(key, -1):
                        best_ts[key] = c_ts
                        marks[key] = float(px)
        return marks, best_ts

    def _collect_latest_mark_prices(self) -> dict[str, float]:
        """Collect latest valid close prices per asset from orchestrator buffers/indicators."""
        marks, _ = self._collect_latest_mark_prices_with_ts()
        return marks

    async def handle_performance(self, request: web.Request) -> web.Response:
        """
        Performance analytics endpoint.
        In LIVE (armed) / TESTNET mode, serves 100% real OKX API positions, open orders,
        closed positions history, and USDT metrics from ExecutionManager (zero Paper rows).
        """
        raw_asset = request.query.get("asset", "ALL").strip()
        asset = "ALL" if raw_asset.upper() == "ALL" else raw_asset.upper()
        raw_tf = request.query.get("tf", "ALL").strip()
        tf = "ALL" if raw_tf.upper() == "ALL" else raw_tf.lower()
        raw_conf = request.query.get("confidence", "ALL").strip()
        confidence = "ALL" if raw_conf.upper() == "ALL" else raw_conf
        raw_dir = request.query.get("direction", "ALL").strip().upper()
        direction = raw_dir if raw_dir in ("BUY", "SELL") else "ALL"
        exec_mgr = getattr(self._orchestrator, "execution_manager", None)
        is_exchange_mode = bool(exec_mgr is not None and exec_mgr.is_exchange_mode)
        default_limit = 50 if is_exchange_mode else 20
        limit_str = request.query.get("limit", str(default_limit))
        try:
            limit = int(limit_str)
        except ValueError:
            limit = default_limit

        if is_exchange_mode:
            live_payload = exec_mgr.get_live_dashboard_snapshot(
                asset=asset,
                timeframe=tf,
                direction=direction,
                limit=limit,
            )
            status_code = 200 if live_payload.get("summary_available", True) else 503
            return web.json_response(live_payload, status=status_code)

        tracker = getattr(self._orchestrator, "outcome_tracker", None)
        if not tracker:
            return web.json_response({"status": "error", "message": "Tracker not initialized"}, status=503)

        mark_prices, mark_ts = self._collect_latest_mark_prices_with_ts()
        metrics = tracker.get_metrics(
            asset=asset,
            timeframe=tf,
            confidence=confidence,
            mark_prices=mark_prices,
            mark_price_timestamps=mark_ts,
        )
        recent_tracks = tracker.get_recent_tracks(asset=asset, timeframe=tf, confidence=confidence, limit=limit)

        data = {
            "status": "ok",
            "tracking_mode": "paper_forward_test",
            "last_updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "filters": {
                "asset": asset,
                "timeframe": tf,
                "confidence": confidence,
            },
            "metrics": metrics,
            "recent_tracks": recent_tracks,
            "disclaimer": "Đây là kết quả paper-tracking dựa trên nến OHLC đã đóng. Kết quả chưa bao gồm spread, commission, funding, swap và slippage thực tế; không phải cam kết hiệu quả giao dịch.",
        }
        return web.json_response(data)

    async def handle_get_config(self, request: web.Request) -> web.Response:
        """
        WP-DISCORD: Read-only configuration status endpoint.
        Returns strictly boolean flags; NEVER exposes webhook URLs, API keys, or tokens.
        """
        notifier = getattr(self._orchestrator, "_notifier", None)
        discord_configured = bool(
            (notifier and notifier.is_configured)
            or _is_valid_discord_webhook_url(str(CONFIG.get("discord_webhook_url") or ""))
        )
        return web.json_response({
            "status": "ok",
            "discord_configured": discord_configured,
            "twelvedata_configured": bool(self._orchestrator._twelve and self._orchestrator._twelve.is_configured),
            "telegram_enabled": bool(self._orchestrator._tg and self._orchestrator._tg.is_enabled),
        })

    async def handle_save_config(self, request: web.Request) -> web.Response:
        admin_token = _get_admin_token()
        if not admin_token:
            return web.json_response(
                {
                    "status": "error",
                    "code": "config_disabled",
                    "message": "Hot configuration is disabled because ADMIN_TOKEN is not configured.",
                },
                status=403,
            )

        max_body = int(CONFIG.get("CONFIG_MAX_BODY_BYTES", 4096))
        if request.content_length is not None and request.content_length > max_body:
            return web.json_response(
                {"status": "error", "message": f"Payload too large (max {max_body} bytes)"},
                status=413,
            )
        raw_body = await request.content.read(max_body + 1)
        if len(raw_body) > max_body:
            return web.json_response(
                {"status": "error", "message": f"Payload too large (max {max_body} bytes)"},
                status=413,
            )

        client_ip = request.remote or "127.0.0.1"
        now_ts = time.monotonic()
        window_sec = float(CONFIG.get("CONFIG_AUTH_WINDOW_SECONDS", 60.0))
        max_failures = int(CONFIG.get("CONFIG_AUTH_MAX_FAILURES_PER_MIN", 5))
        max_ips = int(CONFIG.get("CONFIG_AUTH_MAX_TRACKED_IPS", 1024))

        ip_failures = self._auth_failures.get(client_ip)
        if ip_failures is not None:
            while ip_failures and (now_ts - ip_failures[0]) > window_sec:
                ip_failures.popleft()
            if not ip_failures:
                self._auth_failures.pop(client_ip, None)
                ip_failures = None

        if ip_failures is not None and len(ip_failures) >= max_failures:
            return web.json_response(
                {"status": "error", "message": "Too many failed authentication attempts. Try again later."},
                status=429,
            )

        token_ok = _check_bearer_authorization(request, admin_token)

        if not token_ok:
            if client_ip not in self._auth_failures:
                if len(self._auth_failures) >= max_ips:
                    oldest_ip = next(iter(self._auth_failures))
                    self._auth_failures.pop(oldest_ip, None)
                self._auth_failures[client_ip] = deque()
            self._auth_failures[client_ip].append(now_ts)
            logger.warning(f"[SECURITY] Unauthorized POST /api/config attempt from {client_ip}")
            return web.json_response(
                {"status": "error", "message": "Unauthorized: invalid or missing Bearer token"},
                status=401,
            )

        raw_ctype = request.headers.get("Content-Type", "")
        media_type = raw_ctype.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            return web.json_response(
                {"status": "error", "message": "Unsupported Media Type: Content-Type must be application/json"},
                status=415,
            )

        try:
            data = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return web.json_response({"status": "error", "message": "Invalid JSON"}, status=400)

        if not isinstance(data, dict):
            return web.json_response({"status": "error", "message": "JSON payload must be an object"}, status=400)

        allowed_keys = set(CONFIG.get("API_CONFIG_ALLOWED_KEYS", API_CONFIG_ALLOWED_KEYS))
        unknown_keys = [k for k in data.keys() if k not in allowed_keys]
        if unknown_keys:
            return web.json_response(
                {"status": "error", "message": f"Disallowed configuration key(s): {', '.join(sorted(str(k) for k in unknown_keys))}"},
                status=400,
            )

        max_val_len = int(CONFIG.get("CONFIG_MAX_VALUE_LEN", 512))
        validated_fields: dict[str, str] = {}
        for k, raw_val in data.items():
            if not isinstance(raw_val, str):
                return web.json_response(
                    {"status": "error", "code": "invalid_value", "message": f"Invalid value type for {k}"},
                    status=400,
                )
            if _is_empty_or_spaces_only(raw_val):
                validated_fields[k] = ""
                continue
            if not _is_valid_config_value(raw_val, max_len=max_val_len):
                return web.json_response(
                    {"status": "error", "code": "invalid_value", "message": f"Invalid value for {k}"},
                    status=400,
                )
            validated_fields[k] = raw_val

        twelve_key   = validated_fields.get("twelvedata_api_key", "")
        tg_token     = validated_fields.get("telegram_bot_token", "")
        tg_chat      = validated_fields.get("telegram_chat_id", "")
        discord_url  = validated_fields.get("discord_webhook_url", "")

        if discord_url and not _is_valid_discord_webhook_url(discord_url):
            return web.json_response(
                {
                    "status": "error",
                    "code": "invalid_value",
                    "message": "Invalid value for discord_webhook_url: must be a valid HTTPS Discord webhook URL",
                },
                status=400,
            )

        updates_to_save: dict[str, str] = {}
        if twelve_key:
            updates_to_save["TWELVE_API_KEY"] = twelve_key
        if tg_token:
            updates_to_save["TG_BOT_TOKEN"] = tg_token
        if tg_chat:
            updates_to_save["TG_CHAT_ID"] = tg_chat
        if discord_url:
            updates_to_save["DISCORD_WEBHOOK_URL"] = discord_url

        # Persist atomically FIRST; if disk write fails, return redacted error and keep existing in-memory config!
        if updates_to_save:
            try:
                _update_dotenv(updates_to_save)
            except Exception as exc:
                safe_err = redact(exc, extra_secrets=updates_to_save.values())
                logger.error(f"POST /api/config persistence failed ({type(exc).__name__}): {safe_err}")
                return web.json_response(
                    {"status": "error", "message": f"Failed to persist configuration ({type(exc).__name__})."},
                    status=500,
                )

        if twelve_key:
            CONFIG["twelvedata_api_key"] = twelve_key
            if self._orchestrator._twelve:
                self._orchestrator._twelve.update_key(twelve_key)
                td_assets = [
                    a for a, c in CONFIG["assets"].items()
                    if c.get("source") == "twelvedata" and c.get("enabled", True)
                ]
                if td_assets:
                    asyncio.create_task(self._orchestrator.reload_asset_buffers(td_assets))

        if tg_token or tg_chat:
            if tg_token:
                CONFIG["telegram_bot_token"] = tg_token
            if tg_chat:
                CONFIG["telegram_chat_id"] = tg_chat
            if self._orchestrator._tg:
                self._orchestrator._tg.update_config(CONFIG["telegram_bot_token"], CONFIG["telegram_chat_id"])

        if discord_url:
            CONFIG["discord_webhook_url"] = discord_url
            notifier = getattr(self._orchestrator, "_notifier", None)
            if notifier:
                notifier.update_config(discord_url)
            if hasattr(self._orchestrator, "on_notifier_config_changed"):
                self._orchestrator.on_notifier_config_changed()

        notifier = getattr(self._orchestrator, "_notifier", None)
        return web.json_response({
            "status": "ok",
            "message": "Configuration saved & applied in realtime!",
            "twelvedata_configured": bool(self._orchestrator._twelve and self._orchestrator._twelve.is_configured),
            "telegram_enabled": bool(self._orchestrator._tg and self._orchestrator._tg.is_enabled),
            "discord_configured": bool(
                (notifier and notifier.is_configured)
                or _is_valid_discord_webhook_url(str(CONFIG.get("discord_webhook_url") or ""))
            ),
        })

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({
            "status": "ok",
            "time": int(time.time()),
        })

    async def start(self) -> None:
        try:
            self._runner = web.AppRunner(self._app)
            await self._runner.setup()
            self._site = web.TCPSite(self._runner, self._host, self._port)
            await self._site.start()
            logger.info(f"Web Dashboard listening on http://{self._host}:{self._port}")
        except Exception as exc:
            logger.error(f"Failed to start Web Dashboard on {self._host}:{self._port}: {exc}")

    async def stop(self) -> None:
        if self._runner:
            try:
                await self._runner.cleanup()
                logger.info("Web Dashboard stopped cleanly")
            except Exception as exc:
                logger.error(f"Error stopping Web Dashboard: {exc}")


# =============================================================================
# SECTION 11: MAIN ORCHESTRATOR
# =============================================================================

class IndicatorOrchestrator:
    """
    Top-level coordinator for the entire pipeline:
      _init_session  -> create shared aiohttp session + fetchers
      _init_buffers  -> create CircularBuffers and pre-fill with history
      _asset_loop    -> per-(asset, tf) infinite poll-compute-signal loop
      _flush_loop    -> periodic state snapshot to disk
      run            -> starts all asyncio tasks & web dashboard
    """

    def __init__(
        self,
        tracker_db_path: Optional[str] = None,
        outcome_tracker: Optional[SignalOutcomeTracker] = None,
        execution_manager: Optional[ExecutionManager] = None,
    ) -> None:
        self._bufs:                    dict[str, dict[str, CircularBuffer]] = {}
        self._rules                    = RuleEngine()
        self._confluence_engine        = ConfluenceDecisionEngine(CONFIG)
        self._persist:                 Optional[StatePersistence]   = None
        self._tg:                      Optional[TelegramDispatcher] = None
        self._notifier_inst:           Optional[DiscordNotifier]    = None
        self._session:                 Optional[aiohttp.ClientSession] = None
        self._binance:                 Optional[BinanceFetcher]      = None
        self._twelve:                  Optional[TwelveDataFetcher]   = None
        self._yahoo:                   Optional[YahooFinanceFetcher] = None
        self._background_yahoo_tasks:  set[asyncio.Task]             = set()
        self._inflight_yahoo_assets:   set[str]                      = set()
        self._yahoo_retry_tasks:       dict[str, asyncio.Task]       = {}
        self._portfolio_apply_lock:    Optional[asyncio.Lock]        = None
        self._scheduler_wakeup_event:  Optional[asyncio.Event]       = None
        self._deferred_capital_entries_by_ts: dict[int, list[tuple[str, str, Candle, Optional[TradeAdvice]]]] = {}
        self._dashboard:               Optional[DashboardServer]    = None
        self._start_time:              float                        = time.time()
        self._latest_indicators:       dict[str, dict[str, dict]]   = {}
        self._recent_signals:          deque[dict]                  = deque(maxlen=50)
        self._recent_signals_by_stream: dict[tuple[str, str], deque[dict]] = {}
        self._last_processed_close_ts: dict[tuple[str, str], int]   = {}
        self._startup_history_cutoff_ts: dict[tuple[str, str], int] = {}
        self._delivered_signal_keys: dict[tuple[str, str, str, int], bool] = {}
        self._exhausted_signal_keys: dict[tuple[str, str, str, int], float] = {}
        self._inflight_signal_keys: set[tuple[str, str, str, int]] = set()
        self._scheduled_dispatch_keys: set[tuple[str, str, str, int]] = set()
        self._active_dispatch_tasks: set[asyncio.Task] = set()
        self._pending_retry_by_candle: dict[tuple[str, str, int], dict[str, Signal]] = {}
        self._deferred_retries: dict[tuple[str, str, str, int], tuple[float, Signal, int]] = {}
        self._deferred_base_due: dict[tuple[str, str, str, int], float] = {}
        self._deferred_url_rl_due: dict[tuple[str, str, str, int], dict[str, float]] = {}
        self._retry_wakeup_event: Optional[asyncio.Event] = None
        self._pending_simultaneous_batches: dict[str, tuple[int, list[str], int, float]] = {}
        self._pending_batch_retry_seconds: float = 5.0
        self._pending_batch_max_attempts: int = 6
        self._pending_batch_ttl_seconds: float = 300.0
        self._pending_advice_inserts: dict[tuple[str, str], tuple[int, TradeAdvice]] = {}
        self._latest_advice:           dict[str, dict[str, TradeAdvice]] = {}
        if outcome_tracker is not None:
            self.outcome_tracker: Optional[SignalOutcomeTracker] = outcome_tracker
        else:
            db_target = tracker_db_path or CONFIG.get(
                "TRACKER_DB_PATH", os.path.join(BASE_DIR, "data", "signal_tracker.db")
            )
            self.outcome_tracker = SignalOutcomeTracker(db_path=db_target, config=CONFIG)
        if self.outcome_tracker and getattr(self.outcome_tracker, "_init_ok", False):
            try:
                self.migrate_deprecated_timeframe_trades()
            except Exception as exc:
                logger.error(f"[Orchestrator] Post-init 15m migration failed: {exc}")
                self.outcome_tracker._init_ok = False
        self._active_execution_tasks: set[asyncio.Task] = set()
        self._execution_batch_queue: Optional[list[SignalIntentRequest]] = None
        self._deferred_exec_batches_by_ts: dict[int, list[SignalIntentRequest]] = {}
        self._pending_exec_4h_fetches: dict[str, set[Optional[int]]] = {}
        if execution_manager is not None:
            self.execution_manager: Optional[ExecutionManager] = execution_manager
        else:
            tracker_db_fallback = getattr(self.outcome_tracker, "db_path", None) or tracker_db_path
            raw_exec_mode = str(
                os.environ.get("EXECUTION_MODE", CONFIG.get("EXECUTION_MODE", "OFF")) or "OFF"
            ).strip().upper()
            if tracker_db_fallback and raw_exec_mode in ("TESTNET", "LIVE"):
                root, ext = os.path.splitext(str(tracker_db_fallback))
                suffix = "_live" if raw_exec_mode == "LIVE" else "_testnet"
                tracker_db_fallback = f"{root}{suffix}{ext or '.db'}"
            exec_cfg = ExecutionConfig.from_config_and_env(
                CONFIG,
                db_path_override=tracker_db_fallback,
            )
            self.execution_manager = ExecutionManager(
                exec_cfg,
                asset_order=tuple(CONFIG.get("assets", {}).keys()),
            )

    @property
    def _notifier(self) -> Optional[DiscordNotifier]:
        return self._notifier_inst

    @_notifier.setter
    def _notifier(self, val: Optional[DiscordNotifier]) -> None:
        self._notifier_inst = val
        if val is not None:
            try:
                setattr(val, "_on_config_changed", self.on_notifier_config_changed)
            except Exception:
                pass

    def migrate_deprecated_timeframe_trades(self, db_conn=None) -> int:
        """Close stale tracks on deprecated timeframes (15m) once at startup."""
        if db_conn is not None:
            return migrate_deprecated_timeframe_trades(db_conn)
        if self.outcome_tracker and hasattr(self.outcome_tracker, "db_path"):
            return migrate_deprecated_timeframe_trades(self.outcome_tracker.db_path)
        return migrate_deprecated_timeframe_trades()

    def _compute_advice_for_asset(
        self,
        asset: str,
        tf: str,
        ind: dict,
        decision_ts_utc: Optional[int] = None,
    ) -> TradeAdvice:
        """Compute trade advice using deterministic MTF As-Of indicators without triggering notifications."""
        cfg = CONFIG["assets"].get(asset, {})
        cfg_tfs = cfg.get("timeframes", [])

        # Chọn khung tham chiếu MTF phù hợp nhất (ưu tiên khung lớn hơn liền kề hoặc khung dưới liền kề)
        other_tf = None
        if tf in ("15m", "15min"):
            other_tf = "1h" if "1h" in cfg_tfs else ("4h" if "4h" in cfg_tfs else None)
        elif tf == "1h":
            other_tf = "4h" if "4h" in cfg_tfs else ("15m" if "15m" in cfg_tfs else ("15min" if "15min" in cfg_tfs else None))
        elif tf == "4h":
            other_tf = "1h" if "1h" in cfg_tfs else ("15m" if "15m" in cfg_tfs else ("15min" if "15min" in cfg_tfs else None))
        else:
            other_tf = next((t for t in cfg_tfs if t != tf), None)

        buf = self._bufs.get(asset, {}).get(tf)
        if decision_ts_utc is None:
            if buf and buf.latest:
                decision_ts_utc = int(buf.latest.ts)
            elif ind and ind.get("ts") is not None:
                decision_ts_utc = int(ind["ts"])

        # WP-3: Strict MTF As-Of snapshot — only include other_tf candles with close_ts_utc <= decision_ts_utc
        other_tf_snapshot = None
        if other_tf:
            other_buf = self._bufs.get(asset, {}).get(other_tf)
            if other_buf and len(other_buf) > 0 and decision_ts_utc is not None:
                other_tf_snapshot = _compute_indicators_as_of(other_buf, decision_ts_utc)
            else:
                cached_other = self._latest_indicators.get(asset, {}).get(other_tf)
                if cached_other and (
                    decision_ts_utc is None
                    or cached_other.get("ts") is None
                    or int(cached_other["ts"]) <= int(decision_ts_utc)
                ):
                    other_tf_snapshot = cached_other

        n_candles = CONFIG.get("COUNTER_MOVE_LOOKBACK_CANDLES", 3)
        if buf and decision_ts_utc is not None:
            recent_candles = buf.candles_as_of(decision_ts_utc, limit=n_candles)
        else:
            recent_candles = buf.last_n_candles(n_candles) if buf else []

        stream_signals = self._recent_signals_by_stream.get((asset, tf))
        recent_sigs = list(stream_signals) if stream_signals is not None else list(self._recent_signals)

        advice = self._confluence_engine.decide(
            asset=asset,
            timeframe=tf,
            snapshot=ind,
            recent_signals=recent_sigs,
            recent_candles=recent_candles,
            other_tf_snapshot=other_tf_snapshot,
            other_timeframe=other_tf,
        )
        self._latest_advice.setdefault(asset, {})[tf] = advice
        return advice

    def process_simultaneous_closes(
        self,
        asset: str,
        candles_by_tf: dict[str, Candle],
    ) -> dict[str, TradeAdvice]:
        """
        WP-3: Order-invariant evaluation when multiple timeframes (e.g. 1h & 4h) close simultaneously.
        Step 1: Push all closed candles and update all indicator snapshots first.
        Step 2: Call ConfluenceDecisionEngine.decide() using strict as-of snapshots so
                1h_first == 4h_first is guaranteed.
        """
        # Phase 1: push all candles & recompute indicator snapshots
        for tf, candle in candles_by_tf.items():
            buf = self._bufs.setdefault(asset, {}).get(tf)
            if buf is None:
                buf = CircularBuffer(CONFIG["buffer_size"], asset, tf)
                self._bufs[asset][tf] = buf
            buf.push(candle)
            ind = _compute_indicators_with_zone(buf)
            self._latest_indicators.setdefault(asset, {})[tf] = ind
            self._last_processed_close_ts[(asset, tf)] = int(candle.ts)

        # Phase 2: evaluate advice for each tf with strict as-of decision_ts_utc
        results: dict[str, TradeAdvice] = {}
        for tf, candle in candles_by_tf.items():
            ind = self._latest_indicators[asset][tf]
            results[tf] = self._compute_advice_for_asset(
                asset, tf, ind, decision_ts_utc=int(candle.ts)
            )
        return results

    # ------------------------------------------------------------------ setup
    async def _init_session(self) -> None:
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=20, ttl_dns_cache=300),
            timeout=aiohttp.ClientTimeout(total=15),
        )
        self._binance = BinanceFetcher(self._session)
        self._twelve  = TwelveDataFetcher(self._session, CONFIG["twelvedata_api_key"])
        self._yahoo   = YahooFinanceFetcher(self._session)
        if self.execution_manager is not None:
            self.execution_manager.attach_session(self._session)

    def _effective_observed_ts(self, cfg: dict, now_ts: Optional[float] = None) -> int:
        """
        WP-2: For TwelveData and Yahoo Finance assets, enforce settle delay on startup/reload/poll
        so we never ingest or checkpoint a bar during its first 20 seconds after close.
        """
        now = int(time.time()) if now_ts is None else int(now_ts)
        if cfg.get("source") in ("twelvedata", "yahoo"):
            return now - _poll_offset_for_cfg(cfg)
        return now

    @staticmethod
    def _is_yahoo_asset(asset: str) -> bool:
        """Return True only when the asset's configured market data source is Yahoo Finance."""
        return CONFIG.get("assets", {}).get(asset, {}).get("source") == "yahoo"

    @staticmethod
    def _yahoo_1h_passed_4h_boundary(
        asset: str,
        tf: str,
        peer_tf: str,
        boundary_ts: int,
        peer_max_ts: int,
    ) -> bool:
        """Return True for Yahoo 4h when 1h has already progressed past boundary_ts across a holiday/maintenance gap."""
        return (
            IndicatorOrchestrator._is_yahoo_asset(asset)
            and tf == "4h"
            and peer_tf == "1h"
            and int(peer_max_ts) > int(boundary_ts)
        )

    @staticmethod
    def _expected_next_session_close_ts(asset: str, tf: str, prev_close_ts: int) -> int:
        """
        D1/D2: Compute the next expected candle close timestamp according to the asset's trading session.
        - BTC/ETH (24/7 Binance): prev_close_ts + tf_sec
        - XAU/XAG/WTI/BRENT (CME/Metals): skips Fri 22:00 UTC -> Sun 22:00 UTC weekend closure
        - Legacy OIL (USO / NYSE): next regular session close via next_oil_nyse_poll_schedule
        """
        tf_sec = TF_SECONDS.get(tf, 3600)
        if asset in _CME_WEEKEND_CLOSED_ASSETS:
            cand = int(prev_close_ts) + tf_sec
            while _is_xau_weekend_closed_close_ts(cand, tf_sec=tf_sec):
                cand += tf_sec
            return cand
        if asset == "OIL":
            _, next_close, _ = next_oil_nyse_poll_schedule([tf], offset=0, now_ts=float(prev_close_ts))
            return int(next_close)
        return int(prev_close_ts) + tf_sec

    def _filter_contiguous_candles(
        self,
        asset: str,
        tf: str,
        candles: list[Candle],
        last_proc: int,
        obs_ts: int,
    ) -> tuple[list[Candle], list[Candle]]:
        """
        D1/D2: Shared session-aware contiguous-grid filter used by _init_buffers(),
        reload_asset_buffers(), and _process_asset_close() across BTC, ETH, XAU, and OIL.
        Returns (candles_to_push, new_closed_candles).
        Stops at the first missing intra-session bar relative to anchor (last_proc or active track
        checkpoint on cold startup) so newer bars never skip a late-arriving SL/TP candle.
        """
        latest_by_ts: dict[int, Candle] = {}
        for c in candles:
            c_ts = int(c.ts)
            if c_ts <= int(obs_ts):
                latest_by_ts[c_ts] = c
        closed_valid = [latest_by_ts[ts_k] for ts_k in sorted(latest_by_ts)]
        if not closed_valid:
            return [], []

        anchor = int(last_proc)
        anchor_from_suspect_track = False
        if anchor == 0 and self.outcome_tracker:
            active = self.outcome_tracker._active_tracks.get(f"{asset}_{tf}")
            if active is not None:
                anchor = int(
                    active.last_evaluated_candle_ts
                    if active.last_evaluated_candle_ts is not None
                    else active.created_at_ts
                )
                anchor_from_suspect_track = (active.data_quality == "suspect_tz")
            else:
                closed_cp = self.outcome_tracker.get_stream_last_ts(asset, tf, clean_only_when_closed=True)
                if closed_cp and int(closed_cp) > 0:
                    anchor = int(closed_cp)
        if anchor > 0:
            to_push: list[Candle] = []
            contiguous_new: list[Candle] = []
            expected_ts = self._expected_next_session_close_ts(asset, tf, anchor)
            if anchor_from_suspect_track and self.outcome_tracker:
                # WP-2/D1/D2: Detect legacy off-grid suspect_tz checkpoint (e.g. XAU 4h saved at 05:00 UTC on UTC+7 host
                # while canonical UTC feed is on 00/04/08/12/16/20 UTC). Quarantine it so stream recovers cleanly!
                tf_sec = TF_SECONDS.get(tf, 3600)
                matches_grid = any(int(c.ts) in (anchor, expected_ts) for c in closed_valid)
                has_newer = any(int(c.ts) > anchor for c in closed_valid)
                if not matches_grid and has_newer:
                    is_off_grid = False
                    if asset in _CME_WEEKEND_CLOSED_ASSETS:
                        is_off_grid = (anchor % tf_sec != 0) and all(int(c.ts) % tf_sec == 0 for c in closed_valid)
                    elif asset == "OIL":
                        ny_tz = _get_nyse_tz()
                        dt_a = datetime.datetime.fromtimestamp(anchor, tz=ny_tz)
                        valid_times = _nyse_session_close_times_et(dt_a.date(), tf)
                        is_off_grid = (dt_a.hour, dt_a.minute) not in valid_times or dt_a.second != 0
                    if is_off_grid:
                        quarantined = self.outcome_tracker.quarantine_suspect_tz_track(
                            asset,
                            tf,
                            reason="Cách ly tự động: checkpoint lịch sử lệch múi giờ (suspect_tz) không khớp lưới UTC chuẩn.",
                        )
                        if not quarantined:
                            logger.warning(
                                f"[{asset} {tf}] Deferring UTC grid recovery because suspect_tz quarantine persistence failed."
                            )
                            return [], []
                        new_closed = [c for c in closed_valid if int(c.ts) > int(last_proc)]
                        return closed_valid, new_closed
            tf_sec = TF_SECONDS.get(tf, 3600)
            is_yahoo_asset = self._is_yahoo_asset(asset)
            yahoo_gap_grace_sec = max(2 * tf_sec, 7200)
            for c in closed_valid:
                c_ts = int(c.ts)
                if c_ts <= anchor:
                    to_push.append(c)
                    continue
                if c_ts == expected_ts:
                    to_push.append(c)
                    contiguous_new.append(c)
                    expected_ts = self._expected_next_session_close_ts(asset, tf, c_ts)
                elif c_ts > expected_ts:
                    gap_age_sec = int(obs_ts) - int(expected_ts)
                    if is_yahoo_asset and gap_age_sec >= yahoo_gap_grace_sec:
                        logger.warning(
                            f"[{asset} {tf}] Confirmed historical Yahoo gap at ts={expected_ts} before ts={c_ts} "
                            f"(age={gap_age_sec}s >= {yahoo_gap_grace_sec}s); advancing across holiday/maintenance break."
                        )
                        to_push.append(c)
                        contiguous_new.append(c)
                        expected_ts = self._expected_next_session_close_ts(asset, tf, c_ts)
                        continue
                    logger.warning(
                        f"[{asset} {tf}] Missing intermediate session candle ts={expected_ts} before ts={c_ts}; "
                        f"deferring newer bars to prevent skipping SL/TP."
                    )
                    break
            return to_push, contiguous_new

        new_closed = [c for c in closed_valid if int(c.ts) > int(last_proc)]
        return closed_valid, new_closed

    @staticmethod
    def _push_if_not_older(buf: CircularBuffer, candle: Candle) -> None:
        """Push candle to buffer while silently skipping strictly older historical bars (still allows same-ts replacement)."""
        if buf.latest is not None and int(candle.ts) < int(buf.latest.ts):
            return
        buf.push(candle)

    @staticmethod
    def _merge_historical_into_buffer(buf: CircularBuffer, historical_bars: list[Candle]) -> bool:
        """
        WP-2/WP-3: Merge all confirmed historical bars chronologically by timestamp into `buf`
        (works for ANY buffer length including >=60 or full maxlen=300).
        Latest source data takes precedence on timestamp collision so OHLCV corrections on already-closed
        bars are applied cleanly. Returns True if any retained candle's (ts, O, H, L, C, V) changed.
        """
        if not historical_bars:
            return False
        prev_sig = tuple(
            (int(c.ts), float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume))
            for c in buf._buf
        )
        if not prev_sig:
            for c in sorted(historical_bars, key=lambda x: int(x.ts)):
                buf.push(c)
            return len(buf) > 0
        # Existing buffer first, then newer source bars overwrite on matching timestamp
        merged_by_ts: dict[int, Candle] = {int(c.ts): c for c in buf._buf}
        for c in historical_bars:
            merged_by_ts[int(c.ts)] = c
        ordered = [merged_by_ts[k] for k in sorted(merged_by_ts.keys())]
        maxlen = buf._buf.maxlen
        if maxlen is not None and len(ordered) > maxlen:
            ordered = ordered[-maxlen:]
        new_sig = tuple(
            (int(c.ts), float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume))
            for c in ordered
        )
        if new_sig == prev_sig:
            return False
        buf._buf.clear()
        buf._buf.extend(ordered)
        return True

    def _seed_rules_from_buffer(self, asset: str, tf: str, buf: CircularBuffer, lookback_bars: int = 4) -> None:
        """
        D1/D2 & WP-3 & WP-DISCORD: Rebuild RuleEngine._prev and per-stream conflict signal history
        cleanly from the trailing closed candles in `buf` with Discord dispatch strictly disabled:
        - Removes stale signals in the recomputed window so obsolete conflicts vanish after gap fill/OHLCV fix.
        - Resets RuleEngine._prev to the bar strictly preceding the recomputed window before replaying in order.
        """
        if buf is None or len(buf) == 0:
            return
        all_bars = list(buf._buf)
        n = min(len(all_bars), max(1, int(lookback_bars)))
        tail_bars = all_bars[-n:]
        start_ts = int(tail_bars[0].ts)

        # 1) Clear stale signals in [start_ts, +inf) for this stream so obsolete conflicts cannot linger
        stream_q = self._recent_signals_by_stream.get((asset, tf))
        if stream_q is not None:
            kept_stream = [s for s in stream_q if int(s.get("ts", 0)) < start_ts]
            stream_q.clear()
            stream_q.extend(kept_stream)
        if self._recent_signals:
            kept_global = [
                s for s in self._recent_signals
                if not (s.get("asset") == asset and s.get("timeframe") == tf and int(s.get("ts", 0)) >= start_ts)
            ]
            self._recent_signals.clear()
            self._recent_signals.extend(kept_global)

        # 2) Reset RuleEngine._prev to the bar strictly before tail_bars[0]
        if len(all_bars) > n:
            prev_bar = all_bars[-n - 1]
            prev_ind = _compute_indicators_as_of(buf, int(prev_bar.ts))
            if prev_ind is not None:
                self._rules._prev.setdefault(asset, {})[tf] = prev_ind
            else:
                self._rules._prev.get(asset, {}).pop(tf, None)
        else:
            self._rules._prev.get(asset, {}).pop(tf, None)

        # 3) Replay tail_bars chronologically with Discord dispatch strictly off
        for c in tail_bars:
            ind_c = _compute_indicators_as_of(buf, int(c.ts))
            if ind_c is not None:
                self._evaluate_rules_for_candle(asset, tf, ind_c, int(c.ts), dispatch_alerts=False)

    def _trim_unpaired_shared_tail(
        self,
        asset: str,
        asset_staged: dict[str, list[Candle]],
        anchor_by_tf: Optional[dict[str, int]] = None,
    ) -> dict[str, list[Candle]]:
        """
        WP-3: During startup (_init_buffers) or hot-reload (reload_asset_buffers), verify that
        every shared close timestamp within the overlapping/tail range is present in ALL co-closing
        timeframes (including when a peer has an internal hole like [T, T+8h] missing T+4h, or returned []).
        Trims ALL timeframes strictly before the earliest missing shared boundary and queues it for retry.
        """
        active_tfs = set(asset_staged.keys()) | set(self._bufs.get(asset, {}).keys())
        if len(active_tfs) <= 1:
            return {tf: list(bars) for tf, bars in asset_staged.items()}

        # Build set, min, and max of available timestamps per timeframe (newly staged + existing buffer)
        avail_by_tf: dict[str, set[int]] = {}
        min_ts_by_tf: dict[str, int] = {}
        max_ts_by_tf: dict[str, int] = {}
        for tf in active_tfs:
            ts_set: set[int] = {int(c.ts) for c in asset_staged.get(tf, [])}
            existing_buf = self._bufs.get(asset, {}).get(tf)
            if existing_buf is not None:
                ts_set.update(int(c.ts) for c in existing_buf._buf)
            avail_by_tf[tf] = ts_set
            min_ts_by_tf[tf] = min(ts_set) if ts_set else 0
            max_ts_by_tf[tf] = max(ts_set) if ts_set else 0

        earliest_blocked_ts: Optional[int] = None
        earliest_req_tfs: list[str] = []

        for tf, bars in asset_staged.items():
            tf_anchor = int((anchor_by_tf or {}).get(tf, 0) or 0)
            # Check every shared close boundary where a co-closing peer is missing:
            # - At or after tf_anchor (unprocessed catch-up window): ANY peer missing c_ts (whether empty or late-starting) halts!
            # - Before/without tf_anchor (fresh historical window): halt on internal peer holes (>= min_ts) or empty-peer tail.
            for c in bars:
                c_ts = int(c.ts)
                req_tfs = self._expected_co_closing_tfs(asset, c_ts, active_tfs=active_tfs)
                if len(req_tfs) > 1:
                    missing_peer = [
                        rtf for rtf in req_tfs
                        if rtf != tf
                        and c_ts not in avail_by_tf.get(rtf, set())
                        and not self._yahoo_1h_passed_4h_boundary(
                            asset, tf, rtf, c_ts, max_ts_by_tf.get(rtf, 0)
                        )
                        and (
                            (tf_anchor > 0 and c_ts >= tf_anchor)
                            or (max_ts_by_tf.get(rtf, 0) > 0 and c_ts >= min_ts_by_tf.get(rtf, 0))
                        )
                    ]
                    if missing_peer:
                        if earliest_blocked_ts is None or c_ts < earliest_blocked_ts:
                            earliest_blocked_ts = c_ts
                            earliest_req_tfs = req_tfs
                        break

            # Fallback when no DB/stream anchor exists yet (day-1 startup) and peer TF returned completely empty ([])
            if tf_anchor <= 0:
                for c in reversed(bars):
                    c_ts = int(c.ts)
                    req_tfs = self._expected_co_closing_tfs(asset, c_ts, active_tfs=active_tfs)
                    if len(req_tfs) > 1:
                        missing_empty = [
                            rtf for rtf in req_tfs
                            if rtf != tf and max_ts_by_tf.get(rtf, 0) == 0
                        ]
                        if missing_empty:
                            if earliest_blocked_ts is None or c_ts < earliest_blocked_ts:
                                earliest_blocked_ts = c_ts
                                earliest_req_tfs = req_tfs
                        break

        if earliest_blocked_ts is not None:
            logger.warning(
                f"[{asset}] Startup/reload halting all timeframes before unpaired shared close ts={earliest_blocked_ts} "
                f"(waiting for co-closing timeframes {earliest_req_tfs})."
            )
            if asset not in self._pending_simultaneous_batches:
                self._pending_simultaneous_batches[asset] = (earliest_blocked_ts, list(earliest_req_tfs), 1, time.time())
            return {
                tf: [c for c in bars if int(c.ts) < earliest_blocked_ts]
                for tf, bars in asset_staged.items()
            }
        return {tf: list(bars) for tf, bars in asset_staged.items()}

    def _replay_synced_and_backfill_asset(
        self,
        asset: str,
        asset_tfs: list[str],
        raw_staged: dict[str, list[Candle]],
        synced_staged: dict[str, list[Candle]],
        prev_cps: dict[str, int],
    ) -> None:
        """Single-asset wrapper delegating to the chronological portfolio replay helper."""
        self._replay_synced_and_backfill_portfolio(
            [(asset, asset_tfs, raw_staged, synced_staged, prev_cps)]
        )

    def _replay_synced_and_backfill_portfolio(
        self,
        asset_specs: list[tuple[str, list[str], dict[str, list[Candle]], dict[str, list[Candle]], dict[str, int]]],
    ) -> None:
        """
        Shared chronological catch-up pipeline across one or many portfolio assets (startup & reload):
        1. Prepares per-asset replay bars and prefix buffers using exact per-asset MTF rules.
        2. Merges all unprocessed synchronized bars by ascending close timestamp across the portfolio.
           At identical close timestamps, processes open-position exits/lifecycles before pending entry fills
           in canonical (asset_rank, tf_rank) order so live & cold replay produce identical slots and free_cash.
        3. Evaluates any remaining unsynced tail bars chronologically across participating assets.
        """
        if not asset_specs:
            return
        enabled_tfs = CONFIG.get("TRACKER_ENABLED_TIMEFRAMES", ["1h", "4h"])
        cfg_asset_order = {a: idx for idx, a in enumerate(CONFIG.get("assets", {}).keys())}
        asset_specs = sorted(
            asset_specs,
            key=lambda s: cfg_asset_order.get(s[0], len(cfg_asset_order)),
        )
        asset_rank_map = {a: idx for idx, (a, _, _, _, _) in enumerate(asset_specs)}

        orig_bufs_by_asset: dict[str, dict[str, CircularBuffer]] = {}
        work_bufs_by_asset: dict[str, dict[str, CircularBuffer]] = {}
        raw_by_asset: dict[str, dict[str, list[Candle]]] = {}
        synced_by_asset: dict[str, dict[str, list[Candle]]] = {}
        prev_cps_by_asset: dict[str, dict[str, int]] = {}
        tfs_by_asset: dict[str, list[str]] = {}
        has_empty_peer_by_asset: dict[str, bool] = {}
        replayed_tfs_by_asset: dict[str, set[str]] = {}
        halted_tfs_by_asset: dict[str, set[str]] = {}
        db_halted_tfs_by_asset: dict[str, set[str]] = {}
        pending_cps_by_asset: dict[str, dict[str, int]] = {}

        portfolio_bars_by_ts: dict[int, list[tuple[str, str, Candle]]] = {}
        unsynced_by_ts: dict[int, list[tuple[str, str, Candle]]] = {}
        synced_streams: set[tuple[str, str]] = set()

        for asset, asset_tfs, raw_staged, synced_staged, prev_cps in asset_specs:
            orig_bufs = dict(self._bufs.get(asset, {}))
            orig_bufs_by_asset[asset] = orig_bufs
            work_bufs_by_asset[asset] = dict(orig_bufs)
            raw_by_asset[asset] = raw_staged
            synced_by_asset[asset] = synced_staged
            prev_cps_by_asset[asset] = prev_cps
            tfs_by_asset[asset] = asset_tfs
            has_empty_peer = len(asset_tfs) > 1 and any(len(orig_bufs.get(ptf, [])) == 0 for ptf in asset_tfs)
            has_empty_peer_by_asset[asset] = has_empty_peer
            replayed_tfs_by_asset[asset] = set()
            halted_tfs_by_asset[asset] = set()
            db_halted_tfs_by_asset[asset] = set()
            pending_cps_by_asset[asset] = {}

            if self.outcome_tracker:
                self._flush_pending_advice_inserts_for_asset(
                    asset,
                    enabled_tfs,
                    halted_tfs_by_asset[asset],
                    db_halted_tfs_by_asset[asset],
                    dispatch_live=False,
                )

            per_tf_stage: dict[str, tuple[Optional[CircularBuffer], list[Candle], list[Candle], bool, Optional[int]]] = {}
            ordered_asset_tfs = sorted(asset_tfs, key=_tracker_tf_rank)
            for tf in ordered_asset_tfs:
                orig_buf = orig_bufs.get(tf)
                synced_bars = synced_staged.get(tf, [])
                if not synced_bars:
                    if tf in enabled_tfs and tf not in db_halted_tfs_by_asset[asset]:
                        for uc in raw_staged.get(tf, []):
                            unsynced_by_ts.setdefault(int(uc.ts), []).append((asset, tf, uc))
                    continue

                if tf in db_halted_tfs_by_asset[asset]:
                    continue

                prev_cp = int(prev_cps.get(tf, 0))
                active_tr = self.outcome_tracker._active_tracks.get(f"{asset}_{tf}") if self.outcome_tracker else None
                replay_after = 0
                inclusive = False
                tail_only = False

                if active_tr is not None:
                    track_cp = int(
                        active_tr.last_evaluated_candle_ts
                        if active_tr.last_evaluated_candle_ts is not None
                        else active_tr.created_at_ts
                    )
                    if getattr(active_tr, "data_quality", "clean") == "suspect_tz":
                        replay_after = track_cp
                    else:
                        replay_after = min(prev_cp, track_cp) if prev_cp > 0 else track_cp
                elif prev_cp > 0:
                    replay_after = prev_cp
                else:
                    last_db_ts = self.outcome_tracker.get_stream_last_ts(asset, tf) if self.outcome_tracker else None
                    if last_db_ts is not None:
                        replay_after = int(last_db_ts)
                        inclusive = True
                    else:
                        tail_only = True

                if tail_only:
                    orig_latest_ts = int(orig_buf.latest.ts) if (orig_buf and orig_buf.latest) else 0
                    synced_last_ts = int(synced_bars[-1].ts)
                    replay_bars = synced_bars[-1:] if synced_last_ts >= orig_latest_ts else []
                    peer_start_ts: Optional[int] = None
                elif has_empty_peer:
                    replay_bars = []
                    peer_start_ts = None
                    if prev_cp == 0 and replay_after > 0:
                        self._last_processed_close_ts[(asset, tf)] = min(
                            int(orig_buf.latest.ts) if (orig_buf and orig_buf.latest) else int(replay_after),
                            int(replay_after),
                        )
                elif inclusive:
                    replay_bars = [c for c in synced_bars if int(c.ts) >= replay_after]
                    after_bars = [c for c in replay_bars if int(c.ts) > replay_after]
                    peer_start_ts = int(after_bars[0].ts) if after_bars else None
                else:
                    replay_bars = [c for c in synced_bars if int(c.ts) > replay_after]
                    peer_start_ts = int(replay_bars[0].ts) if replay_bars else None

                synced_last_ts_tf = int(synced_bars[-1].ts) if synced_bars else 0
                if tf in enabled_tfs and not halted_tfs_by_asset[asset]:
                    raw_bars_tf = raw_staged.get(tf, [])
                    unsynced_candidates = (
                        list(raw_bars_tf)
                        if has_empty_peer
                        else [uc for uc in raw_bars_tf if int(uc.ts) > synced_last_ts_tf]
                    )
                    for uc in unsynced_candidates:
                        unsynced_by_ts.setdefault(int(uc.ts), []).append((asset, tf, uc))

                per_tf_stage[tf] = (orig_buf, synced_bars, replay_bars, tail_only, peer_start_ts)

            non_tail_starts = [
                p_ts
                for _tf_k, (_ob, _sb, _rb, is_tail, p_ts) in per_tf_stage.items()
                if not is_tail and p_ts is not None
            ]
            if non_tail_starts and not has_empty_peer:
                peer_cutoff = min(non_tail_starts)
                for tf_k in list(per_tf_stage.keys()):
                    ob_k, sb_k, rb_k, is_tail, p_ts = per_tf_stage[tf_k]
                    if is_tail:
                        aligned_rb = [c for c in sb_k if int(c.ts) >= peer_cutoff]
                        if aligned_rb:
                            per_tf_stage[tf_k] = (ob_k, sb_k, aligned_rb, is_tail, p_ts)

            for tf in ordered_asset_tfs:
                if tf not in per_tf_stage:
                    continue
                orig_buf, synced_bars, replay_bars, _is_tail, _p_ts = per_tf_stage[tf]
                if not replay_bars:
                    continue

                replayed_tfs_by_asset[asset].add(tf)
                first_replay_ts = int(replay_bars[0].ts)
                prefix_by_ts: dict[int, Candle] = {}
                if orig_buf is not None:
                    for bc in orig_buf._buf:
                        if int(bc.ts) < first_replay_ts:
                            prefix_by_ts[int(bc.ts)] = bc
                for sc in synced_bars:
                    if int(sc.ts) < first_replay_ts:
                        prefix_by_ts[int(sc.ts)] = sc
                prefix_ordered = [prefix_by_ts[k] for k in sorted(prefix_by_ts.keys())][-CONFIG["buffer_size"]:]

                wbuf = CircularBuffer(CONFIG["buffer_size"], asset, tf)
                for pc in prefix_ordered:
                    self._push_if_not_older(wbuf, pc)
                work_bufs_by_asset[asset][tf] = wbuf
                if len(wbuf) > 0:
                    ind_pre = _compute_indicators_with_zone(wbuf)
                    self._latest_indicators.setdefault(asset, {})[tf] = ind_pre
                    self._seed_rules_from_buffer(asset, tf, wbuf)

                for c in replay_bars:
                    portfolio_bars_by_ts.setdefault(int(c.ts), []).append((asset, tf, c))
                    synced_streams.add((asset, tf, int(c.ts)))

        all_timeline_ts = sorted(set(portfolio_bars_by_ts.keys()) | set(unsynced_by_ts.keys()))
        if all_timeline_ts:
            for asset in work_bufs_by_asset:
                self._bufs[asset] = work_bufs_by_asset[asset]
            deferred_unsynced_streams: set[tuple[str, str]] = set()
            open_statuses = (
                TrackStatus.OPEN.value,
                TrackStatus.PARTIAL_TP1.value,
                TrackStatus.PARTIAL_TP2.value,
            )
            try:
                for ts_step in all_timeline_ts:
                    self._flush_deferred_capital_entries(max_ts=ts_step - 1)
                    # 1. Push & compute indicators + rules + MTF advice ONLY for synchronized bars at ts_step
                    raw_sync_items = [
                        (a, tf, c)
                        for a, tf, c in portfolio_bars_by_ts.get(ts_step, [])
                        if tf not in halted_tfs_by_asset[a]
                    ]
                    sync_items = sorted(
                        raw_sync_items,
                        key=lambda x: (asset_rank_map.get(x[0], 0), _tracker_tf_rank(x[1])),
                    )
                    step_inds: dict[tuple[str, str], Optional[dict]] = {}
                    for a, tf, next_c in sync_items:
                        wbuf = self._bufs[a][tf]
                        self._push_if_not_older(wbuf, next_c)
                        ind_next = _compute_indicators_as_of(wbuf, ts_step)
                        step_inds[(a, tf)] = ind_next
                        if ind_next is not None:
                            self._latest_indicators.setdefault(a, {})[tf] = ind_next
                            self._evaluate_rules_for_candle(a, tf, ind_next, ts_step, dispatch_alerts=False)

                    step_advices: dict[tuple[str, str], Optional[TradeAdvice]] = {}
                    for a, tf, _ in sync_items:
                        ind_next = step_inds.get((a, tf))
                        adv_next: Optional[TradeAdvice] = None
                        if ind_next is not None and not has_empty_peer_by_asset[a]:
                            adv_next = self._compute_advice_for_asset(a, tf, ind_next, decision_ts_utc=ts_step)
                        step_advices[(a, tf)] = adv_next

                    # 2. Merge synchronized items and eligible unsynced tail items due at ts_step in chronological order
                    tracker_entries: dict[tuple[str, str], tuple[str, str, Candle, bool]] = {}
                    for a, tf, next_c in sync_items:
                        tracker_entries[(a, tf)] = (a, tf, next_c, True)
                    for a, tf, uc in unsynced_by_ts.get(ts_step, []):
                        if (a, tf) in tracker_entries:
                            continue
                        if tf in db_halted_tfs_by_asset[a]:
                            continue
                        if (a, tf) in deferred_unsynced_streams:
                            self._sync_execution_after_closed_candle(
                                a, tf, ts_step, None, None,
                                candle_ohlc=(float(uc.open), float(uc.high), float(uc.low), float(uc.close)),
                            )
                            continue
                        if self.outcome_tracker and f"{a}_{tf}" in self.outcome_tracker._active_tracks:
                            tracker_entries[(a, tf)] = (a, tf, uc, False)
                        elif (
                            self.execution_manager is not None
                            and self.execution_manager.is_exchange_mode
                            and self.execution_manager.get_active_candle_intent(a, tf) is not None
                        ):
                            self._sync_execution_after_closed_candle(
                                a, tf, ts_step, None, None,
                                candle_ohlc=(float(uc.open), float(uc.high), float(uc.low), float(uc.close)),
                            )

                    ordered_tracker_items = sorted(
                        tracker_entries.values(),
                        key=lambda x: (asset_rank_map.get(x[0], 0), _tracker_tf_rank(x[1])),
                    )

                    # 3a. Evaluate OPEN / PARTIAL_TP exits & lifecycles FIRST across all assets & TFs at ts_step
                    # SignalOutcomeTracker automatically maintains per-timestamp open-bar snapshots across live/replay/backfill/deferred
                    processed_open: set[tuple[str, str]] = set()
                    if self.outcome_tracker:
                        for a, tf, bar_c, is_sync in ordered_tracker_items:
                            if tf not in enabled_tfs:
                                continue
                            cur_tr = self.outcome_tracker._active_tracks.get(f"{a}_{tf}")
                            if cur_tr is None or cur_tr.status not in open_statuses:
                                continue
                            if is_sync:
                                self.outcome_tracker.process_closed_candle(
                                    asset=a,
                                    timeframe=tf,
                                    candle=bar_c,
                                    latest_advice=step_advices.get((a, tf)),
                                )
                                self._consume_tracker_lifecycle_events()
                                processed_open.add((a, tf))
                                if self.outcome_tracker._stream_write_failed.get((a, tf), False):
                                    halted_tfs_by_asset[a].add(tf)
                                    db_halted_tfs_by_asset[a].add(tf)
                                else:
                                    self._sync_execution_after_closed_candle(
                                        a, tf, ts_step, step_advices.get((a, tf)), cur_tr,
                                        candle_ohlc=(float(bar_c.open), float(bar_c.high), float(bar_c.low), float(bar_c.close)),
                                    )
                            else:
                                bf_ok = self._run_backfill_and_sync_execution(
                                    a, tf, [bar_c], stop_on_unsynced_unfilled_limit=True
                                )
                                self._consume_tracker_lifecycle_events()
                                processed_open.add((a, tf))
                                if not bf_ok:
                                    db_halted_tfs_by_asset[a].add(tf)

                    # 3b. Evaluate PENDING_ENTRY fills, create new tracks, and advance checkpoints
                    if not self._has_inflight_yahoo_open_position_at(ts_step):
                        self._flush_deferred_capital_entries(max_ts=ts_step)
                    for a, tf, bar_c, is_sync in ordered_tracker_items:
                        if tf in halted_tfs_by_asset[a] or tf in db_halted_tfs_by_asset[a]:
                            continue
                        if self.outcome_tracker and tf in enabled_tfs:
                            if self._has_inflight_yahoo_open_position_at(ts_step, exclude_asset=a):
                                adv_deferred = (
                                    step_advices.get((a, tf))
                                    if (is_sync and not has_empty_peer_by_asset[a])
                                    else None
                                )
                                q_list = self._deferred_capital_entries_by_ts.setdefault(ts_step, [])
                                if not any(qa == a and qtf == tf for qa, qtf, _, _ in q_list):
                                    q_list.append((a, tf, bar_c, adv_deferred))
                                if is_sync:
                                    orig_b = orig_bufs_by_asset[a].get(tf)
                                    orig_latest_ts = int(orig_b.latest.ts) if (orig_b and orig_b.latest) else 0
                                    synced_bars_tf = synced_by_asset[a].get(tf, [])
                                    synced_last_ts = int(synced_bars_tf[-1].ts) if synced_bars_tf else 0
                                    if orig_latest_ts > 0 and synced_last_ts >= orig_latest_ts:
                                        cp_val = min(orig_latest_ts, int(ts_step))
                                        if cp_val > pending_cps_by_asset[a].get(tf, 0):
                                            pending_cps_by_asset[a][tf] = cp_val
                                    elif orig_latest_ts > 0 and int(ts_step) <= orig_latest_ts and synced_bars_tf:
                                        cp_val = int(ts_step)
                                        if cp_val > pending_cps_by_asset[a].get(tf, 0):
                                            pending_cps_by_asset[a][tf] = cp_val
                                if (
                                    (a, tf) not in processed_open
                                    and self.execution_manager is not None
                                    and self.execution_manager.is_exchange_mode
                                    and self.execution_manager.get_active_candle_intent(a, tf) is not None
                                ):
                                    self._sync_execution_after_closed_candle(
                                        a, tf, ts_step, None, None,
                                        candle_ohlc=(float(bar_c.open), float(bar_c.high), float(bar_c.low), float(bar_c.close)),
                                    )
                                continue
                            if (a, tf) not in processed_open:
                                if is_sync:
                                    pre_pb = self.outcome_tracker._active_tracks.get(f"{a}_{tf}")
                                    self.outcome_tracker.process_closed_candle(
                                        asset=a,
                                        timeframe=tf,
                                        candle=bar_c,
                                        latest_advice=step_advices.get((a, tf)),
                                    )
                                    self._consume_tracker_lifecycle_events()
                                    if self.outcome_tracker._stream_write_failed.get((a, tf), False):
                                        halted_tfs_by_asset[a].add(tf)
                                        db_halted_tfs_by_asset[a].add(tf)
                                        continue
                                    self._sync_execution_after_closed_candle(
                                        a, tf, ts_step, step_advices.get((a, tf)), pre_pb,
                                        candle_ohlc=(float(bar_c.open), float(bar_c.high), float(bar_c.low), float(bar_c.close)),
                                    )
                                else:
                                    cur_tr = self.outcome_tracker._active_tracks.get(f"{a}_{tf}")
                                    if cur_tr is not None:
                                        bf_ok = self._run_backfill_and_sync_execution(
                                            a, tf, [bar_c], stop_on_unsynced_unfilled_limit=True
                                        )
                                        self._consume_tracker_lifecycle_events()
                                        if not bf_ok:
                                            db_halted_tfs_by_asset[a].add(tf)
                                            continue
                                        after_tr = self.outcome_tracker._active_tracks.get(f"{a}_{tf}")
                                        if (
                                            after_tr is not None
                                            and after_tr.status == TrackStatus.PENDING_ENTRY.value
                                            and after_tr.entry_type != "now"
                                        ):
                                            last_ev = (
                                                after_tr.last_evaluated_candle_ts
                                                if after_tr.last_evaluated_candle_ts is not None
                                                else after_tr.created_at_ts
                                            )
                                            if int(bar_c.ts) > int(last_ev):
                                                deferred_unsynced_streams.add((a, tf))
                                                continue
                            if is_sync:
                                adv_next = step_advices.get((a, tf))
                                if adv_next is not None and not has_empty_peer_by_asset[a]:
                                    if self._is_blocked_by_higher_tf_pending_insert(
                                        a, tf, getattr(adv_next, "action", ""), ts_step
                                    ):
                                        self._pending_advice_inserts[(a, tf)] = (ts_step, adv_next)
                                        halted_tfs_by_asset[a].add(tf)
                                        db_halted_tfs_by_asset[a].add(tf)
                                        continue
                                    logger.info(
                                        f"[Tracker] Replay advice track evaluated for [{a} {tf}]: {adv_next.action} ({adv_next.confidence})"
                                    )
                                    self.outcome_tracker.maybe_create_track(
                                        asset=a,
                                        timeframe=tf,
                                        advice=adv_next,
                                        candle_ts=ts_step,
                                    )
                                    if self.outcome_tracker._stream_create_status.get((a, tf)) == "error":
                                        self._pending_advice_inserts[(a, tf)] = (ts_step, adv_next)
                                        halted_tfs_by_asset[a].add(tf)
                                        db_halted_tfs_by_asset[a].add(tf)
                                        continue

                        if is_sync:
                            orig_b = orig_bufs_by_asset[a].get(tf)
                            orig_latest_ts = int(orig_b.latest.ts) if (orig_b and orig_b.latest) else 0
                            synced_bars_tf = synced_by_asset[a].get(tf, [])
                            synced_last_ts = int(synced_bars_tf[-1].ts) if synced_bars_tf else 0
                            if orig_latest_ts > 0 and synced_last_ts >= orig_latest_ts:
                                cp_val = min(orig_latest_ts, int(ts_step))
                                if cp_val > pending_cps_by_asset[a].get(tf, 0):
                                    pending_cps_by_asset[a][tf] = cp_val
                            elif orig_latest_ts > 0 and int(ts_step) <= orig_latest_ts and synced_bars_tf:
                                cp_val = int(ts_step)
                                if cp_val > pending_cps_by_asset[a].get(tf, 0):
                                    pending_cps_by_asset[a][tf] = cp_val
            finally:
                for asset, orig_bufs in orig_bufs_by_asset.items():
                    self._bufs[asset] = orig_bufs

        self._flush_deferred_capital_entries()

        # Restore indicators/rules/tail advice on committed buffers and checkpoints
        for asset in [spec[0] for spec in asset_specs]:
            orig_bufs = orig_bufs_by_asset[asset]
            for tf in tfs_by_asset[asset]:
                buf_tf = orig_bufs.get(tf)
                if buf_tf is None or len(buf_tf) == 0:
                    continue
                ind_tail = _compute_indicators_with_zone(buf_tf)
                self._latest_indicators.setdefault(asset, {})[tf] = ind_tail
                if tf not in replayed_tfs_by_asset[asset] or tf in db_halted_tfs_by_asset[asset]:
                    self._seed_rules_from_buffer(asset, tf, buf_tf)
                synced_bars_tf = synced_by_asset[asset].get(tf, [])
                synced_last_ts = int(synced_bars_tf[-1].ts) if synced_bars_tf else 0
                buf_latest_ts = int(buf_tf.latest.ts) if buf_tf.latest else 0
                if (
                    ind_tail is not None
                    and not has_empty_peer_by_asset[asset]
                    and synced_bars_tf
                    and synced_last_ts >= buf_latest_ts
                    and (tf not in replayed_tfs_by_asset[asset] or tf in db_halted_tfs_by_asset[asset])
                ):
                    self._compute_advice_for_asset(asset, tf, ind_tail, decision_ts_utc=buf_latest_ts)
                if synced_bars_tf and buf_latest_ts > 0 and tf not in db_halted_tfs_by_asset[asset]:
                    has_db_anchor = bool(
                        int(prev_cps_by_asset[asset].get(tf, 0)) > 0
                        or (self.outcome_tracker and self.outcome_tracker.get_stream_last_ts(asset, tf, clean_only_when_closed=True) is not None)
                    )
                    if not (has_empty_peer_by_asset[asset] and has_db_anchor):
                        cp_val = (
                            pending_cps_by_asset[asset].get(tf, min(buf_latest_ts, synced_last_ts))
                            if tf in replayed_tfs_by_asset[asset]
                            else min(buf_latest_ts, synced_last_ts)
                        )
                        prev_saved = int(self._last_processed_close_ts.get((asset, tf), 0))
                        if cp_val > prev_saved:
                            self._last_processed_close_ts[(asset, tf)] = cp_val

    async def _init_single_asset_buffers(
        self,
        asset: str,
        cfg: dict,
        inter_tf_sleep_s: float = 1.0,
    ) -> tuple[str, list[str], dict[str, list[Candle]], dict[str, list[Candle]], dict[str, int]]:
        """Initialize buffers for one asset and return its portfolio replay spec."""
        self._bufs[asset] = {}
        obs_ts = self._effective_observed_ts(cfg)
        asset_raw_staged: dict[str, list[Candle]] = {}
        for tf in cfg["timeframes"]:
            buf = CircularBuffer(CONFIG["buffer_size"], asset, tf)
            self._bufs[asset][tf] = buf
            self._startup_history_cutoff_ts[(asset, tf)] = max(
                self._startup_history_cutoff_ts.get((asset, tf), 0), int(obs_ts)
            )
            try:
                candles = await self._fetch_from_checkpoint(asset, cfg, tf, obs_ts=obs_ts, min_limit=300)
            except Exception as exc:
                logger.warning(f"  [{asset} {tf}] startup fetch error: {redact(exc)}")
                candles = []
            to_push, _ = self._filter_contiguous_candles(asset, tf, candles, last_proc=0, obs_ts=obs_ts)
            asset_raw_staged[tf] = to_push
            if inter_tf_sleep_s > 0:
                await asyncio.sleep(inter_tf_sleep_s)

        anchor_by_tf = {
            tf: int(self.outcome_tracker.get_stream_last_ts(asset, tf, clean_only_when_closed=True) or 0)
            if self.outcome_tracker
            else 0
            for tf in cfg["timeframes"]
        }
        synced_staged = self._trim_unpaired_shared_tail(asset, asset_raw_staged, anchor_by_tf=anchor_by_tf)
        for tf in cfg["timeframes"]:
            buf = self._bufs[asset][tf]
            for c in synced_staged.get(tf, []):
                self._push_if_not_older(buf, c)
            logger.info(f"  [{asset} {tf}] loaded {len(buf)} candles")
            if len(buf) > 0:
                ind = _compute_indicators_with_zone(buf)
                self._latest_indicators.setdefault(asset, {})[tf] = ind
                self._seed_rules_from_buffer(asset, tf, buf)
        return (asset, list(cfg.get("timeframes", [])), asset_raw_staged, synced_staged, {})

    async def _finalize_late_yahoo_init(self, asset: str, init_task: asyncio.Task) -> None:
        """Complete deferred Yahoo startup warmup under _get_portfolio_apply_lock and flush waiting entries."""
        try:
            spec = await init_task
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning(f"[{asset}] Deferred startup init failed: {redact(exc)}")
            spec = None
        finally:
            self._inflight_yahoo_assets.discard(asset)

        async with self._get_portfolio_apply_lock():
            if spec is not None:
                self._replay_synced_and_backfill_portfolio([spec])
            self._flush_deferred_capital_entries()
        await self._reconcile_execution_if_exchange()

    async def _init_buffers(self) -> None:
        logger.info("Pre-filling circular buffers with historical data...")
        portfolio_specs: list[tuple[str, list[str], dict[str, list[Candle]], dict[str, list[Candle]], dict[str, int]]] = []
        yahoo_init_tasks: dict[str, asyncio.Task] = {}

        for asset, cfg in CONFIG["assets"].items():
            if not cfg.get("enabled", True):
                logger.info(
                    f"  [{asset}] skipped ({cfg.get('disabled_reason', 'disabled')})"
                )
                continue
            if cfg.get("source") == "yahoo":
                self._bufs[asset] = {tf: CircularBuffer(CONFIG["buffer_size"], asset, tf) for tf in cfg["timeframes"]}
                self._inflight_yahoo_assets.add(asset)
                try:
                    yahoo_init_tasks[asset] = asyncio.create_task(
                        self._init_single_asset_buffers(asset, cfg, inter_tf_sleep_s=0.0)
                    )
                except Exception:
                    self._inflight_yahoo_assets.discard(asset)
                    raise
                continue
            spec = await self._init_single_asset_buffers(asset, cfg, inter_tf_sleep_s=1.0)
            portfolio_specs.append(spec)

        if yahoo_init_tasks:
            startup_grace = max(
                0.0,
                float(getattr(self, "_startup_yahoo_grace_seconds", CONFIG.get("yahoo_startup_grace_seconds", 5.0))),
            )
            await asyncio.wait(yahoo_init_tasks.values(), timeout=startup_grace)
            for asset, yt in yahoo_init_tasks.items():
                if yt.done():
                    self._inflight_yahoo_assets.discard(asset)
                    if not yt.cancelled() and yt.exception() is None:
                        portfolio_specs.append(yt.result())
                    elif yt.exception() is not None:
                        logger.warning(f"[{asset}] Startup init error: {redact(yt.exception())}")
                else:
                    late_init = asyncio.create_task(self._finalize_late_yahoo_init(asset, yt))
                    self._background_yahoo_tasks.add(late_init)
                    late_init.add_done_callback(self._background_yahoo_tasks.discard)

        async with self._get_portfolio_apply_lock():
            self._replay_synced_and_backfill_portfolio(portfolio_specs)

    def _effective_stream_checkpoint(self, asset: str, tf: str, buf: Optional[CircularBuffer]) -> int:
        """
        Compute contiguous checkpoint anchor for (asset, tf), capping against active clean track's
        SQLite checkpoint so stream checkpoint never skips past un-evaluated track bars.
        """
        stream_cp = int(self._last_processed_close_ts.get((asset, tf), 0))
        active_tr = self.outcome_tracker._active_tracks.get(f"{asset}_{tf}") if self.outcome_tracker else None
        if active_tr is not None:
            if getattr(active_tr, "data_quality", "clean") == "suspect_tz":
                return stream_cp
            track_cp = int(
                active_tr.last_evaluated_candle_ts
                if active_tr.last_evaluated_candle_ts is not None
                else active_tr.created_at_ts
            )
            if stream_cp == 0:
                return min(int(buf.latest.ts), track_cp) if (buf and buf.latest) else track_cp
            return min(stream_cp, track_cp)
        if stream_cp == 0:
            if buf and buf.latest:
                return int(buf.latest.ts)
            if self.outcome_tracker:
                closed_cp = self.outcome_tracker.get_stream_last_ts(asset, tf, clean_only_when_closed=True)
                if closed_cp and int(closed_cp) > 0:
                    return int(closed_cp)
        return stream_cp

    async def reload_asset_buffers(self, asset_names: list[str]) -> None:
        """Fetch historical candles and compute indicators for specific assets in background."""
        logger.info(f"Reloading historical buffers for assets: {asset_names}...")
        ordered_names = [a for a in CONFIG["assets"] if a in set(asset_names)] + [
            a for a in asset_names if a not in CONFIG["assets"]
        ]
        portfolio_specs: list[tuple[str, list[str], dict[str, list[Candle]], dict[str, list[Candle]], dict[str, int]]] = []
        for asset in ordered_names:
            if asset not in CONFIG["assets"]:
                continue
            cfg = CONFIG["assets"][asset]
            if not cfg.get("enabled", True):
                continue
            obs_ts = self._effective_observed_ts(cfg)
            staged_to_push: dict[str, list[Candle]] = {}
            prev_cps: dict[str, int] = {}
            for tf in cfg["timeframes"]:
                buf = self._bufs.get(asset, {}).get(tf)
                if not buf:
                    buf = CircularBuffer(CONFIG["buffer_size"], asset, tf)
                    self._bufs.setdefault(asset, {})[tf] = buf
                self._startup_history_cutoff_ts[(asset, tf)] = max(
                    self._startup_history_cutoff_ts.get((asset, tf), 0), int(obs_ts)
                )
                prev_cps[tf] = int(self._last_processed_close_ts.get((asset, tf), 0))
                last_proc = self._effective_stream_checkpoint(asset, tf, buf)
                candles = await self._fetch_from_checkpoint(asset, cfg, tf, obs_ts=obs_ts, min_limit=300)
                merged_by_ts: dict[int, Candle] = {}
                if len(buf) > 0:
                    for bc in buf._buf:
                        merged_by_ts[int(bc.ts)] = bc
                for sc in (candles or []):
                    if int(sc.ts) <= int(obs_ts):
                        merged_by_ts[int(sc.ts)] = sc
                combined_candles = [merged_by_ts[k] for k in sorted(merged_by_ts)]
                to_push, _ = self._filter_contiguous_candles(asset, tf, combined_candles, last_proc=last_proc, obs_ts=obs_ts)
                staged_to_push[tf] = to_push
                await asyncio.sleep(1)

            # WP-3: Trim unpaired shared-close tail before committing buffers, computing advice, or advancing checkpoint
            anchor_by_tf = {
                tf: int(
                    prev_cps.get(tf)
                    or (self.outcome_tracker.get_stream_last_ts(asset, tf, clean_only_when_closed=True) if self.outcome_tracker else 0)
                    or 0
                )
                for tf in cfg["timeframes"]
            }
            synced_staged = self._trim_unpaired_shared_tail(asset, staged_to_push, anchor_by_tf=anchor_by_tf)
            for tf in cfg["timeframes"]:
                buf = self._bufs[asset][tf]
                self._merge_historical_into_buffer(buf, synced_staged.get(tf, []))
                logger.info(f"  [{asset} {tf}] loaded {len(buf)} candles (hot-reload)")
                if len(buf) > 0:
                    ind = _compute_indicators_with_zone(buf)
                    self._latest_indicators.setdefault(asset, {})[tf] = ind
                    self._seed_rules_from_buffer(asset, tf, buf)
            portfolio_specs.append((asset, list(cfg["timeframes"]), staged_to_push, synced_staged, prev_cps))

        self._replay_synced_and_backfill_portfolio(portfolio_specs)

    # --------------------------------------------------------------- fetching
    async def _fetch(
        self,
        asset: str,
        cfg: dict,
        tf: str,
        limit: int = 2,
        observed_at_utc: Optional[int] = None,
        start_ts_utc: Optional[int] = None,
    ) -> list[Candle]:
        src = cfg["source"]
        sym = cfg["symbol"]
        if src == "binance":
            return await self._binance.fetch_candles(
                sym, tf, limit, observed_at_utc=observed_at_utc, start_ts_utc=start_ts_utc
            )
        if src == "twelvedata":
            return await self._twelve.fetch_candles(
                sym, tf, limit, observed_at_utc=observed_at_utc, start_ts_utc=start_ts_utc
            )
        if src == "yahoo":
            return await self._yahoo.fetch_candles(
                sym, tf, limit, observed_at_utc=observed_at_utc, start_ts_utc=start_ts_utc
            )
        logger.warning(f"Unknown source '{src}' for {asset}")
        return []

    def _oldest_checkpoint(self, asset: str, tf: str) -> int:
        """Return oldest non-zero checkpoint across stream _last_processed_close_ts, buffer, and active/SQLite track."""
        candidates: list[int] = []
        stream_ts = self._last_processed_close_ts.get((asset, tf), 0)
        buf = self._bufs.get(asset, {}).get(tf)
        if stream_ts > 0:
            candidates.append(int(stream_ts))
        elif buf and buf.latest:
            candidates.append(int(buf.latest.ts))
        if self.outcome_tracker:
            active = self.outcome_tracker._active_tracks.get(f"{asset}_{tf}")
            if active is not None:
                tr_ts = (
                    active.last_evaluated_candle_ts
                    if active.last_evaluated_candle_ts is not None
                    else active.created_at_ts
                )
                if tr_ts and int(tr_ts) > 0:
                    candidates.append(int(tr_ts))
            elif stream_ts == 0 and (buf is None or len(buf) == 0):
                db_ts = self.outcome_tracker.get_stream_last_ts(asset, tf, clean_only_when_closed=True)
                if db_ts and int(db_ts) > 0:
                    candidates.append(int(db_ts))
        return min(candidates) if candidates else 0

    def _compute_fetch_limit(self, asset: str, tf: str, now_utc: int) -> int:
        """Determine how many closed bars to fetch from both stream checkpoint and active track checkpoint."""
        tf_sec = TF_SECONDS.get(tf, 3600)
        anchor = self._oldest_checkpoint(asset, tf)
        if anchor > 0 and now_utc > anchor:
            missed_bars = max(0, (now_utc - anchor) // tf_sec) + 2
            return max(5, min(300, int(missed_bars)))
        return 5

    async def _fetch_from_checkpoint(
        self,
        asset: str,
        cfg: dict,
        tf: str,
        obs_ts: int,
        min_limit: int = 5,
    ) -> list[Candle]:
        """
        D1/D2: Fetch closed candles covering the full gap from oldest checkpoint to obs_ts.
        Paginates in chunks of up to 300 bars starting before anchor (including warmup bars on cold startup)
        when missed bars + warmup exceed 300.
        """
        import inspect

        tf_sec = TF_SECONDS.get(tf, 3600)
        anchor = self._oldest_checkpoint(asset, tf)
        buf_cur = self._bufs.get(asset, {}).get(tf)
        warmup_bars = 120 if (buf_cur is None or len(buf_cur) == 0) else 0
        missed_bars = ((obs_ts - anchor) // tf_sec + 2) if (anchor > 0 and obs_ts > anchor) else min_limit
        total_needed = (missed_bars + warmup_bars) if (anchor > 0 and obs_ts > anchor) else min_limit

        fetch_fn = self._fetch
        accepts_start = False
        try:
            sig = inspect.signature(fetch_fn)
            accepts_start = (
                "start_ts_utc" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except Exception:
            accepts_start = False

        if total_needed <= 300 or not accepts_start or anchor <= 0:
            lim = max(min_limit, min(300, int(total_needed)))
            return await fetch_fn(asset, cfg, tf, limit=lim, observed_at_utc=obs_ts)

        # Paginate forward from pre-anchor warmup start in chunks of 300
        collected_by_ts: dict[int, Candle] = {}
        cursor_start = max(1, int(anchor) - warmup_bars * tf_sec)
        is_sparse_src = cfg.get("source") in ("twelvedata", "yahoo")
        max_pages = min(50, (total_needed // 250) + 3)
        for _ in range(max_pages):
            if cursor_start >= obs_ts:
                break
            page = await fetch_fn(asset, cfg, tf, limit=300, observed_at_utc=obs_ts, start_ts_utc=cursor_start)
            if not page:
                if is_sparse_src:
                    next_window = cursor_start + 300 * tf_sec
                    if next_window <= cursor_start or next_window >= obs_ts:
                        break
                    cursor_start = next_window
                    continue
                break
            max_ts_page = cursor_start
            for c in page:
                c_ts = int(c.ts)
                collected_by_ts[c_ts] = c
                if c_ts > max_ts_page:
                    max_ts_page = c_ts
            if max_ts_page >= obs_ts:
                break
            if is_sparse_src:
                next_cursor = max(max_ts_page, cursor_start + 300 * tf_sec) if len(page) < 300 else max_ts_page
                if next_cursor <= cursor_start:
                    break
                cursor_start = next_cursor
            else:
                if max_ts_page <= cursor_start or len(page) < 300:
                    break
                cursor_start = max_ts_page
        return [collected_by_ts[k] for k in sorted(collected_by_ts.keys())]

    def _expected_co_closing_tfs(self, asset: str, close_ts_utc: int, active_tfs: Optional[set[str]] = None) -> list[str]:
        """
        WP-3: Return all active timeframes for `asset` that are scheduled to close at `close_ts_utc`.
        Used to enforce simultaneous MTF synchronization at every shared close boundary during catch-up replay.
        """
        cfg = CONFIG["assets"].get(asset, {})
        supported = set(CONFIG.get("SUPPORTED_TIMEFRAMES", ["1h", "4h"]))
        tfs = [tf for tf in cfg.get("timeframes", []) if tf in supported]
        if active_tfs is not None:
            tfs = [tf for tf in tfs if tf in active_tfs]
        ts_int = int(close_ts_utc)
        co_closing: list[str] = []
        if asset == "OIL":
            ny_tz = _get_nyse_tz()
            dt_ny = datetime.datetime.fromtimestamp(ts_int, tz=ny_tz)
            for tf in tfs:
                valid_times = _nyse_session_close_times_et(dt_ny.date(), tf)
                if dt_ny.second == 0 and (dt_ny.hour, dt_ny.minute) in valid_times:
                    co_closing.append(tf)
            return co_closing
        for tf in tfs:
            tf_sec = TF_SECONDS.get(tf, 3600)
            if asset in _CME_WEEKEND_CLOSED_ASSETS and _is_xau_weekend_closed_close_ts(ts_int, tf_sec=tf_sec):
                continue
            if tf_sec > 0 and (ts_int % tf_sec) == 0:
                co_closing.append(tf)
        return co_closing

    def _active_notifier_url(self) -> str:
        """Current configured Discord webhook URL (empty string if unset/Telegram mode)."""
        if self._notifier is None:
            return ""
        return str(getattr(self._notifier, "_webhook_url", "") or "")

    def _notifier_rate_limit_until(self) -> float:
        """Earliest allowed webhook send timestamp imposed by Discord HTTP 429 on current target URL."""
        if self._notifier is not None and hasattr(self._notifier, "get_rate_limit_until"):
            return float(self._notifier.get_rate_limit_until())
        return 0.0

    def _effective_due_for_key(self, deliv_key: tuple[str, str, str, int]) -> float:
        """Compute effective retry due timestamp combining non-429 base backoff and rate-limit due for active webhook URL."""
        active_url = self._active_notifier_url()
        base_due = self._deferred_base_due.get(deliv_key)
        if base_due is None:
            entry = self._deferred_retries.get(deliv_key)
            base_due = entry[0] if entry is not None else 0.0
        url_due = self._deferred_url_rl_due.get(deliv_key, {}).get(active_url, 0.0) if active_url else 0.0
        return max(float(base_due), float(url_due), self._notifier_rate_limit_until())

    def on_notifier_config_changed(self) -> None:
        """Recompute pending retry schedules for the active webhook destination and wake retry loop."""
        for key in list(self._deferred_retries.keys()):
            _old_due, sig, att = self._deferred_retries[key]
            self._deferred_retries[key] = (self._effective_due_for_key(key), sig, att)
        if self._retry_wakeup_event is not None:
            self._retry_wakeup_event.set()

    def _is_stream_or_key_busy(self, sig: Signal) -> bool:
        """True when the same signal key or (if cooldown enabled for rule signals) the same stream already has an active dispatch."""
        is_x5_alert = sig.signal_type in X5DCA_ALERT_SIGNAL_TYPES
        if is_x5_alert:
            lc_key = (sig.asset, sig.timeframe, sig.signal_type, int(getattr(sig, "ts", 0)))
            if self._notifier is not None and lc_key in getattr(self._notifier, "_inflight_lifecycle_keys", ()):
                return True
            if lc_key in self._inflight_signal_keys or lc_key in self._scheduled_dispatch_keys:
                return True
            return False

        dedup_key = (sig.asset, sig.timeframe, sig.signal_type)
        stream_key = (sig.asset, sig.timeframe)
        cooldown = float(getattr(self._notifier, "_cooldown_seconds", 0.0)) if self._notifier is not None else 0.0
        if self._notifier is not None:
            if dedup_key in getattr(self._notifier, "_inflight_keys", ()):
                return True
            if cooldown > 0.0 and stream_key in getattr(self._notifier, "_inflight_streams", ()):
                return True
        for k in (self._inflight_signal_keys | self._scheduled_dispatch_keys):
            if (k[0], k[1], k[2]) == dedup_key:
                return True
            if (
                cooldown > 0.0
                and k[2] not in X5DCA_ALERT_SIGNAL_TYPES
                and (k[0], k[1]) == stream_key
            ):
                return True
        return False

    def _is_deferred_waiting(self, deliv_key: tuple[str, str, str, int], now_ts: Optional[float] = None) -> bool:
        """Return True when `deliv_key` must still wait for either its retry_after or active webhook-level 429 window."""
        now = time.time() if now_ts is None else float(now_ts)
        if now < self._notifier_rate_limit_until():
            return True
        if deliv_key not in self._deferred_retries and deliv_key not in self._deferred_base_due:
            return False
        return now < self._effective_due_for_key(deliv_key)

    def _next_deferred_retry_due(self) -> Optional[float]:
        """Earliest due timestamp among dispatchable deferred retries, factoring in active webhook limits and stream locks."""
        if self._notifier is None and self._tg is None:
            return None
        dues: list[float] = []
        for key, (_due, sig, _att) in self._deferred_retries.items():
            if (
                key in self._delivered_signal_keys
                or key in self._exhausted_signal_keys
                or key in self._inflight_signal_keys
                or key in self._scheduled_dispatch_keys
                or self._is_stream_or_key_busy(sig)
            ):
                continue
            dues.append(self._effective_due_for_key(key))
        return min(dues) if dues else None

    def _pop_deferred_key(self, deliv_key: tuple[str, str, str, int]) -> None:
        self._deferred_retries.pop(deliv_key, None)
        self._deferred_base_due.pop(deliv_key, None)
        self._deferred_url_rl_due.pop(deliv_key, None)

    def _defer_without_attempt(
        self,
        deliv_key: tuple[str, str, str, int],
        sig: Signal,
        due_ts: float,
        rate_limit_url: Optional[str] = None,
    ) -> None:
        """Park/extend a deferred retry without burning retry attempts (used for shared 429 webhook window or busy stream)."""
        prev = self._deferred_retries.get(deliv_key)
        attempts = prev[2] if prev is not None else 0
        prev_base = self._deferred_base_due.get(deliv_key, 0.0)
        if rate_limit_url:
            base_due = max(prev_base, time.time())
            url_map = self._deferred_url_rl_due.setdefault(deliv_key, {})
            url_map[rate_limit_url] = max(url_map.get(rate_limit_url, 0.0), float(due_ts))
        else:
            base_due = max(prev_base, float(due_ts))
        self._deferred_base_due[deliv_key] = base_due
        eff_due = self._effective_due_for_key(deliv_key)
        self._deferred_retries[deliv_key] = (eff_due, sig, attempts)
        while len(self._deferred_retries) > 200:
            oldest = next(iter(self._deferred_retries))
            self._pop_deferred_key(oldest)
        candle_key = (deliv_key[0], deliv_key[1], deliv_key[3])
        bucket = self._pending_retry_by_candle.setdefault(candle_key, {})
        bucket[deliv_key[2]] = sig
        if len(self._pending_retry_by_candle) > 200:
            oldest_c = next(iter(self._pending_retry_by_candle))
            self._pending_retry_by_candle.pop(oldest_c, None)

    def _defer_failed_signal(
        self,
        deliv_key: tuple[str, str, str, int],
        sig: Signal,
        retry_after_s: float,
        rate_limit_url: Optional[str] = None,
    ) -> None:
        """Store a failed delivery with webhook-scoped 429 wait + URL-independent base due (or mark terminal exhausted after >5 retries)."""
        prev = self._deferred_retries.get(deliv_key)
        attempts = (prev[2] + 1) if prev is not None else 1
        now = time.time()
        prev_base = self._deferred_base_due.get(deliv_key, 0.0)
        wait_val = max(0.0, float(retry_after_s))
        if rate_limit_url:
            base_due = max(prev_base, now)
            url_map = self._deferred_url_rl_due.setdefault(deliv_key, {})
            url_map[rate_limit_url] = max(url_map.get(rate_limit_url, 0.0), now + wait_val)
        else:
            base_due = max(prev_base, now + wait_val)
        self._deferred_base_due[deliv_key] = base_due
        due_ts = self._effective_due_for_key(deliv_key)
        if attempts > 5:
            self._exhausted_signal_keys[deliv_key] = due_ts
            while len(self._exhausted_signal_keys) > 2000:
                oldest_e = next(iter(self._exhausted_signal_keys))
                self._exhausted_signal_keys.pop(oldest_e, None)
            self._pop_deferred_key(deliv_key)
            candle_key = (deliv_key[0], deliv_key[1], deliv_key[3])
            bucket = self._pending_retry_by_candle.get(candle_key)
            if bucket is not None:
                bucket.pop(deliv_key[2], None)
                if not bucket:
                    self._pending_retry_by_candle.pop(candle_key, None)
            return
        self._deferred_retries[deliv_key] = (due_ts, sig, attempts)
        while len(self._deferred_retries) > 200:
            oldest = next(iter(self._deferred_retries))
            self._pop_deferred_key(oldest)
        if self._retry_wakeup_event is not None:
            self._retry_wakeup_event.set()

    def _on_dispatch_task_done(self, task: asyncio.Task) -> None:
        self._active_dispatch_tasks.discard(task)
        if self._retry_wakeup_event is not None:
            self._retry_wakeup_event.set()

    def _active_dispatch_channel(self) -> Optional[str]:
        """Return 'discord', 'telegram', or None matching _dispatch_signal_once channel routing."""
        if self._notifier is not None:
            return "telegram" if isinstance(self._notifier, TelegramDispatcher) else "discord"
        if self._tg is not None:
            return "telegram"
        return None

    def _is_signal_dispatch_allowed(self, signal_type: str, is_rule_signal: Optional[bool] = None) -> bool:
        """Apply Discord whitelist/flags ONLY when active target is Discord; Telegram fallback passes unrestricted."""
        channel = self._active_dispatch_channel()
        if channel is None:
            return False
        if channel == "telegram":
            return True
        if is_rule_signal is None:
            is_rule_signal = str(signal_type) in _RULE_ENGINE_SIGNAL_TYPES
        flag_key = "DISCORD_RULE_SIGNALS_ENABLED" if is_rule_signal else None
        return _is_discord_signal_allowed(signal_type, flag_key=flag_key)

    def _schedule_signal_dispatch(self, sig: Signal, deliv_key: tuple[str, str, str, int]) -> Optional[asyncio.Task]:
        """Single dispatch gate honoring active channel policy, settled/exhausted/in-flight guards, webhook 429, and stream locks."""
        if (
            not self._is_signal_dispatch_allowed(sig.signal_type)
            or deliv_key in self._delivered_signal_keys
            or deliv_key in self._exhausted_signal_keys
            or deliv_key in self._inflight_signal_keys
            or deliv_key in self._scheduled_dispatch_keys
        ):
            return None
        now = time.time()
        rl_until = self._notifier_rate_limit_until()
        if now < rl_until:
            self._defer_without_attempt(deliv_key, sig, rl_until, rate_limit_url=self._active_notifier_url() or None)
            if self._retry_wakeup_event is not None:
                self._retry_wakeup_event.set()
            return None
        if deliv_key in self._deferred_retries or deliv_key in self._deferred_base_due:
            eff_due = self._effective_due_for_key(deliv_key)
            if now < eff_due:
                return None
        if self._is_stream_or_key_busy(sig):
            base_due = self._deferred_base_due.get(deliv_key, 0.0)
            self._defer_without_attempt(deliv_key, sig, max(now, base_due))
            return None
        self._scheduled_dispatch_keys.add(deliv_key)
        try:
            task = asyncio.create_task(self._dispatch_signal_once(sig, deliv_key))
        except Exception:
            self._scheduled_dispatch_keys.discard(deliv_key)
            raise
        self._active_dispatch_tasks.add(task)
        task.add_done_callback(self._on_dispatch_task_done)
        return task

    def _flush_deferred_retries(self) -> list[asyncio.Task]:
        """Re-dispatch deferred failed deliveries whose active webhook rate-limit and base backoff have elapsed."""
        if not self._deferred_retries or (self._notifier is None and self._tg is None):
            return []
        now = time.time()
        rl_until = self._notifier_rate_limit_until()
        if now < rl_until:
            return []
        scheduled: list[asyncio.Task] = []
        for key, (_due, sig, _att) in list(self._deferred_retries.items()):
            if key in self._delivered_signal_keys or key in self._exhausted_signal_keys:
                self._pop_deferred_key(key)
                continue
            if not self._is_signal_dispatch_allowed(sig.signal_type):
                self._pop_deferred_key(key)
                continue
            if now >= self._effective_due_for_key(key) and not self._is_stream_or_key_busy(sig):
                task = self._schedule_signal_dispatch(sig, key)
                if task is not None:
                    scheduled.append(task)
        return scheduled

    async def _notifier_retry_loop(self) -> None:
        """Non-blocking background scheduler waking at earliest due_ts without awaiting slow in-flight HTTP calls."""
        self._retry_wakeup_event = asyncio.Event()
        try:
            while True:
                self._retry_wakeup_event.clear()
                dispatched = self._flush_deferred_retries()
                if dispatched:
                    # Yield one event-loop turn so spawned tasks register in-flight guards without blocking other due items
                    await asyncio.sleep(0)

                next_due = self._next_deferred_retry_due()
                if next_due is None:
                    if not self._retry_wakeup_event.is_set():
                        await self._retry_wakeup_event.wait()
                    continue

                wait_sec = max(0.0, next_due - time.time())
                if wait_sec <= 0.0:
                    if not self._retry_wakeup_event.is_set():
                        await asyncio.sleep(0)
                    continue

                wait_task = asyncio.create_task(self._retry_wakeup_event.wait())
                sleep_task = asyncio.create_task(asyncio.sleep(wait_sec))
                try:
                    _done, pending = await asyncio.wait(
                        {wait_task, sleep_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                except asyncio.CancelledError:
                    for t in (wait_task, sleep_task):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(wait_task, sleep_task, return_exceptions=True)
                    raise
        except asyncio.CancelledError:
            raise
        finally:
            self._retry_wakeup_event = None
            active = list(self._active_dispatch_tasks)
            for t in active:
                if not t.done():
                    t.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)
            self._active_dispatch_tasks.clear()

    def _refresh_published_advice(self, asset: str, tfs: list[str]) -> None:
        """Recompute published advice from the latest as-of snapshots after history was corrected (tracker/alerts untouched)."""
        for tf in tfs:
            buf = self._bufs.get(asset, {}).get(tf)
            ind = self._latest_indicators.get(asset, {}).get(tf)
            if buf is None or buf.latest is None or ind is None:
                continue
            self._compute_advice_for_asset(asset, tf, ind, decision_ts_utc=int(buf.latest.ts))

    def _prune_retry_queue_for_stream(self, asset: str, tf: str, up_to_ts: int) -> None:
        """Drop retry buckets and exhausted markers for candles older than the advanced stream checkpoint."""
        cutoff = int(up_to_ts)
        stale = [
            k for k in self._pending_retry_by_candle
            if k[0] == asset and k[1] == tf and k[2] < cutoff
        ]
        for k in stale:
            self._pending_retry_by_candle.pop(k, None)
        stale_ex = [
            k for k in self._exhausted_signal_keys
            if k[0] == asset and k[1] == tf and k[3] < cutoff
        ]
        for k in stale_ex:
            self._exhausted_signal_keys.pop(k, None)

    async def _dispatch_signal_once(self, sig: Signal, deliv_key: tuple[str, str, str, int]) -> None:
        """
        Dispatch a signal to active notifier:
        - Prevents duplicate concurrent HTTP calls while the first attempt for `deliv_key` is still in-flight.
        - Delivered, exhausted, or final policy-suppressed -> mark settled, do NOT retry.
        - Webhook-level 429 or stream in-flight collision -> defer cleanly without spinning or early POST.
        - True transient delivery failure -> retain in bounded per-candle retry bucket & timed deferred queue.
        """
        if (
            deliv_key in self._inflight_signal_keys
            or deliv_key in self._delivered_signal_keys
            or deliv_key in self._exhausted_signal_keys
        ):
            self._scheduled_dispatch_keys.discard(deliv_key)
            return
        now = time.time()
        rl_until = self._notifier_rate_limit_until()
        if now < rl_until:
            self._defer_without_attempt(deliv_key, sig, rl_until, rate_limit_url=self._active_notifier_url() or None)
            self._scheduled_dispatch_keys.discard(deliv_key)
            if self._retry_wakeup_event is not None:
                self._retry_wakeup_event.set()
            return
        if (deliv_key in self._deferred_retries or deliv_key in self._deferred_base_due) and now < self._effective_due_for_key(deliv_key):
            self._scheduled_dispatch_keys.discard(deliv_key)
            return
        candle_key = (deliv_key[0], deliv_key[1], deliv_key[3])
        sig_type = deliv_key[2]
        if not self._is_signal_dispatch_allowed(sig.signal_type):
            self._scheduled_dispatch_keys.discard(deliv_key)
            return
        outcome: Optional[str] = None
        self._inflight_signal_keys.add(deliv_key)
        try:
            if self._notifier is not None:
                res = await self._notifier.dispatch_signal(sig)
                if hasattr(self._notifier, "get_last_outcome"):
                    outcome = self._notifier.get_last_outcome(sig)
            elif self._tg is not None:
                res = await self._tg.dispatch_signal(sig)
            else:
                return
            if outcome == "inflight":
                # Another in-flight delivery owns the stream/key; park in deferred queue until active task finishes
                self._defer_without_attempt(deliv_key, sig, time.time())
                return
            if res is not False or outcome == "suppressed":
                self._delivered_signal_keys[deliv_key] = True
                if len(self._delivered_signal_keys) > 2000:
                    oldest_k = next(iter(self._delivered_signal_keys))
                    self._delivered_signal_keys.pop(oldest_k, None)
                bucket = self._pending_retry_by_candle.get(candle_key)
                if bucket is not None:
                    bucket.pop(sig_type, None)
                    if not bucket:
                        self._pending_retry_by_candle.pop(candle_key, None)
                self._pop_deferred_key(deliv_key)
            else:
                # True delivery failure -> retain for bounded per-candle replay retry + time-based deferred retry
                bucket = self._pending_retry_by_candle.setdefault(candle_key, {})
                bucket[sig_type] = sig
                if len(self._pending_retry_by_candle) > 200:
                    oldest_c = next(iter(self._pending_retry_by_candle))
                    self._pending_retry_by_candle.pop(oldest_c, None)
                ra = getattr(self._notifier, "last_retry_after_seconds", None) if self._notifier is not None else None
                rl_url = None
                if ra is not None:
                    rl_url = getattr(self._notifier, "last_rate_limit_url", None) or (self._active_notifier_url() or None)
                elif self._notifier is not None and hasattr(self._notifier, "get_rate_limit_remaining"):
                    rem = float(self._notifier.get_rate_limit_remaining())
                    if rem > 0.0:
                        ra = rem
                        rl_url = self._active_notifier_url() or None
                self._defer_failed_signal(deliv_key, sig, float(ra) if ra else 0.0, rate_limit_url=rl_url)
        except Exception as exc:
            bucket = self._pending_retry_by_candle.setdefault(candle_key, {})
            bucket[sig_type] = sig
            if len(self._pending_retry_by_candle) > 200:
                oldest_c = next(iter(self._pending_retry_by_candle))
                self._pending_retry_by_candle.pop(oldest_c, None)
            self._defer_failed_signal(deliv_key, sig, 0.0)
            logger.warning(f"[Notifier] Signal delivery failed for {deliv_key}: {redact(exc)}")
        finally:
            self._inflight_signal_keys.discard(deliv_key)
            self._scheduled_dispatch_keys.discard(deliv_key)
            if outcome != "inflight" and self._retry_wakeup_event is not None:
                self._retry_wakeup_event.set()

    def _consume_tracker_lifecycle_events(self) -> list[dict]:
        """Safely retrieve and clear committed lifecycle events even when tracker is a test stub."""
        tr = getattr(self, "outcome_tracker", None)
        if tr is not None and hasattr(tr, "consume_lifecycle_events"):
            return tr.consume_lifecycle_events()
        return []

    def _record_and_schedule_x5_signal(self, sig: Signal, dispatch_alerts: bool = True) -> None:
        stream_q = self._recent_signals_by_stream.setdefault((sig.asset, sig.timeframe), deque(maxlen=50))
        existing_keys = {(s.get("signal_type"), s.get("ts")) for s in stream_q}
        will_external = bool(
            dispatch_alerts
            and (self._notifier is not None or self._tg is not None)
            and self._is_signal_dispatch_allowed(sig.signal_type, is_rule_signal=False)
        )
        if (sig.signal_type, sig.ts) not in existing_keys:
            if not will_external:
                logger.info(f">> [SIGNAL DETECTED] [{sig.asset} {sig.timeframe}] {sig.signal_type} @ {sig.price:.4f}")
            sig_dict = sig.to_dict()
            self._recent_signals.appendleft(sig_dict)
            stream_q.appendleft(sig_dict)
        if will_external:
            deliv_key = (sig.asset, sig.timeframe, sig.signal_type, int(sig.ts))
            self._schedule_signal_dispatch(sig, deliv_key)

    def _dispatch_tracker_lifecycle_events(
        self,
        events: list[dict],
        dispatch_alerts: bool = True,
    ) -> list[Signal]:
        """Record lifecycle events and schedule non-blocking alerts honoring channel policy (text only, no embeds)."""
        if not dispatch_alerts or not events:
            return []
        is_telegram = self._active_dispatch_channel() == "telegram"
        signals: list[Signal] = []
        for ev in events:
            ev_type = str(ev["event_type"])
            msg_text = (
                DiscordNotifier.format_telegram_lifecycle_event(ev)
                if is_telegram
                else DiscordNotifier.format_lifecycle_event(ev)
            )
            sig = Signal(
                asset=str(ev["asset"]),
                timeframe=str(ev["timeframe"]),
                signal_type=ev_type,
                message=msg_text,
                price=float(ev.get("price", 0.0) or 0.0),
                ts=int(ev["candle_ts"]),
                embed=None,
            )
            signals.append(sig)
            self._record_and_schedule_x5_signal(
                sig,
                dispatch_alerts=self._is_signal_dispatch_allowed(ev_type, is_rule_signal=False),
            )
        return signals

    def _dispatch_live_tracker_events(self) -> list[Signal]:
        """Consume committed tracker lifecycle events and dispatch only those past startup cutoff."""
        dispatched: list[Signal] = []
        for ev in self._consume_tracker_lifecycle_events():
            a_ev = str(ev.get("asset", ""))
            tf_ev = str(ev.get("timeframe", ""))
            ev_ts = int(ev.get("candle_ts", 0) or 0)
            cutoff_ts = self._startup_history_cutoff_ts.get((a_ev, tf_ev), 0)
            if ev_ts > cutoff_ts:
                dispatched.extend(self._dispatch_tracker_lifecycle_events([ev], dispatch_alerts=True))
        return dispatched

    def _schedule_execution_intent(
        self,
        asset: str,
        tf: str,
        advice: TradeAdvice,
        created_tr: Optional[SignalTrack],
        candle_ts: int,
        candle_close: Optional[float] = None,
    ) -> None:
        """Queue or schedule an ExecutionManager intent strictly for live post-cutoff signals."""
        if self.execution_manager is None or not self.execution_manager.is_enabled:
            return
        if int(candle_ts) <= self._startup_history_cutoff_ts.get((asset, tf), 0):
            return
        direction = str(
            (getattr(created_tr, "direction", None) if created_tr is not None else None)
            or getattr(advice, "action", "")
            or ""
        ).strip().upper()
        if direction not in ("BUY", "SELL"):
            return
        entry_type_val = str(
            (getattr(created_tr, "entry_type", None) if created_tr is not None else None)
            or getattr(advice, "entry_type", "")
            or ""
        ).strip().lower()
        if entry_type_val not in ("now", "wait_pullback"):
            logger.warning(f"[Execution] Skipping unsupported entry_type={entry_type_val!r} for [{asset} {tf}]")
            return
        planned_val = getattr(created_tr, "planned_entry", None) if created_tr is not None else None
        if planned_val is None:
            planned_val = getattr(advice, "entry_price", None) or getattr(advice, "entry_zone", None)
        if planned_val is None:
            return
        sig_ts = (
            int(getattr(created_tr, "signal_candle_ts", candle_ts) or candle_ts)
            if created_tr is not None
            else int(candle_ts)
        )
        close_val = candle_close
        if close_val is None:
            buf = self._bufs.get(asset, {}).get(tf)
            if buf is not None:
                for bc in reversed(list(buf._buf)):
                    if int(getattr(bc, "ts", 0) or 0) == sig_ts:
                        close_val = bc.close
                        break
        ref_px_dec: Optional[Decimal] = None
        if close_val is not None:
            try:
                ref_px_dec = Decimal(str(close_val))
            except (InvalidOperation, ValueError, TypeError):
                ref_px_dec = Decimal("NaN")
        req = SignalIntentRequest(
            asset=asset,
            timeframe=tf,
            direction=direction,
            entry_type=entry_type_val,
            signal_candle_ts=sig_ts,
            planned_entry=Decimal(str(planned_val)),
            pending_bar_limit=None,
            reference_price=ref_px_dec,
        )
        if self._execution_batch_queue is not None:
            self._execution_batch_queue.append(req)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.execution_manager.on_signal_intent(req))
        self._active_execution_tasks.add(task)
        task.add_done_callback(self._active_execution_tasks.discard)

    def _has_pending_4h_barrier_for_ts(self, ts_val: int, clock_now: float, stale_sec: float) -> bool:
        """True while any due 4h Yahoo fetch covering `ts_val` is still in flight within stale_sec."""
        if not self._pending_exec_4h_fetches:
            return False
        if clock_now > float(ts_val) + float(stale_sec):
            return False
        for target_set in self._pending_exec_4h_fetches.values():
            if not target_set:
                continue
            if None in target_set or int(ts_val) in target_set:
                return True
        return False

    async def _reconcile_execution_if_exchange(self) -> None:
        """Process pending cancellations and reconcile OKX state when running in TESTNET or armed LIVE mode."""
        if (
            self.execution_manager is None
            or not self.execution_manager.is_enabled
            or not self.execution_manager.is_exchange_mode
        ):
            return
        await self.execution_manager.reconcile_and_process_cancellations()

    async def _execution_reconcile_loop(self) -> None:
        """Periodic reconciliation loop (active only when TESTNET or armed LIVE)."""
        if self.execution_manager is None:
            return
        interval = max(1, int(self.execution_manager.config.reconcile_sec))
        while True:
            await asyncio.sleep(interval)
            try:
                await self.execution_manager.reconcile_and_process_cancellations()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[Execution.{self.execution_manager.config.mode.value}] Periodic reconcile error: {redact(exc)}")

    async def _flush_ready_execution_batches(self) -> None:
        """Flush parked per-timestamp execution batches once matching 4h Yahoo barriers resolve or expire."""
        if not self._deferred_exec_batches_by_ts or self.execution_manager is None or not self.execution_manager.is_enabled:
            return
        clock_now = float(self.execution_manager._clock())
        stale_sec = float(self.execution_manager.config.stale_sec)
        ready_timestamps = [
            b_ts
            for b_ts in sorted(list(self._deferred_exec_batches_by_ts.keys()))
            if not self._has_pending_4h_barrier_for_ts(b_ts, clock_now, stale_sec)
        ]
        if ready_timestamps:
            await self._reconcile_execution_if_exchange()
        for b_ts in ready_timestamps:
            batch = self._deferred_exec_batches_by_ts.pop(b_ts, [])
            if batch:
                await self.execution_manager.process_signal_batch(batch)

    async def _enqueue_and_flush_execution_batch(self, batch: list[SignalIntentRequest]) -> None:
        """Merge SignalIntentRequest items by signal_candle_ts (deduping signal_key) and flush ready timestamps."""
        if not batch or self.execution_manager is None or not self.execution_manager.is_enabled:
            return
        for req in batch:
            b_ts = int(req.signal_candle_ts)
            bucket = self._deferred_exec_batches_by_ts.setdefault(b_ts, [])
            if not any(existing.signal_key == req.signal_key for existing in bucket):
                bucket.append(req)
        await self._flush_ready_execution_batches()

    def _sync_execution_after_closed_candle(
        self,
        asset: str,
        tf: str,
        candle_ts: int,
        advice: Optional[TradeAdvice],
        pre_track: Optional[SignalTrack],
        candle_close: Optional[float] = None,
        candle_ohlc: Optional[tuple[float, float, float, float]] = None,
    ) -> None:
        """
        Evaluate existing SHADOW pending expiry/invalidation (always from intent's own planned_entry,
        never paper's post-fill mutated track) and step SHADOW_APPROVED positions via X5DCASimulator,
        releasing the slot when closed or when a restored/live paper track finishes.
        NOTE: Keeps startup cutoff solely for NEW intent creation in _schedule_execution_intent.
        """
        if self.execution_manager is None or not self.execution_manager.is_enabled:
            return

        eff_close = candle_close
        if eff_close is None and candle_ohlc is not None:
            eff_close = float(candle_ohlc[3])

        validity_status: Optional[str] = None
        if advice is not None:
            val = getattr(advice, "validity", {})
            raw_val = val.get("status") if isinstance(val, dict) else str(val)
            if str(raw_val or "").strip().lower() == AdviceValidityStatus.INVALIDATED.value:
                validity_status = AdviceValidityStatus.INVALIDATED.value

        if validity_status is None and eff_close is not None:
            pending_intent = self.execution_manager.get_pending_intent(asset, tf)
            if pending_intent is not None:
                try:
                    planned_f = float(pending_intent.planned_entry)
                except (ValueError, TypeError):
                    planned_f = 0.0
                if planned_f > 0.0:
                    sim_cfg = (
                        self.outcome_tracker._sim_cfg
                        if (self.outcome_tracker is not None and hasattr(self.outcome_tracker, "_sim_cfg"))
                        else build_x5dca_sim_config(CONFIG)
                    )
                    _, liq_proxy = calc_x5dca_reference_levels(planned_f, pending_intent.direction, sim_cfg)
                    pending_adv = TradeAdvice(
                        action=pending_intent.direction,
                        entry_type=pending_intent.entry_type,
                        entry_price=planned_f,
                        entry_zone=planned_f,
                        stop_loss=None,
                        liquidation_proxy_price=liq_proxy,
                    )
                    ind_snap = self._latest_indicators.get(asset, {}).get(tf) or {}
                    atr_raw = ind_snap.get("atr")
                    ema_raw = ind_snap.get("ema_fast")
                    val_res = check_advice_validity(
                        pending_adv,
                        current_price=float(eff_close),
                        atr=float(atr_raw) if atr_raw is not None else 0.0,
                        cfg=CONFIG,
                        current_ema_fast=float(ema_raw) if ema_raw is not None else None,
                    )
                    validity_status = str(val_res.get("status", "") or "")

        self.execution_manager.on_closed_candle(
            asset,
            tf,
            int(candle_ts),
            validity_status,
            candle_ohlc=candle_ohlc,
        )
        if pre_track is not None and self.outcome_tracker is not None:
            post_track = self.outcome_tracker._active_tracks.get(f"{asset}_{tf}")
            if post_track is None:
                sig_ts = int(getattr(pre_track, "signal_candle_ts", 0) or getattr(pre_track, "created_at_ts", 0))
                sig_dir = str(getattr(pre_track, "direction", "") or "").strip().upper()
                if sig_ts > 0 and sig_dir in ("BUY", "SELL"):
                    sig_key = make_signal_key(asset, tf, sig_ts, sig_dir)
                    close_reason = str(getattr(pre_track, "status", "CLOSED") or "CLOSED")
                    self.execution_manager.on_shadow_track_closed(sig_key, reason=close_reason)

    def _run_backfill_and_sync_execution(
        self,
        asset: str,
        tf: str,
        candles: list[Candle],
        stop_on_unsynced_unfilled_limit: bool = False,
    ) -> bool:
        """Run backfill_active_tracks and synchronize EVERY processed closed candle to ExecutionManager."""
        if not self.outcome_tracker:
            return True
        pre_tr = self.outcome_tracker._active_tracks.get(f"{asset}_{tf}")
        self.outcome_tracker.backfill_active_tracks(
            asset, tf, candles, stop_on_unsynced_unfilled_limit=stop_on_unsynced_unfilled_limit
        )
        if not self.outcome_tracker.last_backfill_ok:
            return False
        post_tr = self.outcome_tracker._active_tracks.get(f"{asset}_{tf}")
        ordered_candles = sorted(candles, key=lambda c: int(c.ts))
        for idx, bar_c in enumerate(ordered_candles):
            bar_ts = int(bar_c.ts)
            is_last_synced = (post_tr is None) and (
                idx == len(ordered_candles) - 1
                or (pre_tr is not None and int(getattr(pre_tr, "closed_at_ts", 0) or 0) == bar_ts)
            )
            self._sync_execution_after_closed_candle(
                asset,
                tf,
                bar_ts,
                None,
                pre_tr if is_last_synced else None,
                candle_ohlc=(float(bar_c.open), float(bar_c.high), float(bar_c.low), float(bar_c.close)),
            )
            if is_last_synced:
                pre_tr = None
        return True

    def _create_track_and_dispatch_advice(
        self,
        asset: str,
        tf: str,
        advice: TradeAdvice,
        candle_ts: int,
        candle_close: Optional[float] = None,
    ) -> bool:
        """Single Source of Truth helper: persist track and dispatch X5-DCA advice alert if live."""
        created_tr = self.outcome_tracker.maybe_create_track(
            asset=asset,
            timeframe=tf,
            advice=advice,
            candle_ts=candle_ts,
        )
        if self.outcome_tracker._stream_create_status.get((asset, tf)) == "error":
            return False
        if int(candle_ts) > self._startup_history_cutoff_ts.get((asset, tf), 0):
            if created_tr is not None:
                self.dispatch_advice_alert(asset, tf, advice, candle_ts, dispatch_alerts=True)
                self._schedule_execution_intent(
                    asset, tf, advice, created_tr, int(candle_ts), candle_close=candle_close
                )
            else:
                reject_reason = getattr(self.outcome_tracker, "_stream_create_reject_reason", {}).get((asset, tf))
                if reject_reason in ("portfolio_gate", "concurrent_same_asset") or (
                    reject_reason == "stream_active"
                    and self.execution_manager is not None
                    and self.execution_manager.is_enabled
                    and not self.execution_manager.has_active_asset_slot(asset)
                ):
                    self._schedule_execution_intent(
                        asset, tf, advice, None, int(candle_ts), candle_close=candle_close
                    )
        return True

    def dispatch_advice_alert(
        self,
        asset: str,
        tf: str,
        advice: TradeAdvice,
        candle_ts: int,
        dispatch_alerts: bool = True,
    ) -> Optional[Signal]:
        """Schedule non-blocking minimal entry advice alert while preserving confidence metadata for Web UI."""
        if not dispatch_alerts or getattr(advice, "action", "WAIT") not in ("BUY", "SELL"):
            return None
        sig_type = f"ADVICE_{advice.action}"
        ref_px = getattr(advice, "entry_price", None) or getattr(advice, "entry_zone", None) or 0.0
        conf_val = getattr(advice, "confidence", None)
        conf_score_val = getattr(advice, "confidence_score", None)
        is_telegram = self._active_dispatch_channel() == "telegram"
        msg_text = (
            DiscordNotifier.format_telegram_advice_alert(asset, tf, advice)
            if is_telegram
            else DiscordNotifier.format_advice_alert(asset, tf, advice)
        )
        sig = Signal(
            asset=asset,
            timeframe=tf,
            signal_type=sig_type,
            message=msg_text,
            price=float(ref_px),
            ts=int(candle_ts),
            embed=None,
            confidence=str(conf_val) if conf_val is not None else None,
            confidence_score=int(conf_score_val) if conf_score_val is not None else None,
        )
        self._record_and_schedule_x5_signal(
            sig,
            dispatch_alerts=self._is_signal_dispatch_allowed(sig_type, is_rule_signal=False),
        )
        return sig

    def _evaluate_rules_for_candle(
        self,
        asset: str,
        tf: str,
        ind: dict,
        candle_ts: int,
        dispatch_alerts: bool = True,
    ) -> list[Signal]:
        """Run RuleEngine.evaluate() in candle order, update per-stream signal history (deduped by type+ts), and enforce channel policy."""
        stream_q = self._recent_signals_by_stream.setdefault((asset, tf), deque(maxlen=50))
        existing_keys = {(s.get("signal_type"), s.get("ts")) for s in stream_q}
        sigs = self._rules.evaluate(ind)
        dispatched_types: set[str] = set()
        ts_int = int(candle_ts)
        for sig in sigs:
            sig.ts = ts_int
            will_external = bool(dispatch_alerts and self._is_signal_dispatch_allowed(sig.signal_type, is_rule_signal=True))
            if (sig.signal_type, sig.ts) not in existing_keys:
                logger.info(f"  >> {sig.signal_type}")
                if dispatch_alerts and not will_external:
                    logger.info(f">> [SIGNAL DETECTED] [{sig.asset} {sig.timeframe}] {sig.signal_type} @ {sig.price:.4f}")
                sig_dict = sig.to_dict()
                self._recent_signals.appendleft(sig_dict)
                stream_q.appendleft(sig_dict)
                existing_keys.add((sig.signal_type, sig.ts))
            if will_external:
                deliv_key = (asset, tf, sig.signal_type, ts_int)
                if self._schedule_signal_dispatch(sig, deliv_key) is not None:
                    dispatched_types.add(sig.signal_type)
        # O(1) lookup: retry any previously failed delivery for this exact (asset, tf, candle_ts)
        if dispatch_alerts and self._active_dispatch_channel() is not None:
            candle_bucket = self._pending_retry_by_candle.get((asset, tf, ts_int))
            if candle_bucket:
                for p_type, p_sig in list(candle_bucket.items()):
                    if p_type in dispatched_types:
                        continue
                    if not self._is_signal_dispatch_allowed(p_type, is_rule_signal=True):
                        continue
                    p_key = (asset, tf, p_type, ts_int)
                    self._schedule_signal_dispatch(p_sig, p_key)
        return sigs

    def _get_portfolio_apply_lock(self) -> asyncio.Lock:
        """Lazy asyncio.Lock serializing portfolio stage/replay commits across live & late Yahoo callbacks."""
        if self._portfolio_apply_lock is None:
            self._portfolio_apply_lock = asyncio.Lock()
        return self._portfolio_apply_lock

    @contextlib.contextmanager
    def _capture_execution_batch(self):
        """Collect SignalIntentRequest items created during a synchronous closed-candle step."""
        batch: list[SignalIntentRequest] = []
        self._execution_batch_queue = batch
        try:
            yield batch
        finally:
            self._execution_batch_queue = None

    def _get_scheduler_wakeup_event(self) -> asyncio.Event:
        """Lazy asyncio.Event waking _portfolio_scheduler_loop on urgent non-Yahoo retries."""
        if self._scheduler_wakeup_event is None:
            self._scheduler_wakeup_event = asyncio.Event()
        return self._scheduler_wakeup_event

    def _on_pending_simultaneous_batch_updated(self, asset: str) -> None:
        """Start dedicated non-blocking retry task for Yahoo batches or wake scheduler for sync batches."""
        cfg = CONFIG.get("assets", {}).get(asset, {})
        if cfg.get("source") == "yahoo":
            self._schedule_pending_yahoo_retry(asset)
        elif self._scheduler_wakeup_event is not None:
            self._scheduler_wakeup_event.set()

    def _schedule_pending_yahoo_retry(self, asset: str) -> None:
        """Ensure at most one background retry loop handles a Yahoo asset's _pending_simultaneous_batches entry."""
        existing = self._yahoo_retry_tasks.get(asset)
        if existing is not None and not existing.done():
            return
        if asset not in self._pending_simultaneous_batches:
            return

        async def _retry_runner() -> None:
            try:
                while True:
                    pending = self._pending_simultaneous_batches.get(asset)
                    if pending is None:
                        break
                    target_close_ts, due_tfs, attempts, first_ts = pending
                    max_att = int(getattr(self, "_pending_batch_max_attempts", 6))
                    ttl_sec = float(getattr(self, "_pending_batch_ttl_seconds", 300.0))
                    is_cme_closed = (
                        asset in _CME_WEEKEND_CLOSED_ASSETS
                        and all(
                            _is_xau_weekend_closed_close_ts(int(target_close_ts), tf_sec=TF_SECONDS.get(dtf, 3600))
                            for dtf in (due_tfs or ["1h"])
                        )
                    )
                    if is_cme_closed or attempts >= max_att or (time.time() - first_ts) >= ttl_sec:
                        self._pending_simultaneous_batches.pop(asset, None)
                        logger.warning(f"[{asset}] Expired pending batch target_close_ts={target_close_ts}; resuming normal schedule.")
                        break
                    wait = float(getattr(self, "_pending_batch_retry_seconds", 5.0))
                    if wait > 0:
                        await asyncio.sleep(wait)
                    if asset in self._inflight_yahoo_assets:
                        await asyncio.sleep(max(0.05, wait))
                        continue
                    cur_pending = self._pending_simultaneous_batches.get(asset)
                    if cur_pending is None:
                        break
                    p_ts, p_tfs, _, _ = cur_pending
                    await self._process_portfolio_close(
                        {asset: list(p_tfs)},
                        target_close_ts=int(p_ts),
                        retry_delay_seconds=3.0 if wait >= 1.0 else 0.0,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"[YahooRetry:{asset}] deferred batch error: {redact(exc)}")

        task = asyncio.create_task(_retry_runner())
        self._yahoo_retry_tasks[asset] = task
        self._background_yahoo_tasks.add(task)
        def _cleanup(t: asyncio.Task) -> None:
            self._background_yahoo_tasks.discard(t)
            if self._yahoo_retry_tasks.get(asset) is t:
                self._yahoo_retry_tasks.pop(asset, None)
        task.add_done_callback(_cleanup)

    def _has_inflight_yahoo_open_position_at(self, ts_step: int, exclude_asset: Optional[str] = None) -> bool:
        """True if an in-flight Yahoo asset holds an active open track not yet evaluated at `ts_step`."""
        if not self.outcome_tracker or not self._inflight_yahoo_assets:
            return False
        live_open_statuses = (
            TrackStatus.OPEN.value,
            TrackStatus.PARTIAL_TP1.value,
            TrackStatus.PARTIAL_TP2.value,
        )
        for y_asset in self._inflight_yahoo_assets:
            if exclude_asset is not None and y_asset == exclude_asset:
                continue
            for tf in CONFIG.get("assets", {}).get(y_asset, {}).get("timeframes", ("1h", "4h")):
                tr = self.outcome_tracker._active_tracks.get(f"{y_asset}_{tf}")
                if tr is not None and tr.status in live_open_statuses:
                    last_ev = tr.last_evaluated_candle_ts if tr.last_evaluated_candle_ts is not None else tr.created_at_ts
                    if int(last_ev) < int(ts_step):
                        return True
        return False

    def _is_blocked_by_higher_tf_pending_insert(
        self,
        asset: str,
        tf: str,
        direction: str,
        candle_ts: int,
    ) -> bool:
        """True if a higher-priority timeframe (e.g. 4h before 1h) of same asset+direction is parked in _pending_advice_inserts."""
        if not direction or direction not in ("BUY", "SELL"):
            return False
        cur_rank = _tracker_tf_rank(tf)
        ts_val = int(candle_ts)
        for (p_asset, p_tf), (p_ts, p_adv) in self._pending_advice_inserts.items():
            if p_asset != asset:
                continue
            if _tracker_tf_rank(p_tf) >= cur_rank:
                continue
            if getattr(p_adv, "action", None) == direction and int(p_ts) <= ts_val:
                return True
        return False

    def _flush_pending_advice_inserts_for_asset(
        self,
        asset: str,
        enabled_tfs: set[str],
        halt_set: set[str],
        db_halt_set: set[str],
        dispatch_live: bool = True,
    ) -> None:
        """Retry parked _pending_advice_inserts in _tracker_tf_rank order (4h before 1h), holding lower-TF peers while 4h is halted."""
        if not self.outcome_tracker:
            return
        pending_tfs = sorted(
            [p_tf for (p_a, p_tf) in list(self._pending_advice_inserts.keys()) if p_a == asset and p_tf in enabled_tfs],
            key=_tracker_tf_rank,
        )
        for p_tf in pending_tfs:
            pending_adv = self._pending_advice_inserts.get((asset, p_tf))
            if pending_adv is None:
                continue
            p_ts, p_adv = pending_adv
            if self._is_blocked_by_higher_tf_pending_insert(asset, p_tf, getattr(p_adv, "action", ""), p_ts):
                halt_set.add(p_tf)
                db_halt_set.add(p_tf)
                continue
            if dispatch_live:
                ok = self._create_track_and_dispatch_advice(asset, p_tf, p_adv, candle_ts=p_ts)
            else:
                self.outcome_tracker.maybe_create_track(asset, p_tf, p_adv, candle_ts=p_ts)
                ok = (self.outcome_tracker._stream_create_status.get((asset, p_tf)) != "error")
            if not ok:
                halt_set.add(p_tf)
                db_halt_set.add(p_tf)
                continue
            self._pending_advice_inserts.pop((asset, p_tf), None)

    def _execute_pass3b_entry(
        self,
        a: str,
        tf: str,
        next_c: Candle,
        adv_next: Optional[TradeAdvice],
        ts_step: int,
        halt_set: Optional[set[str]] = None,
        db_halt_set: Optional[set[str]] = None,
        entry_marks_override: Optional[dict[str, float]] = None,
    ) -> bool:
        """Run Pass 3b pending-entry fill + new track creation for (a, tf) at `ts_step`. Returns False on SQLite error."""
        live_open_statuses = (
            TrackStatus.OPEN.value,
            TrackStatus.PARTIAL_TP1.value,
            TrackStatus.PARTIAL_TP2.value,
        )
        if not self.outcome_tracker or tf not in CONFIG.get("TRACKER_ENABLED_TIMEFRAMES", ["1h", "4h"]):
            return True
        cur_tr = self.outcome_tracker._active_tracks.get(f"{a}_{tf}")
        if cur_tr is None or cur_tr.status not in live_open_statuses:
            if entry_marks_override is not None:
                self.outcome_tracker.process_closed_candle(
                    asset=a,
                    timeframe=tf,
                    candle=next_c,
                    latest_advice=adv_next,
                    entry_marks_override=entry_marks_override,
                )
            else:
                self.outcome_tracker.process_closed_candle(
                    asset=a,
                    timeframe=tf,
                    candle=next_c,
                    latest_advice=adv_next,
                )
            if self.outcome_tracker._stream_write_failed.get((a, tf), False):
                self._consume_tracker_lifecycle_events()
                if halt_set is not None:
                    halt_set.add(tf)
                if db_halt_set is not None:
                    db_halt_set.add(tf)
                return False
            self._sync_execution_after_closed_candle(
                a, tf, ts_step, adv_next, cur_tr,
                candle_ohlc=(float(next_c.open), float(next_c.high), float(next_c.low), float(next_c.close)),
            )
            lc_events = self._consume_tracker_lifecycle_events()
            should_dispatch_lc = (ts_step > self._startup_history_cutoff_ts.get((a, tf), 0))
            self._dispatch_tracker_lifecycle_events(lc_events, dispatch_alerts=should_dispatch_lc)
        if adv_next:
            if self._is_blocked_by_higher_tf_pending_insert(a, tf, getattr(adv_next, "action", ""), ts_step):
                self._pending_advice_inserts[(a, tf)] = (ts_step, adv_next)
                if halt_set is not None:
                    halt_set.add(tf)
                if db_halt_set is not None:
                    db_halt_set.add(tf)
                return False
            if not self._create_track_and_dispatch_advice(
                a, tf, adv_next, candle_ts=ts_step, candle_close=float(next_c.close)
            ):
                self._pending_advice_inserts[(a, tf)] = (ts_step, adv_next)
                if halt_set is not None:
                    halt_set.add(tf)
                if db_halt_set is not None:
                    db_halt_set.add(tf)
                return False
        return True

    def _flush_one_deferred_capital_ts(self, d_ts: int) -> bool:
        """Flush a single deferred capital-allocation timestamp in canonical asset/tf order."""
        cfg_assets = CONFIG.get("assets", {})
        cfg_order = {a: idx for idx, a in enumerate(cfg_assets.keys())}
        enabled_tfs = set(CONFIG.get("TRACKER_ENABLED_TIMEFRAMES", ["1h", "4h"]))

        pending_due = sorted(
            [
                (p_a, p_tf, p_ts, p_adv)
                for (p_a, p_tf), (p_ts, p_adv) in list(self._pending_advice_inserts.items())
                if p_tf in enabled_tfs and int(p_ts) <= int(d_ts)
            ],
            key=lambda item: (int(item[2]), cfg_order.get(item[0], len(cfg_order)), item[0], _tracker_tf_rank(item[1])),
        )
        for p_a, p_tf, p_ts, p_adv in pending_due:
            cur_pending = self._pending_advice_inserts.get((p_a, p_tf))
            if cur_pending is None or int(cur_pending[0]) != int(p_ts):
                continue
            if self._is_blocked_by_higher_tf_pending_insert(p_a, p_tf, getattr(p_adv, "action", ""), p_ts):
                return False
            if not self._create_track_and_dispatch_advice(p_a, p_tf, p_adv, candle_ts=p_ts):
                return False
            self._pending_advice_inserts.pop((p_a, p_tf), None)

        entries = self._deferred_capital_entries_by_ts.pop(d_ts, [])
        ordered_entries = sorted(
            entries,
            key=lambda item: (cfg_order.get(item[0], len(cfg_order)), item[0], _tracker_tf_rank(item[1])),
        )
        for idx, (a, tf, next_c, adv_next) in enumerate(ordered_entries):
            if not self._execute_pass3b_entry(a, tf, next_c, adv_next, ts_step=d_ts):
                pending_entry = self._pending_advice_inserts.get((a, tf))
                parked_in_pending = pending_entry is not None and int(pending_entry[0]) == int(d_ts)
                remaining = ordered_entries[idx + 1:] if parked_in_pending else ordered_entries[idx:]
                if remaining:
                    self._deferred_capital_entries_by_ts[d_ts] = remaining
                return False
        return True

    def _flush_deferred_capital_entries(self, max_ts: Optional[int] = None) -> None:
        """Flush parked Pass 3b capital-allocation entries in chronological + portfolio order once inflight Yahoo exits clear."""
        if not self._deferred_capital_entries_by_ts or not self.outcome_tracker:
            return
        for d_ts in sorted(list(self._deferred_capital_entries_by_ts.keys())):
            if max_ts is not None and d_ts > int(max_ts):
                break
            if self._has_inflight_yahoo_open_position_at(d_ts):
                break
            if not self._flush_one_deferred_capital_ts(d_ts):
                return

    async def _flush_deferred_capital_entries_async(self, max_ts: Optional[int] = None) -> None:
        """Async version flushing one deferred timestamp at a time and awaiting its execution batch before advancing."""
        if not self._deferred_capital_entries_by_ts or not self.outcome_tracker:
            return
        for d_ts in sorted(list(self._deferred_capital_entries_by_ts.keys())):
            if max_ts is not None and d_ts > int(max_ts):
                break
            if self._has_inflight_yahoo_open_position_at(d_ts):
                break
            with self._capture_execution_batch() as d_batch:
                ok = self._flush_one_deferred_capital_ts(d_ts)
            if d_batch:
                await self._enqueue_and_flush_execution_batch(d_batch)
            if not ok:
                return

    async def _finalize_late_yahoo_fetch(
        self,
        asset: str,
        due_tfs: list[str],
        fetch_task: asyncio.Task,
        target_close_ts: Optional[int],
    ) -> None:
        """Finish a deferred slow Yahoo fetch in background and apply cleanly under _get_portfolio_apply_lock."""
        try:
            _, fetched_map = await fetch_task
        except asyncio.CancelledError:
            self._inflight_yahoo_assets.discard(asset)
            self._pending_exec_4h_fetches.pop(asset, None)
            return
        except Exception as exc:
            logger.warning(f"[{asset}] Late Yahoo fetch failed: {redact(exc)}")
            self._inflight_yahoo_assets.discard(asset)
            self._pending_exec_4h_fetches.pop(asset, None)
            async with self._get_portfolio_apply_lock():
                await self._flush_deferred_capital_entries_async()
            await self._flush_ready_execution_batches()
            return
        self._inflight_yahoo_assets.discard(asset)
        try:
            await self._process_portfolio_close(
                {asset: due_tfs},
                target_close_ts=target_close_ts,
                retry_delay_seconds=0.0,
                max_retries=0,
                _prefetched={asset: fetched_map},
            )
        finally:
            self._pending_exec_4h_fetches.pop(asset, None)
            await self._flush_ready_execution_batches()
            await self._reconcile_execution_if_exchange()

    async def _process_portfolio_close(
        self,
        asset_due_map: dict[str, list[str]],
        target_close_ts: Optional[int] = None,
        retry_delay_seconds: float = 0.0,
        max_retries: int = 2,
        _prefetched: Optional[dict[str, dict[str, list[Candle]]]] = None,
    ) -> dict[str, dict[str, Optional[TradeAdvice]]]:
        """
        Synchronized multi-asset live scheduler path sharing deterministic portfolio ordering
        (open exits BEFORE pending entries at each timestamp in canonical asset/tf order).
        Non-Yahoo healthy assets never block waiting on slow/hanging Yahoo fetches.
        """
        if not asset_due_map:
            return {}
        cfg_assets = CONFIG.get("assets", {})
        cfg_order = {a: idx for idx, a in enumerate(cfg_assets.keys())}
        ordered_assets = sorted(
            [a for a in asset_due_map if cfg_assets.get(a, {}).get("enabled", True)],
            key=lambda a: (cfg_order.get(a, len(cfg_order)), a),
        )
        if not ordered_assets:
            return {}

        now_utc = int(time.time())
        enabled_tfs = CONFIG.get("TRACKER_ENABLED_TIMEFRAMES", ["1h", "4h"])
        self._flush_deferred_retries()

        # Phase 1: Fetch concurrently, isolating slow Yahoo sources from ready Binance/TwelveData sources
        async def _fetch_asset_due(asset: str) -> tuple[str, dict[str, list[Candle]]]:
            cfg = cfg_assets[asset]
            due_tfs = list(asset_due_map.get(asset, []))
            obs_ts = self._effective_observed_ts(cfg, now_ts=now_utc)
            is_simul_batch = (target_close_ts is not None and len(due_tfs) > 1)

            async def _fetch_one(tf: str) -> tuple[str, list[Candle]]:
                self._process_timeframe(asset, tf)
                buf_cur = self._bufs.get(asset, {}).get(tf)
                req_min_limit = 300 if (buf_cur is None or len(buf_cur) < 60) else 5
                candles = await self._fetch_from_checkpoint(asset, cfg, tf, obs_ts=obs_ts, min_limit=req_min_limit)
                if target_close_ts is not None and int(target_close_ts) <= obs_ts:
                    for _ in range(max(0, int(max_retries))):
                        ready = (
                            any(int(c.ts) == int(target_close_ts) for c in candles)
                            if is_simul_batch
                            else any(int(c.ts) >= int(target_close_ts) for c in candles)
                        )
                        if ready:
                            break
                        if retry_delay_seconds > 0:
                            await asyncio.sleep(retry_delay_seconds)
                        candles = await self._fetch_from_checkpoint(asset, cfg, tf, obs_ts=obs_ts, min_limit=req_min_limit)
                return tf, candles

            pairs = await asyncio.gather(*[_fetch_one(tf) for tf in due_tfs])
            return asset, dict(pairs)

        all_fetched: dict[str, dict[str, list[Candle]]] = {}
        if _prefetched is not None:
            for a in ordered_assets:
                if a in _prefetched:
                    all_fetched[a] = _prefetched[a]
        else:
            sync_assets = [a for a in ordered_assets if cfg_assets[a].get("source") != "yahoo"]
            yahoo_assets = [a for a in ordered_assets if cfg_assets[a].get("source") == "yahoo"]
            sync_tasks = {a: asyncio.create_task(_fetch_asset_due(a)) for a in sync_assets}
            yahoo_tasks: dict[str, asyncio.Task] = {}
            for a in yahoo_assets:
                if a in self._inflight_yahoo_assets:
                    if "4h" in asset_due_map.get(a, []):
                        ts_bkey = int(target_close_ts) if target_close_ts is not None else None
                        self._pending_exec_4h_fetches.setdefault(a, set()).add(ts_bkey)
                    continue
                self._inflight_yahoo_assets.add(a)
                try:
                    yahoo_tasks[a] = asyncio.create_task(_fetch_asset_due(a))
                except Exception:
                    self._inflight_yahoo_assets.discard(a)
                    raise

            if sync_tasks:
                try:
                    sync_results = await asyncio.gather(*sync_tasks.values())
                except BaseException:
                    if yahoo_tasks:
                        for yt in yahoo_tasks.values():
                            if not yt.done():
                                yt.cancel()
                        await asyncio.gather(*yahoo_tasks.values(), return_exceptions=True)
                        for a in yahoo_tasks:
                            self._inflight_yahoo_assets.discard(a)
                    raise
                for a, fetched_map in sync_results:
                    all_fetched[a] = fetched_map

            if yahoo_tasks:
                if not sync_assets:
                    try:
                        done_list = await asyncio.gather(*yahoo_tasks.values(), return_exceptions=True)
                        for a, res_item in zip(yahoo_tasks.keys(), done_list):
                            if isinstance(res_item, Exception):
                                logger.warning(f"[{a}] Yahoo fetch failed: {redact(res_item)}")
                                all_fetched[a] = {}
                            else:
                                all_fetched[a] = res_item[1]
                    finally:
                        for a in yahoo_tasks:
                            self._inflight_yahoo_assets.discard(a)
                else:
                    grace_s = max(0.0, float(getattr(self, "_portfolio_yahoo_grace_seconds", CONFIG.get("yahoo_portfolio_grace_seconds", 0.05))))
                    await asyncio.wait(yahoo_tasks.values(), timeout=grace_s)
                    for a, yt in yahoo_tasks.items():
                        if yt.done():
                            self._inflight_yahoo_assets.discard(a)
                            if not yt.cancelled() and yt.exception() is None:
                                all_fetched[a] = yt.result()[1]
                            elif yt.exception() is not None:
                                logger.warning(f"[{a}] Yahoo fetch failed: {redact(yt.exception())}")
                                all_fetched[a] = {}
                        else:
                            if "4h" in asset_due_map.get(a, []):
                                ts_bkey = int(target_close_ts) if target_close_ts is not None else None
                                self._pending_exec_4h_fetches.setdefault(a, set()).add(ts_bkey)
                            late_task = asyncio.create_task(
                                self._finalize_late_yahoo_fetch(a, list(asset_due_map[a]), yt, target_close_ts)
                            )
                            self._background_yahoo_tasks.add(late_task)
                            late_task.add_done_callback(self._background_yahoo_tasks.discard)

        ordered_assets = [a for a in ordered_assets if a in all_fetched]
        if not ordered_assets:
            return {}

        pre_exec_batch: list[SignalIntentRequest] = []
        async with self._get_portfolio_apply_lock():
            asset_rank_map = {a: idx for idx, a in enumerate(ordered_assets)}
            results_by_asset: dict[str, dict[str, Optional[TradeAdvice]]] = {a: {} for a in ordered_assets}
            target_results_by_asset: dict[str, dict[str, Optional[TradeAdvice]]] = {a: {} for a in ordered_assets}
            is_simul_batch_by_asset: dict[str, bool] = {}
            target_deferred_by_asset: dict[str, bool] = {a: False for a in ordered_assets}
            active_tfs_by_asset: dict[str, set[str]] = {}
            halted_tfs_by_asset: dict[str, set[str]] = {a: set() for a in ordered_assets}
            db_halted_tfs_by_asset: dict[str, set[str]] = {a: set() for a in ordered_assets}
            refresh_tfs_by_asset: dict[str, set[str]] = {a: set() for a in ordered_assets}
            raw_to_push_by_asset_tf: dict[tuple[str, str], list[Candle]] = {}
            portfolio_bars_by_ts: dict[int, list[tuple[str, str, Candle]]] = {}

            for asset in ordered_assets:
                cfg = cfg_assets[asset]
                due_tfs = list(asset_due_map.get(asset, []))
                is_simul_batch = (target_close_ts is not None and len(due_tfs) > 1)
                is_simul_batch_by_asset[asset] = is_simul_batch
                active_tfs_by_asset[asset] = set(self._bufs.get(asset, {}).keys()) | set(due_tfs)

            staged_by_asset: dict[str, dict[str, tuple[CircularBuffer, int, list[Candle], list[Candle]]]] = {}
            for asset in ordered_assets:
                cfg = cfg_assets[asset]
                obs_ts = self._effective_observed_ts(cfg, now_ts=now_utc)
                due_tfs = list(asset_due_map.get(asset, []))
                is_simul_batch = is_simul_batch_by_asset[asset]
                active_asset_tfs = active_tfs_by_asset[asset]
                staged: dict[str, tuple[CircularBuffer, int, list[Candle], list[Candle]]] = {}
                fetched_map = all_fetched.get(asset, {})

                for tf in due_tfs:
                    candles = fetched_map.get(tf, [])
                    buf = self._bufs.setdefault(asset, {}).get(tf)
                    if buf is None:
                        buf = CircularBuffer(CONFIG["buffer_size"], asset, tf)
                        self._bufs[asset][tf] = buf
                    last_proc = self._effective_stream_checkpoint(asset, tf, buf)
                    merged_by_ts: dict[int, Candle] = {}
                    if len(buf) > 0:
                        for bc in buf._buf:
                            merged_by_ts[int(bc.ts)] = bc
                    for sc in (candles or []):
                        if int(sc.ts) <= int(obs_ts):
                            merged_by_ts[int(sc.ts)] = sc
                    combined_candles = [merged_by_ts[k] for k in sorted(merged_by_ts)]
                    if not combined_candles:
                        logger.warning(f"No candles: {asset} {tf}")
                        staged[tf] = (buf, last_proc, [], [])
                        raw_to_push_by_asset_tf[(asset, tf)] = []
                        continue
                    to_push, new_closed = self._filter_contiguous_candles(
                        asset, tf, combined_candles, last_proc=last_proc, obs_ts=obs_ts
                    )
                    staged[tf] = (buf, last_proc, to_push, new_closed)
                    raw_to_push_by_asset_tf[(asset, tf)] = list(to_push)

                if not is_simul_batch:
                    for tf in due_tfs:
                        buf, last_proc, to_push, new_closed = staged[tf]
                        if not new_closed:
                            continue
                        blocked_ts: Optional[int] = None
                        blocked_req_tfs: list[str] = []
                        for c in new_closed:
                            c_ts = int(c.ts)
                            req_tfs = self._expected_co_closing_tfs(asset, c_ts, active_tfs=active_asset_tfs)
                            if len(req_tfs) > 1:
                                missing_other = []
                                for rtf in req_tfs:
                                    if rtf == tf:
                                        continue
                                    buf_rtf = self._bufs.get(asset, {}).get(rtf, CircularBuffer(1, asset, rtf))._buf
                                    if any(int(bc.ts) == c_ts for bc in buf_rtf):
                                        continue
                                    staged_rtf = staged.get(rtf, (None, 0, [], []))[2]
                                    peer_max_ts = max(
                                        max((int(bc.ts) for bc in buf_rtf), default=0),
                                        max((int(sc.ts) for sc in staged_rtf), default=0),
                                    )
                                    if self._yahoo_1h_passed_4h_boundary(asset, tf, rtf, c_ts, peer_max_ts):
                                        continue
                                    missing_other.append(rtf)
                                if missing_other:
                                    blocked_ts = c_ts
                                    blocked_req_tfs = req_tfs
                                    break
                        if blocked_ts is not None:
                            logger.warning(
                                f"[{asset} {tf}] Halting single-TF catch-up before shared close ts={blocked_ts} "
                                f"until co-closing timeframes {blocked_req_tfs} are synchronized."
                            )
                            if asset not in self._pending_simultaneous_batches:
                                self._pending_simultaneous_batches[asset] = (blocked_ts, list(blocked_req_tfs), 1, time.time())
                                self._on_pending_simultaneous_batch_updated(asset)
                            to_push = [c for c in to_push if int(c.ts) < blocked_ts]
                            new_closed = [c for c in new_closed if int(c.ts) < blocked_ts]
                            staged[tf] = (buf, last_proc, to_push, new_closed)

                target_deferred = False
                if is_simul_batch:
                    missing_tfs: list[str] = []
                    for tf in due_tfs:
                        buf, _, to_push, _ = staged[tf]
                        in_push = any(int(c.ts) == int(target_close_ts) for c in to_push)
                        in_buf = any(int(c.ts) == int(target_close_ts) for c in buf._buf)
                        if not (in_push or in_buf):
                            missing_tfs.append(tf)
                    if missing_tfs:
                        target_deferred = True
                        prev_pending = self._pending_simultaneous_batches.get(asset)
                        if prev_pending is not None and prev_pending[0] == int(target_close_ts):
                            attempts = prev_pending[2] + 1
                            first_ts = prev_pending[3]
                        else:
                            attempts = 1
                            first_ts = time.time()
                        max_att = int(getattr(self, "_pending_batch_max_attempts", 6))
                        ttl_sec = float(getattr(self, "_pending_batch_ttl_seconds", 300.0))
                        is_cme_closed = (
                            asset in _CME_WEEKEND_CLOSED_ASSETS
                            and all(
                                _is_xau_weekend_closed_close_ts(int(target_close_ts), tf_sec=TF_SECONDS.get(dtf, 3600))
                                for dtf in (due_tfs or ["1h"])
                            )
                        )
                        if is_cme_closed or attempts >= max_att or (time.time() - first_ts) >= ttl_sec:
                            self._pending_simultaneous_batches.pop(asset, None)
                            logger.warning(
                                f"[{asset}] Evicting stale/non-trading simultaneous batch target_close_ts={target_close_ts} "
                                f"(attempts={attempts}, missing={missing_tfs})."
                            )
                        else:
                            self._pending_simultaneous_batches[asset] = (int(target_close_ts), list(due_tfs), attempts, first_ts)
                            self._on_pending_simultaneous_batch_updated(asset)
                            logger.warning(
                                f"[{asset}] Deferring simultaneous close batch target_close_ts={target_close_ts} "
                                f"(attempt {attempts}/{max_att}, missing contiguous={missing_tfs}); processing earlier ready bars first."
                            )
                    else:
                        self._pending_simultaneous_batches.pop(asset, None)
                target_deferred_by_asset[asset] = target_deferred

                if self.outcome_tracker:
                    with self._capture_execution_batch() as asset_pre_batch:
                        self._flush_pending_advice_inserts_for_asset(
                            asset,
                            enabled_tfs,
                            halted_tfs_by_asset[asset],
                            db_halted_tfs_by_asset[asset],
                            dispatch_live=True,
                        )
                    pre_exec_batch.extend(asset_pre_batch)

                for tf in sorted(due_tfs, key=_tracker_tf_rank):
                    buf, last_proc, to_push, new_closed = staged[tf]
                    if last_proc == 0 and len(buf) == 0 and new_closed:
                        boot_cutoff = int(target_close_ts) if target_close_ts is not None else int(new_closed[-1].ts)
                        peer_starts = [int(staged[ptf][3][0].ts) for ptf in due_tfs if ptf != tf and staged[ptf][3]]
                        if peer_starts:
                            boot_cutoff = min(boot_cutoff, min(peer_starts))
                        bootstrap_bars = [c for c in new_closed if int(c.ts) < boot_cutoff]
                        live_new_closed = [c for c in new_closed if int(c.ts) >= boot_cutoff]
                        for c in bootstrap_bars:
                            self._push_if_not_older(buf, c)
                        if bootstrap_bars and len(buf) > 0:
                            ind_boot = _compute_indicators_with_zone(buf)
                            self._latest_indicators.setdefault(asset, {})[tf] = ind_boot
                            self._seed_rules_from_buffer(asset, tf, buf)
                        new_closed = live_new_closed
                        older_bars = [c for c in to_push if int(c.ts) < boot_cutoff]
                    else:
                        older_bars = [c for c in to_push if int(c.ts) <= last_proc] if new_closed else list(to_push)
                        if older_bars:
                            if self._merge_historical_into_buffer(buf, older_bars) and len(buf) > 0:
                                ind_merged = _compute_indicators_with_zone(buf)
                                self._latest_indicators.setdefault(asset, {})[tf] = ind_merged
                                self._seed_rules_from_buffer(asset, tf, buf)
                                refresh_tfs_by_asset[asset].add(tf)
                            else:
                                for c in older_bars:
                                    self._push_if_not_older(buf, c)

                    if tf in db_halted_tfs_by_asset[asset]:
                        continue

                    if not new_closed:
                        if self.outcome_tracker and to_push and f"{asset}_{tf}" in self.outcome_tracker._active_tracks:
                            bf_ok = self._run_backfill_and_sync_execution(asset, tf, to_push)
                            self._dispatch_live_tracker_events()
                            if not bf_ok:
                                halted_tfs_by_asset[asset].add(tf)
                                db_halted_tfs_by_asset[asset].add(tf)
                        continue

                    if self.outcome_tracker and tf in enabled_tfs and older_bars and f"{asset}_{tf}" in self.outcome_tracker._active_tracks:
                        bf_ok = self._run_backfill_and_sync_execution(asset, tf, older_bars)
                        self._dispatch_live_tracker_events()
                        if not bf_ok:
                            halted_tfs_by_asset[asset].add(tf)
                            db_halted_tfs_by_asset[asset].add(tf)
                            continue

                    for c in new_closed:
                        if target_deferred and target_close_ts is not None and int(c.ts) >= int(target_close_ts):
                            continue
                        portfolio_bars_by_ts.setdefault(int(c.ts), []).append((asset, tf, c))
                staged_by_asset[asset] = staged

            if pre_exec_batch:
                await self._enqueue_and_flush_execution_batch(pre_exec_batch)

            # Phase 2: Unified chronological portfolio replay across ALL due assets & timeframes
            live_open_statuses = (
                TrackStatus.OPEN.value,
                TrackStatus.PARTIAL_TP1.value,
                TrackStatus.PARTIAL_TP2.value,
            )
            sorted_portfolio_ts = sorted(portfolio_bars_by_ts.keys())
            for ts_step in sorted_portfolio_ts:
                await self._flush_deferred_capital_entries_async(max_ts=ts_step - 1)
                step_items_all = [
                    (a, tf, c)
                    for a, tf, c in portfolio_bars_by_ts[ts_step]
                    if tf not in halted_tfs_by_asset[a]
                ]
                if not step_items_all:
                    continue

                # Check WP-3 co-closing completeness independently per asset before evaluating ts_step
                ready_items: list[tuple[str, str, Candle]] = []
                items_by_asset: dict[str, list[tuple[str, Candle]]] = {}
                for a, tf, c in step_items_all:
                    items_by_asset.setdefault(a, []).append((tf, c))
                for a, a_items in items_by_asset.items():
                    req_tfs = self._expected_co_closing_tfs(a, ts_step, active_tfs=active_tfs_by_asset[a])
                    if len(req_tfs) > 1:
                        step_tf_set = {tf for tf, _ in a_items}
                        missing_co = []
                        for rtf in req_tfs:
                            if rtf in step_tf_set:
                                continue
                            buf_rtf = self._bufs.get(a, {}).get(rtf, CircularBuffer(1, a, rtf))._buf
                            if any(int(bc.ts) == ts_step for bc in buf_rtf):
                                continue
                            raw_rtf = raw_to_push_by_asset_tf.get((a, rtf), [])
                            peer_max_ts = max(
                                max((int(bc.ts) for bc in buf_rtf), default=0),
                                max((int(sc.ts) for sc in raw_rtf), default=0),
                            )
                            if "4h" in step_tf_set and self._yahoo_1h_passed_4h_boundary(a, "4h", rtf, ts_step, peer_max_ts):
                                continue
                            missing_co.append(rtf)
                        if missing_co:
                            logger.warning(
                                f"[{a}] Halting catch-up replay before shared close ts={ts_step}; "
                                f"waiting for missing co-closing timeframes {missing_co}."
                            )
                            if a not in self._pending_simultaneous_batches:
                                self._pending_simultaneous_batches[a] = (ts_step, list(req_tfs), 1, time.time())
                                self._on_pending_simultaneous_batch_updated(a)
                            for rtf in req_tfs:
                                halted_tfs_by_asset[a].add(rtf)
                            continue
                    for tf, c in a_items:
                        ready_items.append((a, tf, c))
                if not ready_items:
                    continue

                step_items_sorted = sorted(
                    ready_items,
                    key=lambda item: (asset_rank_map.get(item[0], 0), _tracker_tf_rank(item[1])),
                )

                step_inds: dict[tuple[str, str], Optional[dict]] = {}
                for a, tf, next_c in step_items_sorted:
                    buf = self._bufs[a][tf]
                    self._push_if_not_older(buf, next_c)
                    ind_next = _compute_indicators_as_of(buf, ts_step)
                    step_inds[(a, tf)] = ind_next
                    if ind_next is not None:
                        self._latest_indicators.setdefault(a, {})[tf] = ind_next
                        rsi = f"{ind_next['rsi']:.1f}" if ind_next.get("rsi") is not None else "N/A"
                        atr = f"{ind_next['atr']:.4f}" if ind_next.get("atr") is not None else "N/A"
                        logger.info(f"[{a} {tf}] close={next_c.close:.4f} RSI={rsi} ATR={atr}")
                        cutoff_ts = self._startup_history_cutoff_ts.get((a, tf), 0)
                        should_dispatch = (ts_step > cutoff_ts)
                        self._evaluate_rules_for_candle(a, tf, ind_next, ts_step, dispatch_alerts=should_dispatch)

                step_advices: dict[tuple[str, str], Optional[TradeAdvice]] = {}
                for a, tf, _ in step_items_sorted:
                    ind_next = step_inds.get((a, tf))
                    adv_next: Optional[TradeAdvice] = None
                    if ind_next is not None:
                        adv_next = self._compute_advice_for_asset(a, tf, ind_next, decision_ts_utc=ts_step)
                        results_by_asset[a][tf] = adv_next
                        if is_simul_batch_by_asset[a] and target_close_ts is not None and ts_step == int(target_close_ts):
                            target_results_by_asset[a][tf] = adv_next
                    step_advices[(a, tf)] = adv_next

                # Pass 3a: Open position exits/lifecycles FIRST across ALL assets & timeframes at ts_step
                # SignalOutcomeTracker automatically maintains per-timestamp open-bar snapshots across live/replay/backfill/deferred
                processed_open_live: set[tuple[str, str]] = set()
                if self.outcome_tracker:
                    for a, tf, next_c in step_items_sorted:
                        if tf not in enabled_tfs or tf in halted_tfs_by_asset[a]:
                            continue
                        cur_tr = self.outcome_tracker._active_tracks.get(f"{a}_{tf}")
                        if cur_tr is not None and cur_tr.status in live_open_statuses:
                            self.outcome_tracker.process_closed_candle(
                                asset=a,
                                timeframe=tf,
                                candle=next_c,
                                latest_advice=step_advices.get((a, tf)),
                            )
                            processed_open_live.add((a, tf))
                            if self.outcome_tracker._stream_write_failed.get((a, tf), False):
                                self._consume_tracker_lifecycle_events()
                                halted_tfs_by_asset[a].add(tf)
                                db_halted_tfs_by_asset[a].add(tf)
                            else:
                                self._sync_execution_after_closed_candle(
                                    a, tf, ts_step, step_advices.get((a, tf)), cur_tr,
                                    candle_ohlc=(float(next_c.open), float(next_c.high), float(next_c.low), float(next_c.close)),
                                )
                                lc_events = self._consume_tracker_lifecycle_events()
                                should_dispatch_lc = (ts_step > self._startup_history_cutoff_ts.get((a, tf), 0))
                                self._dispatch_tracker_lifecycle_events(lc_events, dispatch_alerts=should_dispatch_lc)

                # Pass 3b: Pending entry fills, new track creation, and stream checkpoints
                if not self._has_inflight_yahoo_open_position_at(ts_step):
                    await self._flush_deferred_capital_entries_async(max_ts=ts_step - 1)
                with self._capture_execution_batch() as step_exec_batch:
                    if not self._has_inflight_yahoo_open_position_at(ts_step):
                        self._flush_deferred_capital_entries(max_ts=ts_step)
                    for a, tf, next_c in step_items_sorted:
                        if tf in halted_tfs_by_asset[a]:
                            continue
                        adv_next = step_advices.get((a, tf))
                        if self.outcome_tracker and tf in enabled_tfs:
                            has_stalled_deferred = bool(
                                self._deferred_capital_entries_by_ts
                                and min(self._deferred_capital_entries_by_ts.keys()) <= int(ts_step)
                            )
                            if has_stalled_deferred or self._has_inflight_yahoo_open_position_at(ts_step, exclude_asset=a):
                                q_list = self._deferred_capital_entries_by_ts.setdefault(ts_step, [])
                                if not any(qa == a and qtf == tf for qa, qtf, _, _ in q_list):
                                    q_list.append((a, tf, next_c, adv_next))
                                if (
                                    (a, tf) not in processed_open_live
                                    and self.execution_manager is not None
                                    and self.execution_manager.is_exchange_mode
                                    and self.execution_manager.get_active_candle_intent(a, tf) is not None
                                ):
                                    self._sync_execution_after_closed_candle(
                                        a, tf, ts_step, None, None,
                                        candle_ohlc=(float(next_c.open), float(next_c.high), float(next_c.low), float(next_c.close)),
                                    )
                            elif not self._execute_pass3b_entry(
                                a, tf, next_c, adv_next, ts_step,
                                halt_set=halted_tfs_by_asset[a], db_halt_set=db_halted_tfs_by_asset[a],
                            ):
                                continue
                        self._last_processed_close_ts[(a, tf)] = ts_step
                        self._prune_retry_queue_for_stream(a, tf, ts_step)
                if _prefetched is not None:
                    is_last_step = (ts_step == sorted_portfolio_ts[-1])
                    for pa in _prefetched:
                        bset = self._pending_exec_4h_fetches.get(pa)
                        if bset:
                            bset.discard(int(ts_step))
                            if is_last_step:
                                bset.discard(None)
                            if not bset:
                                self._pending_exec_4h_fetches.pop(pa, None)
                if step_exec_batch:
                    await self._enqueue_and_flush_execution_batch(step_exec_batch)
                elif _prefetched is not None:
                    await self._flush_ready_execution_batches()

            # Flush any earlier parked Pass 3b entries if waiting Yahoo open exits have resolved
            await self._flush_deferred_capital_entries_async()
            await self._flush_ready_execution_batches()

            # Backfill any unsynced tail bars chronologically across assets without crossing unfilled limit bars
            if self.outcome_tracker:
                deferred_pairs = {
                    (da, dtf, d_ts)
                    for d_ts, items in self._deferred_capital_entries_by_ts.items()
                    for da, dtf, _, _ in items
                }
                unsynced_live: list[tuple[int, int, int, str, str, Candle]] = []
                for a in ordered_assets:
                    for tf in asset_due_map.get(a, []):
                        if tf not in enabled_tfs or tf in db_halted_tfs_by_asset[a]:
                            continue
                        if f"{a}_{tf}" in self.outcome_tracker._active_tracks and raw_to_push_by_asset_tf.get((a, tf)):
                            for uc in raw_to_push_by_asset_tf[(a, tf)]:
                                if (a, tf, int(uc.ts)) in deferred_pairs:
                                    continue
                                unsynced_live.append((int(uc.ts), asset_rank_map.get(a, 0), _tracker_tf_rank(tf), a, tf, uc))
                        elif (
                            self.execution_manager is not None
                            and self.execution_manager.is_exchange_mode
                            and self.execution_manager.get_active_candle_intent(a, tf) is not None
                            and raw_to_push_by_asset_tf.get((a, tf))
                        ):
                            for uc in raw_to_push_by_asset_tf[(a, tf)]:
                                if (a, tf, int(uc.ts)) in deferred_pairs:
                                    continue
                                self._sync_execution_after_closed_candle(
                                    a, tf, int(uc.ts), None, None,
                                    candle_ohlc=(float(uc.open), float(uc.high), float(uc.low), float(uc.close)),
                                )
                deferred_live_streams: set[tuple[str, str]] = set()
                for _, _, _, ua, utf, uc in sorted(unsynced_live, key=lambda x: (x[0], x[1], x[2])):
                    if utf in db_halted_tfs_by_asset[ua]:
                        continue
                    if (ua, utf) in deferred_live_streams:
                        self._sync_execution_after_closed_candle(
                            ua, utf, int(uc.ts), None, None,
                            candle_ohlc=(float(uc.open), float(uc.high), float(uc.low), float(uc.close)),
                        )
                        continue
                    bf_ok = self._run_backfill_and_sync_execution(
                        ua, utf, [uc], stop_on_unsynced_unfilled_limit=True
                    )
                    self._dispatch_live_tracker_events()
                    if not bf_ok:
                        db_halted_tfs_by_asset[ua].add(utf)
                        continue
                    tr = self.outcome_tracker._active_tracks.get(f"{ua}_{utf}")
                    if tr is not None and tr.status == TrackStatus.PENDING_ENTRY.value and tr.entry_type != "now":
                        last_ev = tr.last_evaluated_candle_ts if tr.last_evaluated_candle_ts is not None else tr.created_at_ts
                        if int(uc.ts) > int(last_ev):
                            deferred_live_streams.add((ua, utf))

            for a in ordered_assets:
                if refresh_tfs_by_asset[a]:
                    self._refresh_published_advice(a, sorted(set(self._bufs.get(a, {}).keys())))

            await self._reconcile_execution_if_exchange()

            out: dict[str, dict[str, Optional[TradeAdvice]]] = {}
            for a in ordered_assets:
                if target_deferred_by_asset[a]:
                    out[a] = {}
                elif is_simul_batch_by_asset[a] and target_results_by_asset[a]:
                    out[a] = target_results_by_asset[a]
                else:
                    out[a] = results_by_asset[a]
        return out

    async def _process_asset_close(
        self,
        asset: str,
        due_tfs: list[str],
        target_close_ts: Optional[int] = None,
        retry_delay_seconds: float = 0.0,
        max_retries: int = 2,
    ) -> dict[str, Optional[TradeAdvice]]:
        """Single-asset delegation to the synchronized multi-asset _process_portfolio_close() pipeline."""
        res = await self._process_portfolio_close(
            {asset: due_tfs},
            target_close_ts=target_close_ts,
            retry_delay_seconds=retry_delay_seconds,
            max_retries=max_retries,
        )
        return res.get(asset, {})

    # ------------------------------------------------------------- per-candle
    async def _process(self, asset: str, tf: str) -> None:
        """Single-timeframe cycle delegating to synchronized _process_asset_close()."""
        await self._process_asset_close(asset, [tf])

    # ------------------------------------------------------------------ loops
    def _next_asset_schedule(self, asset: str, now_ts: Optional[float] = None) -> tuple[float, int, list[str]]:
        """
        Compute next synchronized close boundary for an asset across all its supported timeframes.
        Groups timeframes closing at the exact same timestamp (e.g. 1h & 4h at 12:00 UTC) into one due_tfs batch.
        Respects market trading hours for OIL (NYSE) and XAU (skips Fri 22:00..Sun 22:00 UTC weekend closure).
        """
        cfg = CONFIG["assets"].get(asset, {})
        supported = set(CONFIG.get("SUPPORTED_TIMEFRAMES", ["1h", "4h"]))
        tfs = [tf for tf in cfg.get("timeframes", []) if tf in supported]
        poll_offset = _poll_offset_for_cfg(cfg)
        now = time.time() if now_ts is None else float(now_ts)

        if asset == "OIL":
            return next_oil_nyse_poll_schedule(tfs, offset=poll_offset, now_ts=now)

        phase_map = cfg.get("phase_offset_seconds", 0)
        by_close_ts: dict[int, list[str]] = {}
        for tf in tfs:
            tf_sec = TF_SECONDS.get(tf, 3600)
            phase_offset = int(phase_map.get(tf, 0) if isinstance(phase_map, dict) else phase_map or 0)
            wait_sec = seconds_until_next_close(tf_sec, poll_offset, phase_offset_seconds=phase_offset, now_ts=now)
            close_ts = int(round(now + wait_sec - poll_offset))
            # WP-2: Skip CME/Metals weekend closure (bars with zero overlap with [Sun 22:00, Fri 22:00] UTC)
            if asset in _CME_WEEKEND_CLOSED_ASSETS:
                while _is_xau_weekend_closed_close_ts(close_ts, tf_sec=tf_sec):
                    close_ts += tf_sec
            by_close_ts.setdefault(close_ts, []).append(tf)

        next_close_ts = min(by_close_ts.keys())
        wait_min = max(0.0, (next_close_ts + poll_offset) - now)
        due = sorted(set(by_close_ts[next_close_ts]), key=lambda x: TF_SECONDS.get(x, 3600))
        return wait_min, next_close_ts, due

    async def _portfolio_scheduler_loop(self) -> None:
        """
        Synchronized multi-asset scheduler grouping all enabled assets that share the same
        next close timestamp into one deterministic _process_portfolio_close() call.
        """
        supported = set(CONFIG.get("SUPPORTED_TIMEFRAMES", ["1h", "4h"]))
        active_assets = [
            a for a, cfg in CONFIG["assets"].items()
            if cfg.get("enabled", True) and any(tf in supported for tf in cfg.get("timeframes", []))
        ]
        logger.info(f"Synchronized portfolio scheduler loop started for assets={active_assets}")
        wakeup_ev = self._get_scheduler_wakeup_event()
        while True:
            pending_assets: dict[str, list[str]] = {}
            pending_ts_by_asset: dict[str, int] = {}
            for asset in list(self._pending_simultaneous_batches.keys()):
                pending = self._pending_simultaneous_batches.get(asset)
                if pending is None:
                    continue
                target_close_ts, due_tfs, attempts, first_ts = pending
                max_att = int(getattr(self, "_pending_batch_max_attempts", 6))
                ttl_sec = float(getattr(self, "_pending_batch_ttl_seconds", 300.0))
                if (
                    attempts >= max_att
                    or (time.time() - first_ts) >= ttl_sec
                    or (
                        asset in _CME_WEEKEND_CLOSED_ASSETS
                        and all(
                            _is_xau_weekend_closed_close_ts(int(target_close_ts), tf_sec=TF_SECONDS.get(dtf, 3600))
                            for dtf in (due_tfs or ["1h"])
                        )
                    )
                ):
                    self._pending_simultaneous_batches.pop(asset, None)
                    logger.warning(f"[{asset}] Expired pending batch target_close_ts={target_close_ts}; resuming normal schedule.")
                    continue
                if CONFIG.get("assets", {}).get(asset, {}).get("source") == "yahoo":
                    self._schedule_pending_yahoo_retry(asset)
                    continue
                pending_assets[asset] = list(due_tfs)
                pending_ts_by_asset[asset] = int(target_close_ts)

            if pending_assets:
                wait = float(getattr(self, "_pending_batch_retry_seconds", 5.0))
                await asyncio.sleep(wait)
                for p_ts in sorted(set(pending_ts_by_asset.values())):
                    batch_map = {a: pending_assets[a] for a, ts in pending_ts_by_asset.items() if ts == p_ts}
                    try:
                        await self._process_portfolio_close(
                            batch_map,
                            target_close_ts=p_ts,
                            retry_delay_seconds=3.0 if wait >= 1.0 else 0.0,
                        )
                    except Exception as exc:
                        logger.error(f"[PortfolioScheduler] deferred batch error: {exc}", exc_info=True)
                continue

            now = time.time()
            schedules = {a: self._next_asset_schedule(a, now_ts=now) for a in active_assets}
            if not schedules:
                await asyncio.sleep(5.0)
                continue
            min_close_ts = min(int(s[1]) for s in schedules.values())
            co_closing_assets = {a: list(s[2]) for a, s in schedules.items() if int(s[1]) == min_close_ts}
            wait = max(0.0, max(float(schedules[a][0]) for a in co_closing_assets))
            wakeup_ev.clear()
            if wait > 0:
                sleep_task = asyncio.create_task(asyncio.sleep(wait))
                wake_task = asyncio.create_task(wakeup_ev.wait())
                try:
                    done_tasks, pending_tasks = await asyncio.wait(
                        {sleep_task, wake_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError:
                    sleep_task.cancel()
                    wake_task.cancel()
                    await asyncio.gather(sleep_task, wake_task, return_exceptions=True)
                    raise
                for pt in pending_tasks:
                    pt.cancel()
                if pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
                if wake_task in done_tasks and sleep_task not in done_tasks:
                    continue
            else:
                await asyncio.sleep(0)
            try:
                await self._process_portfolio_close(
                    co_closing_assets,
                    target_close_ts=min_close_ts,
                    retry_delay_seconds=3.0 if wait >= 1.0 else 0.0,
                )
            except Exception as exc:
                logger.error(f"[PortfolioScheduler] close cycle error: {exc}", exc_info=True)

    async def _asset_scheduler_loop(self, asset: str) -> None:
        """Synchronized per-asset scheduler grouping simultaneous timeframe closes (1h + 4h) and retrying bounded deferred batches."""
        logger.info(f"Synchronized scheduler loop started for {asset}")
        while True:
            pending = self._pending_simultaneous_batches.get(asset)
            if pending is not None:
                target_close_ts, due_tfs, attempts, first_ts = pending
                max_att = int(getattr(self, "_pending_batch_max_attempts", 6))
                ttl_sec = float(getattr(self, "_pending_batch_ttl_seconds", 300.0))
                if (
                    attempts >= max_att
                    or (time.time() - first_ts) >= ttl_sec
                    or (
                        asset in _CME_WEEKEND_CLOSED_ASSETS
                        and all(
                            _is_xau_weekend_closed_close_ts(int(target_close_ts), tf_sec=TF_SECONDS.get(dtf, 3600))
                            for dtf in (due_tfs or ["1h"])
                        )
                    )
                ):
                    self._pending_simultaneous_batches.pop(asset, None)
                    logger.warning(f"[{asset}] Expired pending batch target_close_ts={target_close_ts}; resuming normal schedule.")
                    continue
                wait = float(getattr(self, "_pending_batch_retry_seconds", 5.0))
                logger.debug(f"[{asset}] retrying deferred batch due_tfs={due_tfs} close_ts={target_close_ts} after {wait:.1f}s")
            else:
                wait, target_close_ts, due_tfs = self._next_asset_schedule(asset)
                logger.debug(f"[{asset}] sleep {wait:.1f}s for due_tfs={due_tfs} close_ts={target_close_ts}")
            await asyncio.sleep(wait)
            try:
                await self._process_asset_close(
                    asset,
                    due_tfs,
                    target_close_ts=target_close_ts,
                    retry_delay_seconds=3.0 if wait >= 1.0 else 0.0,
                )
            except Exception as exc:
                logger.error(f"[{asset}] scheduler loop error: {exc}", exc_info=True)

    async def _asset_loop(self, asset: str, tf: str) -> None:
        """Legacy single-timeframe loop wrapper (kept for backward compatibility)."""
        cfg = CONFIG["assets"].get(asset, {})
        tf_sec = TF_SECONDS.get(tf, 900)
        poll_offset = _poll_offset_for_cfg(cfg)
        phase_map = cfg.get("phase_offset_seconds", 0)
        phase_offset = int(phase_map.get(tf, 0) if isinstance(phase_map, dict) else phase_map or 0)
        logger.info(
            f"Loop started: {asset} {tf} (period={tf_sec}s, offset={poll_offset}s, phase={phase_offset}s)"
        )
        while True:
            if asset == "OIL":
                wait, target_close_ts, _ = next_oil_nyse_poll_schedule([tf], offset=poll_offset)
            else:
                wait = seconds_until_next_close(tf_sec, poll_offset, phase_offset_seconds=phase_offset)
                target_close_ts = int(round(time.time() + wait - poll_offset))
            logger.debug(f"[{asset} {tf}] sleep {wait:.1f}s")
            await asyncio.sleep(wait)
            try:
                await self._process_asset_close(asset, [tf], target_close_ts=target_close_ts)
            except Exception as exc:
                logger.error(f"[{asset} {tf}] loop error: {exc}", exc_info=True)

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(CONFIG["state_flush_interval"])
            try:
                state = {
                    "flushed_at": int(time.time()),
                    "assets": {
                        a: {
                            tf: {
                                "buf_len":      len(b),
                                "latest_ts":    b.latest.ts    if b.latest else None,
                                "latest_close": b.latest.close if b.latest else None,
                            }
                            for tf, b in tfs.items()
                        }
                        for a, tfs in self._bufs.items()
                    },
                }
                self._persist.save(state)
            except Exception as exc:
                logger.error(f"Flush loop error: {exc}")

    # ------------------------------------------------------------------- main
    async def run(self) -> None:
        await self._init_session()
        self._persist = StatePersistence(CONFIG["state_file"], CONFIG["state_max_bytes"])
        self._notifier = DiscordNotifier(
            CONFIG.get("discord_webhook_url", ""),
            alert_cooldown_minutes=CONFIG.get("alert_cooldown_minutes", 15),
            dedup_window_seconds=CONFIG.get("dedup_window_seconds", 300),
        )
        self._tg      = TelegramDispatcher(
            CONFIG["telegram_bot_token"], CONFIG["telegram_chat_id"]
        )

        # Launch Web Dashboard
        self._dashboard = DashboardServer(self, CONFIG["web_host"], CONFIG["web_port"])
        await self._dashboard.start()

        if (
            self.execution_manager is not None
            and self.execution_manager.is_enabled
            and self.execution_manager.is_exchange_mode
        ):
            await self.execution_manager.reconcile_on_startup()

        await self._init_buffers()
        await self._reconcile_execution_if_exchange()
        if (
            self._notifier.is_enabled
            and (
                isinstance(self._notifier, TelegramDispatcher)
                or _is_discord_signal_allowed("ENGINE_STARTED", flag_key="DISCORD_STARTUP_ALERT_ENABLED")
            )
        ):
            active_assets = [a for a, c in CONFIG["assets"].items() if c.get("enabled", True)]
            await self._notifier.send(
                f"**[ENGINE STARTED]**\n"
                f"Assets: `{', '.join(active_assets)}`\n"
                f"EMA {CONFIG['ema_fast']}/{CONFIG['ema_slow']} | "
                f"RSI {CONFIG['rsi_period']} | BB | ATR\n"
                f"`{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}`"
            )

        tasks = [asyncio.create_task(self._portfolio_scheduler_loop(), name="portfolio_scheduler")]
        tasks.append(asyncio.create_task(self._notifier_retry_loop(), name="notifier_retry"))
        tasks.append(asyncio.create_task(self._flush_loop(),          name="flush"))
        if (
            self.execution_manager is not None
            and self.execution_manager.is_enabled
            and self.execution_manager.is_exchange_mode
        ):
            tasks.append(asyncio.create_task(self._execution_reconcile_loop(), name="execution_reconcile"))
        tasks.append(asyncio.create_task(
            DiskWatchdog(
                self._notifier,
                CONFIG["disk_alert_threshold_pct"],
                CONFIG["disk_check_interval"],
            ).run(),
            name="watchdog",
        ))
        logger.info(f"All {len(tasks)} tasks started -- engine running 24/7")
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            logger.info("Shutdown requested")
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            bg_yahoo = list(self._background_yahoo_tasks)
            for bt in bg_yahoo:
                bt.cancel()
            if bg_yahoo:
                await asyncio.gather(*bg_yahoo, return_exceptions=True)
            self._background_yahoo_tasks.clear()
            self._inflight_yahoo_assets.clear()
            bg_exec = list(self._active_execution_tasks)
            for et in bg_exec:
                et.cancel()
            if bg_exec:
                await asyncio.gather(*bg_exec, return_exceptions=True)
            self._active_execution_tasks.clear()
            if self.execution_manager:
                await self.execution_manager.close()
            if self._dashboard:
                await self._dashboard.stop()
            if self._session:
                await self._session.close()
            if self._notifier:
                await self._notifier.close()
            if self._tg:
                await self._tg.close()
            logger.info("Engine stopped cleanly")

    def run_cycle(self) -> None:
        """Run one evaluation cycle for supported timeframes."""
        for asset in CONFIG.get("assets", {}):
            for tf in CONFIG.get("SUPPORTED_TIMEFRAMES", ["1h", "4h"]):
                self._process_timeframe(asset, tf)

    def _process_timeframe(self, asset: str, tf: str) -> None:
        """Hook called for each timeframe processed in an evaluation cycle."""
        pass


Orchestrator = IndicatorOrchestrator


# =============================================================================
# SECTION 12: LOGGING SETUP & ENTRY POINT
# =============================================================================

def setup_logging() -> logging.Logger:
    """
    Rotating file logger + unbuffered stdout handler.
    5 MB per file, 2 backup files => max 15 MB logs on disk.
    Gracefully falls back to stdout if file write permission is denied in container.
    """
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    handlers: list[logging.Handler] = []

    try:
        log_dir = os.path.dirname(CONFIG["log_file"])
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        fh = RotatingFileHandler(
            CONFIG["log_file"],
            maxBytes=CONFIG["log_max_bytes"],
            backupCount=CONFIG["log_backup_count"],
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        fh.setLevel(logging.DEBUG)
        handlers.append(fh)
    except Exception as exc:
        print(f"[WARN] Cannot create file logger ({exc}) -> Fallback to Console-only", flush=True)

    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    ch.setLevel(logging.INFO)
    handlers.append(ch)

    redact_filter = RedactingLogFilter()

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    # Close and clear existing handlers to prevent duplicate lines or file locks
    for old_h in list(root.handlers):
        try:
            old_h.close()
        except Exception:
            pass
    root.handlers.clear()
    root.filters.clear()
    root.addFilter(redact_filter)
    for h in handlers:
        h.addFilter(redact_filter)
        root.addHandler(h)

    ind_logger = logging.getLogger("indicator")
    ind_logger.filters.clear()
    ind_logger.addFilter(redact_filter)
    for h in ind_logger.handlers:
        h.addFilter(redact_filter)
    return ind_logger


logger = setup_logging()


def main() -> None:
    try:
        logger.info("=" * 60)
        logger.info("  HOSTING INDICATOR ENGINE v1.0  (low-resource edition)")
        logger.info(f"  Python {sys.version.split()[0]}")
        logger.info(f"  Dashboard available at http://{CONFIG['web_host']}:{CONFIG['web_port']}")
        logger.info("=" * 60)
        asyncio.run(IndicatorOrchestrator().run())
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt -- shutting down cleanly.")
    except BaseException as exc:
        import traceback
        print("\n" + "!" * 60, file=sys.stderr, flush=True)
        print(f"  [FATAL BOOT CRASH] Unhandled Exception: {exc}", file=sys.stderr, flush=True)
        print("  Traceback:", file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
        print("!" * 60 + "\n", file=sys.stderr, flush=True)
        try:
            sys.stderr.flush()
            sys.stdout.flush()
        except Exception:
            pass
        # Pause 15 seconds so cloud dashboard has time to ingest and display full error logs
        time.sleep(15)
        sys.exit(1)


if __name__ == "__main__":
    main()
