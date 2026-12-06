# REPORT (Executor — Phase 3 Round 2)

## Đã làm
Xử lý toàn bộ **14 mục Major** và **1 mục Minor** từ `handoff/AUDIT.md` (Round 1):

- **Major 1 (`[R6]`, `execution/position_manager.py:_evaluate_dca_queue`)**: Chuyển bước kiểm tra số dư `get_balance("USDT")` lên TRƯỚC, và đưa bước kiểm tra live `TP1_G{tp_gen}` trên OKX làm chốt chặn CUỐI CÙNG ngay trước khi commit/gửi DCA. Nếu thiếu bản ghi TP1, hoặc truy vấn lỗi/`51603`, lập tức hoãn DCA (`all_verified=False`). Nếu phát hiện TP1 vừa khớp, khóa ngay `dca_locked=True` và gọi `_ensure_be_protection` trong cùng vòng reconcile.
- **Major 2 & Major 14 (`[R5][R7]`, `execution/position_manager.py:_ensure_be_protection`)**: Không tin cờ `be_sl_active`/`be_sl_emergency` một cách mù quáng khi `pos_sz > 0`. Mỗi vòng đều đối chiếu trạng thái sống của `BE_SL` (`ACTIVE_ALGO_ORDER_STATES`) và `BE_SL_EMERGENCY`: nếu `BE_SL` rơi vào `order_failed`/`canceled`/`not_found`/`rejected` hoặc `BE_SL_EMERGENCY` từng timeout về `not_found`, hệ thống kiểm tra breach và gửi lại lệnh bảo vệ với helper `_prepare_retryable_child_order` (`:R{n}` suffix cho lệnh đã lên sàn).
- **Major 3 (`[R4][R7]`, `execution/position_manager.py:_ensure_tp_ladder`)**: Lọc `missing_legs` tính cả các chân `not_found`/`rejected`/`canceled`, tính `live_covered_sz` theo lượng còn mở `sz - filled_sz` thay vì tổng `sz`, giúp đặt bù chính xác chân TP thiếu sau partial fill / restart.
- **Major 4 (`[R6][R7]`, `execution/position_manager.py:_prepare_retryable_child_order`)**: Khi `DCA_{k}` từng timeout về `not_found`/`rejected`, nến hợp lệ tiếp theo tự động re-arm nguyên tử bản ghi `DCA_{k}` sang `submitting` trước khi gửi lại thay vì bị kẹt vĩnh viễn.
- **Major 5 (`[R2][R6]`, `execution/store.py` & `execution/position_manager.py`)**: Nâng cấp lưu nến chờ DCA thành hàng đợi FIFO `pending_dca_candles` theo timestamp trong `evaluate_closed_candle`, và dùng `ExecutionStore.merge_position_state` (`BEGIN IMMEDIATE` read-modify-write) chỉ xóa đúng `remove_candle_ts` đã xử lý, bảo toàn mọi nến vừa đến đồng thời trong lúc đang `await` HTTP.
- **Major 6 (`[R6]`, `engine.py`, `execution/manager.py`, `execution/store.py`)**: Bổ sung `entry_type_filter` cho `store.get_pending_intent` và thêm `ExecutionManager.get_active_candle_intent` (bao gồm `FILLED` kể cả `entry_type='now'`) để các nhánh replay/live unsynced tail & deferred Pass 3b trong `engine.py` tiếp tục đẩy nến OHLC cho vị thế TESTNET đang mở sau khi paper track đã đóng.
- **Major 7 (`[R4][R6]`, `execution/position_manager.py:sync_and_manage_filled_intent`)**: Theo dõi `dca_filled_sz_by_role` lũy kế; khi `DCA_{k}` khớp bổ sung từ partial sang full (lượng khớp tăng thêm), tự động tăng `tp_generation` để hủy TP thế hệ cũ và tính lại bộ TP đủ khối lượng + `avgPx` mới mà không tăng sai `dca_count`.
- **Major 8 (`[R4]`, `execution/position_manager.py:_ensure_tp_ladder`)**: Bắt buộc vị thế trên sàn có `pos > 0` và `avgPx > 0` hợp lệ trước khi đặt mới hoặc cập nhật bộ TP; nếu thiếu `avgPx`, trả `all_verified=False` để chờ vòng sau.
- **Major 9 (`[R3][R4]`, `execution/sizing.py:build_tp_ladder_for_position`)**: Bỏ làm tròn trung gian `avg_rounded`; nhân trực tiếp `avg_dec` với từng tier TP rồi mới làm tròn 1 lần theo `tick_sz`.
- **Major 10 (`[R5]`, `execution/position_manager.py` & `execution/store.py`)**: Lưu write-once map `tp_gen_avg_px[tp_gen]` bằng chính `avgPx` dùng để dựng từng thế hệ TP. Khi `TP1` khớp khóa hòa vốn, lấy `avgPx` theo thế hệ `TP1` khớp sớm nhất, tránh dính `avgPx` sau DCA đồng thời.
- **Major 11 (`[R7]`, `execution/position_manager.py` Step C Cleanup)**: Không loại client ID khỏi tập pending khi gặp xung đột (`get_order` báo `51603` trong khi snapshot pending vẫn liệt kê nó và cancel chưa xác nhận), giữ `cleanup_pending=True`. Luôn re-read fresh `get_positions`, `get_pending_orders`, `get_pending_algo_orders` ngay trước khi chuyển `FILLED -> CLOSED_EXCHANGE` (nếu `f_pos_sz > 0` do DCA vừa khớp thì hủy đóng và quản lý tiếp vị thế mở).
- **Major 12 (`[R7]`, `execution/position_manager.py`)**: Mọi nhánh trả về trong `sync_and_manage_filled_intent` luôn ưu tiên `RECON_UNVERIFIED` bất cứ khi nào `all_verified=False`, không để `any_updated=True` che mất trạng thái chưa xác minh.
- **Major 13 (`[R1][R7]`, `execution/okx_private.py:_paginate_after`)**: Trả lỗi `INVALID_PAGINATION_CURSOR` (`ok=False`) nếu trang đầy (`len == page_limit`) thiếu ID hoặc cursor không tiến (trùng toàn bộ ID đã thấy).
- **Minor (`[R5]`)**: Cập nhật tài liệu đúng bộ 4 mã lỗi immediate SL breach trong code là `51006, 51277, 51279, 51280` (`IMMEDIATE_SL_BREACH_CODES`).

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã kiểm tra đồng bộ cả 4 điểm chuyển tiếp nến đóng trong `engine.py` (replay unsynced tail, replay Pass 3b deferred, live Pass 3b deferred, live unsynced tail) để tất cả cùng dùng `get_active_candle_intent`, trong khi nhánh check invalidation pending entry vẫn giữ nguyên `get_pending_intent`.
- Đã thống nhất mọi lần cập nhật `position_state_json` trong `PositionLifecycleManager` đi qua `store.merge_position_state(...)` và mọi retry regular/algo child order đi qua `_prepare_retryable_child_order(...)`.
- Đã bổ sung 3 test regression chuyên biệt trong `test_execution_phase3.py` bao phủ cả 14 Majors và pass Pre-Audit Gate (`python -m pytest -q` + `git diff --check`).

## File đã thay đổi
- `engine.py`
- `execution/sizing.py`
- `execution/okx_private.py`
- `execution/store.py`
- `execution/position_manager.py`
- `execution/manager.py`
- `test_execution_phase3.py`
- `handoff/REPORT.md` & `handoff/history/REPORT_phase3_r2.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -v test_execution_phase1.py test_execution_phase2.py test_execution_phase3.py`: `47 passed in 31.57s` (exit 0).
- `git diff --check`: exit 0 (sau khi xóa 1 dòng trống cuối `test_execution_phase3.py`).
- `python -m pytest -q` (chạy lại sau edit cuối cùng): `305 passed in 115.69s (0:01:55)` (exit 0).

## Chưa làm / hạn chế / chưa test
- Toàn bộ kiểm thử tự động chạy offline qua `FakeOKXDemoExchange` và SQLite tạm; chế độ `LIVE` giữ nguyên fail-closed.

## Câu hỏi cho người giám sát
- Không có.
