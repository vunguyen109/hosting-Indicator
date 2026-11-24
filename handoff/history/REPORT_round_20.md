# REPORT (Executor — Round 20)

## Đã làm
Khắc phục toàn bộ **3 Major** và **1 Minor** trong `handoff/AUDIT.md` (Round 19 — 0 Blocker):

### Khắc phục Major
1. **WP-DISCORD — Replay nến không đặt lại số lượt retry hoặc vượt `retry_after` khi hết lượt (`engine.py`: `IndicatorOrchestrator._exhausted_signal_keys`, `_defer_failed_signal`, `_schedule_signal_dispatch`, `_dispatch_signal_once`, `_prune_retry_queue_for_stream`)**:
   - Khi `attempts > 5` trong `_defer_failed_signal()`, khóa cảnh báo `(asset, tf, signal_type, candle_ts)` được ghi vào `_exhausted_signal_keys` (giới hạn FIFO `2000` mục, chỉ dọn trong `_prune_retry_queue_for_stream()` khi checkpoint đã vượt nến đó), đồng thời dọn khỏi `_deferred_retries` và `_pending_retry_by_candle`.
   - Cả cổng `_schedule_signal_dispatch()` lẫn `_dispatch_signal_once()` kiểm tra `_exhausted_signal_keys` trước khi gửi, nên dù tracker ghi lỗi giữ nguyên checkpoint thì poll tiếp theo cũng không bao giờ gửi POST thứ 7.
   - Test mới: `TestRound20AuditFixes.test_round20_major1_exhausted_retry_never_replays_when_checkpoint_stuck` — mô phỏng 6 lần `429 (retry_after=65)` ở `0, 65, 130, 195, 260, 325s` với checkpoint giữ nguyên; poll ở `330s` và `400s` đều giữ nguyên `sess.calls == 6`.
2. **WP-DISCORD — Vòng retry bất đồng bộ không chặn asset khác & không lặp spin khi cùng luồng đang gửi (`engine.py`: `IndicatorOrchestrator._notifier_retry_loop`, `_active_dispatch_tasks`, `_on_dispatch_task_done`, `_is_stream_or_key_busy`, `_next_deferred_retry_due`, `_flush_deferred_retries`, `_dispatch_signal_once`)**:
   - `_notifier_retry_loop()` không `await asyncio.gather(*dispatched)` nữa mà chạy tác vụ gửi ở nền (`_active_dispatch_tasks`), dọn sạch khi hủy ở `finally:`, và đánh thức qua `_on_dispatch_task_done()` khi tác vụ hoàn tất. Nhờ đó một HTTP POST chậm của tài sản này không chặn lịch gửi tới hạn sớm hơn của tài sản khác.
   - Bổ sung `_is_stream_or_key_busy(sig)` kiểm tra cả `_inflight_keys`/`_inflight_streams` của `DiscordNotifier` và `_inflight_signal_keys`/`_scheduled_dispatch_keys` của orchestrator; các mục bị khóa luồng không được xếp lịch lặp hoặc tính vào `_next_deferred_retry_due()` cho đến khi tác vụ đang giữ luồng kết thúc (`_on_dispatch_task_done` / `finally`).
   - Khi `outcome == "inflight"` xảy ra ở `_dispatch_signal_once()`, cảnh báo được giữ trong `_deferred_retries` qua `_defer_without_attempt()` mà không tự đánh thức vòng lặp cho tới khi chủ sở hữu thật xong.
   - Test mới: `TestRound20AuditFixes.test_round20_major2_nonblocking_staggered_assets_and_zero_spin_same_stream` — xác minh BTC HTTP treo vẫn cho ETH (`due=+50ms`) gửi ngay ở `~60ms`; đồng thời 2 cảnh báo cùng luồng `("BTC", "1h")` qua 60 lượt event loop chỉ gọi notifier 1 lần trong lúc POST đầu treo, và sau khi POST đầu xong thì POST thứ 2 chạy đúng 1 lần rồi settle.
3. **WP-DISCORD — Giữ hạn HTTP `429` theo webhook / phạm vi rate limit (`engine.py`: `DiscordNotifier._rate_limit_until_by_url`, `get_rate_limit_until`, `get_rate_limit_remaining`, `send`, `IndicatorOrchestrator._notifier_rate_limit_until`, `_defer_without_attempt`, `_schedule_signal_dispatch`, `_flush_deferred_retries`)**:
   - `DiscordNotifier.send()` đọc `X-RateLimit-Scope` (lưu `last_rate_limit_scope`) và cập nhật `_rate_limit_until_by_url[self._webhook_url] = time.time() + retry_after` cho mọi phản hồi `429`.
   - Trước mỗi HTTP `session.post()` (tôn trọng lần ngủ retry nội bộ của chính lần gửi hiện tại nhưng chặn mọi lượt gọi mới hoặc khi có `429` mới xa hơn), `send()` kiểm tra `get_rate_limit_until()` và từ chối gửi sớm với `last_retry_after_seconds = rem`.
   - `_schedule_signal_dispatch()`, `_flush_deferred_retries()`, `_next_deferred_retry_due()` và `_dispatch_signal_once()` áp dụng `max(due, rl_until)` và hoãn các cảnh báo đến sau (như ETH dùng chung webhook khi BTC vừa dính `429 shared`) vào `_deferred_retries` mà không tốn `attempts` cho tới đúng mốc hết hạn.
   - Test mới: `TestRound20AuditFixes.test_round20_major3_shared_webhook_429_blocks_other_asset_and_defers_until_due` — BTC nhận `429 (X-RateLimit-Scope: shared, retry_after=65)` ở `t=0`; ETH ở `t=1` không tạo thêm POST (`calls=1`) và vào `_deferred_retries` với `due=t+65`; ở `t=30` không gửi; ở `t=66` cả BTC và ETH gửi thành công (`calls=3`).

### Khắc phục Minor
- Cập nhật `DiskWatchdog` (`engine.py`): đổi docstring, type hint tham số `dispatcher: Optional[Union[DiscordNotifier, TelegramDispatcher]]`, trường `self._notifier` và gọi `await self._notifier.send(msg)`.
- Test mới: `TestRound20AuditFixes.test_round20_minor_disk_watchdog_uses_notifier_attribute`.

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
1. **`python -m pytest test_engine.py -k TestRound20AuditFixes -q`**: **`4 passed, 162 deselected in 1.24s`**.
2. **`python -m pytest -q`**: **`174 passed in 47.32s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound20AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
