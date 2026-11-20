# REPORT (Executor — Round 15)

## Đã làm
Khắc phục triệt để toàn bộ **1 Major và 3 Minor** trong `handoff/AUDIT.md` (Round 14 — 0 Blocker):

### Khắc phục Major
1. **WP-3 — Hợp nhất toàn bộ nến lịch sử có timestamp mới vào buffer (kể cả nến điền vào khoảng trống giữa đáy và đỉnh khi nến đầu trùng đáy buffer) (`engine.py`: `IndicatorOrchestrator._merge_historical_into_buffer`)**:
   - Loại bỏ điều kiện chỉ hợp nhất khi có nến cũ hơn đáy buffer (`int(c.ts) < oldest_in_buf`). Thay vào đó, kiểm tra bất kỳ nến nào trong `historical_bars` có timestamp chưa có trong `buf` (`existing_ts`), hợp nhất theo thứ tự timestamp tăng dần, giữ nguyên bản trong buffer nếu trùng timestamp, rồi tính lại chỉ báo và seed lại `RuleEngine` trước khi quyết định ở mốc đồng đóng.
   - Đã thêm regression test với buffer `4h` bắt đầu bằng 5 nến thưa có đáy trùng chính xác với đáy của chuỗi 80 nến đầy đủ, xác nhận sau lượt retry buffer tăng lên đủ 80 nến, `ema_slow`, `atr` và `mtf_agreement` đều khác `None`.

### Khắc phục Minor
1. **WP-DISCORD — Lưu và thử lại tín hiệu giao lỗi khi replay sau lỗi SQLite, đồng thời giữ khử trùng tín hiệu đã giao thành công (`engine.py`: `IndicatorOrchestrator._pending_retry_signals`, `_dispatch_signal_once`, `_evaluate_rules_for_candle`)**:
   - Khi gửi tín hiệu cho `(asset, tf, candle_ts)`, lưu vào `_pending_retry_signals` theo khóa `(asset, tf, signal_type, candle_ts)` và chỉ xóa khỏi hàng chờ retry / đánh dấu vào `_delivered_signal_keys` khi gửi thành công (`res is not False`). Khi replay lại nến đó sau lỗi SQLite, tự động thử lại mọi tín hiệu chưa giao thành công (kể cả tín hiệu chuyển trạng thái như `EMA_CROSS_UP` mà `RuleEngine._prev` không phát lại).
   - Đã thêm regression test có track đang hoạt động thực sự gây `_stream_write_failed=True` và giữ nguyên checkpoint ở lượt đầu: xác nhận `BB_BREAKOUT_UP` (giao thành công lượt 1) chỉ gửi 1 lần, còn `EMA_CROSS_UP` (giao lỗi lượt 1) được thử lại thành công ở lượt 2.
2. **D4 — Áp dụng giá mở cửa của nến kế tiếp cho lệnh market (`entry_type == "now"`) trước khi xét `latest_advice.validity` cuối nến (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Chỉ áp dụng hủy theo `latest_advice.validity == INVALIDATED` cho lệnh chờ (`track.entry_type != "now"`). Lệnh market khớp tất định tại `candle.open` trước khi advice cuối nến hình thành, đảm bảo đường live và đường backfill sau restart cho kết quả giống nhau 100%.
   - Đã thêm regression test đối chiếu trực tiếp đường live (với `latest_advice` mang `INVALIDATED` tường minh) và đường backfill trên cùng dữ liệu: cả hai cùng ghi `OPEN` với `actual_entry=102.0`.
3. **WP-DISCORD — Đồng bộ đầy đủ mục lục, sơ đồ kiến trúc, lệnh chạy và log mẫu trong `README.md`**:
   - Cập nhật dòng tiêu đề tài sản/khung thời gian (`BTC/ETH/XAU/OIL`, `1h`/`4h`), liên kết mục lục mục 3, sơ đồ kiến trúc (Discord Webhook + SQLite), hướng dẫn chạy local và log khởi động mẫu.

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
   - **`160 passed in 46.68s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound15AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 15):
   ```text
    M PROJECT_ARCHITECTURE.md
    M README.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 15):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    README.md               |  39 ++--
    engine.py               |  42 ++--
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 154 ++++++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
