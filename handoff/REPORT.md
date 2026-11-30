# REPORT (Executor) — Task 4 Round 3 (Yahoo Finance Commodities)

## Đã làm
- **`B1` (`[engine.py:5974]` — Bảo vệ chặt cấu trúc phản hồi Yahoo & cô lập lỗi parser)**:
  - Trong `YahooFinanceFetcher._parse_and_filter_1h_bars()` (`engine.py:5954-5984`): kiểm tra tường minh `isinstance` đối với `payload` (`dict`), `chart` (`dict`), `result` (`list`), `res0` (`dict`), `timestamp` (`list`), `indicators` (`dict`), `quote` (`list`), `quotes` (`dict`), và từng cột `open`/`high`/`low`/`close`/`volume` (`list`). Trả về `[]` khi sai kiểu thay vì gọi `len()`/`.get()` trực tiếp.
  - Trong `fetch_candles()` (`engine.py:6123-6130`): bọc `_parse_and_filter_1h_bars` và `_resample_1h_to_4h` trong `try ... except Exception`, log qua `redact()` và trả về `[]` để `run()` và scheduler không bị crash.
- **`M1` & `M3` (`[engine.py:10516, 11436, 12170]` `[R2 / Bất biến 3]` — Tách hẳn warmup & pending retry Yahoo khỏi vòng lập lịch nguồn khỏe)**:
  - Tách `_init_single_asset_buffers()` và `_finalize_late_yahoo_init()` (`engine.py:10516-10615`): `_init_buffers()` nạp đồng bộ nguồn chính (`BTC`, `ETH`, `XAU`) và cho Yahoo thời gian chờ giới hạn (`_startup_yahoo_grace_seconds`); tài sản Yahoo chưa xong được hoàn tất nền dưới `_get_portfolio_apply_lock()` để `run()` khởi động `_portfolio_scheduler_loop` ngay lập tức.
  - Thêm `_schedule_pending_yahoo_retry()`, `_on_pending_simultaneous_batch_updated()`, và `_scheduler_wakeup_event` (`engine.py:11436-11510`): mọi batch pending của Yahoo (kể cả từ callback muộn) chạy qua tác vụ retry nền riêng theo `_pending_batch_retry_seconds` mà không khóa `_portfolio_scheduler_loop` đang ngủ 3.600s hay lúc poll `BTC`/`ETH`/`XAU`. Vòng chờ của `_portfolio_scheduler_loop` dùng `asyncio.sleep` kết hợp `wakeup_ev.wait()` (`engine.py:12225-12244`).
- **`M2` (`[engine.py:11504, 11820]` `[REGRESSION]` — Giữ bất biến đóng trước, mở sau trên SQLite khi Yahoo về muộn)**:
  - Buffer, chỉ báo, rule và Pass 3a của nguồn khỏe (`BTC`, `ETH`, `XAU`) vẫn tiến hành ngay lập tức.
  - Thêm `_has_inflight_yahoo_open_position_at()`, `_execute_pass3b_entry()`, và `_flush_deferred_capital_entries()` (`engine.py:11504-11610`): khi một tài sản Yahoo đang in-flight có vị thế mở ở timestamp nhỏ hơn `ts_step`, các lệnh mở/fill Pass 3b tại `ts_step` (và `unsynced_live` backfill tương ứng) được xếp hàng tạm vào `_deferred_capital_entries_by_ts[ts_step]` và flush theo đúng thứ tự `(asset, timeframe)` ngay khi tác vụ Yahoo giải phóng `_inflight_yahoo_assets` (dù thắng hay lỗi), bảo đảm trạng thái SQLite và `free_cash` đồng nhất tuyệt đối giữa 2 thứ tự đến.
- **`M4` (`[engine.py:11460]` `[REGRESSION]` — Giải phóng `_inflight_yahoo_assets` khi nguồn đồng bộ lỗi)**:
  - Bọc `asyncio.gather(*sync_tasks.values())` trong `try ... except BaseException`: khi có ngoại lệ, hủy và await `yahoo_tasks`, xóa sạch khóa khỏi `_inflight_yahoo_assets` trước khi re-raise; đồng thời luôn dọn `_inflight_yahoo_assets.discard(asset)` ở mọi đường thoát của `_finalize_late_yahoo_fetch`.
- **`M5` (`[engine.py:6072]` `[R1]` — Kiểm tra biên 58 ngày bằng `start_ts_utc` gốc)**:
  - Tính điều kiện `(obs_ts - int(start_ts_utc)) <= 58 * 86400` theo `start_ts_utc` gốc trước khi căn lùi `aligned_p1` về đầu bucket `tf_sec` cho `period1`.
- **Kiểm thử hồi quy (`[test_engine.py]`)**:
  - Thêm 6 bài test chuyên biệt trong `TestYahooFinanceCommodities` (`test_b1_...`, `test_m1_...`, `test_m2_...`, `test_m3_...`, `test_m4_...`, `test_m5_...`).

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Kiểm tra đồng bộ tất cả điểm ghi `_pending_simultaneous_batches`, dọn `_inflight_yahoo_assets`, và đồng nhất Pass 3b giữa live và deferred flush qua `_execute_pass3b_entry()`.
- Toàn bộ Pre-Audit Gate chạy lại sau lần sửa cuối đạt 100%.

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_commodities_yahoo_r3.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **248 passed in 86.56s**.
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed in 0.05s**.
- `git diff --check -- engine.py test_engine.py`: thoát mã **0**.

## Chưa làm / hạn chế / chưa test
- Không gọi mạng Yahoo Finance thật trong test tự động (`Non-Goals`); toàn bộ xác minh qua `aiohttp.test_utils.TestServer`, mock SQLite tạm và event điều khiển thứ tự.

## Câu hỏi cho người giám sát
- Không có.
