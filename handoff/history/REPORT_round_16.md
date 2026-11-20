# REPORT (Executor — Round 16)

## Đã làm
Khắc phục triệt để toàn bộ **2 Major và 1 Minor** trong `handoff/AUDIT.md` (Round 15 — 0 Blocker):

### Khắc phục Major
1. **WP-3 — Hợp nhất nến bù trong cửa sổ buffer cho mọi kích thước buffer (kể cả `>= 60` và đầy `maxlen=300`) ở cả poll và hot-reload (`engine.py`: `IndicatorOrchestrator._merge_historical_into_buffer`, `reload_asset_buffers`, `_process_asset_close`)**:
   - `_merge_historical_into_buffer()` so sánh trực tiếp tuple timestamp trước và sau khi hợp nhất (`prev_ts_tuple != new_ts_tuple`), không giới hạn bởi `len(buf) < 60` và vẫn phát hiện thay đổi nội dung kể cả khi buffer đã đầy `maxlen=300`.
   - Cả `_process_asset_close()` và `reload_asset_buffers()` đều gọi `_merge_historical_into_buffer()`; khi cửa sổ buffer thay đổi, tính lại snapshot chỉ báo và seed lại trạng thái `RuleEngine` theo thứ tự nến trước khi quyết định ở mốc đồng đóng.
   - Đã thêm regression test khởi tạo buffer `1h` có đúng 60 nến thiếu `T-2h`, sau đó poll chung `1h`/`4h` trả nến bù `T-2h` trong cửa sổ 5 nến: xác nhận `ema_slow` và `atr` tại `T` khớp chính xác với buffer có lịch sử đầy đủ.
2. **WP-DISCORD — Phân biệt tín hiệu bị chặn theo chính sách (cooldown/dedup) khỏi lỗi gửi thật, dọn hàng chờ khi checkpoint tiến và tra cứu O(1) theo nến (`engine.py`: `DiscordNotifier._record_outcome`, `get_last_outcome`, `dispatch_signal`, `IndicatorOrchestrator._pending_retry_by_candle`, `_prune_retry_queue_for_stream`, `_dispatch_signal_once`, `_evaluate_rules_for_candle`, `_process_asset_close`)**:
   - `DiscordNotifier.dispatch_signal()` ghi nhận kết quả rõ ràng (`"delivered"`, `"suppressed"`, `"failed"`) theo khóa tín hiệu (giới hạn 2000 khóa) thông qua `get_last_outcome()`.
   - `_dispatch_signal_once()` coi cả `"delivered"` và `"suppressed"` (chặn có chủ đích bởi cooldown/dedup/inflight) là đã xử lý xong (không đưa vào hàng chờ retry); chỉ lưu các lỗi gửi thật vào `_pending_retry_by_candle` (khóa `(asset, tf, candle_ts)` → `{signal_type: Signal}`, giới hạn tối đa 200 bucket nến).
   - `_evaluate_rules_for_candle()` tra cứu O(1) trực tiếp theo `(asset, tf, candle_ts)` thay vì quét toàn bộ hàng chờ; `_prune_retry_queue_for_stream()` tự động dọn các bucket cũ hơn checkpoint mỗi khi checkpoint tiến.
   - Đã thêm regression test chạy 1.000 nến liên tiếp dùng `DiscordNotifier` thật ở chế độ console với cooldown mặc định (2 tín hiệu cùng luồng mỗi nến): `_pending_retry_by_candle` luôn giữ ở `0` (không rò bộ nhớ).

### Khắc phục Minor
- Cập nhật `README.md` (dòng 4, 6, 36, 57–58, 138–139) mô tả rõ luồng vận hành thực tế là **Discord Webhook** hoặc **Console Mode**, ghi rõ các biến `TG_BOT_TOKEN` / `TG_CHAT_ID` chỉ giữ để tương thích cấu hình cũ và loại bỏ trailing spaces để `git diff --check` sạch 100%.

### Bảng số liệu Q1 (Fixture UTC 6 nến `1h`, 2 lệnh BUY market, `entry=100.0`, `ATR=2.0`)
- Chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- **Nguồn cấu hình**:
  - `baseline_1.5_2.0_3.0`: hình học baseline quy định trong `TASK.md` (2 TP chia 50/50).
  - `tight_1.5_1.5_2.5` và `wide_2.0_2.5_4.0`: hai phương án thay thế do Executor chọn trong `compare_tp_sl_geometries()` để đối chiếu với baseline.
  - `live_default_40_35_25`: hàng đối chứng tái hiện cấu hình live mặc định của `decide()` cho BTC `1h` ở `entry=100.0, ATR=2.0` (3 TP tại `101.0 / 101.5 / 102.0`, tỷ lệ `40/35/25`, `SL=97.0`).

  | Hình học | `closed_count` (`bounds`) | `raw_sample_count` (`paired_clean`) | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `paired_clean_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** (Baseline theo `TASK.md`, 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** (Phương án thay thế do Executor chọn, 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** (Phương án thay thế do Executor chọn, 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -1.75R | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |
  | **`live_default_40_35_25`** (Đối chứng live `decide()`: 3 TP `101/101.5/102`, `SL=97`) | 2 | 1 (—) | 1 (50.0%) | -1.27R | — | -0.87R | -0.40R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `README.md`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**:
   - **`162 passed in 48.29s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound16AuditFixes`).
2. **`git diff --check -- engine.py test_engine.py README.md`**:
   - Thoát mã `0` (không lỗi whitespace).
3. **`git status --porcelain`** (trước khi commit Round 16):
   ```text
    M PROJECT_ARCHITECTURE.md
    M README.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
4. **`git diff --stat`** (trước khi commit Round 16):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    README.md               |  16 +-
    engine.py               | 124 +++++++---
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 104 +++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
