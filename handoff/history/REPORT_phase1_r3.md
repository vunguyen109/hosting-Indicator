# REPORT (Executor) — Phase 1 Round 3

## Đã làm
Đã hoàn tất xử lý toàn bộ **6 mục Major** từ `handoff/AUDIT.md` (Round 2):

1. **[engine.py] `[R6]` (`SHADOW_APPROVED` `now` tự quản lý vòng đời đóng độc lập khi không có paper track)**:
   - Tạo `execution/shadow.py` (`step_shadow_position`), sử dụng `X5DCASimulator` (cùng rule X5-DCA + TP1 Breakeven SL từ `ExecutionConfig.to_x5_sim_config()`), lưu trạng thái `shadow_pos_json` trong `execution_intents` (kèm safe `ALTER TABLE` migration trong `execution/store.py`).
   - Khi `_sync_execution_after_closed_candle` nhận nến đóng (`candle_ohlc`) trên luồng tài sản đó, `ExecutionManager.on_closed_candle` tự fill ở nến mở kế tiếp và step `X5DCASimulator` đến khi đóng TP3/SL/Liquidated -> tự động chuyển `SHADOW_CLOSED` và giải phóng slot kể cả khi paper tracker chọn mã khác ở cùng slot cuối.
2. **[engine.py] `[R3]` (Barrier chống nguồn Yahoo `4h` trả muộn làm `1h` thắng sai slot cuối)**:
   - Thêm `_pending_exec_4h_fetches`, `_deferred_exec_batches_by_ts`, `_has_pending_4h_barrier_for_ts` và `_flush_ready_execution_batches` trong `IndicatorOrchestrator`.
   - Khi `_process_portfolio_close` hoãn một luồng Yahoo có `4h` sang `_finalize_late_yahoo_fetch`, đăng ký barrier theo `target_close_ts`. Mọi ứng viên execution cùng mốc đóng được giữ lại ở hàng đợi đến khi fetch `4h` hoàn tất/lỗi/hủy hoặc quá hạn `stale_sec`, bảo đảm `4h` luôn được xét trước `1h` mà không làm trễ luồng nến paper.
3. **[engine.py] `[R6]` (Xả hàng đợi `_deferred_capital_entries_by_ts` theo từng mốc trước nến đóng kế tiếp)**:
   - Tách `async def _flush_deferred_capital_entries_async` (dùng chung `_flush_one_deferred_capital_ts` với đường đồng bộ), gom và chờ ghi batch execution của từng mốc `d_ts` **ngay sau mỗi mốc `d_ts`** trước khi bước sang mốc sau hay nến kế tiếp, áp dụng đồng bộ cả ở `_process_portfolio_close` lẫn `_finalize_late_yahoo_fetch`.
4. **[engine.py] `[R6]` (Lệnh chờ đánh giá vô hiệu hóa theo chính ngưỡng `planned_entry` của intent)**:
   - Trong `_sync_execution_after_closed_candle`, luôn tính `liquidation_proxy_price` từ `pending_intent.planned_entry` và `pending_intent.direction` (tuyệt đối không đọc lại trường đã bị paper tracker ghi đè sau khi khớp).
5. **[engine.py] `[R6]` (Không bỏ sót nến đã đóng trong backfill khi paper dừng chờ MTF)**:
   - Cập nhật `_run_backfill_and_sync_execution` và 2 luồng `deferred_live_streams` / `deferred_unsynced_streams` (`_process_portfolio_close`, `_replay_synced_and_backfill_portfolio`) để `ExecutionManager.on_closed_candle` luôn nhận đủ từng nến đã đóng của stream một cách lũy đẳng theo `last_evaluated_candle_ts`.
6. **[execution/models.py, execution/manager.py, execution/store.py, engine.py] `[R6]` (`pending_bar_limit` tôn trọng `TRACK_PENDING_EXPIRY_CANDLES`)**:
   - Đổi `SignalIntentRequest.pending_bar_limit` sang `Optional[int] = None`; `ExecutionManager` lấy mặc định theo timeframe từ `config.pending_expiry_candles` khi không truyền tường minh, dùng thống nhất cho cả hook engine lẫn lời gọi trực tiếp.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ toàn bộ 5 đường xử lý nến đóng/backfill (`Pass 3a`, `_execute_pass3b_entry`, `unsynced_live` + `deferred_live_streams`, `_process_portfolio_close` `older_bars`, `_replay_synced_and_backfill_portfolio` Pass 3a/3b + `deferred_unsynced_streams`) để cùng truyền `candle_ohlc` qua `_sync_execution_after_closed_candle`.
- Rà soát đồng bộ toàn bộ các điểm gọi `_flush_deferred_capital_entries` trong ngữ cảnh `async` (`_finalize_late_yahoo_fetch` và 3 điểm trong `_process_portfolio_close`) sang `_flush_deferred_capital_entries_async`.
- Bổ sung 6 test hồi quy tương ứng vào `test_execution_phase1.py`, pass `284 passed`, `git diff --check` thoát 0.

## File đã thay đổi
- `execution/shadow.py` (mới)
- `execution/models.py`, `execution/store.py`, `execution/manager.py`
- `engine.py`
- `test_execution_phase1.py` (tổng 26 tests Phase 1)
- `handoff/REPORT.md`, `handoff/history/REPORT_phase1_r3.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
1. `python -m py_compile engine.py execution/__init__.py execution/models.py execution/sizing.py execution/okx_specs.py execution/store.py execution/shadow.py execution/manager.py` -> thoát mã `0`.
2. `python -m pytest -v test_execution_phase1.py` -> `26 passed in 10.16s`.
3. `python -m pytest -q` -> `284 passed in 94.87s` (258 tests cũ + 26 tests Phase 1).
4. `git diff --check` -> thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa kết nối private/Demo/Live OKX API (nằm ngoài phạm vi Phase 1).

## Câu hỏi cho người giám sát
- Không có.
