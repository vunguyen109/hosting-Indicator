# REPORT (Executor) — Task 4 Round 4 (Yahoo Finance Commodities)

## Đã làm
- **`M2` (`[engine.py:10403, 10621]` `[REGRESSION] [R2 / Bất biến 3]` — Hoãn quyết định dùng vốn tại `Pass 3b` trong `_replay_synced_and_backfill_portfolio()` khi có vị thế Yahoo in-flight)**:
  - Cập nhật `_flush_deferred_capital_entries(self, max_ts: Optional[int] = None)` (`engine.py:11601`) hỗ trợ giới hạn timestamp `max_ts` để xả các lệnh chờ theo đúng thứ tự thời gian và danh mục (`max_ts=ts_step - 1` trước bước `ts_step`, và `max_ts=ts_step` ngay sau `Pass 3a` nếu không còn vị thế mở Yahoo in-flight ở `<= ts_step`).
  - Trong `_replay_synced_and_backfill_portfolio()` (`engine.py:10325-10505`): tại `Pass 3b`, khi `_has_inflight_yahoo_open_position_at(ts_step, exclude_asset=a)` là `True`, lệnh `BTC`/`ETH`/`XAU` được hoãn vào `_deferred_capital_entries_by_ts[ts_step]` (vẫn tiến checkpoint `pending_cps_by_asset` và buffer/chỉ báo bình thường), và được `_finalize_late_yahoo_init()` xả lại sau khi `WTI` đóng TP3 ở `Pass 3a` tại cùng timestamp `t1`.
- **Mở rộng test `M2` (`[test_engine.py:12817]`)**:
  - Bổ sung nhánh kiểm thử `_init_buffers()` vào `test_m2_late_yahoo_preserves_sqlite_exits_before_entries_and_free_cash`, so sánh trực tiếp trạng thái SQLite (`WTI=closed_tp3`, `BTC=open`) và `free_cash` (`25.82853625`) giữa hai kịch bản `WTI` trả về trong grace window và `WTI` trả về muộn qua `_background_yahoo_tasks`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Cả hai đường replay dùng chung vốn (`_process_portfolio_close()` live/poll và `_replay_synced_and_backfill_portfolio()` startup/reload) dùng chung cùng cơ chế `_has_inflight_yahoo_open_position_at()` + `_deferred_capital_entries_by_ts` + `_flush_deferred_capital_entries(max_ts=...)`.
- Toàn bộ Pre-Audit Gate chạy lại sau lần sửa cuối đạt 100%.

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_commodities_yahoo_r4.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **248 passed in 83.40s**.
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed in 0.03s**.
- `git diff --check -- engine.py test_engine.py`: thoát mã **0**.

## Chưa làm / hạn chế / chưa test
- Không gọi mạng Yahoo Finance thật trong test tự động (`Non-Goals`).

## Câu hỏi cho người giám sát
- Không có.
