# REPORT (Executor — Round 21)

## Đã làm
Khắc phục toàn bộ **2 Major** và **2 Minor** trong `handoff/AUDIT.md` (Round 20 — 0 Blocker):

### Khắc phục Major
1. **WP-DISCORD — Phản hồi `200/204` đến muộn không xóa hạn chờ `429` đang còn hiệu lực (`engine.py`: `DiscordNotifier.send`)**:
   - Khi nhận HTTP `200/204`, `DiscordNotifier.send()` chỉ xóa mục trong `_rate_limit_until_by_url[target_url]` và `_rate_limit_scope_by_url[target_url]` nếu `existing_until <= time.time()` (đã hết hạn).
   - Nếu một request khác vừa thiết lập hạn `429` xa hơn trong khi request cũ còn đang chờ, phản hồi `204` đến muộn giữ nguyên hạn chờ đó cho các lượt gửi tiếp theo.
   - Test mới: `TestRound21AuditFixes.test_round21_major1_late_204_never_clears_newer_429_rate_limit` — BTC gửi trước (đang treo), ETH nhận `429 shared (retry_after=65)` tại `t=1000`, `204` của BTC về tại `t=1001` giữ nguyên `due=1065`, XAU tại `t=1001` không tạo POST thứ 3 mà được hoãn tới `t=1065` rồi gửi thành công tại `t=1066`.
2. **WP-DISCORD — Chụp `target_url` theo từng POST để hot-reload webhook không làm sai hạn chờ (`engine.py`: `DiscordNotifier.update_config`, `send`)**:
   - Đầu mỗi attempt trong `send()`, chụp `target_url = self._webhook_url` và dùng chính `target_url` cho `session.post(target_url, ...)` lẫn việc kiểm tra/cập nhật `_rate_limit_until_by_url[target_url]` và `_rate_limit_scope_by_url[target_url]`.
   - `update_config()` đồng bộ `last_rate_limit_scope` theo webhook đang kích hoạt và không xóa hạn của URL cũ; nếu response `429` đến từ URL cũ sau khi đã chuyển sang URL mới, `last_retry_after_seconds` chỉ phản ánh trạng thái URL hiện tại.
   - Test mới: `TestRound21AuditFixes.test_round21_major2_hot_reload_during_inflight_post_scopes_429_to_original_url` — đổi webhook từ A sang B khi POST tới A đang treo; A nhận `429 (65s)` chỉ gắn hạn lên A (`2065`), B gửi được ngay, và khi cấu hình quay lại A tại `t=2002` thì A vẫn bị chặn không gửi POST.

### Khắc phục Minor
1. **`DiskWatchdog.run()` chỉ đặt `_alerted = True` khi notifier xác nhận thành công (`engine.py`: `DiskWatchdog.run`)**: giữ `logger.critical` và kiểm tra `sent_ok = await self._notifier.send(msg); self._alerted = bool(sent_ok)` để thử gửi lại ở chu kỳ sau nếu lần trước bị `429` / lỗi mạng.
   - Test mới: `TestRound21AuditFixes.test_round21_minor1_disk_watchdog_retries_after_notifier_failure`.
2. **Sửa type hint `DiskWatchdog.__init__` bỏ `Union` chưa import (`engine.py`: `DiskWatchdog.__init__`)**: dùng `dispatcher: DiscordNotifier | TelegramDispatcher | None`.
   - Test mới: `TestRound21AuditFixes.test_round21_minor2_disk_watchdog_get_type_hints_no_name_error`.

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
1. **`python -m pytest test_engine.py -k TestRound21AuditFixes -q`**: **`4 passed, 166 deselected in 0.88s`**.
2. **`python -m pytest -q`**: **`178 passed in 46.19s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound21AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
