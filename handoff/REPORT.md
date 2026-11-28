# REPORT (Executor — Round 4)

## Đã làm
Đã khắc phục dứt điểm toàn bộ **2/2 Major** còn lại từ `handoff/AUDIT.md` (Round 3):

- **[Major 1] `[R3][R6][Invariant 3]` Đồng bộ hóa bộ xử lý đóng nến danh mục đa tài sản giữa Live và Replay (`engine.py`, `test_engine.py`)**:
  - Thêm `_process_portfolio_close(asset_due_map, target_close_ts=..., retry_delay_seconds=..., max_retries=...)` trên `IndicatorOrchestrator`, gom toàn bộ asset/timeframe đóng cùng mốc thời gian vào một bước sắp xếp duy nhất theo thứ tự chuẩn hóa `(CONFIG["assets"] rank, TIMEFRAME_ORDER)`.
  - Tại mỗi `ts_step`, chạy Pass 3a xử lý toàn bộ vị thế đang mở/thoát (`open`, `partial_tp1`, `partial_tp2`) **trước** Pass 3b xử lý `pending_entry` + `maybe_create_track()` trên toàn bộ các asset tham gia (giải phóng slot & `free_cash` trước khi xét lệnh chờ cùng mốc timestamp, bất kể thứ tự nhận nến).
  - `_process_asset_close()` ủy quyền trực tiếp sang `_process_portfolio_close({asset: due_tfs}, ...)` (Single Source of Truth), đồng thời `_replay_synced_and_backfill_portfolio()` chuẩn hóa thứ tự `asset_specs` theo `CONFIG["assets"]` để không phụ thuộc thứ tự nạp asset.
  - Bổ sung `_portfolio_scheduler_loop()` trong `IndicatorOrchestrator.run()` nhóm tất cả asset đóng cùng mốc `min_close_ts` vào một chu kỳ `_process_portfolio_close()` thay vì chạy các task `_asset_scheduler_loop` độc lập (vẫn giữ `_asset_scheduler_loop` cho tương thích ngược).
- **[Major 2] `[R3][R4]` Khôi phục cờ TP & Breakeven SL khi `payload_json` rỗng (`engine.py`, `test_engine.py`)**:
  - Tại `_load_active_tracks()`, khi `payload_json` bị rỗng (`'{}'`) hoặc thiếu `tp_hit_flags`, khôi phục nhất quán `tp_hit_flags` từ trạng thái SQL (`partial_tp1` → `[True, False, False]`, `partial_tp2` → `[True, True, False]`, `closed_tp3` → `[True, True, True]`) kết hợp timestamp TP trong payload, đồng bộ `sl_active` và `sl_price` (fallback từ `avg_entry`/`actual_entry`), và kiểm tra bảo vệ `qty > 0` cho các vị thế `partial_tp1`/`partial_tp2` (fail-closed trả về `False` nếu dữ liệu mâu thuẫn không thể khôi phục).
- **Kiểm thử bổ sung (`test_engine.py`)**:
  - Thêm `test_r6_14_round3_audit_regressions_cross_asset_live_replay_parity_and_partial_tp1_empty_payload`: kiểm chứng hoán đổi thứ tự nhận nến `BTC` + `ETH` trên cùng timestamp `10800` khi đủ 5 slot trên cả `_process_portfolio_close` (live) và `_replay_synced_and_backfill_portfolio` (cả 4 tổ hợp cho `BTC=open, ETH=closed_tp3, free_cash=25.82853625`); đồng thời kiểm chứng `partial_tp1` restart với `payload_json = '{}'` bảo toàn `qty = 0.45` và `free_cash = 91.25644` khi nến kế tiếp chạm lại `TP1`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- **Live & Replay Portfolio Synchronization**: Rà soát đồng bộ giữa `IndicatorOrchestrator.run()`, `_portfolio_scheduler_loop()`, `_process_portfolio_close()`, `_process_asset_close()`, và `_replay_synced_and_backfill_portfolio()`.
- **DB Persistence & Recovery**: Rà soát đồng bộ `_init_db()`, `_load_active_tracks()`, `_save_track_status()`, `_apply_x5_position_to_track()`, và `_track_to_x5_position()`.
- Đã pass Pre-Audit Gate (`test_x5dca_simulation.py`, full `pytest -q`, `git diff --check`) với 0 lỗi trước khi nộp báo cáo Round 4.

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- (`x5dca_simulation.py`, `test_x5dca_simulation.py` giữ nguyên từ Round 3)

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest test_x5dca_simulation.py -q`:
  - Kết quả: `13 passed in 0.04s` (exit code `0`, 0 failed, 0 skipped).
- `python -m pytest -q`:
  - Kết quả: `221 passed in 83.79s (0:01:23)` (exit code `0`, 0 failed, 0 skipped).
- `git diff --check -- x5dca_simulation.py test_x5dca_simulation.py engine.py test_engine.py`:
  - Kết quả: exit code `0`.

## Chưa làm / hạn chế / chưa test
- Không chỉnh sửa `render_dashboard_html` / HTML/JS Dashboard và Discord templates (thuộc `Non-Goals`, tách sang `handoff/TASK_NEXT_X5DCA_UI.md`).

## Câu hỏi cho người giám sát
- Không có.
