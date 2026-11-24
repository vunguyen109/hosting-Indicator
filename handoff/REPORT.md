# REPORT (Executor — Round 22)

## Đã làm
Khắc phục toàn bộ **3 Major** trong `handoff/AUDIT.md` (Round 21 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **WP-2 / D1–D4 — Khử trùng nến cùng timestamp (giữ bản cuối cùng) trước khi lọc lưới liên tục (`engine.py`: `IndicatorOrchestrator._filter_contiguous_candles`)**:
   - Trước khi kiểm tra lưới thời gian đóng nến liên tục, `_filter_contiguous_candles()` gộp các nến có cùng `int(c.ts)` (giữ bản xuất hiện sau cùng trong phản hồi) và lọc `c_ts <= int(obs_ts)`, rồi sắp tăng dần theo timestamp.
   - Khi một lượt poll trả hai bản ghi cùng timestamp (bản cũ trước, bản cập nhật OHLCV sau), cả `CircularBuffer` lẫn `SignalOutcomeTracker.process_closed_candle()` nhận đúng bản cập nhật mới nhất ngay trong chính lượt poll đó (không bỏ lỡ SL/TP).
   - Test mới: `TestRound22AuditFixes.test_round22_major1_duplicate_timestamp_candles_in_single_poll_keep_latest_for_buffer_and_sl` — poll trả hai bản cùng `t1` (`low=99` rồi `low=94 <= SL=95`) cập nhật `buf.latest.low == 94.0` và đóng track `closed_sl` ngay lập tức.
2. **WP-DISCORD — Tách hạn `429` theo webhook URL trong hàng đợi & đánh thức lại khi đổi đích (`engine.py`: `DiscordNotifier.update_config`, `send`, `IndicatorOrchestrator._notifier`, `_effective_due_for_key`, `on_notifier_config_changed`, `_defer_failed_signal`, `_defer_without_attempt`, `DashboardServer.handle_api_config`)**:
   - Tách riêng thời gian chờ không phụ thuộc URL (`_deferred_base_due`) khỏi hạn chờ `429` gắn với từng URL (`_deferred_url_rl_due[key][url]`) và luôn tính `_effective_due_for_key(key)` theo `_active_notifier_url()`.
   - Gắn callback `_on_config_changed` qua setter `_notifier` và gọi `on_notifier_config_changed()` từ cả `DiscordNotifier.update_config()` lẫn `POST /api/config`: tính lại `due` cho các tín hiệu đang chờ theo webhook mới và đánh thức `_notifier_retry_loop()` tức thì, giữ nguyên `attempts` và `base_due` do các lỗi khác.
   - Test mới: `TestRound22AuditFixes.test_round22_major2_hot_switch_webhook_clears_old_429_wait_for_queued_signals_and_wakes_retry_loop` — webhook A trả `429 (65s)` tại `t=1000`, `POST /api/config` đổi sang B tại `t=1001` đánh thức retry loop gửi cả tín hiệu đang chờ lẫn tín hiệu mới tới B ngay tại `t=1001`; đồng thời xác minh `attempts` và `base_due` non-429 vẫn bảo toàn khi đổi URL.
3. **WP-DISCORD — Che toàn diện token mới đang cập nhật trong log khi lưu cấu hình thất bại (`engine.py`: `redact`, `_update_dotenv`, `DashboardServer.handle_api_config`; `test_engine.py`: `test_major3_api_config_disk_write_failure_returns_500_and_keeps_old_config`)**:
   - Thêm tham số `extra_secrets` vào `redact(value, extra_secrets=None)` để extract và che cả full URL lẫn token mới đang chuẩn bị ghi trước khi `CONFIG` hay `os.environ` được cập nhật.
   - Truyền `safe_updates.values()` trong `_update_dotenv()` và `updates_to_save.values()` trong `POST /api/config` vào `redact(...)`, kèm thông tin loại ngoại lệ cố định.
   - Bổ sung assertion kiểm tra log mức `ERROR` trong `test_major3_api_config_disk_write_failure_returns_500_and_keeps_old_config` và thêm `TestRound22AuditFixes.test_round22_major3_dotenv_write_failure_redacts_new_token_in_stdout_and_error_log`.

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
1. **`python -m pytest test_engine.py -k "TestRound22AuditFixes or test_major3_api_config_disk_write_failure" -q`**: **`4 passed, 169 deselected in 0.73s`**.
2. **`python -m pytest -q`**: **`181 passed in 50.09s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound22AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
