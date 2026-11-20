# REPORT (Executor)

## Đã làm
Hoàn thành trọn bộ 4 gói trong `handoff/TASK.md` (Round 1):

### Gói 1 (`WP-2`): Chuẩn hóa Timestamp UTC, Lọc Nến Đóng & Đồng bộ Lưới Giờ Giao Dịch
- **Chuẩn hóa UTC & `TwelveDataFetcher.fetch_candles()`**: Luôn truyền `"timezone": "UTC"` trong query `params`; parse `datetime` tường minh với `datetime.timezone.utc`; quy ước thống nhất `Candle.open_ts_utc` và `Candle.ts` (`close_ts_utc = open_ts_utc + TF_SECONDS[interval]`), đồng bộ với mốc đóng nến Binance.
- **Lọc nến chưa đóng & nến synthetic phẳng cuối tuần**: Bỏ 100% nến có `close_ts_utc > observed_at_utc` và lọc bỏ nến phẳng cuối tuần (`open == high == low == close` và `volume == 0`) của `XAU/USD` và `USO` trong khung giờ Metals/NYSE đóng cửa.
- **`CircularBuffer.push()`**: Chặn nến lùi thời gian (`ts < last_ts`, ghi `logger.warning` và bỏ qua) và thay thế tại chỗ khi trùng timestamp (`ts == last_ts`).
- **Lịch poll & xử lý `XAG`**: Tăng độ trễ chờ chốt nến TwelveData lên `twelvedata_poll_offset_seconds = 20`; mở rộng `seconds_until_next_close(..., phase_offset_seconds=...)` hỗ trợ lưới đóng nến lệch `:30` cho `OIL/USO` (`1800s`) kèm theo dõi `_last_processed_close_ts`; vô hiệu hóa `XAG` với `enabled: False, disabled_reason: "disabled_plan_limit"` để tránh tốn quota request lỗi.
- **SQLite `data_quality` migration**: Thêm cột `data_quality TEXT NOT NULL DEFAULT 'clean'` (idempotent) và đánh dấu `suspect_tz` một lần cho các bản ghi lịch sử `XAU`/`OIL` trước bản vá (lưu mốc vào bảng `tracker_meta`).

### Gói 2 (`D1, D2, D5 & WP-3`): Khôi phục Tracker sau Restart, Chống Tạo Track Trùng & MTF Tất Định
- **Chống nhân đôi track (`D5`)**: Thêm cột `signal_candle_ts`, `last_evaluated_candle_ts`, chỉ mục duy nhất `UNIQUE(asset, timeframe, signal_candle_ts)` và dùng `INSERT OR IGNORE` trong `maybe_create_track()` (kèm alias `record_advice()`).
- **Backfill nến bị lỡ (`D1, D2`)**: Cài đặt `SignalOutcomeTracker.backfill_active_tracks()` duyệt tuần tự mọi nến đóng có `close_ts_utc > last_evaluated_candle_ts`, gọi trong `_init_buffers()`, `reload_asset_buffers()` và `_process()` trước khi xét tạo track mới; đảm bảo idempotent (không đánh giá lại nến cũ) và không bắn lại thông báo `RuleEngine` trên nến lịch sử lúc khởi động.
- **MTF As-Of Tất Định (`WP-3`), `Q-A` & `detect_conflict()`**:
  - Thêm `_compute_indicators_as_of(buf, decision_ts_utc)` chỉ sử dụng nến thỏa `close_ts_utc <= decision_ts_utc`.
  - Thêm `IndicatorOrchestrator.process_simultaneous_closes()` cập nhật xong toàn bộ buffer/indicator trước khi gọi `decide()`, đảm bảo bất biến thứ tự (`1h_first == 4h_first`).
  - Áp dụng phạt `-1` vào `confidence_score` khi `mtf_agree is None` (tương tự `mtf_agree is False`).
  - Sửa `detect_conflict()` lọc đúng cửa sổ `CONFLICT_LOOKBACK_CANDLES = 2` nến gần nhất theo `current_candle_ts - 2 * tf_sec` và tách `_recent_signals_by_stream` theo `(asset, timeframe)`.

### Gói 3 (`D3, D4, T3`): Mô hình Khớp Lệnh, Kiểm tra Phía Entry, Thứ tự Intrabar & Thống kê Chuẩn
- **Kiểm tra phía `wait_pullback` (`Q-B`)**: `BUY` chỉ gán `wait_pullback` tại `EMA20` khi `ema20 <= close` và `(close - ema20)/atr >= pullback_threshold`; `SELL` chỉ gán `wait_pullback` khi `ema20 >= close` và `(ema20 - close)/atr >= pullback_threshold`; ngược lại chuyển sang `entry_type = "now"` tại `close`.
- **Mô hình khớp lệnh (`D4`)**: `now` khớp tại `candle.open`; `BUY Limit` khớp khi `candle.low <= planned_entry` với `actual_entry = min(planned_entry, candle.open)`; `SELL Limit` khớp khi `candle.high >= planned_entry` với `actual_entry = max(planned_entry, candle.open)`.
- **Đếm nến Expiry, Ưu tiên SL/TP trước Expiry, Gap qua SL & Nến Ambiguous (`D3, V3`)**:
  - Đếm hạn theo số nến giao dịch thực sự đóng (`pending_bars_elapsed` hạn `5` nến; `open_bars_elapsed` hạn `72` nến `1h` / `18` nến `4h`).
  - Trên nến đạt hạn expiry, đánh giá SL/TP trước khi xét `expired`.
  - Tính giá thoát gap qua SL (`min(stop_loss, candle.open)` cho `BUY`, `max(stop_loss, candle.open)` cho `SELL`) thay vì kẹp cứng `-1.0R`.
  - Ghi nhận `same_bar_ambiguous = 1`, `conservative_r` (SL-first) và `optimistic_r` (TP-first) cho nến chạm đồng thời SL & TP.
- **Thống kê chuẩn (`T3`)**: `get_metrics()` / `get_performance_summary()` mặc định chỉ thống kê `data_quality = 'clean'`, tách `pending_expired_count` (`actual_entry IS NULL`) khỏi mẫu số `closed_count`, xuất đầy đủ `raw_win_rate`, `raw_expectancy_r`, `conservative_win_rate`, `conservative_expectancy_r`, `optimistic_win_rate`, `optimistic_expectancy_r`, `ambiguous_count`, `ambiguous_rate_pct`.

### Gói 4 (`WP-DISCORD` & `Q1`): Discord Webhook & Đánh giá Hình học TP/SL
- **`DiscordNotifier` (`WP-DISCORD`)**: Gửi HTTP POST JSON tới `DISCORD_WEBHOOK_URL` (chấp nhận `200/204`, retry khi `429` theo `retry_after`, timeout `10s`), giữ chống spam (`alert_cooldown_minutes`, `dedup_window_seconds`) và `alert_history`; redact URL trong mọi log/exception; bổ sung `GET /api/config` chỉ trả trạng thái boolean (`discord_configured`, `twelvedata_configured`, `telegram_enabled`) và hỗ trợ cập nhật `discord_webhook_url` qua `POST /api/config`.
- **Đánh giá hình học TP/SL (`Q1`)**: Cài đặt `compare_tp_sl_geometries()` so sánh công bằng `baseline_1.5_2.0_3.0` (`SL=1.5*ATR, TP1=2.0*ATR, TP2=3.0*ATR`) với `tight_1.5_1.5_2.5` và `wide_2.0_2.5_4.0` trên cùng fixture nến UTC và chính sách Gói 3.

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Lưu ý: `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, và `scripts/run_loop.sh` là các thay đổi chưa commit có sẵn trong working tree trước khi bắt đầu Round 1; Executor không chạm vào các file này và không stage vào commit của Executor).*

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q` → **`96 passed in 12.67s`** (toàn bộ 89 tests regression hiện có + 7 test mới cho Gói 1–4 đều pass 100%).
- Cập nhật assertion `GET /api/config` tại `test_engine.py:1780` từ `405` sang `200` (kiểm tra cờ boolean `discord_configured` và không lộ secret) theo đúng yêu cầu Gói 4 (`TASK.md:70`), và gắn logger `"indicator"` cho `TestOutcomeTrackerCandidateCheckLog` để pass ổn định trên cả `pytest` lẫn `unittest`.

## Chưa làm / hạn chế / chưa test
- Chưa chạy integration test trực tiếp với Discord Webhook thật hoặc TwelveData live API thật (đã kiểm thử bằng local `aiohttp.test_utils.TestServer` thật cho HTTP `204`, `429`, timeout và timezone UTC).
- Giữ class `TelegramDispatcher` như lớp tương thích ngược để không phá vỡ các test bảo mật `TestWPSecurity` hiện có, trong khi `IndicatorOrchestrator` và `DiskWatchdog` sử dụng `DiscordNotifier` làm kênh chính.

## Câu hỏi cho người giám sát
- Không có.
