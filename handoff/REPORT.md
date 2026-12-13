# REPORT (Executor — Round 3)

## Đã làm (Khắc phục toàn bộ 4 Major + 1 Minor từ Audit Vòng 2)
1. **Major 1 (`[execution/models.py:211]` `[R3]`)**:
   - Đổi `if max_pullback <= Decimal("0"):` thành `if max_pullback < Decimal("0"):` để bảo toàn giá trị cấu hình hợp lệ `0` (`0%`) cho cả `cfg["execution_max_pullback_pct"]` lẫn `EXECUTION_MAX_PULLBACK_PCT` (chỉ fallback về `0.15` khi giá trị âm).
2. **Major 2 (`[execution/store.py:751]` `[R2]`)**:
   - Cập nhật truy vấn `last_error` trong `ExecutionStore.get_status_summary()`: khi `updated_at_ts` bằng nhau giữa hai intent trong cùng 1 giây, ưu tiên theo ID bản ghi mới nhất trong `execution_decisions` ứng với trạng thái hiện tại của intent (`COALESCE((SELECT MAX(d.id) FROM execution_decisions d WHERE d.signal_key = ei.signal_key AND d.status = ei.status), 0) DESC, ei.id DESC`) — vẫn giữ nguyên bộ lọc 3 trạng thái lỗi (`REJECTED_EXCHANGE`, `REJECTED_PREFLIGHT`, `ORDER_UNKNOWN`) và đếm đủ `SHADOW_REJECTED` trong `status_counts`.
3. **Major 3 (`[execution/manager.py:597]` `[R2]`)**:
   - Tại nhánh đối soát `51603` (`ORDER_NOT_FOUND_ON_EXCHANGE`) trong `_sync_active_order_intent_locked()`, lưu `safe_51603_msg = self._safe_error_msg(q_resp.s_msg or q_resp.msg)`, ghi đầy đủ `okx_code`/`okx_msg` vào `details`, và gọi `logger.error(f"[Execution.TESTNET] REJECTED_EXCHANGE [{intent.signal_key}] reason=ORDER_NOT_FOUND_ON_EXCHANGE cl_ord_id={order.cl_ord_id} code=51603 msg={safe_51603_msg}")`.
4. **Major 4 (`[engine.py:9196]` `[R2]`)**:
   - Sửa `renderExecutionSummary(es)` trên Dashboard JS để phân biệt rõ từng chế độ: `OFF` (`Disabled`), `TESTNET` (`Reconciled` / `Chưa Reconcile`), `SHADOW` (`Shadow`), và `LIVE`/`INVALID` (`Chặn đặt lệnh (Fail-Closed)`), không bao giờ hiển thị `LIVE (Active)` hoặc `INVALID (Active)`.
5. **Minor & Regression Tests (`[test_execution_hotfix.py]` `[R4]`)**:
   - Cập nhật ca flush WTI (`_flush_pending_advice_inserts_for_asset`) dùng hai giá khác nhau (`entry_price=83.30`, `candle.close=83.40`) và xác nhận `basis_ref_price == "83.4"` trong `execution_decisions`.
   - Bổ sung `test_r3_zero_max_pullback_pct_from_cfg_and_env` (kiểm chứng `0%` qua cả config & env, khớp `okx_mid` pass và lệch `3%` bị `REJECTED_PULLBACK_OUT_OF_RANGE`).
   - Bổ sung `test_r2_51603_reconcile_logs_error_and_same_second_last_error_tiebreak` (kiểm chứng log `ERROR` khi reconcile `51603` có redact secret và `last_error` ưu tiên quyết định `51603` mới hơn `ETH` cùng giây).
   - Bổ sung kiểm chứng Node DOM trực tiếp trên `renderExecutionSummary()` cho các nhãn `LIVE`, `INVALID`, `SHADOW`, `TESTNET`, `OFF`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát toàn bộ nhánh chuyển sang `REJECTED_EXCHANGE` trong `execution/manager.py` (`_sync_active_order_intent_locked`, `_submit_testnet_entry_locked`): mọi nhánh đều đã ghi `logger.error` kèm `signal_key`, `code`/`reason`, và thông điệp đã lọc qua `_safe_error_msg()`.
- Pre-Audit Gate đạt 100%: `python -m pytest -q` -> `319 passed in 181.55s` (`0` failed, `0` skipped), `git diff --check` -> mã `0`.

## File đã thay đổi
- `engine.py`
- `execution/models.py`
- `execution/store.py`
- `execution/manager.py`
- `test_execution_hotfix.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q test_execution_hotfix.py` -> `7 passed in 4.89s`
- `python -m pytest -q` -> `319 passed in 181.55s` (`0` failed, `0` skipped)
- `git diff --check` -> mã thoát `0`

## Chưa làm / hạn chế / chưa test
- Không có.

## Câu hỏi cho người giám sát
- Không có.
