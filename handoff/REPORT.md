# REPORT (Executor — Round 3)

## Đã làm
Khắc phục dứt điểm toàn bộ **2 Blocker, 6 Major và 1 Minor** của `handoff/AUDIT.md` (Round 2):

### Khắc phục Blocker
1. **D1/D2/D5 — Chuẩn hóa timestamp Binance legacy lệch `-1s` (`engine.py`: `_normalize_legacy_binance_ts`, `_init_db`, `_load_active_tracks`)**:
   - Thêm helper `_normalize_legacy_binance_ts()` chuyển các mốc `close_ms // 1000` (VD `3599 -> 3600`, `7199 -> 7200`) về đúng biên đóng UTC trong cả cột SQL (`created_at_ts`, `entry_filled_at_ts`, `closed_at_ts`, `signal_candle_ts`, `last_evaluated_candle_ts`) lẫn các trường timestamp bên trong `payload_json` trước khi tạo `UNIQUE` index và khôi phục checkpoint.
   - Xử lý an toàn tránh xung đột nếu khóa chuẩn hóa đã tồn tại; replay sau nâng cấp không đánh giá lại nến đã fill và không sinh 2 khóa `3599`/`3600`.
2. **D1/D2 — Dừng ngay khi lỗi ghi SQLite giữa lượt backfill (`engine.py`: `SignalOutcomeTracker._last_write_failed`, `last_backfill_ok`, `backfill_active_tracks`, `_init_buffers`, `_process_asset_close`)**:
   - `backfill_active_tracks()` đặt `last_backfill_ok = False` và `break` ngay tại nến ghi lỗi (không nhảy sang nến kế tiếp).
   - `_process_asset_close()` và `_init_buffers()` kiểm tra `last_backfill_ok` / `_last_write_failed`, hoàn tác `_last_processed_close_ts` và không xử lý nến mới hơn hay tạo track mới cho đến khi các nến trước được lưu thành công.

### Khắc phục Major
1. **WP-3 — Giữ batch đồng thời ở trạng thái chờ khi 1 khung đến trễ (`engine.py`: `IndicatorOrchestrator._pending_simultaneous_batches`, `_process_asset_close`)**:
   - Với batch đóng đồng thời (`len(due_tfs) > 1` có `target_close_ts`), retry các khung thiếu `c.ts >= target_close_ts` tối đa `max_retries` lần; nếu vẫn thiếu, lưu vào `_pending_simultaneous_batches` và trả `{}` mà không tiến checkpoint, không gọi `decide()` với snapshot cũ và không tạo track.
2. **WP-2 — Đồng nhất mốc đóng nến cuối phiên OIL (`16:00 ET`) giữa Fetcher và Scheduler (`engine.py`: `_compute_candle_close_ts_utc`, `TwelveDataFetcher.fetch_candles`, `next_oil_nyse_poll_schedule`)**:
   - Dùng chung quy tắc `_compute_candle_close_ts_utc()`: với `USO` trong phiên chính NYSE (`09:30..16:00 ET`), nến cuối phiên `1h` (`15:30 ET`) và `4h` (`13:30 ET`) đều có mốc đóng `16:00 ET` (UTC), khớp 100% với lịch poll `16:00:20 ET`.
3. **D3/D4 — Tính P&L từ giá khớp và giá thoát thực tế khi gap xuyên SL ngay lúc fill (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Tính `realized_r` và `realized_margin_pnl_pct` chặt chẽ từ `(actual_entry -> gap_exit)` với mẫu số R `planned_risk = max(|planned_entry - stop_loss|, 1e-6)` khi SL nằm sai phía sau gap mở cửa (`actual_entry == gap_exit == candle.open` -> `0.0R`, `0.0%` margin PnL cho cả market/limit BUY & SELL).
4. **T3 — Track ambiguous legacy thiếu dữ liệu cận không bị gán cứng `-1`/`0` (`engine.py`: `SignalOutcomeTracker.get_metrics`)**:
   - Giữ nguyên `closed_count` gồm toàn bộ track đã khớp và kết thúc, đồng thời tách `ambiguous_missing_bounds_count` và `bounds_sample_count`; các cận `conservative_*` / `optimistic_*` chỉ tính trên `bounds_sample_count` có dữ liệu cận thực sự.
5. **WP-DISCORD — Xử lý lỗi `parsed.port` an toàn (`engine.py`: `_is_valid_discord_webhook_url`)**:
   - Đọc `parsed.port` và `parsed.hostname` bên trong `try ... except ValueError`, từ chối mọi port tường minh trên host Discord, trả HTTP `400` trên `POST /api/config` và fallback an toàn sang Web/Console mode lúc khởi động.
6. **Q1 — Kết quả so sánh hình học TP/SL trên fixture UTC có đủ gap xuyên SL và nến ambiguous**:
   - **Fixture**: 6 nến đóng chuẩn UTC (`1h`), 2 lệnh BUY market (`idx=0` chạm nến ambiguous `high=109, low=94`; `idx=3` gap xuyên SL tại `open=94` sau khi fill `101`, `ATR=2.0`), chính sách đóng cuối fixture đồng nhất: mark-to-market theo giá `close` của nến cuối fixture với `status='expired'` cho mọi track còn mở để toàn bộ hình học có cùng mẫu số `closed_count`.

   | Hình học (`SL / TP1 / TP2` theo ATR) | `closed_count` | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
   | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
   | **`baseline_1.5_2.0_3.0`** | 2 | 1 (50.0%) | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
   | **`tight_1.5_1.5_2.5`** | 2 | 1 (50.0%) | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
   | **`wide_2.0_2.5_4.0`** | 2 | 1 (50.0%) | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |

### Khắc phục Minor
- Bổ sung kiểm thử `TwelveDataFetcher` dưới 2 cấu hình múi giờ hệ điều hành (`UTC` và `Asia/Ho_Chi_Minh`) và kiểm thử chạm **TP (`CLOSED_TP3`)** lẫn chạm **SL (`CLOSED_SL`)** trên đúng **nến thứ 72** (đều ưu tiên trước `EXPIRED`) tại `test_engine.py`: `TestRound3AuditFixes.test_major6_and_minor1_q1_gap_ambiguous_tz_independence_and_72nd_bar_tp_sl`.

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Không sửa `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`).*

## Cách kiểm tra / lệnh đã chạy và kết quả
- Lệnh: `python -m pytest -q`
- Kết quả: **`111 passed in 26.54s`** (0 failed, 0 skipped — gồm 89 regression tests gốc + 22 test suites mới trong `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes`, và `TestRound3AuditFixes`).
- Đã chạy độc lập script trích xuất kết quả `compare_tp_sl_geometries()` cho bảng Q1 ở trên (tất cả 3 hình học đạt `closed_count=2`, `ambiguous_count=1`).

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (tất cả đã được kiểm thử cục bộ qua `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
