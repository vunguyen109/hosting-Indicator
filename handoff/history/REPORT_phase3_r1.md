# REPORT (Executor — Phase 3 Round 1)

## Đã làm
- **[R1] Config, OKX V5 Algo/Balance Client & Security**:
  - `execution/models.py`: Bổ sung `max_dca_per_position` (`EXECUTION_MAX_DCA_PER_POSITION`, mặc định `2`), `sl_trigger_px_type` (`EXECUTION_SL_TRIGGER_PX_TYPE`, mặc định `"mark"`, hợp lệ `mark`/`last`/`index`), và `ExecutionIntent.position_state` (`Optional[dict[str, Any]]`).
  - `execution/okx_private.py`: Tổng quát hóa `_request(..., body_payload=...)` ký JSON object/array, bổ sung `reduce_only: bool = False` trong `place_order`, tách helper phân trang `_paginate_after`, bổ sung `place_algo_order`, `cancel_algo_orders` (chunk theo lô 10 phần tử), `get_algo_order`, `get_pending_algo_orders`, `get_balance(ccy="USDT")`, đồng thời sanitize toàn bộ `sMsg` trong `data` bằng `redact_okx_secrets`. Chế độ `LIVE` giữ nguyên fail-closed (`REJECTED_MODE_NOT_ENABLED`).
- **[R2] SQLite Schema v2 -> v3 Migration & Child Orders State**:
  - `execution/store.py`: Nâng cấp `schema_version` lên `'3'`, thêm cột `position_state_json` vào `execution_intents` (migration an toàn giữ nguyên toàn bộ bảng/dữ liệu Phase 1–2 và `signal_tracks`).
  - Thêm `upsert_child_order`, `update_order_by_cl_ord_id`, `get_order_by_role`, `get_order_by_cl_ord_id`, `update_position_state`, helper `_build_order_patch_sql`, và cập nhật `evaluate_closed_candle` để lưu snapshot nến đóng gần nhất (`pending_dca_candle`) cho vị thế `FILLED` ở chế độ `TESTNET`.
- **[R3] Decimal TP Ladder & DCA Sizing**:
  - `execution/sizing.py` & `execution/__init__.py`: Thêm `build_tp_ladder_for_position(...)` (tính theo `avg_entry_px` thực tế, tự động fallback `3 -> 2 -> 1` chân không để dư dust `sum(tp_sz) == pos_sz`) và `compute_dca_order_qty(...)`.
- **[R4] Tự động đặt TP reduceOnly theo `avgPx` thực tế**:
  - `execution/position_manager.py` & `execution/manager.py`: Khi `ENTRY` (`now` market hoặc `wait_pullback` limit) khớp sang `FILLED`, `PositionLifecycleManager.sync_and_manage_filled_intent` đặt 3 lệnh `limit` `reduceOnly=True` (`TP1_G{k}`, `TP2_G{k}`, `TP3_G{k}`) theo `avgPx` thực tế và tự phục hồi nếu timeout/lỗi tạm thời (`50004`) qua reconcile mà không tạo lệnh trùng.
- **[R5] Khóa DCA & Breakeven SL ngay khi TP1 khớp (Partial hoặc Full)**:
  - `execution/position_manager.py`: Khi `TP1` khớp một phần hoặc toàn bộ (`exchange_state == "filled"` hoặc `filled_sz > 0`), chốt vĩnh viễn `dca_locked=True` và đặt lệnh điều kiện `BE_SL` (`ordType="conditional"`, `slOrdPx="-1"`, `reduceOnly=True`, `slTriggerPxType=config.sl_trigger_px_type`). Nếu giá ticker đã chạm/vượt ngưỡng BE hoặc OKX trả mã lỗi `51277`/`51278`/`51279`, kích hoạt ngay `BE_SL_EMERGENCY` Market `reduceOnly=True`.
- **[R6] Capped DCA, Hysteresis, Balance Gate, Kill-Switch & TP Rollover**:
  - `execution/position_manager.py`: Đánh giá DCA theo nến đóng (`pending_dca_candle`), giới hạn tối đa `max_dca_per_position` (mặc định `2`), tối đa 1 DCA mỗi nến đóng (`last_dca_candle_ts`), kiểm tra hysteresis `dca_trigger_reset`, kiểm tra `get_balance("USDT")`, re-query `TP1` trực tiếp trước khi gửi DCA để triệt tiêu race TP1-vs-DCA, chặn DCA mới khi `kill_switch=True` (vẫn cho TP/BE_SL/cleanup chạy), và rollover `TP_G{k} -> TP_G{k+1}` (hủy toàn bộ TP thế hệ cũ trước khi đặt lại TP theo `avgPx` mới).
- **[R7] Cleanup trước `CLOSED_EXCHANGE`, Algo Drift Guard & Crash Recovery**:
  - `execution/position_manager.py` & `execution/manager.py`: Khi vị thế về `0`, bắt buộc hủy và xác nhận trạng thái terminal cho toàn bộ child regular/algo orders trước khi chuyển `FILLED -> CLOSED_EXCHANGE` và nhả slot. Cập nhật Drift Guard trong `ExecutionManager._reconcile_exchange_locked` hỗ trợ `get_pending_algo_orders`, làm mới snapshot khi có mutation, và đối chiếu net filled exposure `sum(ENTRY+DCA) - sum(TP+EMERGENCY)`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã gom toàn bộ logic quản lý vòng đời vị thế, parse số thập phân (`parse_finite_decimal`, `parse_non_negative_decimal`), đối chiếu `find_matching_position_sz` và quy tắc cleanup/reconcile vào `execution/position_manager.py` để cả `ExecutionManager` (startup/poll/market-fill) và `PositionLifecycleManager` dùng chung 1 nguồn chuẩn duy nhất.
- Đã pass Pre-Audit Gate: `python -m pytest -q` (302 passed, 0 failed) và `git diff --check` (exit 0).

## File đã thay đổi
- `execution/__init__.py`
- `execution/models.py`
- `execution/sizing.py`
- `execution/okx_private.py`
- `execution/store.py`
- `execution/position_manager.py` (mới)
- `execution/manager.py`
- `test_execution_phase2.py` (cập nhật `FakeOKXDemoExchange` + kiểm tra schema >= 2 / `3`)
- `test_execution_phase3.py` (mới, 7 bộ test offline `[R1]`..`[R7]`)

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -v test_execution_phase1.py test_execution_phase2.py`: `37 passed in 16.22s` (exit 0).
- `python -m pytest -v test_execution_phase3.py`: `7 passed in 5.96s` (exit 0).
- `python -m pytest -q`: `302 passed in 108.56s (0:01:48)` (exit 0).
- `git diff --check`: exit 0 (0 whitespace/conflict markers).

## Chưa làm / hạn chế / chưa test
- Toàn bộ test Phase 3 chạy hoàn toàn offline trên `FakeOKXDemoExchange` (không gửi lệnh thật lên OKX Demo REST trong bộ test tự động; chế độ `LIVE` giữ nguyên fail-closed).

## Câu hỏi cho người giám sát
- Không có.
