# REPORT (Executor)

## Đã làm
- **`[R1]` OKX Private API Read-Only (`execution/okx_private.py`)**
  - Thêm `OKXPrivateClient.get_positions_history(inst_type="SWAP", inst_id=None, limit=100)` gọi `GET /api/v5/account/positions-history`, clamp `limit` vào `1..100`, validate envelope trả về (`list` các `Mapping`), dùng chung cơ chế ký HMAC, header `x-simulated-trading` theo mode và `redact_okx_secrets()`.
- **`[R2]` Cache Snapshot OKX Thực Tế & Tổng Hợp KPI (`execution/store.py`, `execution/manager.py`)**
  - `execution/store.py`: bổ sung 4 helper strictly read-only (`_connect_readonly()`, không tạo DB, không ghi WAL/metadata): `list_recent_intents_ro()`, `list_all_intents_ro()`, `list_intents_by_statuses_ro()`, `list_orders_ro()`.
  - `execution/manager.py`:
    - Thêm cache in-memory read-only trong `__init__` (`_last_exchange_positions`, `_last_exchange_pending_orders`, `_last_exchange_closed_positions`, `_last_reconcile_ts`, `_last_pos_history_fetch_ts`, `_pos_history_fetched_once`, `_last_in_use_margin_usdt`, `_last_unrealized_pnl_usdt`, `_pos_history_refresh_sec = 60.0`).
    - Thêm các helper chuẩn hóa: `_parse_ms_int`, `_fmt_utc_ms`, `_dec_to_float`, `_dec_to_plain_or_none`, `_extract_usdt_frozen_bal`, `_normalize_exchange_positions`, `_normalize_exchange_orders`, `_normalize_closed_positions`.
    - Cập nhật `_reconcile_exchange_locked()`: lưu cache vị thế mở (`abs(pos) > 0`), lệnh Limit & Conditional đang treo, `unrealized_pnl_usdt`, `in_use_margin_usdt` (ưu tiên `frozenBal`, fallback tổng `margin` vị thế mở), `_last_reconcile_ts`; gọi `get_positions_history()` theo throttle 60s (hoặc ngay khi `closed_positions > 0` / lần đầu chưa fetch) theo chế độ **soft-fail** (chỉ log warning đã redact, giữ cache cũ, không set `all_verified = False`).
    - Bổ sung vào `get_status_summary()`: `max_active_positions`, `last_reconcile_ts`, `in_use_margin_usdt`, `unrealized_pnl_usdt`, `open_positions_count`, `open_orders_count` (và trả `None` cho `open_positions_count` / `open_orders_count` khi fail-closed do DB sai/chưa xác minh owner).
    - Thêm `get_live_dashboard_snapshot(asset="ALL", timeframe="ALL", direction="ALL", limit=50)` qua cổng `_verify_db_owner_for_hook()` (trả payload degraded `summary_available=False` khi sai owner hoặc lỗi đọc DB thay vì đánh dấu sai `DRIFT`), ghép dữ liệu intent/order từ DB (`timeframe`, `signal_key`, `dca_count`, `be_sl_active`, `be_sl_price`, `tp_orders_count`, `tp_prices`, `role`, `tracked`/`DRIFT`), áp lọc `asset`/`timeframe`/`direction`, và tính bộ KPI thực tế theo USDT (`net_pnl_usdt`, `total_fees_paid`, `net_fees_usdt`, `avg_roi_margin_pct`, `liquidated_count`, `pending_expired_count`, `win_count`, `loss_count`, `closed_count`, `win_rate_pct`, `profit_factor`, `expectancy_usdt`, `max_drawdown_usdt`, `entry_fill_rate_pct`, `equity_curve_usdt`, `sample_size_warning`).
- **`[R3]` API & Giao Diện Dashboard (`engine.py`)**
  - `DashboardServer.handle_performance()`: đọc thêm `direction` (`ALL`/`BUY`/`SELL`). Khi `exec_mgr is not None and exec_mgr.is_exchange_mode`, trả trực tiếp `exec_mgr.get_live_dashboard_snapshot(...)` (HTTP `503` khi `summary_available=False`, `recent_tracks=[]` — 0 dòng Paper Simulator). Khi `OFF`/`SHADOW`/unarmed `LIVE`, giữ nguyên phản hồi Paper cũ.
  - `HTML_DASHBOARD`: giữ nguyên toàn bộ nhãn tĩnh phục vụ `test_render_dashboard_html_x5dca_labels_and_no_legacy_sl`; thêm `escapeHtml()`; thêm `#liveExchangeInfoBar`, `#liveDriftAlert`, 3 bảng OKX thực tế (`#liveOpenPositionsSection`, `#liveOpenOrdersSection`, `#liveClosedPositionsSection`), `#paperTracksSection` (ẩn trong exchange mode), `#perfConfFilterGroup` (ẩn trong exchange mode), `#equityChartTitle`/`#equityChartAxisHint`, và `renderEquitySvgUsdt()`.
  - `updateDashboard()`: khi `LIVE` armed hoặc `TESTNET`, cập nhật KPI ví (`Total Equity`, `Free Cash`, `In use`, `Floating PnL`) chỉ từ `execution_summary`, không gọi `renderAccountWalletSummary(data.tracker_summary)`.
  - `fetchPerformanceData()`: chỉ gắn query param `direction` khi `perfFilters.dir !== 'ALL'` để giữ tương thích hoàn toàn với test out-of-order Node mock cũ (`test_round3_audit_fixes_regression`).
- **`[R4]` Kiểm thử (`test_execution_phase5_dashboard.py`)**
  - Thêm 4 test phủ `get_positions_history()` (LIVE/TESTNET headers, limit clamp, malformed envelope, secret redaction), caching 3 vị thế (`ETH`/`CL`/`XAU`) + 9 lệnh treo (8 `TP*_G0` limit + 1 `BE_SL` conditional) + throttle 60s + soft-fail + KPI USDT + lọc `asset`/`direction`, phát hiện `DRIFT` + `/api/performance` `LIVE` vs `OFF` + cô lập DB sai owner, và kiểm tra `escapeHtml` + ID bảng + `node --check` cho JS nhúng.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã rà soát đồng bộ toàn bộ điểm đọc DB của Dashboard (`get_status_summary`, `get_live_dashboard_snapshot`) đều đi qua `_verify_db_owner_for_hook()` và các helper `_ro` (không tạo DB, không ghi WAL, fail-closed `summary_available=False` khi sai owner hoặc lỗi đọc DB).
- Đã rà soát cả `updateDashboard()` (`/api/snapshot`) và `renderPerformance()` (`/api/performance`) để đảm bảo chế độ `LIVE`/`TESTNET` tuyệt đối không bị ghi đè số dư hay bảng lệnh bởi Paper Simulator.
- Đã pass Pre-Audit Gate: `python -m pytest -q` đạt `336 passed in 112.60s (0:01:52)`, `0 failed`, `0 skipped`; `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` trả mã `0`.

## File đã thay đổi
- `execution/okx_private.py`
- `execution/store.py`
- `execution/manager.py`
- `engine.py`
- `test_execution_phase5_dashboard.py` (mới)
- `handoff/TASK.md`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q` → `336 passed in 112.60s (0:01:52)` (exit code `0`, `0` failed, `0` skipped).
- `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` → exit code `0`.
- Không đọc/in/commit `.env` hay secret; không sửa `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, hay schema/migration DB; chưa chạy `git push`.

## Chưa làm / hạn chế / chưa test
- `positions-history` chỉ lấy tối đa 100 vị thế đã đóng gần nhất (theo Non-Goals Phase 5).
- Chưa test kết nối trực tiếp tới tài khoản OKX LIVE từ môi trường test offline.

## Câu hỏi cho người giám sát
- Không có.
