# REPORT (Executor) — Phase 1 Round 4

## Đã làm
- Khắc phục triệt để mục Major còn lại từ `handoff/AUDIT.md` (Round 3) tại `[engine.py:12269] [R3]`:
  - Trong `_finalize_late_yahoo_fetch`, giữ nguyên barrier `_pending_exec_4h_fetches[asset]` trong suốt thời gian chạy `await self._process_portfolio_close(...)` (chỉ dọn cuối hàm trong `finally:` kèm `_flush_ready_execution_batches()` dự phòng).
  - Trong `_process_portfolio_close`, khi đang xử lý dữ liệu `_prefetched` cho asset có barrier (`sorted_portfolio_ts`), chỉ giải phóng khóa barrier cho `ts_step` (hoặc `None` ở `ts_step` cuối) **sau khi** bước Pass 3b của chính `ts_step` đó đã thu thập xong ứng viên vào `step_exec_batch` — bảo đảm nến cũ hơn khi callback trả 2 nến liên tiếp tuyệt đối không làm xả sớm `BTC 1h` ở mốc đích trước khi `WTI 4h` cùng mốc đích được đưa vào batch.
- Bổ sung test hồi quy `test_round3_major2_late_yahoo_two_bars_still_prefers_4h` trong `test_execution_phase1.py` xác minh trực tiếp kịch bản callback trả 2 nến liên tiếp (`1699985600` stale + `1700000000` target): SQLite ghi nhận WTI cũ `REJECTED_STALE_SIGNAL`, WTI `4h` tại mốc đích đạt `SHADOW_APPROVED` và `BTC 1h` tại mốc đích bị từ chối `REJECTED_MAX_SLOTS`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Kiểm tra cả 2 nhánh kết thúc trong `_finalize_late_yahoo_fetch` (bình thường/rỗng/WAIT và exception/cancel): đều xóa barrier trong `finally` và gọi `await self._flush_ready_execution_batches()` để không bao giờ kẹt batch `1h` khi Yahoo lỗi hoặc không có tín hiệu.
- Pass toàn bộ Pre-Audit Gate (`285 passed in 101.32s`, `git diff --check` thoát mã 0).

## File đã thay đổi
- `engine.py`
- `test_execution_phase1.py` (tổng 27 tests Phase 1)
- `handoff/REPORT.md`, `handoff/history/REPORT_phase1_r4.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
1. `python -m py_compile engine.py` -> thoát mã `0`.
2. `python -m pytest -v test_execution_phase1.py` -> `27 passed in 11.24s`.
3. `python -m pytest -q` -> `285 passed in 101.32s` (258 tests cũ + 27 tests Phase 1).
4. `git diff --check` -> thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa kết nối private/Demo/Live OKX API (nằm ngoài phạm vi Phase 1).

## Câu hỏi cho người giám sát
- Không có.
