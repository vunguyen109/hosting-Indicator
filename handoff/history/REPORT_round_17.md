# REPORT (Executor — Round 17)

## Đã làm
Khắc phục triệt để toàn bộ **3 Major** trong `handoff/AUDIT.md` (Round 16 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **WP-2/WP-3 — Ưu tiên dữ liệu nguồn mới và phát hiện thay đổi OHLCV trên cùng timestamp trong `_merge_historical_into_buffer()` (`engine.py`: `IndicatorOrchestrator._merge_historical_into_buffer`)**:
   - Đổi thứ tự ưu tiên hợp nhất để nến mới từ nguồn ghi đè nến cũ trên cùng timestamp (`merged_by_ts` nạp `buf._buf` trước, sau đó ghi đè bằng `historical_bars`).
   - So sánh thay đổi theo toàn bộ nội dung `(ts, open, high, low, close, volume)` của cửa sổ buffer giữ lại thay vì chỉ so sánh tuple timestamp, đảm bảo cả poll và hot-reload đều cập nhật buffer, tính lại `_latest_indicators` và seed lại `RuleEngine` khi nguồn sửa giá OHLCV của nến đã đóng.
   - Đã thêm regression test sửa `close` từ `100.0` thành `150.0` trên cùng timestamp qua cả poll lẫn hot-reload, xác nhận cả buffer lẫn snapshot chỉ báo đều cập nhật thành `150.0`.
2. **WP-3 — Xóa tín hiệu xung đột cũ và đặt lại `RuleEngine._prev` trước vùng tính lại trong `_seed_rules_from_buffer()` (`engine.py`: `IndicatorOrchestrator._seed_rules_from_buffer`)**:
   - Trước khi chạy lại `RuleEngine` trên các nến cuối vùng tính lại `[start_ts, +inf)`:
     1. Xóa sạch các tín hiệu cũ có `ts >= start_ts` của luồng `(asset, tf)` khỏi `_recent_signals_by_stream` và `_recent_signals`.
     2. Đặt lại `RuleEngine._prev[asset][tf]` về nến ngay trước `tail_bars[0]` (hoặc xóa nếu không có nến trước).
     3. Replay `tail_bars` theo thứ tự thời gian với `dispatch_alerts=False` (giữ im lặng hoàn toàn với Discord).
   - Đã thêm regression test nạp nến bù `T-3h` làm hết hiệu lực tín hiệu `BB_BREAKOUT_DOWN` giả tại `T-1h`, xác nhận cả `_recent_signals_by_stream` lẫn quyết định `advice` tại `T` khớp tuyệt đối với đường chạy đủ lịch sử từ đầu.
3. **WP-DISCORD — Phân biệt `inflight` khỏi `suppressed` để lượt gửi trùng không khóa retry khi lượt đầu thất bại (`engine.py`: `DiscordNotifier.dispatch_signal`, `IndicatorOrchestrator._inflight_signal_keys`, `_dispatch_signal_once`, `_evaluate_rules_for_candle`)**:
   - `DiscordNotifier.dispatch_signal()` ghi nhận `"inflight"` riêng cho `"inflight_dedup"` / `"inflight_cooldown"`, tách biệt với `"suppressed"` (`"cooldown"` / `"dedup_window"`).
   - `IndicatorOrchestrator` duy trì `_inflight_signal_keys` để chặn tạo thêm lượt HTTP trùng khi lượt đầu còn đang chạy, đồng thời không bao giờ đánh dấu `_delivered_signal_keys` khi gặp `"inflight"`, để chính lượt đang chạy quyết định trạng thái giao và quyền retry.
   - Đã thêm regression test cho cả 2 trường hợp khi có lượt trùng trong lúc `send()` đang chờ: lượt đầu **thất bại** (replay thử lại `send()` lần 2 thành công) và lượt đầu **thành công** (replay không gửi trùng, `send()` chỉ gọi 1 lần).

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
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**:
   - **`165 passed in 47.64s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound17AuditFixes`).
2. **`git diff --check -- engine.py test_engine.py`**:
   - Thoát mã `0` (không lỗi whitespace).
3. **`git status --porcelain`** (trước khi commit Round 17):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
4. **`git diff --stat`** (trước khi commit Round 17):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               |  86 +++++--
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 194 +++++++++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
