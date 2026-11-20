# REPORT (Executor — Round 8)

## Đã làm
Khắc phục triệt để toàn bộ **2 Blocker và 3 Major** trong `handoff/AUDIT.md` (Round 7):

### Khắc phục Blocker
1. **WP-3 — Tách Phase 2A / Phase 2B trong `_process_asset_close()` để quyết định MTF tại mốc đóng đồng thời `T` bất biến theo thứ tự `due_tfs` (`engine.py`: `IndicatorOrchestrator._process_asset_close`)**:
   - **Phase 2A**: Đánh giá `eval_candle` tại mốc `T` (rules, `_compute_advice_for_asset(..., decision_ts_utc=T)`, `backfill_active_tracks(prior_bars)`, `process_closed_candle(eval_candle)`, `maybe_create_track(eval_candle)`) cho **tất cả** khung đến hạn trong `due_tfs` trước khi đẩy bất kỳ nến nào sau `T`.
   - **Phase 2B**: Chỉ sau khi mọi khung đã chốt quyết định tại `T` mới đẩy và replay tuần tự `after_bars` (`> T`).
   - Đã thêm regression test chạy cả 2 thứ tự `["1h", "4h"]` và `["4h", "1h"]` với 300 nến `1h` sau `T`, khẳng định cả quyết định `1h` lẫn `4h` (`action`, `confidence_score`, `mtf_agreement`) đều trùng khớp tuyệt đối.
2. **WP-2/D1/D2 — Tự động cách ly track `suspect_tz` lệch lưới UTC sau restart để khôi phục backfill và live polling (`engine.py`: `SignalOutcomeTracker.quarantine_suspect_tz_track`, `IndicatorOrchestrator._filter_contiguous_candles`)**:
   - Khi `_filter_contiguous_candles()` nhận feed UTC chuẩn từ nguồn và phát hiện `anchor` của track đang mở mang `data_quality == 'suspect_tz'` bị lệch lưới UTC (ví dụ XAU `4h` checkpoint `05:00 UTC` từ máy UTC+7 trong khi feed UTC chuẩn nằm trên lưới `00/04/08/12/16/20 UTC`, không khớp `anchor` hay `expected_ts`):
     - Gọi `outcome_tracker.quarantine_suspect_tz_track()` chuyển track lệch múi giờ đó sang `status='expired'` (giữ nguyên `data_quality='suspect_tz'` trong SQLite, xóa khỏi `_active_tracks`).
     - Khởi tạo stream sạch sẽ từ danh sách `closed_valid` chuẩn UTC để nạp đầy buffer và tiếp tục live polling.
   - Đã thêm regression test migration hai lưới khác nhau (`05:00 UTC` trong DB cũ vs lưới `04/08/12/16/20 UTC` từ feed), xác nhận track bị cách ly đúng `suspect_tz`, buffer nạp đầy và poll nến `20:00 UTC` thành công.

### Khắc phục Major
1. **WP-2/D1/D2 — Fallback múi giờ US Eastern hỗ trợ đầy đủ DST (`EDT`/`EST`) khi runtime thiếu IANA `tzdata` (`engine.py`: `_USEasternTZ`, `_get_nyse_tz`)**:
   - Cài đặt `_USEasternTZ(datetime.tzinfo)` thuần Python theo đúng quy tắc DST Mỹ (EDT `UTC-4` từ Chủ Nhật thứ 2 tháng 3 `02:00 EST` đến Chủ Nhật đầu tháng 11 `02:00 EDT`; EST `UTC-5` phần còn lại).
   - Khi `ZoneInfo("America/New_York")` không khả dụng, `_get_nyse_tz()` ghi `logger.warning` rõ ràng và chuyển sang `_USEasternTZ` thay vì `UTC-5` cố định.
   - Đã thêm regression test mock `ZoneInfoNotFoundError` kiểm tra bằng mốc UTC cố định cho cả mùa hè **EDT** (`2026-06-01`, `10:30 ET == 14:30 UTC`) lẫn mùa đông **EST** (`2026-11-18`, `10:30 ET == 15:30 UTC`) trên cả `next_oil_nyse_poll_schedule()` và `_filter_contiguous_candles("OIL", "1h", ...)`.
2. **D1/D3 — Khôi phục bộ đếm `open_bars_elapsed` / `pending_bars_elapsed` khi migrate DB schema cũ (`engine.py`: `_count_session_bars_between`, `SignalOutcomeTracker._load_active_tracks`)**:
   - Trong `_load_active_tracks()`, nếu track ở trạng thái `open`/`partial_tp1`/`partial_tp2` có `open_bars_elapsed == 0` với `safe_last_eval > entry_filled_at_ts`, tự động khôi phục số nến giao dịch đã đóng giữa `entry_filled_at_ts` và `safe_last_eval` bằng `_count_session_bars_between()` (tính đúng theo lịch 24/7 cho BTC/ETH và lịch phiên cho XAU/OIL). Tương tự cho `pending_bars_elapsed`.
   - Đã thêm regression test nâng cấp DB schema cũ có lệnh BTC `1h` `partial_tp1` (khớp tại `T`, TP1 tại nến 30), xác nhận `open_bars_elapsed == 30` sau khi load và replay nến `31..72` hết hạn đúng `EXPIRED` ở nến thứ 72.
3. **WP-DISCORD — Xử lý chính xác HTTP `429` theo `retry_after` JSON / header `Retry-After` & không gửi lại sớm vượt ngân sách (`engine.py`: `DiscordNotifier.send`)**:
   - Đọc `retry_after` hữu hạn (`>= 0`) từ JSON; nếu thiếu hoặc không hợp lệ (kể cả khi JSON parse thành công nhưng không có khóa `retry_after`), luôn dự phòng đọc header `Retry-After`, cuối cùng mới mặc định `1.0s`.
   - Nếu `retry_after > _max_retry_after_seconds` (`60.0s`), ghi log cảnh báo và kết thúc lần gửi (`return False`) thay vì chờ `60s` rồi gửi lại sớm hơn thời điểm Discord cho phép.
   - Đã thêm regression test cho cả ca `429` có `retry_after=64.57` (hủy ngay sau 1 request, không sleep) và ca JSON hợp lệ thiếu `retry_after` kèm header `Retry-After: 5` (chờ đúng `5.0s` và gửi thành công lần 2).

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
   - **`135 passed in 43.73s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes`, `TestRound3AuditFixes`, `TestRound4AuditFixes`, `TestRound5AuditFixes`, `TestRound6AuditFixes`, `TestRound7AuditFixes`, `TestRound8AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 8):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 8):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 248 ++++++++++++++++++--
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 343 +++++++++++++++++++++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
