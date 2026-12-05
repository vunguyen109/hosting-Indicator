# REPORT (Executor) — Phase 1 Round 2

## Đã làm
Đã khắc phục triệt để **1 Blocker** và toàn bộ **10 Major** từ `handoff/AUDIT.md` (Round 1):

- **Blocker `[engine.py:459]` `[R1]` (`EXECUTION_STALE_SEC=""` crash `import engine`)**:
  - Giữ giá trị chuỗi thô `"EXECUTION_STALE_SEC": os.environ.get("EXECUTION_STALE_SEC", "900")` trong `CONFIG`, để `ExecutionConfig.from_config_and_env` parse an toàn về mặc định `900`.
- **Major #1 `[engine.py:11681]` `[R3]` (Sai bên nhận slot cuối `1h` thắng `4h`)**:
  - Tách `SignalOutcomeTracker.is_stream_signal_eligible` khỏi portfolio gate và ghi nhận `_stream_create_reject_reason`.
  - Tại `_create_track_and_dispatch_advice`, khi tín hiệu live bị paper tracker từ chối chỉ vì `"portfolio_gate"` hoặc `"concurrent_same_asset"`, vẫn đưa ứng viên (với `created_tr=None`) vào batch execution của cùng `ts_step` để `ExecutionManager.process_signal_batch` ưu tiên `4h` trước `1h` trước khi cấp slot.
- **Major #2 `[engine.py:12555]` `[R6]` (Intent ghi sau sự kiện đóng của chính track qua nhiều `ts_step`)**:
  - Chuyển `_capture_execution_batch` sang context manager per-step trong `_process_portfolio_close`: flush `pre_exec_batch` trước vòng lặp `ts_step`, flush `step_exec_batch` ngay cuối **mỗi** `ts_step` (sau Pass 3b, trước khi bước sang `ts_step` kế tiếp), và flush `tail_exec_batch` sau `_flush_deferred_capital_entries()`.
- **Major #3 `[engine.py:11661]` `[R6]` (Restart/Replay/Backfill giữ slot vĩnh viễn)**:
  - Bỏ chặn `startup_history_cutoff_ts` trong `_sync_execution_after_closed_candle` để đồng bộ đóng/hủy đối với các SHADOW intent **đã tồn tại** trong SQLite (giữ nguyên cổng cutoff nghiêm ngặt cho tạo intent mới ở `_schedule_execution_intent`).
  - Tạo helper dùng chung `_run_backfill_and_sync_execution` và gắn đồng bộ vào cả 5 đường đóng/hủy nến: `_process_portfolio_close` Pass 3a, `_execute_pass3b_entry`, `unsynced_live` backfill, `_process_portfolio_close` `older_bars` backfill, và `_replay_synced_and_backfill_portfolio` (cả Pass 3a & Pass 3b, cả `is_sync` & `backfill`).
- **Major #4 `[engine.py:11651]` `[R6]` (Luồng live không tính validity thực tế cho lệnh chờ)**:
  - Thêm `ExecutionManager.get_pending_intent` và cập nhật `_sync_execution_after_closed_candle(..., candle_close=...)`: khi có `SHADOW_PENDING` và `candle_close`, dựng `TradeAdvice` đại diện cho tín hiệu đang chờ (dùng `liquidation_proxy_price`/`stop_loss` và `atr`/`ema_fast` hiện hành) rồi gọi `check_advice_validity(...)` để phát hiện `invalidated` thực tế từ giá đóng nến.
- **Major #5 `[execution/okx_specs.py:169]` `[R5]` (Cache hết TTL vẫn dùng spec cũ)**:
  - Xóa trắng cache hết TTL trước khi refresh; ghi đè cache kể cả khi `parsed` rỗng (`data=[]`), và khi refresh lỗi sau TTL thì trả `{}` để manager từ chối `REJECTED_MARKET_DATA_UNAVAILABLE`.
- **Major #6 `[execution/manager.py:111]` `[R5]` (Tuổi tín hiệu vượt ngưỡng sau `await` OKX HTTP)**:
  - Giữ kiểm tra sớm trước HTTP và đọc lại `self._clock()` sau khi `get_spec`/`get_ticker` trả về để kiểm tra lại `stale_sec` cho cả signal và ticker, dùng `decision_now_ts` làm timestamp quyết định.
- **Major #7 `[engine.py:9898]` `[R1]` (`tracker_db_path` ghi đè `EXECUTION_DB_PATH`)**:
  - Đặt mặc định `"EXECUTION_DB_PATH": os.environ.get("EXECUTION_DB_PATH", "")` và trong `ExecutionConfig.from_config_and_env` ưu tiên `env/CONFIG["EXECUTION_DB_PATH"]` trước rồi mới fallback sang `outcome_tracker.db_path` / `tracker_db_path`.
- **Major #8 `[execution/manager.py:235]` `[R2]` (`entry_type` ngoài miền hợp lệ được duyệt và lưu)**:
  - Kiểm tra ngay đầu `ExecutionManager.on_signal_intent` (raise `ValueError`), kiểm tra trong `build_order_plan` (`REJECTED_INVALID_SPEC`), kiểm tra trong `_schedule_execution_intent`, và thêm ràng buộc SQLite `CHECK (entry_type IN ('now', 'wait_pullback'))`.
- **Major #9 `[execution/sizing.py:78]` `[R4]` (`Decimal("NaN")` gây `InvalidOperation`)**:
  - Kiểm tra `_is_finite_pos(...)` (`is_finite()` trước mọi phép so sánh `<`/`<=`/`>`) cho `planned_entry` và toàn bộ trường `Decimal` của `spec` / tham số trước khi tính toán.
- **Major #10 `[execution/store.py:401]` `[R6]` (Nến vô hiệu hóa vẫn tăng `pending_bars_elapsed`)**:
  - Giữ nguyên `pending_bars_elapsed` khi chuyển sang `CANCELLED_INVALIDATED`, chỉ cập nhật `status`, `reason_code`, `last_evaluated_candle_ts` và ghi đúng số đếm này vào `execution_decisions`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ toàn bộ 5 đường xử lý nến đóng/backfill của `IndicatorOrchestrator` (`Pass 3a`, `_execute_pass3b_entry`, `_process_portfolio_close` `older_bars`/`unsynced_live`, `_replay_synced_and_backfill_portfolio` Pass 3a/3b) -> đều dùng chung `_sync_execution_after_closed_candle` và `_run_backfill_and_sync_execution`.
- Rà soát đồng bộ validate `Decimal` giữa `sizing.py` (`_is_finite_pos`) và `manager.py` (`is_finite() and > 0`), validate `entry_type` giữa `engine.py`, `manager.py`, `sizing.py`, và `store.py`.
- Đã bổ sung 11 test hồi quy cho Blocker + Majors 1–10 vào `test_execution_phase1.py` và pass Pre-Audit Gate (`278 passed`, `git diff --check` thoát 0).

## File đã thay đổi
- `engine.py`
- `execution/models.py`
- `execution/sizing.py`
- `execution/okx_specs.py`
- `execution/store.py`
- `execution/manager.py`
- `test_execution_phase1.py`
- `handoff/REPORT.md`, `handoff/history/REPORT_phase1_r2.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
1. `python -m py_compile engine.py execution/__init__.py execution/models.py execution/sizing.py execution/okx_specs.py execution/store.py execution/manager.py` -> thoát mã `0`.
2. `python -m pytest -v test_execution_phase1.py` -> `20 passed in 6.23s`.
3. `python -m pytest -q` -> `278 passed in 97.68s` (258 tests cũ + 20 tests Phase 1).
4. `git diff --check` -> thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa kết nối private/Demo/Live OKX API (nằm ngoài phạm vi Phase 1).

## Câu hỏi cho người giám sát
- Không có.
