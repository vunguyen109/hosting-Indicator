# REPORT (Executor — Phase 2 Round 3)

## Đã làm
Khắc phục triệt để toàn bộ **4 Major** từ [handoff/AUDIT.md](file:///d:/project/hosting-Indicator/handoff/AUDIT.md) (Round 2):

1. **Major 1 (`[execution/okx_private.py]`, `[execution/manager.py]`, `[R5/R6]`)**:
   - Trong `OKXPrivateClient.get_positions()`: kiểm tra mọi phần tử vị thế phải có `instId` không rỗng và trường `pos` parse được thành số hữu hạn (`""`, `None`, non-numeric, `NaN`/`Inf` trả `_invalid_envelope(..., "INVALID_POSITIONS_DATA")`).
   - Đổi `_find_matching_position_sz()` trả về `Optional[Decimal]`: nếu có bất kỳ dòng nào của `inst_id` chứa `pos` không hợp lệ thì trả về `None` thay vì bỏ qua thành `0`.
   - Cả 3 caller (`_reconcile_exchange_locked` bước `FILLED -> CLOSED_EXCHANGE`, `_process_single_cancellation_locked` nhánh `51603`, và `_sync_active_order_intent_locked` nhánh `51603`) đều kiểm tra `if pos_sz is None`: đánh dấu `all_verified = False` / trả `_RECON_UNVERIFIED` và tuyệt đối giữ nguyên slot.
2. **Major 2 (`[execution/manager.py]`, `[R6]`)**:
   - Thêm helper `_attribute_position_fill_sz(pos_sz, order.sz)` dùng chung cho cả 2 nhánh quy gán vị thế `51603` (`_process_single_cancellation_locked` và `_sync_active_order_intent_locked`): giới hạn `filled_sz = min(pos_sz, order_sz)` khi `order.sz > 0`, để phần vị thế vượt trội (`pos > order.sz`) bị Step 3 Drift Guard phát hiện và khóa asset (`halted_assets`).
3. **Major 3 (`[engine.py]`, `[R5/R6]`)**:
   - Trong `IndicatorOrchestrator.run()`: chuyển `await self.execution_manager.reconcile_on_startup()` (khi `mode == ExecutionMode.TESTNET`) lên chạy **trước** `await self._init_buffers()`, và gọi `await self._reconcile_execution_if_testnet()` ngay sau `await self._init_buffers()` (cũng như sau `_finalize_late_yahoo_init()`), đảm bảo lệnh `ORDER_UNKNOWN` được khôi phục về `OPEN_ORDER` trước khi phát lại nến đóng và mọi `CANCEL_PENDING` sau replay được xử lý hủy ngay.
   - Trong `_replay_synced_and_backfill_portfolio()`: bổ sung nhánh gọi `_sync_execution_after_closed_candle()` cho các nến chưa sync khi `execution_manager.get_pending_intent(a, tf)` đang chờ kể cả khi paper track không còn trong `_active_tracks`.
4. **Major 4 (`[execution/okx_private.py]`, `[execution/manager.py]`, `[R1]`)**:
   - Thêm `redact_okx_secrets(text, credentials, signature)` lọc cả bản gốc và bản URL-encoded của `api_secret`, `passphrase`, `api_key`, `signature` thành `[REDACTED]`.
   - Áp dụng `redact_okx_secrets` lên `msg` và `s_msg` ngay trong `OKXPrivateClient._request()` và bọc `_safe_error_msg()` trong `ExecutionManager` trước mọi lần ghi log, `execution_orders.last_error_msg` và `execution_decisions.details_json`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ cả 3 đường gọi `_find_matching_position_sz()` và cả 2 đường `51603` gán `filled_sz` (`_process_single_cancellation_locked` và `_sync_active_order_intent_locked`) dùng chung `_attribute_position_fill_sz()`.
- Rà soát mọi điểm ghi thông điệp lỗi từ OKX trong `execution/okx_private.py` (`_request`) và `execution/manager.py` (`get_account_config` warning, `set_leverage` reject, `place_order` unknown/reject, `market get_order` unknown, `reconcile 51603` error).
- Rà soát đồng bộ startup replay ở cả `_init_buffers()` và `_finalize_late_yahoo_init()`.
- Pre-Audit Gate: `python -m pytest -q` pass `294/294`; `git diff --check` thoát mã `0`.

## File đã thay đổi
- `execution/okx_private.py`
- `execution/manager.py`
- `engine.py`
- `test_execution_phase2.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_phase2_r3.md` *(mới)*

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -v test_execution_phase1.py test_execution_phase2.py`: `36 passed in 15.69s` (27 tests Phase 1 + 9 tests Phase 2).
- `python -m pytest -q`: `294 passed in 103.02s` (258 nền tảng + 27 Phase 1 + 9 Phase 2).
- `git diff --check`: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Không phát sinh ngoài phạm vi Non-Goals của `handoff/TASK.md`.

## Câu hỏi cho người giám sát
- Không có.
