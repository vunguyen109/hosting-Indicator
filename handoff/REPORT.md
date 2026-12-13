# REPORT (Executor — Round 2)

## Đã làm (Khắc phục toàn bộ 9 Major + 1 Minor từ Audit Vòng 1)
1. **Major 1 (`[engine.py:11832]` `[R3]`)**:
   - `_schedule_execution_intent()` giờ truyền `reference_price` từ `candle_close` (hoặc tra cứu `bc.close` trong `self._bufs` cho cả hai luồng flush `_flush_pending_advice_inserts_for_asset` và `_flush_one_deferred_capital_ts`) cho **cả `now` lẫn `wait_pullback`**.
   - Giá trị `0`, âm, hoặc không hữu hạn (`NaN`/`Inf`) được chuyển trực tiếp qua `Decimal(str(close_val))` sang `ExecutionManager` để reject `REJECTED_INVALID_SPEC` thay vì biến thành `None`; chỉ dùng `None` khi thực sự thiếu nến/giá.
   - Đồng bộ hóa ca mock tại `test_execution_phase1.py:1122` (`test_round2_major1_orphan_shadow_approved_4h_closes_and_frees_slot`) vì `bar6` đặt `close = eth_px * 1.025` (+2.5% dùng để đóng TP3 lệnh trước) trong khi `adv_after` trả về `now` với `entry_price = eth_px` (lệch >1.5% so với `bar6.close`): chỉnh `bar6.close = eth_px * 1.010` và giữ nguyên `high = eth_px * 1.030` để TP3 vẫn khớp y nguyên trong khi basis đóng nến hợp lệ `<= 1.5%`.
2. **Major 2 (`[execution/position_manager.py:79,102,1305]` `[R1]`)**:
   - `extract_order_snapshot()` (`avg_px`) và `extract_algo_snapshot()` (`actual_px_str`) chuẩn hóa qua `format_decimal_plain()`.
   - Sự kiện `DCA_REJECTED_INSUFFICIENT_FUNDS` format `avail_usdt` và `required_usdt` qua `format_decimal_plain()`.
3. **Major 3 (`[execution/models.py:176]` `[REGRESSION]`)**:
   - Chuyển trường mới `max_pullback_pct: Decimal = Decimal("0.15")` xuống cuối dataclass `ExecutionConfig` (sau `pending_expiry_candles`), bảo toàn hoàn toàn thứ tự tham số vị trí cũ (`stale_sec` ở vị trí thứ 6).
4. **Major 4 (`[execution/manager.py:1026]` `[R2]`)**:
   - Nhánh `SHADOW` kiểm tra `created_new` và ghi `logger.warning` với `signal_key` và `intent.reason_code` khi `intent.status == IntentStatus.SHADOW_REJECTED.value`.
5. **Major 5 (`[execution/manager.py:1223,1306]` `[R2]`)**:
   - Dòng `INFO` đặt lệnh limit (`ORDER_PLACED_LIMIT`) ghi đầy đủ `signal_key`, `inst`, `side`, `ord_type`, `px`, `sz`, `ord_id`, `state=live`.
   - Dòng `INFO` / `ERROR` lệnh market ghi đầy đủ `signal_key`, `inst`, `side`, `ord_type`, `sz`, `px`, `filled_sz`, `avg_px`, `ord_id`, `state`.
6. **Major 6 (`[execution/store.py:735]` `[R2]`)**:
   - Truy vấn `last_error` trong `ExecutionStore.get_status_summary()` chỉ lọc `(REJECTED_EXCHANGE, REJECTED_PREFLIGHT, ORDER_UNKNOWN)` (bỏ `SHADOW_REJECTED` khỏi `last_error`, vẫn giữ nguyên đếm `SHADOW_REJECTED` trong `status_counts`).
7. **Major 7 (`[engine.py:7975,8527,9174]` `[R2]`)**:
   - Bổ sung thanh trạng thái `#executionSummaryBar` trên Dashboard và hàm JS `renderExecutionSummary(es)` gọi từ `renderSnapshot()` để hiển thị `mode`, `active_slot_count`, `status_counts`, trạng thái lỗi DB (`summary_available === false`) và `last_error` (dùng hoàn toàn `.textContent`, không `innerHTML`).
8. **Major 8 (`[execution/sizing.py]` `[R1]`)**:
   - Chuyển định nghĩa duy nhất của `format_decimal_plain()` sang `execution/sizing.py` (cập nhật import tại `execution/__init__.py`, `execution/okx_private.py`, `execution/manager.py`, `execution/position_manager.py`) và dùng import cục bộ trong `OrderPlan.to_json_dict()` tại `execution/models.py`.
9. **Major 9 & Minor (`[test_execution_hotfix.py]` `[R4]`, `[execution/manager.py]` `[R2]`)**:
   - `ExecutionManager.get_status_summary()` bổ sung `summary_available` (`True`/`False`) và `summary_error` (đã redact secret) cùng `active_slot_count=None`/`status_counts=None` khi đọc SQLite lỗi để giao diện không hiểu nhầm là hệ thống đang rảnh.
   - Bổ sung đầy đủ các test mới trong `test_execution_hotfix.py`: WTI `90` contracts (cả `OrderPlan` lẫn HTTP `POST`), `extract_order_snapshot`/`extract_algo_snapshot` `4.66E+4 -> 46600`, `DCA_REJECTED_INSUFFICIENT_FUNDS`, chữ ký vị trí `ExecutionConfig(..., 60)`, lỗi `set_leverage` log `ERROR` + `[REDACTED]`, kiểm chứng đủ trường cho `INFO` limit & market, `SHADOW` `WARNING` + `status_counts`/`last_error=None`, `summary_available=False`, Dashboard HTML `textContent`, và test E2E qua `_execute_pass3b_entry` + 2 đường flush (`_flush_pending_advice_inserts_for_asset`, `_flush_one_deferred_capital_ts`) -> `ExecutionManager TESTNET` -> `FakeOKXDemoExchange`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ toàn bộ đường đọc/ghi Decimal trên `execution/models.py`, `execution/sizing.py`, `execution/okx_private.py`, `execution/position_manager.py`, `execution/manager.py`, `execution/store.py`, `execution/__init__.py` — không còn chỗ nào trả `4.66E+4` hay `2E+1`.
- Rà soát đồng bộ 3 điểm tạo/flush `SignalIntentRequest` trong `engine.py` (`_execute_pass3b_entry`, `_flush_pending_advice_inserts_for_asset`, `_flush_one_deferred_capital_ts`).
- Pre-Audit Gate đạt 100%: `python -m pytest -q` -> `317 passed in 162.27s`, `git diff --check` -> mã `0`.

## File đã thay đổi
- `engine.py`
- `execution/__init__.py`
- `execution/models.py`
- `execution/sizing.py`
- `execution/okx_private.py`
- `execution/position_manager.py`
- `execution/store.py`
- `execution/manager.py`
- `test_execution_phase1.py`
- `test_execution_hotfix.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q test_execution_hotfix.py test_execution_phase1.py` -> `32 passed in 19.41s`
- `python -m pytest -q` -> `317 passed in 162.27s` (`0` failed, `0` skipped)
- `git diff --check` -> mã thoát `0`

## Chưa làm / hạn chế / chưa test
- Không có.

## Câu hỏi cho người giám sát
- Không có.
