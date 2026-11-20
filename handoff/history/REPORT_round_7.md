# REPORT (Executor — Round 7)

## Đã làm
Khắc phục triệt để toàn bộ **2 Blocker, 3 Major và 1 Minor** trong `handoff/AUDIT.md` (Round 6):

### Khắc phục Blocker
1. **D1/D2 — Phân trang Binance giữ đầu trang khi truyền `start_ts_utc` (`engine.py`: `BinanceFetcher.fetch_candles`, `IndicatorOrchestrator._fetch_from_checkpoint`)**:
   - Trong `BinanceFetcher.fetch_candles()`: khi `start_ts_utc is not None`, trả về `candles[:limit]` (giữ nguyên nến đầu tiên `T+1h` của trang phân trang tiến) thay vì `candles[-limit:]`; khi `start_ts_utc is None`, vẫn giữ `candles[-limit:]` cho truy vấn gần nhất.
   - Đã thêm regression test đi qua `BinanceFetcher` thực với HTTP mock đúng hợp đồng REST Binance (`startTime`, `limit=301`, 350 nến đã đóng qua 2 trang), xác nhận tải đủ toàn bộ 350 nến liên tiếp từ `T+1h` tới `T+350h`.
2. **D1/D2/WP-3 — Replay toàn bộ chuỗi liên tiếp trước khi bị `CircularBuffer(300)` loại bỏ & đồng bộ snapshot đúng mốc `T` (`engine.py`: `IndicatorOrchestrator._process_asset_close`, `_init_buffers`, `reload_asset_buffers`)**:
   - Trong Phase 1 của `_process_asset_close()`, chỉ đẩy các nến có `ts <= eval_ts` vào `buf` và tính `_compute_indicators_as_of(buf, eval_ts)` (bỏ hoàn toàn fallback sang `_compute_indicators_with_zone(buf)`), đảm bảo trong batch đồng thời `1h/4h` tại mốc đích `T` dù có 350 nến `1h` sau `T` thì snapshot `1h` truyền vào `decide()` vẫn đúng tại `T` (không nhìn trước tương lai).
   - Trong Phase 2 của `_process_asset_close()`, ghép `prior_bars` từ cả `buf._buf` và toàn bộ danh sách `new_closed` (`ts < eval_candle.ts`) để replay đầy đủ vào `SignalOutcomeTracker.backfill_active_tracks()` kể cả khi vượt 300 nến (không bao giờ đánh rơi nến đầu `T+1h` chạm SL); sau đó mới đẩy và đánh giá tuần tự từng nến trong `after_bars` (`> T`).
   - Tương tự trong `_init_buffers()` và `reload_asset_buffers()`: truyền toàn bộ danh sách `staged_to_push` đã lọc liên tục (không dùng `list(buf._buf)` bị cắt 300 nến) cho `backfill_active_tracks()`.

### Khắc phục Major
1. **D1/D2 — Dùng `_fetch_from_checkpoint(..., min_limit=300)` đồng nhất cho restart/hot-reload & hỗ trợ cửa sổ UTC (`start_date`/`end_date`) trong `TwelveDataFetcher` (`engine.py`: `TwelveDataFetcher.fetch_candles`, `_fetch`, `_fetch_from_checkpoint`, `_init_buffers`, `reload_asset_buffers`)**:
   - `_init_buffers()` và `reload_asset_buffers()` gọi `_fetch_from_checkpoint(..., min_limit=300)` đọc trực tiếp `_oldest_checkpoint()` (từ `_last_processed_close_ts`, buffer và `outcome_tracker._active_tracks`), đảm bảo restart/hot-reload với track cách 350 nến vẫn backfill đủ lịch sử và nạp đầy buffer.
   - `TwelveDataFetcher.fetch_candles()` nhận `start_ts_utc`, gửi `start_date` và `end_date` theo định dạng UTC (`%Y-%m-%d %H:%M:%S`) cùng `timezone="UTC"`, `order="ASC"`, và giữ đầu trang (`candles[:limit]`). `_fetch_from_checkpoint()` tiến cursor an toàn qua khoảng cuối tuần/ngày lễ cho TwelveData.
   - Đã kiểm thử restart thực sự bằng instance `SignalOutcomeTracker(db_path)` mới nạp lại cùng SQLite DB + `IndicatorOrchestrator` mới chạy `_init_buffers()` qua 350 nến.
2. **WP-2/D1/D2 — Lịch phiên NYSE đầy đủ ngày nghỉ lễ & phiên rút ngắn 13:00 ET cho OIL (`engine.py`: `_nyse_holidays`, `_nyse_early_close_dates`, `_nyse_session_close_times_et`, `next_oil_nyse_poll_schedule`, `_expected_next_session_close_ts`)**:
   - Bổ sung lịch nghỉ lễ chính thức NYSE (New Year's Day, MLK Day, Washington's Birthday, Good Friday, Memorial Day, Juneteenth, Independence Day, Labor Day, Thanksgiving, Christmas) và các phiên đóng sớm 13:00 ET (Black Friday, July 3, Christmas Eve).
   - Dùng chung `_nyse_session_close_times_et()` cho cả `next_oil_nyse_poll_schedule()` và `_expected_next_session_close_ts("OIL", ...)`.
   - Đã thêm regression test xuyên qua Thanksgiving 2026 (`2026-11-26`), phiên rút ngắn Black Friday (`2026-11-27`, đóng `13:30 ET`) và phiên mở cửa Thứ Hai kế tiếp (`2026-11-30 10:30 ET`).
3. **D3/D4 — Lệnh `limit` khớp trong nến xử lý TP tất định khi `candle.close` xác nhận TP sau fill (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Khi lệnh `limit` (`wait_pullback`) khớp trong thân nến (`not filled_at_open`) và không chạm SL:
     - Nếu `candle.close` xác nhận vượt TP (`close >= tp1` cho BUY, `close <= tp1` cho SELL) → ghi nhận tất định các mức TP được `candle.close` xác nhận.
     - Nếu chỉ râu nến (`high`/`low`) chạm TP còn `candle.close` không xác nhận → giữ nguyên chính sách chống look-ahead (defer sang nến kế tiếp).
   - Đã thêm regression test cho cả BUY và SELL có TP sau fill được `close` xác nhận (đóng `CLOSED_TP3`, `tp1_hit_at_ts == candle.ts`, `realized_r == +2.0R`) và ca wick-only vẫn giữ `OPEN`.

### Khắc phục Minor
- Cập nhật tên hàm và phạm vi kiểm chứng trong `handoff/REPORT.md` và `test_engine.py` khớp hoàn toàn với mã nguồn (`_oldest_checkpoint()` đọc trực tiếp `outcome_tracker._active_tracks`; đổi tên test XAU Round 6 thành `test_major1_xau_midweek_late_sl_candle_not_skipped_on_consecutive_polls`; kiểm thử restart thực sự bằng tracker mới trong `TestRound7AuditFixes`).

### Số liệu Q1 (Fixture UTC 6 nến `1h`, 2 lệnh BUY market, `ATR=2.0`)
- Chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`:

  | Hình học (`SL / TP1 / TP2` theo ATR) | `closed_count` | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** | 2 | 1 (50.0%) | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** | 2 | 1 (50.0%) | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** | 2 | 1 (50.0%) | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**:
   - **`130 passed in 41.18s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes`, `TestRound3AuditFixes`, `TestRound4AuditFixes`, `TestRound5AuditFixes`, `TestRound6AuditFixes`, `TestRound7AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 7):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 7):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 326 ++++++++++++++++++++------
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 331 +++++++++++++++++++++++++-
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
