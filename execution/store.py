"""SQLite persistence layer for Execution Gateway intents, atomic slot locks, and audit decisions."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Optional, Sequence

from execution.models import (
    SLOT_HOLDING_STATUSES,
    ExecutionDecision,
    ExecutionIntent,
    ExecutionOrder,
    IntentStatus,
    SignalIntentRequest,
)
from execution.shadow import step_shadow_position


_SHADOW_SLOT_HOLDING_STATUSES: tuple[str, ...] = (
    IntentStatus.SHADOW_PENDING.value,
    IntentStatus.SHADOW_APPROVED.value,
)


def _safe_json_dict(raw_val: Optional[str]) -> Optional[dict[str, Any]]:
    if not raw_val:
        return None
    try:
        loaded = json.loads(raw_val)
        return loaded if isinstance(loaded, dict) else None
    except Exception:
        return None


def _row_to_intent(row: sqlite3.Row) -> ExecutionIntent:
    keys = set(row.keys())
    plan_obj = _safe_json_dict(row["order_plan_json"])
    pos_state_obj = _safe_json_dict(row["position_state_json"]) if "position_state_json" in keys else None
    return ExecutionIntent(
        intent_id=int(row["id"]),
        signal_key=str(row["signal_key"]),
        asset=str(row["asset"]),
        timeframe=str(row["timeframe"]),
        direction=str(row["direction"]),
        entry_type=str(row["entry_type"]),
        signal_candle_ts=int(row["signal_candle_ts"]),
        planned_entry=str(row["planned_entry"]),
        status=str(row["status"]),
        reason_code=row["reason_code"],
        pending_bars_elapsed=int(row["pending_bars_elapsed"]),
        pending_bar_limit=int(row["pending_bar_limit"]),
        last_evaluated_candle_ts=int(row["last_evaluated_candle_ts"]),
        order_plan=plan_obj,
        position_state=pos_state_obj,
        created_at_ts=int(row["created_at_ts"]),
        updated_at_ts=int(row["updated_at_ts"]),
    )


_ORDER_PATCH_COLS: tuple[str, ...] = (
    "ord_id",
    "pos_side",
    "px",
    "sz",
    "filled_sz",
    "avg_px",
    "exchange_state",
    "last_error_code",
    "last_error_msg",
)


def _build_order_patch_sql(ts_int: int, order_updates: dict[str, Any]) -> tuple[str, list[Any]]:
    assignments = ["updated_at_ts = ?"]
    params: list[Any] = [ts_int]
    for col in _ORDER_PATCH_COLS:
        if col in order_updates:
            assignments.append(f"{col} = ?")
            params.append(order_updates[col])
    return ", ".join(assignments), params


def _row_to_order(row: sqlite3.Row) -> ExecutionOrder:
    return ExecutionOrder(
        order_row_id=int(row["id"]),
        intent_id=int(row["intent_id"]),
        signal_key=str(row["signal_key"]),
        role=str(row["role"]),
        inst_id=str(row["inst_id"]),
        cl_ord_id=str(row["cl_ord_id"]),
        ord_id=row["ord_id"],
        side=str(row["side"]),
        pos_side=row["pos_side"],
        ord_type=str(row["ord_type"]),
        td_mode=str(row["td_mode"]),
        px=row["px"],
        sz=str(row["sz"]),
        filled_sz=str(row["filled_sz"]),
        avg_px=row["avg_px"],
        exchange_state=str(row["exchange_state"]),
        last_error_code=row["last_error_code"],
        last_error_msg=row["last_error_msg"],
        created_at_ts=int(row["created_at_ts"]),
        updated_at_ts=int(row["updated_at_ts"]),
    )


class ExecutionStore:
    """Thread-safe SQLite store managing deterministic execution_intents, decisions, and metadata."""

    def __init__(self, db_path: str, busy_timeout_ms: int = 5000) -> None:
        self.db_path = os.path.abspath(str(db_path))
        self._busy_timeout_ms = int(busy_timeout_ms)
        self._lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=max(1.0, self._busy_timeout_ms / 1000.0), isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms};")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    def ensure_initialized(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS execution_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at_ts INTEGER NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS execution_intents (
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
                        position_state_json TEXT,
                        created_at_ts INTEGER NOT NULL,
                        updated_at_ts INTEGER NOT NULL
                    );
                    """
                )
                cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(execution_intents);").fetchall()
                }
                if "shadow_pos_json" not in cols:
                    conn.execute("ALTER TABLE execution_intents ADD COLUMN shadow_pos_json TEXT;")
                if "position_state_json" not in cols:
                    conn.execute("ALTER TABLE execution_intents ADD COLUMN position_state_json TEXT;")
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_intents_asset_status
                    ON execution_intents(asset, status);
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_intents_stream_status
                    ON execution_intents(asset, timeframe, status);
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS execution_decisions (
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
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_decisions_signal_key
                    ON execution_decisions(signal_key);
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS execution_orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        intent_id INTEGER NOT NULL,
                        signal_key TEXT NOT NULL,
                        role TEXT NOT NULL,
                        inst_id TEXT NOT NULL,
                        cl_ord_id TEXT NOT NULL UNIQUE,
                        ord_id TEXT,
                        side TEXT NOT NULL,
                        pos_side TEXT,
                        ord_type TEXT NOT NULL,
                        td_mode TEXT NOT NULL DEFAULT 'isolated',
                        px TEXT,
                        sz TEXT NOT NULL,
                        filled_sz TEXT NOT NULL DEFAULT '0',
                        avg_px TEXT,
                        exchange_state TEXT NOT NULL,
                        last_error_code TEXT,
                        last_error_msg TEXT,
                        created_at_ts INTEGER NOT NULL,
                        updated_at_ts INTEGER NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_orders_intent_id
                    ON execution_orders(intent_id);
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_orders_signal_role
                    ON execution_orders(signal_key, role);
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_execution_orders_inst_state
                    ON execution_orders(inst_id, exchange_state);
                    """
                )
                now_ts = int(time.time())
                conn.execute(
                    """
                    INSERT INTO execution_meta(key, value, updated_at_ts)
                    VALUES ('schema_version', '3', ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at_ts = excluded.updated_at_ts;
                    """,
                    (now_ts,),
                )
                conn.execute("COMMIT;")
                self._initialized = True
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def get_intent_by_signal_key(self, signal_key: str) -> Optional[ExecutionIntent]:
        self.ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM execution_intents WHERE signal_key = ?;",
                    (signal_key,),
                ).fetchone()
                return _row_to_intent(row) if row is not None else None
            finally:
                conn.close()

    def get_pending_intent(
        self,
        asset: str,
        timeframe: str,
        allowed_statuses: Optional[Sequence[str]] = None,
        entry_type_filter: Optional[str] = "wait_pullback",
    ) -> Optional[ExecutionIntent]:
        """Return active intent for (asset, timeframe), optionally filtered by entry_type and status."""
        self.ensure_initialized()
        asset_norm = str(asset).strip().upper()
        tf_norm = str(timeframe).strip().lower()
        pending_statuses = (
            tuple(str(s) for s in allowed_statuses if str(s))
            if allowed_statuses is not None
            else (
                IntentStatus.SHADOW_PENDING.value,
                IntentStatus.OPEN_ORDER.value,
                IntentStatus.PARTIALLY_FILLED.value,
            )
        )
        if not pending_statuses:
            return None
        placeholders = ",".join("?" for _ in pending_statuses)
        entry_clause = " AND entry_type = ?" if entry_type_filter else ""
        sql_params: list[Any] = [asset_norm, tf_norm]
        if entry_type_filter:
            sql_params.append(str(entry_type_filter))
        sql_params.extend(pending_statuses)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    f"""
                    SELECT * FROM execution_intents
                    WHERE asset = ? AND timeframe = ?{entry_clause} AND status IN ({placeholders})
                    ORDER BY id ASC LIMIT 1;
                    """,
                    tuple(sql_params),
                ).fetchone()
                return _row_to_intent(row) if row is not None else None
            finally:
                conn.close()

    def get_entry_order(self, signal_key: str) -> Optional[ExecutionOrder]:
        """Return the ENTRY execution order for a signal_key, if persisted."""
        return self.get_order_by_role(signal_key, "ENTRY")

    def get_order_by_role(self, signal_key: str, role: str) -> Optional[ExecutionOrder]:
        """Return the execution order for (signal_key, role), if persisted."""
        self.ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT * FROM execution_orders
                    WHERE signal_key = ? AND role = ?
                    ORDER BY id DESC LIMIT 1;
                    """,
                    (signal_key, str(role)),
                ).fetchone()
                return _row_to_order(row) if row is not None else None
            finally:
                conn.close()

    def get_order_by_cl_ord_id(self, cl_ord_id: str) -> Optional[ExecutionOrder]:
        """Return the execution order matching a deterministic cl_ord_id / algo_cl_ord_id."""
        self.ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM execution_orders WHERE cl_ord_id = ? LIMIT 1;",
                    (str(cl_ord_id),),
                ).fetchone()
                return _row_to_order(row) if row is not None else None
            finally:
                conn.close()

    def upsert_child_order(
        self,
        intent_id: int,
        signal_key: str,
        role: str,
        order_data: Mapping[str, Any],
        now_ts: int,
        event_type: str = "",
        details: Optional[dict[str, Any]] = None,
    ) -> tuple[ExecutionOrder, bool]:
        """
        Atomically commit a deterministic child order (`Commit-Before-Submit`) inside SQLite.
        Idempotent on unique `cl_ord_id`: returns `(existing_order, False)` if already stored.
        """
        self.ensure_initialized()
        cl_ord_id = str(order_data["cl_ord_id"])
        ts_int = int(now_ts)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = conn.execute(
                    "SELECT * FROM execution_orders WHERE cl_ord_id = ? LIMIT 1;",
                    (cl_ord_id,),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT;")
                    return _row_to_order(existing), False

                conn.execute(
                    """
                    INSERT INTO execution_orders (
                        intent_id, signal_key, role, inst_id, cl_ord_id, ord_id,
                        side, pos_side, ord_type, td_mode, px, sz, filled_sz, avg_px,
                        exchange_state, last_error_code, last_error_msg, created_at_ts, updated_at_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        int(intent_id),
                        str(signal_key),
                        str(role),
                        str(order_data["inst_id"]),
                        cl_ord_id,
                        order_data.get("ord_id"),
                        str(order_data["side"]),
                        order_data.get("pos_side"),
                        str(order_data["ord_type"]),
                        str(order_data.get("td_mode", "isolated")),
                        order_data.get("px"),
                        str(order_data["sz"]),
                        str(order_data.get("filled_sz", "0")),
                        order_data.get("avg_px"),
                        str(order_data.get("exchange_state", "submitting")),
                        order_data.get("last_error_code"),
                        order_data.get("last_error_msg"),
                        ts_int,
                        ts_int,
                    ),
                )
                if event_type:
                    conn.execute(
                        """
                        INSERT INTO execution_decisions (
                            intent_id, signal_key, event_type, status, reason_code, details_json, ts
                        ) VALUES (?, ?, ?, ?, NULL, ?, ?);
                        """,
                        (
                            int(intent_id),
                            str(signal_key),
                            str(event_type),
                            str(order_data.get("exchange_state", "submitting")),
                            json.dumps(details, sort_keys=True) if details else None,
                            ts_int,
                        ),
                    )
                created = conn.execute(
                    "SELECT * FROM execution_orders WHERE cl_ord_id = ? LIMIT 1;",
                    (cl_ord_id,),
                ).fetchone()
                assert created is not None
                conn.execute("COMMIT;")
                return _row_to_order(created), True
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def update_order_by_cl_ord_id(
        self,
        cl_ord_id: str,
        now_ts: int,
        order_updates: dict[str, Any],
        event_type: str = "",
        reason_code: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> Optional[ExecutionOrder]:
        """Atomically update any execution_orders row identified by `cl_ord_id`."""
        self.ensure_initialized()
        ts_int = int(now_ts)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM execution_orders WHERE cl_ord_id = ? LIMIT 1;",
                    (str(cl_ord_id),),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                set_sql, params = _build_order_patch_sql(ts_int, order_updates)
                params.append(str(cl_ord_id))
                conn.execute(f"UPDATE execution_orders SET {set_sql} WHERE cl_ord_id = ?;", tuple(params))
                if event_type:
                    conn.execute(
                        """
                        INSERT INTO execution_decisions (
                            intent_id, signal_key, event_type, status, reason_code, details_json, ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            int(row["intent_id"]),
                            str(row["signal_key"]),
                            str(event_type),
                            str(order_updates.get("exchange_state", row["exchange_state"])),
                            reason_code,
                            json.dumps(details, sort_keys=True) if details else None,
                            ts_int,
                        ),
                    )
                refreshed = conn.execute(
                    "SELECT * FROM execution_orders WHERE cl_ord_id = ? LIMIT 1;",
                    (str(cl_ord_id),),
                ).fetchone()
                conn.execute("COMMIT;")
                return _row_to_order(refreshed) if refreshed is not None else None
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def merge_position_state(
        self,
        signal_key: str,
        updates: Optional[Mapping[str, Any]] = None,
        now_ts: int = 0,
        remove_candle_ts: Optional[int] = None,
        tp_gen_avg_px_entry: Optional[tuple[str, str]] = None,
        dca_filled_sz_entry: Optional[tuple[str, str]] = None,
        event_type: str = "",
        reason_code: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> Optional[ExecutionIntent]:
        """
        Atomically read-modify-write `position_state_json` inside SQLite `BEGIN IMMEDIATE`,
        preserving concurrently appended `pending_dca_candles`.
        """
        self.ensure_initialized()
        ts_int = int(now_ts)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM execution_intents WHERE signal_key = ? LIMIT 1;",
                    (signal_key,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                intent_id = int(row["id"])
                cur_state = _safe_json_dict(row["position_state_json"]) or {}
                legacy_c = cur_state.pop("pending_dca_candle", None)
                candles: list[dict[str, Any]] = [
                    dict(c) for c in (cur_state.get("pending_dca_candles") or []) if isinstance(c, dict)
                ]
                if isinstance(legacy_c, dict) and not any(int(x.get("ts", 0)) == int(legacy_c.get("ts", 0)) for x in candles):
                    candles.append(dict(legacy_c))
                if updates:
                    for k, v in updates.items():
                        if k in ("pending_dca_candle", "pending_dca_candles"):
                            continue
                        cur_state[k] = v
                if tp_gen_avg_px_entry is not None:
                    gen_k, avg_v = tp_gen_avg_px_entry
                    gen_map = dict(cur_state.get("tp_gen_avg_px") or {})
                    if str(gen_k) not in gen_map:
                        gen_map[str(gen_k)] = str(avg_v)
                    cur_state["tp_gen_avg_px"] = gen_map
                if dca_filled_sz_entry is not None:
                    dca_role, sz_v = dca_filled_sz_entry
                    dca_map = dict(cur_state.get("dca_filled_sz_by_role") or {})
                    dca_map[str(dca_role)] = str(sz_v)
                    cur_state["dca_filled_sz_by_role"] = dca_map
                if remove_candle_ts is not None:
                    rm_ts = int(remove_candle_ts)
                    candles = [c for c in candles if int(c.get("ts", 0)) != rm_ts]
                if candles:
                    cur_state["pending_dca_candles"] = sorted(candles, key=lambda x: int(x.get("ts", 0)))
                else:
                    cur_state.pop("pending_dca_candles", None)

                conn.execute(
                    """
                    UPDATE execution_intents
                    SET position_state_json = ?, updated_at_ts = ?
                    WHERE id = ?;
                    """,
                    (json.dumps(cur_state, sort_keys=True), ts_int, intent_id),
                )
                if event_type:
                    conn.execute(
                        """
                        INSERT INTO execution_decisions (
                            intent_id, signal_key, event_type, status, reason_code, details_json, ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            intent_id,
                            signal_key,
                            str(event_type),
                            str(row["status"]),
                            reason_code,
                            json.dumps(details, sort_keys=True) if details else None,
                            ts_int,
                        ),
                    )
                refreshed = conn.execute(
                    "SELECT * FROM execution_intents WHERE id = ?;",
                    (intent_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return _row_to_intent(refreshed) if refreshed is not None else None
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def update_position_state(
        self,
        signal_key: str,
        position_state: dict[str, Any],
        now_ts: int,
        event_type: str = "",
        reason_code: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> Optional[ExecutionIntent]:
        """Atomically persist `position_state_json` for an intent and optional audit decision."""
        self.ensure_initialized()
        ts_int = int(now_ts)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM execution_intents WHERE signal_key = ? LIMIT 1;",
                    (signal_key,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                intent_id = int(row["id"])
                conn.execute(
                    """
                    UPDATE execution_intents
                    SET position_state_json = ?, updated_at_ts = ?
                    WHERE id = ?;
                    """,
                    (json.dumps(position_state, sort_keys=True), ts_int, intent_id),
                )
                if event_type:
                    conn.execute(
                        """
                        INSERT INTO execution_decisions (
                            intent_id, signal_key, event_type, status, reason_code, details_json, ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            intent_id,
                            signal_key,
                            str(event_type),
                            str(row["status"]),
                            reason_code,
                            json.dumps(details, sort_keys=True) if details else None,
                            ts_int,
                        ),
                    )
                refreshed = conn.execute(
                    "SELECT * FROM execution_intents WHERE id = ?;",
                    (intent_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return _row_to_intent(refreshed) if refreshed is not None else None
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def list_orders(self, signal_key: Optional[str] = None) -> list[ExecutionOrder]:
        self.ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                if signal_key is not None:
                    rows = conn.execute(
                        "SELECT * FROM execution_orders WHERE signal_key = ? ORDER BY id ASC;",
                        (signal_key,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM execution_orders ORDER BY id ASC;"
                    ).fetchall()
                return [_row_to_order(r) for r in rows]
            finally:
                conn.close()

    def list_intents_by_statuses(self, statuses: Sequence[str]) -> list[ExecutionIntent]:
        self.ensure_initialized()
        norm = tuple(str(s) for s in statuses if str(s))
        if not norm:
            return []
        placeholders = ",".join("?" for _ in norm)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM execution_intents WHERE status IN ({placeholders}) ORDER BY id ASC;",
                    norm,
                ).fetchall()
                return [_row_to_intent(r) for r in rows]
            finally:
                conn.close()

    def get_status_summary(
        self,
        active_statuses: Sequence[str] = tuple(SLOT_HOLDING_STATUSES),
    ) -> dict[str, Any]:
        """Read-only execution summary counts and latest error intent details for dashboard exposure."""
        self.ensure_initialized()
        active_set = set(active_statuses)
        status_counts: dict[str, int] = {}
        active_slot_count = 0
        last_error: Optional[dict[str, Any]] = None
        err_statuses = (
            IntentStatus.REJECTED_EXCHANGE.value,
            IntentStatus.REJECTED_PREFLIGHT.value,
            IntentStatus.ORDER_UNKNOWN.value,
        )
        placeholders = ",".join("?" for _ in err_statuses)
        with self._lock:
            conn = self._connect()
            try:
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM execution_intents GROUP BY status;"
                ).fetchall():
                    st = str(row["status"])
                    cnt = int(row["cnt"])
                    status_counts[st] = cnt
                    if st in active_set:
                        active_slot_count += cnt
                err_row = conn.execute(
                    f"SELECT ei.signal_key, ei.status, ei.reason_code, ei.updated_at_ts "
                    f"FROM execution_intents ei WHERE ei.status IN ({placeholders}) "
                    f"ORDER BY ei.updated_at_ts DESC, "
                    f"COALESCE((SELECT MAX(d.id) FROM execution_decisions d WHERE d.signal_key = ei.signal_key AND d.status = ei.status), 0) DESC, "
                    f"ei.id DESC LIMIT 1;",
                    err_statuses,
                ).fetchone()
                if err_row is not None:
                    sig_k = str(err_row["signal_key"])
                    dec_row = conn.execute(
                        "SELECT details_json FROM execution_decisions "
                        "WHERE signal_key = ? ORDER BY id DESC LIMIT 1;",
                        (sig_k,),
                    ).fetchone()
                    det = _safe_json_dict(dec_row["details_json"]) if dec_row is not None else None
                    det = det or {}
                    ord_row = conn.execute(
                        "SELECT last_error_code, last_error_msg FROM execution_orders "
                        "WHERE signal_key = ? AND role = 'ENTRY' ORDER BY id DESC LIMIT 1;",
                        (sig_k,),
                    ).fetchone()
                    last_error = {
                        "signal_key": sig_k,
                        "status": str(err_row["status"]),
                        "reason_code": err_row["reason_code"],
                        "updated_at_ts": int(err_row["updated_at_ts"]),
                        "okx_code": det.get("okx_code") or det.get("err_code") or (ord_row["last_error_code"] if ord_row is not None else None),
                        "okx_msg": det.get("okx_msg") or det.get("msg") or (ord_row["last_error_msg"] if ord_row is not None else None),
                    }
            finally:
                conn.close()
        return {
            "active_slot_count": active_slot_count,
            "status_counts": status_counts,
            "last_error": last_error,
        }

    def transition_intent_and_order(
        self,
        signal_key: str,
        new_status: str,
        reason_code: Optional[str],
        event_type: str,
        now_ts: int,
        details: Optional[dict[str, Any]] = None,
        order_updates: Optional[dict[str, Any]] = None,
        allowed_from_statuses: Optional[Sequence[str]] = None,
    ) -> Optional[ExecutionIntent]:
        """Atomically update an intent, its ENTRY order row, and append a decision audit event."""
        self.ensure_initialized()
        ts_int = int(now_ts)
        allowed_set = set(allowed_from_statuses) if allowed_from_statuses is not None else None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM execution_intents WHERE signal_key = ?;",
                    (signal_key,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                if allowed_set is not None and str(row["status"]) not in allowed_set:
                    conn.execute("COMMIT;")
                    return _row_to_intent(row)

                intent_id = int(row["id"])
                conn.execute(
                    """
                    UPDATE execution_intents
                    SET status = ?, reason_code = ?, updated_at_ts = ?
                    WHERE id = ?;
                    """,
                    (str(new_status), reason_code, ts_int, intent_id),
                )

                if order_updates:
                    set_sql, params = _build_order_patch_sql(ts_int, order_updates)
                    params.append(signal_key)
                    conn.execute(
                        f"UPDATE execution_orders SET {set_sql} WHERE signal_key = ? AND role = 'ENTRY';",
                        tuple(params),
                    )

                if event_type:
                    conn.execute(
                        """
                        INSERT INTO execution_decisions (
                            intent_id, signal_key, event_type, status, reason_code, details_json, ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            intent_id,
                            signal_key,
                            str(event_type),
                            str(new_status),
                            reason_code,
                            json.dumps(details, sort_keys=True) if details else None,
                            ts_int,
                        ),
                    )

                refreshed = conn.execute(
                    "SELECT * FROM execution_intents WHERE id = ?;",
                    (intent_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return _row_to_intent(refreshed) if refreshed is not None else None
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def list_slot_holding_intents(self) -> list[ExecutionIntent]:
        self.ensure_initialized()
        placeholders = ",".join("?" for _ in SLOT_HOLDING_STATUSES)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM execution_intents WHERE status IN ({placeholders}) ORDER BY id ASC;",
                    tuple(sorted(SLOT_HOLDING_STATUSES)),
                ).fetchall()
                return [_row_to_intent(r) for r in rows]
            finally:
                conn.close()

    def list_recent_intents_ro(self, limit: int = 50) -> list[ExecutionIntent]:
        """Strictly read-only fetch of most recent intents (never creates DB or WAL/SHM sidecars)."""
        if not os.path.exists(self.db_path):
            return []
        try:
            lim = max(1, min(500, int(limit)))
        except (TypeError, ValueError):
            lim = 50
        with self._lock:
            conn = self._connect_readonly()
            try:
                if not self._table_exists_ro(conn, "execution_intents"):
                    return []
                rows = conn.execute(
                    "SELECT * FROM execution_intents ORDER BY id DESC LIMIT ?;",
                    (lim,),
                ).fetchall()
                return [_row_to_intent(r) for r in rows]
            finally:
                conn.close()

    def list_all_intents_ro(self) -> list[ExecutionIntent]:
        """Strictly read-only fetch of all intents for dashboard KPI/enrichment joins."""
        if not os.path.exists(self.db_path):
            return []
        with self._lock:
            conn = self._connect_readonly()
            try:
                if not self._table_exists_ro(conn, "execution_intents"):
                    return []
                rows = conn.execute(
                    "SELECT * FROM execution_intents ORDER BY id DESC;"
                ).fetchall()
                return [_row_to_intent(r) for r in rows]
            finally:
                conn.close()

    def list_intents_by_statuses_ro(self, statuses: Sequence[str]) -> list[ExecutionIntent]:
        """Strictly read-only fetch of intents matching `statuses` (never creates DB or WAL/SHM sidecars)."""
        if not os.path.exists(self.db_path):
            return []
        norm = tuple(str(s) for s in statuses if str(s))
        if not norm:
            return []
        placeholders = ",".join("?" for _ in norm)
        with self._lock:
            conn = self._connect_readonly()
            try:
                if not self._table_exists_ro(conn, "execution_intents"):
                    return []
                rows = conn.execute(
                    f"SELECT * FROM execution_intents WHERE status IN ({placeholders}) ORDER BY id ASC;",
                    norm,
                ).fetchall()
                return [_row_to_intent(r) for r in rows]
            finally:
                conn.close()

    def list_orders_ro(self, signal_keys: Optional[Sequence[str]] = None) -> list[ExecutionOrder]:
        """Strictly read-only fetch of orders (optionally filtered by signal_keys)."""
        if not os.path.exists(self.db_path):
            return []
        with self._lock:
            conn = self._connect_readonly()
            try:
                if not self._table_exists_ro(conn, "execution_orders"):
                    return []
                if signal_keys is not None:
                    norm_keys = tuple(str(k) for k in signal_keys if str(k))
                    if not norm_keys:
                        return []
                    placeholders = ",".join("?" for _ in norm_keys)
                    rows = conn.execute(
                        f"SELECT * FROM execution_orders WHERE signal_key IN ({placeholders}) ORDER BY id ASC;",
                        norm_keys,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM execution_orders ORDER BY id ASC;"
                    ).fetchall()
                return [_row_to_order(r) for r in rows]
            finally:
                conn.close()

    def read_dashboard_snapshot_ro(
        self,
        expected_mode: str,
    ) -> tuple[bool, str, list[ExecutionIntent], list[ExecutionOrder]]:
        """
        Single-session strictly read-only dashboard snapshot reader.
        Requires an explicit matching `execution_owner_mode` row before returning any intents/orders.
        """
        exp = str(expected_mode or "").strip().upper()
        if not os.path.exists(self.db_path):
            return False, f"DB not initialized for mode={exp}", [], []
        with self._lock:
            conn = self._connect_readonly()
            try:
                owner: Optional[str] = None
                if self._table_exists_ro(conn, "execution_meta"):
                    row = conn.execute(
                        "SELECT value FROM execution_meta WHERE key = 'execution_owner_mode' LIMIT 1;"
                    ).fetchone()
                    if row is not None and str(row["value"] or "").strip():
                        owner = str(row["value"]).strip().upper()
                if owner is None or owner != exp:
                    return False, f"DB owner unverified/mismatched: owner={owner!r}, expected={exp}", [], []
                intents: list[ExecutionIntent] = []
                orders: list[ExecutionOrder] = []
                if self._table_exists_ro(conn, "execution_intents"):
                    i_rows = conn.execute(
                        "SELECT * FROM execution_intents ORDER BY id DESC;"
                    ).fetchall()
                    intents = [_row_to_intent(r) for r in i_rows]
                if self._table_exists_ro(conn, "execution_orders"):
                    o_rows = conn.execute(
                        "SELECT * FROM execution_orders ORDER BY id ASC;"
                    ).fetchall()
                    orders = [_row_to_order(r) for r in o_rows]
                return True, "", intents, orders
            finally:
                conn.close()

    def _connect_readonly(self) -> sqlite3.Connection:
        abs_path = os.path.abspath(self.db_path).replace("\\", "/")
        has_sidecars = os.path.exists(self.db_path + "-wal") or os.path.exists(self.db_path + "-shm")
        # When no WAL/SHM sidecars exist on disk (e.g. cleanly closed DB), open immutable so SQLite
        # never materializes -wal/-shm files; when sidecars exist, read live WAL normally.
        uri = f"file:{abs_path}?mode=ro" if has_sidecars else f"file:{abs_path}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=max(1.0, self._busy_timeout_ms / 1000.0))
        conn.row_factory = sqlite3.Row
        return conn

    def _table_exists_ro(self, conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1;",
            (table_name,),
        ).fetchone()
        return row is not None

    def _inspect_owner_rows(self, conn: sqlite3.Connection, expected_mode: str) -> tuple[bool, str]:
        """Validate existing `execution_meta` owner and intent statuses against `expected_mode`."""
        exp = str(expected_mode or "").strip().upper()
        owner: Optional[str] = None
        if self._table_exists_ro(conn, "execution_meta"):
            row = conn.execute(
                "SELECT value FROM execution_meta WHERE key = 'execution_owner_mode' LIMIT 1;"
            ).fetchone()
            if row is not None and str(row["value"] or "").strip():
                owner = str(row["value"]).strip().upper()
        if owner is not None:
            if owner != exp:
                return False, f"DB owned by mode={owner}, expected={exp}"
            return True, ""

        if not self._table_exists_ro(conn, "execution_intents"):
            return True, ""

        active_shadow_statuses = (
            IntentStatus.SHADOW_PENDING.value,
            IntentStatus.SHADOW_APPROVED.value,
        )
        active_exchange_statuses = (
            IntentStatus.SUBMITTING.value,
            IntentStatus.OPEN_ORDER.value,
            IntentStatus.PARTIALLY_FILLED.value,
            IntentStatus.FILLED.value,
            IntentStatus.ORDER_UNKNOWN.value,
            IntentStatus.CANCEL_PENDING.value,
        )
        all_exchange_statuses = active_exchange_statuses + (
            IntentStatus.CLOSED_EXCHANGE.value,
            IntentStatus.REJECTED_EXCHANGE.value,
            IntentStatus.REJECTED_PREFLIGHT.value,
        )
        if exp == "SHADOW":
            ph = ",".join("?" for _ in active_exchange_statuses)
            hit = conn.execute(
                f"SELECT 1 FROM execution_intents WHERE status IN ({ph}) LIMIT 1;",
                active_exchange_statuses,
            ).fetchone()
            if hit is not None:
                return False, "DB contains active exchange intents without owner_mode; refusing SHADOW access"
            return True, ""

        if exp not in ("TESTNET", "LIVE"):
            return False, f"Unsupported execution mode={exp}"

        ph_sh = ",".join("?" for _ in active_shadow_statuses)
        hit_sh = conn.execute(
            f"SELECT 1 FROM execution_intents WHERE status IN ({ph_sh}) LIMIT 1;",
            active_shadow_statuses,
        ).fetchone()
        if hit_sh is not None:
            return False, f"DB contains active SHADOW intents without owner_mode; refusing {exp} access"

        ph_active_ex = ",".join("?" for _ in active_exchange_statuses)
        hit_active_ex = conn.execute(
            f"SELECT 1 FROM execution_intents WHERE status IN ({ph_active_ex}) LIMIT 1;",
            active_exchange_statuses,
        ).fetchone()
        if hit_active_ex is not None:
            return False, f"DB contains active exchange intents without owner_mode='{exp}'; refusing {exp} access"

        if exp == "LIVE":
            ph_ex = ",".join("?" for _ in all_exchange_statuses)
            hit_ex = conn.execute(
                f"SELECT 1 FROM execution_intents WHERE status IN ({ph_ex}) LIMIT 1;",
                all_exchange_statuses,
            ).fetchone()
            if hit_ex is not None:
                return False, "DB contains existing exchange intents without owner_mode='LIVE'; refusing LIVE access"
        return True, ""

    def check_mode_owner(self, expected_mode: str) -> tuple[bool, str]:
        """Strictly read-only mode ownership check (never creates DB, never writes WAL or metadata)."""
        if not os.path.exists(self.db_path):
            return True, ""
        with self._lock:
            conn = self._connect_readonly()
            try:
                return self._inspect_owner_rows(conn, expected_mode)
            finally:
                conn.close()

    def claim_mode_owner(self, expected_mode: str, now_ts: Optional[int] = None) -> tuple[bool, str]:
        """Verify mode ownership read-only first, then atomically stamp `execution_owner_mode` on allowed DB."""
        exp = str(expected_mode or "").strip().upper()
        if exp not in ("SHADOW", "TESTNET", "LIVE"):
            return False, f"Refusing to claim DB owner for invalid mode={exp}"
        if os.path.exists(self.db_path):
            ok_ro, err_ro = self.check_mode_owner(exp)
            if not ok_ro:
                return False, err_ro
        self.ensure_initialized()
        ts_val = int(time.time()) if now_ts is None else int(now_ts)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                ok, err = self._inspect_owner_rows(conn, exp)
                if not ok:
                    conn.execute("ROLLBACK;")
                    return False, err
                conn.execute(
                    """
                    INSERT INTO execution_meta(key, value, updated_at_ts)
                    VALUES ('execution_owner_mode', ?, ?)
                    ON CONFLICT(key) DO NOTHING;
                    """,
                    (exp, ts_val),
                )
                row = conn.execute(
                    "SELECT value FROM execution_meta WHERE key = 'execution_owner_mode' LIMIT 1;"
                ).fetchone()
                actual = str(row["value"]).strip().upper() if row is not None else ""
                if actual != exp:
                    conn.execute("ROLLBACK;")
                    return False, f"DB owned by mode={actual}, expected={exp}"
                conn.execute("COMMIT;")
                return True, ""
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def check_slot_conflict(
        self,
        asset: str,
        max_active_positions: int,
        active_statuses: Sequence[str] = tuple(SLOT_HOLDING_STATUSES),
    ) -> Optional[str]:
        """Read-only slot conflict pre-check (never creates DB or writes metadata)."""
        if not os.path.exists(self.db_path):
            return None
        statuses = tuple(sorted(set(active_statuses)))
        if not statuses:
            return None
        asset_norm = str(asset or "").strip().upper()
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            conn = self._connect_readonly()
            try:
                if not self._table_exists_ro(conn, "execution_intents"):
                    return None
                same_asset_row = conn.execute(
                    f"SELECT 1 FROM execution_intents WHERE asset = ? AND status IN ({placeholders}) LIMIT 1;",
                    (asset_norm, *statuses),
                ).fetchone()
                if same_asset_row is not None:
                    return "REJECTED_CONCURRENT_SAME_ASSET"
                cnt_row = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM execution_intents WHERE status IN ({placeholders});",
                    statuses,
                ).fetchone()
                active_slots = int(cnt_row["cnt"]) if cnt_row is not None else 0
                if active_slots >= int(max_active_positions):
                    return "REJECTED_MAX_SLOTS"
                return None
            finally:
                conn.close()

    def has_active_asset_slot(
        self,
        asset: str,
        active_statuses: Sequence[str] = tuple(SLOT_HOLDING_STATUSES),
    ) -> bool:
        """Strictly read-only check whether `asset` holds an active slot (never creates DB or writes)."""
        if not os.path.exists(self.db_path):
            return False
        statuses = tuple(sorted(set(active_statuses)))
        if not statuses:
            return False
        asset_norm = str(asset or "").strip().upper()
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            conn = self._connect_readonly()
            try:
                if not self._table_exists_ro(conn, "execution_intents"):
                    return False
                row = conn.execute(
                    f"SELECT 1 FROM execution_intents WHERE asset = ? AND status IN ({placeholders}) LIMIT 1;",
                    (asset_norm, *statuses),
                ).fetchone()
                return row is not None
            finally:
                conn.close()

    def list_decisions(self, signal_key: Optional[str] = None) -> list[ExecutionDecision]:
        self.ensure_initialized()
        with self._lock:
            conn = self._connect()
            try:
                if signal_key is not None:
                    rows = conn.execute(
                        "SELECT * FROM execution_decisions WHERE signal_key = ? ORDER BY id ASC;",
                        (signal_key,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM execution_decisions ORDER BY id ASC;"
                    ).fetchall()
                out: list[ExecutionDecision] = []
                for r in rows:
                    details = {}
                    if r["details_json"]:
                        try:
                            details = json.loads(r["details_json"])
                        except Exception:
                            details = {}
                    out.append(
                        ExecutionDecision(
                            intent_id=int(r["intent_id"]),
                            signal_key=str(r["signal_key"]),
                            event_type=str(r["event_type"]),
                            status=str(r["status"]),
                            reason_code=r["reason_code"],
                            details=details,
                            ts=int(r["ts"]),
                        )
                    )
                return out
            finally:
                conn.close()

    def record_intent_with_slot_check(
        self,
        request: SignalIntentRequest,
        proposed_status: str,
        reason_code: Optional[str],
        order_plan: Optional[dict[str, Any]],
        details: Optional[dict[str, Any]],
        max_active_positions: int,
        now_ts: int,
        pending_bar_limit: Optional[int] = None,
        reject_status: str = IntentStatus.SHADOW_REJECTED.value,
        initial_order: Optional[dict[str, Any]] = None,
    ) -> tuple[ExecutionIntent, bool]:
        """
        Atomically record a new intent after checking idempotency and active slot constraints.
        Returns `(intent, created_new)` where `created_new` is False for duplicate `signal_key`.
        """
        self.ensure_initialized()
        signal_key = request.signal_key
        asset_norm = str(request.asset).strip().upper()
        tf_norm = str(request.timeframe).strip().lower()
        dir_norm = str(request.direction).strip().upper()
        entry_type_norm = str(request.entry_type or "now").strip().lower()
        plan_json = json.dumps(order_plan, sort_keys=True) if order_plan is not None else None
        details_payload = dict(details or {})

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")

                # 1. Strict idempotency guard inside transaction
                existing = conn.execute(
                    "SELECT * FROM execution_intents WHERE signal_key = ?;",
                    (signal_key,),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT;")
                    return _row_to_intent(existing), False

                final_status = str(proposed_status)
                final_reason = reason_code
                final_plan_json = plan_json

                # 2. Atomic cross-timeframe & cross-direction slot check when acquiring a slot
                if final_status in SLOT_HOLDING_STATUSES:
                    holders_tuple = tuple(sorted(SLOT_HOLDING_STATUSES))
                    placeholders = ",".join("?" for _ in holders_tuple)

                    same_asset_row = conn.execute(
                        f"SELECT signal_key FROM execution_intents WHERE asset = ? AND status IN ({placeholders}) LIMIT 1;",
                        (asset_norm, *holders_tuple),
                    ).fetchone()
                    if same_asset_row is not None:
                        final_status = str(reject_status)
                        final_reason = "REJECTED_CONCURRENT_SAME_ASSET"
                        details_payload["conflicting_signal_key"] = str(same_asset_row["signal_key"])
                        final_plan_json = None
                    else:
                        cnt_row = conn.execute(
                            f"SELECT COUNT(*) AS cnt FROM execution_intents WHERE status IN ({placeholders});",
                            holders_tuple,
                        ).fetchone()
                        active_slots = int(cnt_row["cnt"]) if cnt_row is not None else 0
                        if active_slots >= int(max_active_positions):
                            final_status = str(reject_status)
                            final_reason = "REJECTED_MAX_SLOTS"
                            details_payload["active_slots"] = active_slots
                            details_payload["max_active_positions"] = int(max_active_positions)
                            final_plan_json = None

                resolved_bar_limit = max(
                    1,
                    int(pending_bar_limit if pending_bar_limit is not None else (request.pending_bar_limit if request.pending_bar_limit is not None else 5)),
                )
                ts_int = int(now_ts)
                cur = conn.execute(
                    """
                    INSERT INTO execution_intents (
                        signal_key, asset, timeframe, direction, entry_type,
                        signal_candle_ts, planned_entry, status, reason_code,
                        pending_bars_elapsed, pending_bar_limit, last_evaluated_candle_ts,
                        order_plan_json, shadow_pos_json, created_at_ts, updated_at_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        signal_key,
                        asset_norm,
                        tf_norm,
                        dir_norm,
                        entry_type_norm,
                        int(request.signal_candle_ts),
                        str(request.planned_entry),
                        final_status,
                        final_reason,
                        resolved_bar_limit,
                        int(request.signal_candle_ts),
                        final_plan_json,
                        json.dumps({"stage": "AWAITING_FILL"}) if final_status == IntentStatus.SHADOW_APPROVED.value else None,
                        ts_int,
                        ts_int,
                    ),
                )
                intent_id = int(cur.lastrowid)
                if initial_order is not None and final_status in SLOT_HOLDING_STATUSES:
                    conn.execute(
                        """
                        INSERT INTO execution_orders (
                            intent_id, signal_key, role, inst_id, cl_ord_id, ord_id,
                            side, pos_side, ord_type, td_mode, px, sz, filled_sz, avg_px,
                            exchange_state, last_error_code, last_error_msg, created_at_ts, updated_at_ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            intent_id,
                            signal_key,
                            str(initial_order.get("role", "ENTRY")),
                            str(initial_order["inst_id"]),
                            str(initial_order["cl_ord_id"]),
                            initial_order.get("ord_id"),
                            str(initial_order["side"]),
                            initial_order.get("pos_side"),
                            str(initial_order["ord_type"]),
                            str(initial_order.get("td_mode", "isolated")),
                            initial_order.get("px"),
                            str(initial_order["sz"]),
                            str(initial_order.get("filled_sz", "0")),
                            initial_order.get("avg_px"),
                            str(initial_order.get("exchange_state", "submitting")),
                            initial_order.get("last_error_code"),
                            initial_order.get("last_error_msg"),
                            ts_int,
                            ts_int,
                        ),
                    )
                event_type = "INTENT_APPROVED" if final_status in SLOT_HOLDING_STATUSES else "INTENT_REJECTED"
                conn.execute(
                    """
                    INSERT INTO execution_decisions (
                        intent_id, signal_key, event_type, status, reason_code, details_json, ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        intent_id,
                        signal_key,
                        event_type,
                        final_status,
                        final_reason,
                        json.dumps(details_payload, sort_keys=True) if details_payload else None,
                        ts_int,
                    ),
                )
                created_row = conn.execute(
                    "SELECT * FROM execution_intents WHERE id = ?;",
                    (intent_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return _row_to_intent(created_row), True
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def evaluate_closed_candle(
        self,
        asset: str,
        timeframe: str,
        candle_ts: int,
        validity_status: Optional[str],
        now_ts: int,
        candle_ohlc: Optional[tuple[float, float, float, float]] = None,
        sim_cfg: Any = None,
        allowed_statuses: Optional[Sequence[str]] = None,
    ) -> list[ExecutionIntent]:
        """
        Advance active SHADOW/TESTNET intents on a closed candle:
        - SHADOW_PENDING / OPEN_ORDER / PARTIALLY_FILLED: increment wait bars and cancel/request cancel.
        - SHADOW_APPROVED (`now`): when `candle_ohlc` is provided, step self-contained X5DCASimulator.
        Idempotent for repeated calls at the same `candle_ts`.
        """
        self.ensure_initialized()
        asset_norm = str(asset).strip().upper()
        tf_norm = str(timeframe).strip().lower()
        c_ts = int(candle_ts)
        ts_int = int(now_ts)
        is_invalidated = str(validity_status or "").strip().upper() == "INVALIDATED"
        holders_tuple = (
            tuple(str(s) for s in allowed_statuses if str(s))
            if allowed_statuses is not None
            else tuple(sorted(SLOT_HOLDING_STATUSES))
        )
        if not holders_tuple:
            return []
        placeholders = ",".join("?" for _ in holders_tuple)

        updated_intents: list[ExecutionIntent] = []
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                rows = conn.execute(
                    f"""
                    SELECT * FROM execution_intents
                    WHERE asset = ? AND timeframe = ? AND status IN ({placeholders})
                    ORDER BY id ASC;
                    """,
                    (asset_norm, tf_norm, *holders_tuple),
                ).fetchall()

                for row in rows:
                    last_eval = max(int(row["last_evaluated_candle_ts"]), int(row["signal_candle_ts"]))
                    if c_ts <= last_eval:
                        continue

                    cur_status = str(row["status"])
                    intent_id = int(row["id"])
                    signal_key = str(row["signal_key"])
                    bars = int(row["pending_bars_elapsed"])
                    limit = max(1, int(row["pending_bar_limit"]))

                    if cur_status in (
                        IntentStatus.SHADOW_PENDING.value,
                        IntentStatus.OPEN_ORDER.value,
                        IntentStatus.PARTIALLY_FILLED.value,
                    ):
                        is_shadow_pending = (cur_status == IntentStatus.SHADOW_PENDING.value)
                        if not is_shadow_pending and str(row["entry_type"]) != "wait_pullback":
                            continue
                        if is_invalidated:
                            new_status = (
                                IntentStatus.CANCELLED_INVALIDATED.value
                                if is_shadow_pending
                                else IntentStatus.CANCEL_PENDING.value
                            )
                            reason_code = "CANCELLED_INVALIDATED"
                            event_type = "CANCEL_INVALIDATED" if is_shadow_pending else "CANCEL_REQUESTED"
                            new_bars = bars
                            details = {"candle_ts": c_ts, "pending_bars_elapsed": new_bars, "validity_status": validity_status}
                        else:
                            new_bars = bars + 1
                            if new_bars >= limit:
                                new_status = (
                                    IntentStatus.CANCELLED_EXPIRED.value
                                    if is_shadow_pending
                                    else IntentStatus.CANCEL_PENDING.value
                                )
                                reason_code = "CANCELLED_EXPIRED"
                                event_type = "CANCEL_EXPIRED" if is_shadow_pending else "CANCEL_REQUESTED"
                                details = {"candle_ts": c_ts, "pending_bars_elapsed": new_bars, "pending_bar_limit": limit}
                            else:
                                new_status = cur_status
                                reason_code = row["reason_code"]
                                event_type = ""
                                details = {}

                        conn.execute(
                            """
                            UPDATE execution_intents
                            SET status = ?, reason_code = ?, pending_bars_elapsed = ?,
                                last_evaluated_candle_ts = ?, updated_at_ts = ?
                            WHERE id = ?;
                            """,
                            (new_status, reason_code, new_bars, c_ts, ts_int, intent_id),
                        )
                    elif cur_status == IntentStatus.SHADOW_APPROVED.value:
                        if candle_ohlc is None:
                            continue
                        new_shadow_json, close_reason, details = step_shadow_position(
                            row["shadow_pos_json"],
                            _row_to_intent(row),
                            c_ts,
                            candle_ohlc,
                            sim_cfg=sim_cfg,
                        )
                        if close_reason is not None:
                            new_status = IntentStatus.SHADOW_CLOSED.value
                            reason_code = close_reason
                            event_type = "SHADOW_POSITION_CLOSED"
                        else:
                            new_status = IntentStatus.SHADOW_APPROVED.value
                            reason_code = row["reason_code"]
                            event_type = ""
                        conn.execute(
                            """
                            UPDATE execution_intents
                            SET status = ?, reason_code = ?, shadow_pos_json = ?,
                                last_evaluated_candle_ts = ?, updated_at_ts = ?
                            WHERE id = ?;
                            """,
                            (new_status, reason_code, new_shadow_json, c_ts, ts_int, intent_id),
                        )
                    elif cur_status == IntentStatus.FILLED.value:
                        if candle_ohlc is None:
                            continue
                        pos_state = _safe_json_dict(row["position_state_json"]) or {}
                        legacy_c = pos_state.pop("pending_dca_candle", None)
                        candles_q: list[dict[str, Any]] = [
                            dict(c) for c in (pos_state.get("pending_dca_candles") or []) if isinstance(c, dict)
                        ]
                        if isinstance(legacy_c, dict) and not any(int(x.get("ts", 0)) == int(legacy_c.get("ts", 0)) for x in candles_q):
                            candles_q.append(dict(legacy_c))
                        if not any(int(x.get("ts", 0)) == c_ts for x in candles_q):
                            candles_q.append(
                                {
                                    "ts": c_ts,
                                    "open": float(candle_ohlc[0]),
                                    "high": float(candle_ohlc[1]),
                                    "low": float(candle_ohlc[2]),
                                    "close": float(candle_ohlc[3]),
                                }
                            )
                        pos_state["pending_dca_candles"] = sorted(candles_q, key=lambda x: int(x.get("ts", 0)))
                        new_status = cur_status
                        reason_code = row["reason_code"]
                        event_type = ""
                        details = {}
                        conn.execute(
                            """
                            UPDATE execution_intents
                            SET position_state_json = ?, last_evaluated_candle_ts = ?, updated_at_ts = ?
                            WHERE id = ?;
                            """,
                            (json.dumps(pos_state, sort_keys=True), c_ts, ts_int, intent_id),
                        )
                    else:
                        continue

                    if event_type:
                        conn.execute(
                            """
                            INSERT INTO execution_decisions (
                                intent_id, signal_key, event_type, status, reason_code, details_json, ts
                            ) VALUES (?, ?, ?, ?, ?, ?, ?);
                            """,
                            (
                                intent_id,
                                signal_key,
                                event_type,
                                new_status,
                                reason_code,
                                json.dumps(details, sort_keys=True),
                                ts_int,
                            ),
                        )

                    refreshed = conn.execute(
                        "SELECT * FROM execution_intents WHERE id = ?;",
                        (intent_id,),
                    ).fetchone()
                    if refreshed is not None:
                        updated_intents.append(_row_to_intent(refreshed))

                conn.execute("COMMIT;")
                return updated_intents
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def close_shadow_intent(
        self,
        signal_key: str,
        reason: str,
        now_ts: int,
    ) -> Optional[ExecutionIntent]:
        """SHADOW-only helper to release a SHADOW slot (never touches TESTNET/LIVE intents)."""
        self.ensure_initialized()
        shadow_tuple = _SHADOW_SLOT_HOLDING_STATUSES
        placeholders = ",".join("?" for _ in shadow_tuple)
        ts_int = int(now_ts)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    f"SELECT * FROM execution_intents WHERE signal_key = ? AND status IN ({placeholders});",
                    (signal_key, *shadow_tuple),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None

                intent_id = int(row["id"])
                conn.execute(
                    f"""
                    UPDATE execution_intents
                    SET status = ?, reason_code = ?, updated_at_ts = ?
                    WHERE id = ? AND status IN ({placeholders});
                    """,
                    (IntentStatus.SHADOW_CLOSED.value, reason, ts_int, intent_id, *shadow_tuple),
                )
                conn.execute(
                    """
                    INSERT INTO execution_decisions (
                        intent_id, signal_key, event_type, status, reason_code, details_json, ts
                    ) VALUES (?, ?, 'SHADOW_TRACK_CLOSED', ?, ?, ?, ?);
                    """,
                    (
                        intent_id,
                        signal_key,
                        IntentStatus.SHADOW_CLOSED.value,
                        reason,
                        json.dumps({"reason": reason}, sort_keys=True),
                        ts_int,
                    ),
                )
                refreshed = conn.execute(
                    "SELECT * FROM execution_intents WHERE id = ?;",
                    (intent_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return _row_to_intent(refreshed) if refreshed is not None else None
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()
