# TASK — Phase 5 (`9bf58a4..HEAD`): Thay Thế Hiển Thị Paper Simulator Bằng Dữ Liệu Thực Tế Từ OKX Private API

## Mục tiêu & Phạm vi
Ở chế độ `EXECUTION_MODE=LIVE` (armed) và `TESTNET`, loại bỏ hoàn toàn việc hiển thị số liệu & bảng 5 lệnh giả lập Paper Simulator trên Dashboard (`g4mp4j.bot-keep.xyz`), thay bằng **100% dữ liệu đo thực tế từ OKX V5 Private API + `execution_*.db`** (vị thế mở, lệnh Limit/Conditional TP/SL đang treo, lịch sử vị thế đã đóng, KPI thực tế và Equity Curve theo USDT). Giữ nguyên hành vi cũ cho `OFF` / `SHADOW` / unarmed `LIVE` để bảo toàn tương thích ngược.

---

## Yêu cầu chi tiết (Đánh mã R1..R4 để Auditor trích dẫn)

### `[R1]` Mở rộng OKX Private API Read-Only (`execution/okx_private.py`)
- Thêm `OKXPrivateClient.get_positions_history(inst_type="SWAP", inst_id=None, limit=100) -> OKXApiResponse`:
  - Gọi `GET /api/v5/account/positions-history` với `instType`, `limit` (clamp `1..100`), tùy chọn `instId`.
  - Xác thực envelope trả về (`resp.data` là `list` các `Mapping`; nếu sai trả `_invalid_envelope(resp.http_status, "INVALID_POSITIONS_HISTORY_DATA")`).
  - Dùng chung ký HMAC, header `x-simulated-trading` theo mode và `redact_okx_secrets()`.

### `[R2]` Cache Snapshot Thực Tế & Tổng Hợp KPI Trong `ExecutionManager` (`execution/store.py`, `execution/manager.py`)
- `execution/store.py`: bổ sung các hàm **strictly read-only** (`_connect_readonly()`, không tạo DB, không ghi WAL/metadata):
  - `list_recent_intents_ro(limit=50)`
  - `list_intents_by_statuses_ro(statuses)`
  - `list_orders_ro(signal_keys=None)`
  - `list_all_intents_ro()`
- `execution/manager.py`:
  - Cache in-memory read-only trong `__init__`: `_last_exchange_positions`, `_last_exchange_pending_orders`, `_last_exchange_closed_positions`, `_last_reconcile_ts`, `_last_pos_history_fetch_ts`, `_last_in_use_margin_usdt`, `_last_unrealized_pnl_usdt`, `_pos_history_refresh_sec = 60.0`.
  - Trong `_reconcile_exchange_locked()`:
    - Sau Step 3 & Step 4 (khi đã có snapshot cuối `pos_resp`, `pend_resp`, `algo_resp`, `bal_resp`), chuẩn hóa và cập nhật cache vị thế mở (`abs(pos) > 0`), lệnh Limit & Conditional đang treo, `unrealized_pnl_usdt`, `in_use_margin_usdt` (ưu tiên `frozenBal` của USDT nếu có/hợp lệ, fallback tổng `margin` các vị thế mở), và `_last_reconcile_ts`.
    - Gọi `get_positions_history(inst_type="SWAP", limit=100)` với throttle **60 giây** (hoặc gọi ngay khi `closed_positions > 0` / lần đầu chưa fetch). Lỗi mạng/API chỉ log warning (redacted) và giữ cache cũ — **tuyệt đối không** set `all_verified = False`, không raise, không cản trở cancel/TP/BE_SL/cleanup.
  - Bổ sung vào `get_status_summary()`: `max_active_positions`, `last_reconcile_ts`, `in_use_margin_usdt`, `unrealized_pnl_usdt`, `open_positions_count`, `open_orders_count`.
  - Thêm `get_live_dashboard_snapshot(asset="ALL", timeframe="ALL", direction="ALL", limit=50) -> dict[str, Any]`:
    - Bắt buộc qua `_verify_db_owner_for_hook()` (fail-closed khi sai/chưa xác minh owner, không đọc DB ngoại lai).
    - Đọc intent/order bằng các hàm `_ro` của store.
    - Ghép vị thế mở OKX với intent `FILLED`/`PARTIALLY_FILLED` trong DB để bổ sung `timeframe`, `signal_key`, `dca_count`, `be_sl_active`, `be_sl_price`, `tp_orders_count`, `tp_prices`, `tracked` (`False` = `DRIFT`).
    - Ghép lệnh chờ OKX với `execution_orders` qua `cl_ord_id` để gắn `role` (`ENTRY`, `DCA_*`, `TP*`, `BE_SL`, hoặc `UNTRACKED`).
    - Ghép best-effort `positions-history` với `CLOSED_EXCHANGE` intent cùng `(asset, direction)` để gắn `timeframe`/`signal_key`.
    - Tính **KPI đo thực tế 100% từ OKX**: `wallet` toàn tài khoản (`total_equity`, `free_cash`, `locked_margin`, `unrealized_pnl`, `min_equity_usdt`, `equity_floor_breached`), và `metrics` theo bộ lọc (`net_pnl_usdt`, `total_fees_paid`, `net_fees_usdt`, `avg_roi_margin_pct`, `liquidated_count`, `pending_expired_count`, `win_count`, `loss_count`, `closed_count`, `win_rate_pct`, `profit_factor`, `expectancy_usdt`, `max_drawdown_usdt`, `entry_fill_rate_pct`, `equity_curve_usdt`, `sample_size_warning`).

### `[R3]` API Endpoint & Bỏ Hiển Thị Paper Simulator Trên Dashboard (`engine.py`)
- `DashboardServer.handle_performance()`:
  - Đọc thêm query param `direction` (`ALL` / `BUY` / `SELL`).
  - Khi `exec_mgr is not None and exec_mgr.is_exchange_mode`: trả trực tiếp `exec_mgr.get_live_dashboard_snapshot(...)` (`tracking_mode = "exchange_live"` hoặc `"exchange_testnet"`), **không** trả dòng lệnh Paper Simulator.
  - Khi `OFF` / `SHADOW` / unarmed `LIVE`: giữ nguyên phản hồi cũ (`paper_forward_test`).
- `HTML_DASHBOARD`:
  - Giữ toàn bộ nhãn HTML tĩnh mà `test_render_dashboard_html_x5dca_labels_and_no_legacy_sl` kiểm tra.
  - Thêm `escapeHtml(val)` và escape mọi chuỗi động render qua `innerHTML` (chống XSS).
  - Trong `updateDashboard()`: khi `LIVE` armed hoặc `TESTNET`, cập nhật KPI ví (`Total Equity`, `Free Cash`, `Locked/In use`, `Unrealized`) **chỉ từ `execution_summary`** (không ghi đè bằng `tracker_summary` của Paper). Hiển thị `Slots active: X / max_active_positions` và thời gian đồng bộ UTC trong banner.
  - Trong `renderPerformance()`: khi `tracking_mode` là `exchange_live` / `exchange_testnet`:
    - Ẩn disclaimer Paper, bộ lọc `Độ tin cậy`, và bảng `#paperTracksSection`.
    - Hiển thị badge thông tin OKX API thực tế (tối đa 100 vị thế đã đóng gần nhất) + cảnh báo đỏ `#liveDriftAlert` khi có `halted_assets`.
    - Hiển thị KPI thực & SVG Equity Curve theo **USDT**.
    - Hiển thị **3 bảng dữ liệu thực tế**: (1) Vị thế đang mở trên OKX, (2) Lệnh chờ & TP/SL đang treo trên OKX, (3) Lịch sử vị thế đã đóng trên OKX.
    - Truyền `direction` trong `fetchPerformanceData()`.

### `[R4]` Kiểm thử (`test_execution_phase5_dashboard.py`)
- Test `get_positions_history()` (LIVE/TESTNET header, limit clamp, invalid envelope, redaction).
- Test caching trong `_reconcile_exchange_locked()` (3 vị thế `ETH`/`CL`/`XAU`, 9 lệnh treo gồm 8 limit TP + 1 BE SL, `frozenBal`, throttle 60s, refresh ngay khi `closed_positions > 0`, soft-fail không làm fail reconcile).
- Test `get_live_dashboard_snapshot()` (KPI USDT, enrichment DB, phát hiện `DRIFT`, bộ lọc `asset`/`timeframe`/`direction`, fail-closed khi sai owner DB).
- Test `DashboardServer.handle_performance()` & `handle_snapshot()` ở `LIVE` (0 dòng Paper, đúng 3 vị thế OKX) và `OFF` (giữ nguyên Paper).
- Test kiểm tra cú pháp JS (`node --check` nếu có `node`) và sự hiện diện của `escapeHtml` + các ID bảng OKX thực tế.

---

## Bất biến Kiến trúc (Invariants)
1. 100% Read-Only đối với dữ liệu bổ sung: không đổi logic đặt/hủy lệnh, sizing, DCA, TP, BE SL.
2. Không sửa `x5dca_simulation.py`, schema/migration DB, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, hay `.env`.
3. Mọi lỗi từ `positions-history` chỉ soft-fail (không cản trở reconcile/cancel/TP/BE_SL/cleanup).
4. Escape HTML chống XSS cho mọi dữ liệu động từ API/DB; redact secret OKX trong mọi log/error.
5. Chế độ `OFF` / `SHADOW` / unarmed `LIVE` giữ nguyên hành vi cũ.

---

## Non-Goals
- Không gọi API đặt/hủy lệnh lên OKX thật.
- Không phân trang vượt quá 100 lệnh lịch sử đóng của OKX ở Phase này.
- Không chạy `git push`.

---

## Definition of Done
1. Đáp ứng 100% `[R1]`–`[R4]` và mọi Invariants.
2. `python -m pytest -q` pass 100% (`332` tests cũ + toàn bộ tests mới, `0` failed, `0` skipped).
3. `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` trả mã `0`.
4. `handoff/AUDIT.md` do **Codex CLI** review độc lập đạt `VERDICT: APPROVED`.
