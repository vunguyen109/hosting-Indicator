# REPORT (Executor — Round 3)

## Đã làm
Đã khắc phục toàn bộ **2/2 Blocker**, **6/6 Major** và **1/1 Minor** từ `handoff/AUDIT.md` (Round 2) cùng đầy đủ tiêu chí `[R1]`–`[R6]` trong `handoff/TASK.md`:

- **[Blocker 1] Cô lập DB/State khỏi production trong `test_engine.py` & `IndicatorOrchestrator`**:
  - Tại đầu `test_engine.py`, chuyển hướng `CONFIG["TRACKER_DB_PATH"]` và `CONFIG["state_file"]` sang `tempfile.TemporaryDirectory` riêng của phiên test (kèm `atexit.cleanup`) trước khi bất kỳ `IndicatorOrchestrator()` nào được khởi tạo.
  - Bổ sung tham số tùy chọn tương thích ngược `tracker_db_path: Optional[str] = None` và `outcome_tracker: Optional[SignalOutcomeTracker] = None` cho `IndicatorOrchestrator.__init__()`, đồng thời cập nhật `test_r6_10`, `test_r6_11`, `test_r6_13` truyền `outcome_tracker` / `tracker_db_path` tạm trực tiếp.
- **[Blocker 2] Bảo toàn khởi tạo an toàn khi SQLite chỉ đọc (`migrate_deprecated_timeframe_trades`)**:
  - Đưa bước cập nhật đóng các track deprecated (`15m`/`15min`) vào **bên trong transaction `BEGIN IMMEDIATE` của `SignalOutcomeTracker._init_db()`** trước `COMMIT`, và bảo vệ lời gọi hậu khởi tạo `migrate_deprecated_timeframe_trades()` trong `IndicatorOrchestrator.__init__()` chỉ chạy khi `outcome_tracker._init_ok` là `True` trong khối `try...except` (đặt `_init_ok = False` nếu lỗi). Khi DB trở lại quyền ghi, `_ensure_initialized()` tự động chạy lại toàn bộ khởi tạo + migration an toàn trước khi cho phép xử lý nến.
- **[Major 1] `[R3][R6][Invariant 3]` Đồng nhất thứ tự live (`_process_asset_close`) và replay (`_replay_synced_and_backfill_portfolio`)**:
  - Trong cả `_replay_synced_and_backfill_portfolio()` và `_process_asset_close()`, chuẩn hóa thứ tự thực thi tại cùng một timestamp đóng nến: luôn xử lý các vị thế đang mở/thoát (`open`, `partial_tp1`, `partial_tp2`) **trước** các lệnh `pending_entry` theo `(asset_rank, TIMEFRAME_ORDER)`.
  - Trong `_replay_synced_and_backfill_portfolio()`, hợp nhất trực tiếp các nến phần đuôi chưa đồng bộ (`unsynced_by_ts`) vào cùng dòng thời gian `all_timeline_ts` với phần nến đồng bộ (`portfolio_bars_by_ts`) để nến đuôi đủ điều kiện của một asset luôn khớp/hết hạn đúng timestamp T trước khi vị thế ở asset khác đóng ở T+1h (giữ nguyên nguyên tắc MTF khi phát advice mới).
- **[Major 2] `[R5]` So sánh timestamp giá mark giữa `DashboardServer` và `SignalOutcomeTracker`**:
  - Thêm `DashboardServer._collect_latest_mark_prices_with_ts()` trả về cả giá đóng mới nhất lẫn `ts` của nến tương ứng, và truyền `mark_price_timestamps` vào `get_summary()` / `get_metrics()` tại `handle_snapshot()` và `handle_performance()`.
  - `get_metrics()` chỉ áp dụng mark từ `DashboardServer` cho mỗi asset khi `buf_ts >= self._latest_mark_ts[asset]`, không bao giờ ghi đè mark mới hơn của tracker bằng giá buffer cũ hơn (và vẫn ưu tiên override trực tiếp khi caller truyền `mark_prices` không kèm `mark_price_timestamps`).
- **[Major 3] `[R5][Invariant 2]` Đọc metrics trong một WAL snapshot read transaction duy nhất**:
  - `get_metrics()` mở `with self._get_connection(isolation_level=None) as conn:` và thực thi `BEGIN;` trước câu `SELECT` đầu tiên, bao bọc 3 truy vấn (`rows` có filter, `tracker_meta('x5dca_free_cash')`, và `wallet_open_rows` toàn danh mục) trong cùng một MVCC WAL snapshot rồi `COMMIT;` ở `finally`.
- **[Major 4] `[R3][R4]` Fail-closed khi khôi phục vị thế đang hoạt động (`_load_active_tracks`)**:
  - `_load_active_tracks()` khôi phục đầy đủ các cột định danh và X5-DCA từ cột SQL với fallback từ `payload_json` (kể cả khi `payload_json = '{}'`). Nếu `payload_json` bị hỏng cú pháp hoặc thiếu các trường cốt lõi bắt buộc, `_load_active_tracks()` dừng lại và trả về `False` (`_init_ok = False`), chặn hoàn toàn việc mở lệnh trùng hoặc ghi đè ví.
- **[Major 5] `[R2][R3][Invariant 1]` Single Source of Truth độ chính xác giá TP (`calc_tp_price`)**:
  - Đặt phương thức tĩnh `X5DCASimulator.calc_tp_price()` và `calc_tp_target()` trong `x5dca_simulation.py` kèm `SimConfig.TP_PRICE_DECIMALS: Optional[int] = None` (mặc định `None` giữ nguyên độ chính xác của `test_x5dca_simulation.py`, còn `build_x5dca_sim_config()` gán `CONFIG["X5DCA_TP_PRICE_DECIMALS"] = 4`).
  - Dùng chung `X5DCASimulator.calc_tp_price()` cho cả 3 nhánh gap/intrabar trong `X5DCASimulator.step_candle()`, `calc_x5dca_tp_levels()`, `ConfluenceDecisionEngine.decide()`, `make_advice()` và `SignalOutcomeTracker._build_track_tp_levels()`.
- **[Major 6] `[REGRESSION]` Phân biệt kết thúc fixture vs hết hạn 5 nến chờ trong `_simulate_fixed_atr_geometry_entry`**:
  - `_simulate_fixed_atr_geometry_entry()` chỉ đánh dấu `"pending_expired": True` khi đã quan sát đủ `pending_limit` (5 nến) chưa khớp; khi hết dữ liệu fixture sớm (`0`..`4` nến), trả về `TrackStatus.PENDING_ENTRY.value` với `"pending_expired": False`, giữ `pending_expired_count = 0`.
- **[Minor 1] `[DoD]` Làm rõ vị trí trường SQL vs `payload_json`**:
  - Bảng SQL `signal_tracks` lưu 31 cột bổ sung + 22 cột lõi (`stop_loss` cho phép `NULL`, các cột sổ cái X5-DCA gồm `avg_entry`, `qty`, `ladder_base_qty`, `initial_notional`, `current_notional`, `initial_margin`, `margin_balance`, `total_dca_margin_added`, `dca_count`, `last_dca_candle_ts`, `dca_trigger_reset`, `sl_active`, `sl_price`, `gross_realized_pnl`, `fees_paid`, `forfeited_margin`, `margin_refund`, `insurance_deficit`, `net_pnl_usdt`, `roi_margin_pct`, `funding_net`, `dca_trigger_price`, `liquidation_proxy_price`).
  - Thuộc tính `tp_hit_flags` là trường trên dataclass `SignalTrack` và được serialize/restore qua `payload_json` (cùng `tp1_hit_at_ts`, `tp2_hit_at_ts`, `tp3_hit_at_ts`), không phải cột SQL riêng lẻ.
  - Tham số `CONFIG` X5-DCA đầy đủ gồm: `ENABLE_X5_DCA`, `ENABLE_TP1_BREAKEVEN_SL`, `X5DCA_INITIAL_EQUITY`, `X5DCA_LEVERAGE`, `X5DCA_INITIAL_MARGIN_PCT`, `X5DCA_MAX_ACTIVE_POSITIONS`, `X5DCA_DCA_MARGIN_LOSS_TRIGGER`, `X5DCA_DCA_NOTIONAL_PCT`, `X5DCA_DCA_SLIPPAGE`, `X5DCA_TAKER_FEE`, `X5DCA_MAKER_FEE`, `X5DCA_SL_SLIPPAGE`, `X5DCA_LIQ_SLIPPAGE`, `X5DCA_LIQ_BUFFER`, `X5DCA_TP_TIERS`, `X5DCA_TP_PCTS`, `X5DCA_TP_PRICE_DECIMALS = 4`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- **Đường khởi tạo & Migration DB**: Rà soát đồng bộ `SignalOutcomeTracker._init_db()`, `_load_active_tracks()`, `_ensure_initialized()`, `migrate_deprecated_timeframe_trades()` và `IndicatorOrchestrator.__init__()`.
- **Thứ tự Live vs Replay đa tài sản & MTF**: Rà soát đồng bộ giữa `_process_asset_close()` và `_replay_synced_and_backfill_portfolio()` (cả phần đồng bộ lẫn `unsynced_by_ts`), xác minh trên `test_r6_13`.
- **Độ chính xác ngưỡng TP & Snapshot API**: Rà soát đồng bộ `X5DCASimulator.step_candle()`, `calc_x5dca_tp_levels()`, `get_metrics()`, `get_performance_summary()`, `get_summary()`, `DashboardServer.handle_snapshot()`, `DashboardServer.handle_performance()`.
- Đã pass toàn bộ Pre-Audit Gate (`test_x5dca_simulation.py`, full `pytest -q`, `git diff --check`) trước khi commit Round 3.

## File đã thay đổi
- `x5dca_simulation.py`
- `test_x5dca_simulation.py`
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m py_compile engine.py x5dca_simulation.py test_engine.py test_x5dca_simulation.py`:
  - Kết quả: exit code `0`.
- `python -m pytest test_x5dca_simulation.py -q`:
  - Kết quả: `13 passed in 0.04s` (exit code `0`, 0 failed, 0 skipped).
- `python -m pytest -q`:
  - Kết quả: `220 passed in 79.15s (0:01:19)` (exit code `0`, 0 failed, 0 skipped).
- `git diff --check -- x5dca_simulation.py test_x5dca_simulation.py engine.py test_engine.py`:
  - Kết quả: exit code `0` (chỉ có warning LF/CRLF từ git trên `x5dca_simulation.py`, không có lỗi khoảng trắng).

## Chưa làm / hạn chế / chưa test
- Không chỉnh sửa `render_dashboard_html` / HTML/JS Dashboard và Discord templates (thuộc `Non-Goals`, tách sang `handoff/TASK_NEXT_X5DCA_UI.md`).

## Câu hỏi cho người giám sát
- Không có.
