# REPORT (Executor — Round 23)

## Đã làm
Khắc phục toàn bộ **3 Major** trong `handoff/AUDIT.md` (Round 22 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **WP-2 / D1–D3 — Thống nhất quy tắc giao phiên XAU theo khoảng mở–đóng `[open_ts, close_ts)` cho cả 4h và 1h (`engine.py`: `_xau_interval_intersects_session`, `_is_xau_weekend_closed_close_ts`, `TwelveDataFetcher._is_synthetic_weekend_candle`, `fetch_candles`, `_count_session_bars_between`, `IndicatorOrchestrator._expected_next_session_close_ts`, `_expected_co_closing_tfs`, `_next_asset_schedule`, `_process_asset_close`, `_asset_scheduler_loop`)**:
   - Thêm `_xau_interval_intersects_session(open_ts_utc, close_ts_utc)` kiểm tra liệu nến `[open, close)` có giao với phiên giao dịch Spot Metals hay nằm trọn trong giờ nghỉ cuối tuần `[Fri 22:00, Sun 22:00] UTC`.
   - Cập nhật `_is_xau_weekend_closed_close_ts(close_ts_utc, tf_sec=3600)` và `_is_synthetic_weekend_candle(..., tf_sec=3600)` dùng chung quy tắc theo `tf_sec`: nến XAU `4h` mở lúc `Fri 20:00 UTC` (đóng `Sat 00:00 UTC`, có 2h giao dịch trước khi đóng cửa) không bị coi là nến cuối tuần, trong khi nến `1h` mở `Fri 23:00 UTC` vẫn bị đóng như cũ; bộ lọc nến synthetic phẳng nằm trọn trong giờ nghỉ vẫn giữ nguyên.
   - Truyền `tf_sec` đồng bộ ở tất cả các điểm gọi: lịch poll (`_next_asset_schedule`), batch hết hạn (`_process_asset_close`, `_asset_scheduler_loop`), bước lưới liên tục (`_expected_next_session_close_ts`), kiểm tra co-closing (`_expected_co_closing_tfs`), và đếm backfill (`_count_session_bars_between`).
   - Test mới: `TestRound23AuditFixes.test_round23_major1_xau_4h_weekend_boundary_bar_closes_sl_on_poll_and_restart` — xác minh nến XAU `4h` mở `Fri 20:00 UTC` (`close = Sat 00:00 UTC`, `low = 94.0`) đóng đúng track BUY (`SL = 95.0` -> `closed_sl`) ngay trong cả luồng poll lẫn luồng cold-restart backfill vào thứ Hai.
2. **WP-DISCORD — Đánh thức tức thì lượt chờ ngắn bên trong `send()` khi đổi webhook URL (`engine.py`: `DiscordNotifier._url_change_waiters`, `_wake_url_change_waiters`, `update_config`, `_sleep_until_or_url_change`, `send`)**:
   - `DiscordNotifier._sleep_until_or_url_change()` đăng ký `sleep_task` đang chờ `asyncio.sleep(wait_s)`; khi `update_config()` đổi webhook URL (`clean != prev_url`), `_wake_url_change_waiters()` hủy ngay giấc ngủ của `send()` để quay sang vòng thử tiếp theo trên URL mới ngay lập tức (không phải chờ hết `retry_after=45s` của URL cũ), đồng thời giữ nguyên giới hạn `_rate_limit_until_by_url[url_A]`.
   - Test mới: `TestRound23AuditFixes.test_round23_major2_hot_switch_wakes_inflight_send_sleeping_on_short_429` — webhook A trả `429 (retry_after=45)` tại `t=1000`, `POST /api/config` đổi sang B tại `t=1001` đánh thức `send()` gửi ngay sang B tại `t=1001` (`204`), và khi đổi lại về A tại `t=1002` thì A vẫn giữ giới hạn tới `t=1045`.
3. **WP-DISCORD — Luôn che token webhook hợp lệ kể cả có tiền tố `YOUR_` / `your_` (`engine.py`: `redact`)**:
   - Token trích xuất qua `_RE_DISCORD_WEBHOOK` từ URL đã cấu hình hoặc đang lưu (`CONFIG`, `os.environ`, `extra_secrets`) và các chuỗi nhạy cảm `extra_secrets` truyền trực tiếp từ nhánh lưu `.env` luôn được đưa vào danh sách che của `redact()` bất kể có tiền tố `YOUR_` hay `your_`.
   - Test mới: `TestRound23AuditFixes.test_round23_major3_redacts_valid_webhook_token_prefixed_with_YOUR_across_stdout_log_and_http` — dùng token `YOUR_valid_secret_token_abc123` trong `PermissionError`, kiểm tra đồng thời `stdout` của `_update_dotenv()`, `logger.error` và HTTP `500` JSON của `POST /api/config` đều không chứa token này.

### Bảng số liệu Q1 (Fixture UTC 6 nến `1h`, 2 lệnh BUY market, `entry=100.0`, `ATR=2.0`)
- Chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- **Nguồn cấu hình**:
  - `baseline_1.5_2.0_3.0`: hình học baseline quy định trong `TASK.md` (2 TP chia 50/50).
  - `tight_1.5_1.5_2.5` và `wide_2.0_2.5_4.0`: hai phương án thay thế do Executor chọn trong `compare_tp_sl_geometries()`.
  - `live_default_40_35_25`: đối chứng cấu hình live mặc định của `decide()` (3 TP `101.0 / 101.5 / 102.0`, tỷ lệ `40/35/25`, `SL=97.0`).

  | Hình học | `closed_count` (`bounds`) | `raw_sample_count` (`paired_clean`) | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `paired_clean_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** (Baseline theo `TASK.md`) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** (Phương án thay thế của Executor) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** (Phương án thay thế của Executor) | 2 | 1 (1) | 1 (50.0%) | -1.75R | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |
  | **`live_default_40_35_25`** (Đối chứng live `decide()`) | 2 | 1 (—) | 1 (50.0%) | -1.27R | — | -0.87R | -0.40R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest test_engine.py -k "TestRound19AuditFixes or TestRound23AuditFixes" -q`**: **`6 passed, 170 deselected in 1.03s`**.
2. **`python -m pytest -q`**: **`184 passed in 50.79s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound23AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
