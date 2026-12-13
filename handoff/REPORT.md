# REPORT (Executor)

## Đã làm
- **`[R1]` Chuẩn hóa Decimal phẳng (`format_decimal_plain`), loại bỏ triệt để Scientific Notation (`2E+1`, `1.7E+2`, `4.66E+4`, `6E+1`)**:
  - Thêm helper dùng chung `format_decimal_plain(val)` tại `execution/models.py` (dùng `format(dec, "f")`, cắt số `0`/dấu `.` thừa, chuẩn hóa `-0 -> "0"`) và re-export qua `execution/__init__.py`.
  - Cập nhật `OrderPlan.to_json_dict()` (`execution/models.py`), toàn bộ detail dicts trong `build_order_plan()` (`execution/sizing.py`), chuyển chuỗi hợp đồng/giá trong `ExecutionManager` (`execution/manager.py`) và `PositionLifecycleManager` (`execution/position_manager.py`, bao gồm `extract_order_snapshot`, `extract_algo_snapshot`, `BE_SL`, `BE_SL_EMERGENCY`, `TP*`, `DCA_*`, `be_sl_price`, `initial_entry_notional`, `last_known_avg_px`) sang `format_decimal_plain()`.
  - Defense in Depth tại `OKXPrivateClient` (`execution/okx_private.py`): `set_leverage()` (`lever`), `place_order()` (`sz`, `px`), `place_algo_order()` (`sz`, `slTriggerPx`, `slOrdPx` với ngoại lệ giữ nguyên sentinel `"-1"`).
- **`[R2]` Bật logging minh bạch trong `ExecutionManager` & xuất `execution_summary` trên `/api/snapshot`**:
  - `execution/manager.py`: ghi `logger.warning` khi preflight/slot reject (`_reject`, post-leverage stale check, slot check ở `_submit_testnet_entry_locked`) và khi rơi vào `ORDER_UNKNOWN` / `ORDER_QUERY_UNKNOWN`; ghi `logger.error` cho `REJECTED_SET_LEVERAGE_FAILED`, `REJECTED_EXCHANGE`, `MARKET_UNFILLED_CANCELED` kèm `okx_code`/`okx_msg` đã đi qua `_safe_error_msg()` (redact mọi secret); ghi `logger.info` khi `ORDER_PLACED_LIMIT` / market order thành công và khi `_startup_sync_locked()` reconcile thành công.
  - `execution/store.py`: bổ sung `ExecutionStore.get_status_summary()` đếm `active_slot_count`, `status_counts`, và truy vấn `last_error` gần nhất từ `execution_intents` + `execution_decisions` + `execution_orders`.
  - `execution/manager.py`: bổ sung `ExecutionManager.get_status_summary()` (trả thẳng `{"mode": "OFF", "enabled": False}` khi `OFF` mà không mở DB; redact `last_error["okx_msg"]` khi `SHADOW`/`TESTNET`).
  - `engine.py`: bổ sung trường `"execution_summary"` vào payload JSON của `DashboardServer.handle_snapshot()`.
- **`[R3]` Tách Basis Check (lệch sàn) khỏi khoảng cách Pullback trên `wait_pullback`**:
  - `execution/models.py`: thêm `max_pullback_pct: Decimal = Decimal("0.15")` (`EXECUTION_MAX_PULLBACK_PCT`) trên `ExecutionConfig` và `reference_price: Optional[Decimal] = None` trên `SignalIntentRequest`.
  - `engine.py`: thêm `candle_close: Optional[float] = None` vào `_schedule_execution_intent()` và `_create_track_and_dispatch_advice()`, truyền `float(next_c.close)` từ `_execute_pass3b_entry()`, và tự tra cứu close của nến khớp `sig_ts` trong `self._bufs` khi flush `_pending_advice_inserts` — chỉ gắn `reference_price` khi `entry_type == "wait_pullback"` (giữ `reference_price=None` cho `now`).
  - `execution/manager.py`: khi `request.reference_price is not None`, validate hữu hạn `> 0` và dùng `basis_ref_dec` so với `okx_mid` (`max_basis_pct`); với `wait_pullback` có `reference_price`, kiểm tra thêm `abs(planned_dec - okx_mid) / okx_mid <= max_pullback_pct` (reject `REJECTED_PULLBACK_OUT_OF_RANGE` nếu vượt); khi `reference_price is None`, giữ nguyên fallback dùng `planned_dec`.
- **`[R4]` Bộ regression tests mới**:
  - Tạo `test_execution_hotfix.py` với 5 tests kiểm chứng toàn diện `[R1]–[R3]`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ toàn bộ điểm chuyển `Decimal -> str` trên 6 file trong `execution/` (`models.py`, `sizing.py`, `manager.py`, `position_manager.py`, `okx_private.py`, `__init__.py`), bảo đảm cả lệnh Entry, 3 chân TP `G{k}`, `DCA_*`, `BE_SL`, `BE_SL_EMERGENCY`, và snapshot DB/HTTP đều dùng chung `format_decimal_plain`.
- Rà soát luồng tạo/flush `SignalIntentRequest` tại `_schedule_execution_intent` (`_execute_pass3b_entry`, `_flush_pending_advice_inserts_for_asset`, `_flush_one_deferred_capital_ts`).
- Pre-Audit Gate đạt 100%: `python -m pytest -q` -> `317 passed in 93.62s`, `git diff --check` -> mã thoát `0`.

## File đã thay đổi
- `execution/models.py`
- `execution/sizing.py`
- `execution/__init__.py`
- `execution/okx_private.py`
- `execution/store.py`
- `execution/manager.py`
- `execution/position_manager.py`
- `engine.py`
- `test_execution_hotfix.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q test_execution_hotfix.py test_execution_phase1.py` -> `32 passed in 13.13s`
- `python -m pytest -q` -> `317 passed in 93.62s` (`0` failed, `0` skipped)
- `git diff --check` -> mã thoát `0`

## Chưa làm / hạn chế / chưa test
- Không có (mọi hạng mục trong `handoff/TASK.md` đều đã triển khai và kiểm chứng).

## Câu hỏi cho người giám sát
- Không có.
