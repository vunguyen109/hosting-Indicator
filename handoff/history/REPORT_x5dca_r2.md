# REPORT (Executor — Round 2)

## Đã làm
Đã khắc phục toàn bộ **3/3 Blocker**, **12/12 Major** và **1/1 Minor** từ `handoff/AUDIT.md` (Round 1) cùng các hạng mục `[R1]`–`[R6]` trong `handoff/TASK.md`:

- **[Blocker 1] `[R4]` Atomic SQLite Migration Transaction (`engine.py`)**:
  - `_init_db()` sử dụng `_get_connection(isolation_level=None)` và mở `BEGIN IMMEDIATE` sau `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;`, gộp toàn bộ `DROP TABLE IF EXISTS signal_tracks`, tạo lại schema/index và ghi `tracker_meta` (`x5dca_free_cash`, `x5dca_v2_migration_done`) vào **cùng 1 transaction**. Nếu lỗi phát sinh trước `COMMIT`, `ROLLBACK` hoàn tác cả `DROP TABLE` lẫn metadata và chỉ cập nhật `self.free_cash` sau khi `COMMIT` thành công.
- **[Blocker 2] `[R4]` Fail-Closed Startup & Retry (`engine.py`)**:
  - Bổ sung `_init_ok` và `_ensure_initialized()` kiểm tra cả `_init_db()` lẫn `_load_active_tracks()`. Khi khởi tạo hoặc tải lại DB thất bại, `process_closed_candle()`, `maybe_create_track()`, và `backfill_active_tracks()` từ chối xử lý nến / ghi DB (không bao giờ ghi đè `x5dca_free_cash = 100.0` lên số dư đã commit) và tự động retry phục hồi khi DB hoạt động trở lại.
- **[Blocker 3] `[R3]` Bảo vệ giá mở / OHLC bằng `0` hoặc `non-finite` (`engine.py`, `x5dca_simulation.py`)**:
  - `process_closed_candle()` xác thực 4 giá OHLC (`math.isfinite(v) and v > 0.0`) và `actual_entry > 0.0` trước khi thay đổi `last_evaluated_candle_ts`, `pending_bars_elapsed` hoặc ví `free_cash`.
  - `X5DCASimulator.open_position()` và `X5DCASimulator.step_candle()` kiểm tra giá hợp lệ hữu hạn dương, từ chối/bỏ qua an toàn với log `REJECTED_INVALID_PRICE` / `IGNORED_INVALID_CANDLE` thay vì ném `ZeroDivisionError`.
- **[Major 1] `[R3][R6][Invariant 3]` Chronological Portfolio Replay (`engine.py`)**:
  - Tách helper dùng chung `_replay_synced_and_backfill_portfolio()` cho cả `_init_buffers()` và `reload_asset_buffers()` (giữ `_replay_synced_and_backfill_asset()` là wrapper 1 asset). Trộn sự kiện toàn danh mục theo `ts_step` tăng dần (giữ nguyên rule MTF từng asset), xử lý các vị thế đang mở/thoát lệnh trước lệnh `PENDING_ENTRY` cùng timestamp theo thứ tự chuẩn hóa `(asset_rank, tf_rank)` và sắp xếp chronological cả phần `unsynced_events` đuôi.
- **[Major 2] `[R5]` Truyền `mark_prices` & Cache Key Invalidation (`engine.py`)**:
  - `SignalOutcomeTracker` lưu `_latest_mark_prices` theo từng `ts` nến đóng, tự động vô hiệu hóa cache khi mark thay đổi và key `_cached_metrics_key` theo tập `mark_prices` hiệu lực.
  - `DashboardServer._collect_latest_mark_prices()` lấy giá mới nhất từ `_bufs` / `_latest_indicators` truyền vào `get_summary(mark_prices=...)` tại `handle_snapshot()` và `get_metrics(..., mark_prices=...)` tại `handle_performance()`.
- **[Major 3] `[R5][Invariant 2]` Ví danh mục bất biến dưới bộ lọc thống kê (`engine.py`)**:
  - Trong `get_metrics()`, `locked_margin`, `unrealized_pnl` và `total_equity = db_free_cash + locked_margin + unrealized_pnl` được tính trên **toàn bộ vị thế đang mở (`open`, `partial_tp1`, `partial_tp2`)** trong cùng ảnh chụp SQLite bất kể bộ lọc `asset`/`timeframe`/`confidence`, trong khi các chỉ số giao dịch (`closed_count`, `win_rate`, `expectancy_r`, ...) vẫn áp dụng bộ lọc.
- **[Major 4] `[R5]` Chuẩn hóa `closed_count` (`engine.py`, `test_engine.py`)**:
  - `closed_count` chỉ đếm các trạng thái đóng X5 hợp lệ (`closed_tp3`, `closed_tp`, `closed_sl`, `liquidated`). Tách riêng các bản ghi `expired` đã khớp (do fixture-end MTM close) sang `filled_expired_count` và các bản ghi `ambiguous` cũ sang `ambiguous_count`. Cập nhật assertion trong `test_major4_legacy_ambiguous_missing_bounds_not_fabricated` và các test Q1 tương ứng.
- **[Major 5] `[R5]` Ghi nhận `net_pnl_usdt` đã thực hiện trên lệnh còn mở (`engine.py`)**:
  - `get_metrics()` cộng `net_pnl_usdt` sổ cái trên mọi track đã khớp (`actual_entry is not None`, bao gồm lệnh còn mở sau TP1 và phí vào lệnh), trong khi giữ `win_rate`, `expectancy_r`, `avg_roi_margin_pct` chỉ trên mẫu lệnh đã đóng.
- **[Major 6] `[R2][Invariant 1]` Single Source of Truth thang TP & phân biệt `tp2_price` vs `tp3_price` (`engine.py`)**:
  - Bổ sung `calc_x5dca_tp_levels()` dùng chung cho `ConfluenceDecisionEngine.decide()`, `SignalOutcomeTracker._build_track_tp_levels()`, `make_advice()` và `build_advice_payload()`. Sửa `ConfluenceDecisionEngine.decide()` gán `tp2 = tp_levels_result[1]["price"]` thay vì `tp_levels_result[-1]["price"]` để `tp1_price`, `tp2_price`, `tp3_price` lần lượt tương ứng `1.0%`, `1.5%`, `2.0%`.
- **[Major 7] `[R3][R4]` Bảo toàn `avg_entry` và thang TP sau DCA khi đóng lệnh (`x5dca_simulation.py`, `engine.py`)**:
  - Thêm `Position.last_avg_entry` trong `x5dca_simulation.py` cập nhật tại `execute_dca()` và `close_partial_tp()`. `_apply_x5_position_to_track()` luôn cập nhật `track.avg_entry` và `track.tp_levels` theo `effective_avg` sau DCA ngay cả khi `pos.qty` về `0` trong cùng nến.
- **[Major 8] `[R3]` Bộc lộ log & lý do từ chối DCA thiếu vốn (`engine.py`)**:
  - `process_closed_candle()` trích xuất sự kiện `DCA_REJECTED_INSUFFICIENT_FUNDS` từ `sim.audit_logs`, ghi `logger.warning` kèm `track_id`, `asset`, `timeframe`, `ts` và cập nhật trực tiếp vào `track.result_note`.
- **[Major 9] `[R2]` Kiểm tra `liquidation_proxy_price` ngay cả khi thiếu ATR (`engine.py`)**:
  - `check_advice_validity()` đánh giá điều kiện `INVALIDATED` theo `liquidation_proxy_price` (hoặc fallback `stop_loss`) **trước** khi kiểm tra `atr <= 0` hoặc `reference_price is None`.
- **[Major 10] `[REGRESSION]` `compare_tp_sl_geometries()` phân biệt cấu hình TP/SL (`engine.py`)**:
  - Tách evaluator độc lập `_simulate_fixed_atr_geometry_entry()` cho `mode="fixed_atr"` để mỗi cấu hình (`sl_atr`, `tp1_atr`, `tp2_atr`, `tp1_close_pct`, `tp2_close_pct`) chi phối trực tiếp kết quả mô phỏng Q1 mà không làm thay đổi luồng X5-DCA thuần túy của `SignalOutcomeTracker`; `mode="live_decide"` tiếp tục chạy trên `ConfluenceDecisionEngine` + `SignalOutcomeTracker` với `evaluated_sample_count = closed_count + fixture_expired_count`.
- **[Major 11] `[DoD]` Khớp tên cấu hình, cột DB & khóa trả về trong `REPORT.md`**:
  - Tham số `CONFIG` X5-DCA thực tế: `ENABLE_X5_DCA`, `ENABLE_TP1_BREAKEVEN_SL`, `X5DCA_INITIAL_EQUITY`, `X5DCA_LEVERAGE`, `X5DCA_INITIAL_MARGIN_PCT`, `X5DCA_MAX_ACTIVE_POSITIONS`, `X5DCA_DCA_MARGIN_LOSS_TRIGGER`, `X5DCA_DCA_NOTIONAL_PCT`, `X5DCA_DCA_SLIPPAGE`, `X5DCA_TAKER_FEE`, `X5DCA_MAKER_FEE`, `X5DCA_SL_SLIPPAGE`, `X5DCA_LIQ_SLIPPAGE`, `X5DCA_LIQ_BUFFER`, `X5DCA_TP_TIERS`, `X5DCA_TP_PCTS`.
  - Trường sổ cái trên `SignalTrack` / bảng `signal_tracks`: `avg_entry`, `qty`, `ladder_base_qty`, `initial_notional`, `current_notional`, `initial_margin`, `margin_balance`, `total_dca_margin_added`, `dca_count`, `last_dca_candle_ts`, `dca_trigger_reset`, `sl_active`, `sl_price`, `tp_hit_flags`, `gross_realized_pnl`, `fees_paid`, `forfeited_margin`, `margin_refund`, `insurance_deficit`, `net_pnl_usdt`, `roi_margin_pct`, `funding_net`, `dca_trigger_price`, `liquidation_proxy_price`, `stop_loss` (nullable `None`).
  - Phạm vi khóa trả về của `get_metrics()` / `get_performance_summary()`: bao gồm `total_tracks`, `active_tracks`, `pending_count`, `open_count`, `closed_count`, `filled_expired_count`, `pending_expired_count`, `invalidated_count`, `ambiguous_count`, `liquidated_count`, `free_cash`, `locked_margin`, `unrealized_pnl`, `total_equity`, `net_pnl_usdt`, `total_fees_paid`, `avg_roi_margin_pct`, `dca_triggered_trades`, `total_dca_count`, `tp1_breakeven_sl_count`, `win_rate`, `profit_factor`, `expectancy_r`, v.v.
  - Phạm vi tập con trả về của `get_summary()`: `active_tracks`, `closed_count`, `profit_factor`, `expectancy_r`, `win_rate_pct`, `win_rate`, `free_cash`, `locked_margin`, `unrealized_pnl`, `total_equity`, `net_pnl_usdt`, `liquidated_count`, `sample_size_warning`.
- **[Major 12] `[R6][DoD]` Đạt đủ `13 passed` trong `test_x5dca_simulation.py`**:
  - Bổ sung 5 test có ý nghĩa trong `TestX5DCAEdgeAndVariantCoverage` (`test_dca_trigger_and_fill_slippage_short`, `test_reset_tp_ladder_on_dca_closes_full_qty_and_preserves_last_avg_entry`, `test_tp1_breakeven_sl_gap_and_same_bar_retrace`, `test_slot_limit_concurrent_same_asset_and_insufficient_cash`, `test_invalid_non_positive_or_non_finite_prices_safely_rejected`), nâng tổng số lên **13 test** (`13 passed`).
- **[Minor 1] `[R6]` Sửa nến OHLC hợp lệ trong `test_engine.py`** (`low=80.5, close=80.5` tại `test_r6_3`).

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- **Khởi tạo & migration DB**: rà soát đồng bộ `_init_db()`, `_load_active_tracks()`, `_ensure_initialized()`, `maybe_create_track()`, `process_closed_candle()`, `backfill_active_tracks()` không cho phép ghi ví/track khi DB init lỗi.
- **Replay đa tài sản & live**: rà soát đồng bộ `_init_buffers()`, `reload_asset_buffers()`, `_replay_synced_and_backfill_asset()`, `_replay_synced_and_backfill_portfolio()`, và `backfill_active_tracks()`.
- **Tính toán TP ladder & validity**: rà soát đồng bộ `calc_x5dca_tp_levels()`, `decide()`, `make_advice()`, `build_advice_payload()`, `check_advice_validity()`, `_build_track_tp_levels()`, `_apply_x5_position_to_track()`.
- **Thống kê ví & API**: rà soát đồng bộ `get_metrics()`, `get_performance_summary()`, `get_summary()`, `DashboardServer._collect_latest_mark_prices()`, `handle_snapshot()`, `handle_performance()`.
- Đã pass Pre-Audit Gate (`pytest test_x5dca_simulation.py`, full `pytest -q`, `git diff --check`) với 0 lỗi trước khi nộp báo cáo.

## File đã thay đổi
- `x5dca_simulation.py`
- `test_x5dca_simulation.py`
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest test_x5dca_simulation.py -q`:
  - Kết quả: `13 passed in 0.05s` (exit code `0`, 0 failed, 0 skipped).
- `python -m pytest -q`:
  - Kết quả: `219 passed in 72.59s (0:01:12)` (exit code `0`, 0 failed, 0 skipped).
- `git diff --check -- x5dca_simulation.py test_x5dca_simulation.py engine.py test_engine.py`:
  - Kết quả: exit code `0` (chỉ có warning LF/CRLF từ git trên `x5dca_simulation.py` và `test_x5dca_simulation.py`, không có whitespace error).

## Chưa làm / hạn chế / chưa test
- Không chỉnh sửa `render_dashboard_html` / HTML/JS Dashboard và Discord templates (thuộc `Non-Goals`, tách sang `handoff/TASK_NEXT_X5DCA_UI.md`).

## Câu hỏi cho người giám sát
- Không có.
