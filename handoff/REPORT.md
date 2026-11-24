# REPORT (Executor — Round 19)

## Đã làm
Khắc phục toàn bộ **2 Major** và **1 Minor** trong `handoff/AUDIT.md` (Round 18 — 0 Blocker):

### Khắc phục Major
1. **WP-DISCORD — Kiểm tra `retry_after` tại điểm gửi chung & bảo toàn `retry_after` của phản hồi `429` cuối (`engine.py`: `DiscordNotifier.send`, `IndicatorOrchestrator._is_deferred_waiting`, `_schedule_signal_dispatch`, `_dispatch_signal_once`, `_evaluate_rules_for_candle`)**:
   - Trong `DiscordNotifier.send()`, khi hết lượt thử nội bộ (`attempt + 1 >= retries`) mà phản hồi vẫn là HTTP `429`, ghi `self.last_retry_after_seconds = float(retry_after)` trước khi `return False` (thống nhất với nhánh `retry_after > max_wait`), không làm rơi `retry_after` của lần `429` cuối.
   - Đưa gate `_is_deferred_waiting(deliv_key)` và `_scheduled_dispatch_keys` vào `_schedule_signal_dispatch()` làm cổng gửi chung cho cả `_evaluate_rules_for_candle()` (cả đường replay nến khi checkpoint chưa tiến và bucket `_pending_retry_by_candle`) lẫn `_flush_deferred_retries()`.
   - Kiểm tra trực tiếp `_is_deferred_waiting(deliv_key)` ngay đầu `_dispatch_signal_once()`, đảm bảo không đường gọi nào gửi trước `due_ts`. Khi vượt quá 5 lần deferred retry trong `_defer_failed_signal()`, dọn đồng bộ cả `_pending_retry_by_candle`.
   - Test mới (`TestRound19AuditFixes`):
     - `test_round19_major1a_candle_replay_after_tracker_failure_respects_retry_after`: đi qua `_process_asset_close()`, tracker ghi lỗi làm checkpoint giữ nguyên, HTTP `429 (retry_after=65)` ở `t=0`; poll lại ở `t=30` không gửi request (`calls=1`); ở `t=70` gửi lại thành công (`calls=2`).
     - `test_round19_major1b_three_429_exhausted_send_preserves_final_retry_after`: đi qua `_process_asset_close()`, 3 phản hồi `429 (retry_after=20)` ở `t=0, 20, 40` làm cạn retry nội bộ của `send()`, ghi `due = 40 + 20 = 60`; poll ở `t=45` không gửi (`calls=3`); poll ở `t=61` gửi thành công (`calls=4`).
2. **WP-DISCORD — Tác vụ nền retry tự thức theo `due_ts`, độc lập với lịch poll nến (`engine.py`: `IndicatorOrchestrator._notifier_retry_loop`, `_next_deferred_retry_due`, `_defer_failed_signal`, `run`)**:
   - Thêm tác vụ `_notifier_retry_loop()` vào danh sách `tasks` trong `IndicatorOrchestrator.run()` (cùng vòng đời startup/cancellation/shutdown ở `finally:`).
   - `_notifier_retry_loop()` dùng `asyncio.Event` (`_retry_wakeup_event`, được kích hoạt bởi `_defer_failed_signal()`) kết hợp chờ đúng tới `next_due = _next_deferred_retry_due()`, tự đánh thức và gọi `_flush_deferred_retries()` đúng mốc `due_ts` mà không chờ lịch poll nến.
   - Test mới (`TestRound19AuditFixes.test_round19_major2_run_retry_task_fires_at_due_ts_while_candle_schedulers_sleep`): chạy vòng đời `IndicatorOrchestrator.run()` với đồng hồ giả tại thứ Bảy `2026-11-21 12:00:35 UTC` (scheduler nến ngủ `>= 3500s`), phát tín hiệu gặp HTTP `429 (retry_after=65s)` và xác nhận tác vụ `notifier_retry` tự gửi lại thành công đúng tại `+65s` với `0` poll nến phát sinh trong lúc chờ, rồi dừng sạch khi hủy `run()`.

### Khắc phục Minor
- Xóa trường chết `self._advice_refresh_streams` trong `IndicatorOrchestrator.__init__()` (`engine.py`).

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
1. **`python -m pytest test_engine.py -k TestRound19AuditFixes -q`**: **`3 passed, 159 deselected in 0.58s`**.
2. **`python -m pytest -q`**: **`170 passed in 46.07s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound19AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
