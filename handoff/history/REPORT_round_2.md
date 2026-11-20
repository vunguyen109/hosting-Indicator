# REPORT (Executor — Round 2)

## Đã làm
Khắc phục triệt để toàn bộ **2 Blocker, 9 Major và 3 Minor** được nêu trong `handoff/AUDIT.md` (Round 1), đồng thời giữ nguyên 100% tiêu chí của Gói 1–4 trong `handoff/TASK.md`:

### Khắc phục Blocker
1. **WP-3 — Đồng bộ MTF trên đường chạy scheduler thực tế (`engine.py`: `_asset_scheduler_loop`, `_next_asset_schedule`, `_process_asset_close`, `run`)**:
   - Gom các khung thời gian đóng cùng mốc thời gian (VD `1h` và `4h` tại `12:00 UTC`) theo từng tài sản trong `_asset_scheduler_loop(asset)`.
   - `_process_asset_close()` chia làm 2 pha rõ ràng: **Pha 1** fetch đồng thời toàn bộ khung đến hạn (có retry khi 1 khung trễ), cập nhật xong tất cả `CircularBuffer` và `_latest_indicators` trước; **Pha 2** mới chạy `RuleEngine`, MTF As-Of `_compute_advice_for_asset()` và `SignalOutcomeTracker`. Đảm bảo bất biến thứ tự (`1h_first == 4h_first`) trên đường poll thực tế.
2. **WP-2/D1/D2/D5 — Migration & khôi phục trạng thái track cũ (`engine.py`: `_init_db`, `_load_active_tracks`)**:
   - Đánh dấu `suspect_tz` cho bản ghi lịch sử `XAU`/`OIL` trước khi backfill `signal_candle_ts = created_at_ts` cho các bản ghi `clean` (xử lý chống trùng trước khi tạo `UNIQUE` index) và backfill `last_evaluated_candle_ts` tối thiểu từ `MAX(closed_at_ts, entry_filled_at_ts, created_at_ts)`.
   - `_load_active_tracks()` đọc trực tiếp các cột SQL (`data_quality`, `signal_candle_ts`, `last_evaluated_candle_ts`, `pending_bars_elapsed`, `open_bars_elapsed`, `same_bar_ambiguous`, `conservative_r`, `optimistic_r`, `entry_filled_at_ts`), bảo toàn nhãn `suspect_tz` và khôi phục checkpoint an toàn từ `max(last_eval, tp2_hit, tp1_hit, entry_filled, created_at)` để không đánh giá lại nến đã khớp.

### Khắc phục Major
1. **WP-2 — Thống nhất biên đóng UTC giữa Binance và TwelveData (`engine.py`: `BinanceFetcher.fetch_candles`)**:
   - Binance tính `open_ts_utc = int(r[0]) // 1000` và `close_ts_utc = open_ts_utc + TF_SECONDS[interval]` giống hệt TwelveData, đồng thời lọc nghiêm ngặt theo `close_ts_utc <= observed_at_utc`.
2. **WP-2 — Lịch TwelveData không bỏ lỡ mốc trong cửa sổ settle 20s & OIL neo phiên NYSE (`engine.py`: `seconds_until_next_close`, `next_oil_nyse_poll_schedule`, `_effective_observed_ts`)**:
   - Khi `elapsed < offset` (đang nằm trong cửa sổ settle 20s), trả về `offset - elapsed` thay vì bỏ qua sang chu kỳ sau.
   - Bổ sung `next_oil_nyse_poll_schedule()` neo theo phiên chính thức NYSE `09:30..16:00 America/New_York` (`1h`: `10:30..16:00 ET`; `4h`: `13:30, 16:00 ET`).
   - Startup (`_init_buffers`) và hot-reload (`reload_asset_buffers`) dùng `_effective_observed_ts()` lùi 20s cho TwelveData để không checkpoint nến chưa settle.
3. **D1/D2 — Live backfill từ checkpoint của track & rollback khi lỗi ghi SQLite (`engine.py`: `_compute_fetch_limit`, `process_closed_candle`, `_finish_track`, `_process_asset_close`)**:
   - Tính số nến cần fetch dựa trên độ trễ của `track.last_evaluated_candle_ts`, backfill tuần tự từ `buf` trước nến mới nhất.
   - Snapshot trạng thái `track.__dict__` trước khi xử lý; chỉ tiến checkpoint và xóa khỏi `_active_tracks` sau khi SQLite `commit()` thành công (nếu lỗi ghi thì rollback giữ nguyên track active để thử lại).
4. **D3/D4 — Gap xuyên SL ngay lúc fill (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Xử lý đối xứng cả `BUY` (`candle.open <= stop_loss`) và `SELL` (`candle.open >= stop_loss`) khi gap xuyên SL ngay lúc mở nến fill: đóng ngay `CLOSED_SL` tại `candle.open`, tính `realized_r` theo `planned_risk` (cho kết quả âm `< -1.0R`), giữ nguyên chống look-ahead cho các trường hợp khớp bình thường.
5. **T3 — Chuẩn hóa mẫu số `closed_count`, hòa vốn & ambiguous (`engine.py`: `SignalOutcomeTracker.get_metrics`)**:
   - Tập `closed_count` gồm toàn bộ lệnh đã khớp (`actual_entry IS NOT NULL`) ở trạng thái kết thúc (`closed_tp3`, `closed_sl`, `expired` đã khớp, và `ambiguous`).
   - Lệnh hòa vốn (`realized_r == 0.0`, `breakeven_count`) được đưa vào mẫu số win rate; `raw_win_rate`/`raw_expectancy_r` tính trên tập đã khớp không ambiguous; `conservative_*` / `optimistic_*` / `ambiguous_rate_pct` tính trên toàn bộ `closed_count`.
6. **Q1 — Đóng track 2-TP khi khối lượng còn lại về 0 & đồng nhất `closed_count` (`engine.py`: `process_closed_candle`, `compare_tp_sl_geometries`)**:
   - Đóng `CLOSED_TP3` kèm `closed_at_ts` ngay khi phần còn lại `<= 1e-9` hoặc hết bậc TP (VD lệnh 2-TP 50%/50%).
   - `compare_tp_sl_geometries()` áp dụng đóng mark-to-market đồng nhất tại nến cuối fixture cho mọi track còn mở để toàn bộ hình học có cùng mẫu số `closed_count`.
7. **WP-DISCORD — Chặn SSRF URL Webhook & tắt HTTP redirect (`engine.py`: `_is_valid_discord_webhook_url`, `DiscordNotifier`, `handle_save_config`, `handle_get_config`)**:
   - Xác thực chặt HTTPS + hostname Discord hợp lệ + path `/api/webhooks/<id>/<token>` ở cả env lẫn `POST /api/config` (trả `400` cho URL sai); tắt redirect (`allow_redirects=False`) trong `session.post()`.
8. **WP-DISCORD — Khóa chống race condition khi gửi đồng thời (`engine.py`: `DiscordNotifier._inflight_keys`, `_inflight_streams`, `dispatch_signal`)**:
   - Giữ chỗ đồng bộ trước khi `await self.send(...)`, giải phóng trong `finally` để các lệnh gửi đồng thời không vượt qua dedup/cooldown.
9. **WP-3 — `detect_conflict()` xét toàn bộ tín hiệu trong cửa sổ 2 nến (`engine.py`: `ConfluenceDecisionEngine.detect_conflict`)**:
   - Không cắt `[-lookback:]` theo số lượng tín hiệu khi đã lọc theo cửa sổ thời gian `[current_candle_ts - lookback*tf_sec, current_candle_ts]`.

### Khắc phục Minor
1. **Q-A (`engine.py`: `check_mtf_agreement`)**: Trả `None` khi `trend_other_tf` là `None` hoặc `TrendState.NEUTRAL`.
2. **WP-DISCORD UI (`engine.py`: `HTML_DASHBOARD`)**: Cập nhật modal cấu hình sang trường mật khẩu `Discord Webhook URL` (`cfgDiscordWebhook`) và hiển thị trạng thái từ `GET /api/config` (`discord_configured`).
3. **Bổ sung Unit Tests thực tế (`test_engine.py`: `TestRound2AuditFixes`)**: Thêm 8 test chuyên biệt xác minh từng Blocker, Major, Minor (bao gồm 72-bar expiry thực, legacy DB migration qua `_init_buffers()`, scheduler MTF 2 chiều, Binance/TwelveData boundary, OIL NYSE schedule, SQLite rollback, gap fill BUY/SELL, SSRF + concurrent Discord dispatch).

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Không chạm vào `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`).*

## Cách kiểm tra / lệnh đã chạy và kết quả
- Lệnh: `python -m pytest -q`
- Kết quả: **`104 passed in 22.27s`** (0 failed, 0 skipped — gồm 89 regression tests gốc + 15 test suites mới cho Gói 1–4 và Round 2 Audit fixes).

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hay API TwelveData/Binance production (tất cả đều được kiểm thử bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực trong thư mục tạm).

## Câu hỏi cho người giám sát
- Không có.
