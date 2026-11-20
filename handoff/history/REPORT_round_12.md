# REPORT (Executor — Round 12)

## Đã làm
Khắc phục triệt để toàn bộ **1 Blocker, 2 Major và 1 Minor** trong `handoff/AUDIT.md` (Round 11):

### Khắc phục Blocker
1. **WP-3 — Xử lý khung trả rỗng (`[]`) lúc khởi động/hot-reload và bootstrap lịch sử sâu khi khung đó phục hồi (`engine.py`: `IndicatorOrchestrator._trim_unpaired_shared_tail`, `_init_buffers`, `reload_asset_buffers`, `_process_asset_close`)**:
   - Trong `_trim_unpaired_shared_tail()`: khi một khung cùng đóng trả rỗng (`max_ts_by_tf[rtf] == 0`), vẫn giữ lại mốc giao nhau cuối cùng ở trạng thái chờ (`_pending_simultaneous_batches`) và cắt phần đuôi `>= blocked_ts` của khung kia.
   - Trong `_init_buffers()` và `reload_asset_buffers()`: không công bố advice hoặc tạo track mới trên tài sản đa khung khi còn khung cùng đóng rỗng (`has_empty_peer`), vẫn giữ đầy đủ backfill cho các active track đang mở.
   - Trong `_process_asset_close()`: khi một khung trước đó rỗng (`last_proc == 0 and len(buf) == 0`) phục hồi với lịch sử sâu hơn cửa sổ của khung kia (VD `4h` trả 60–300 nến), nạp toàn bộ nến `< target_close_ts` làm dữ liệu khởi tạo (bootstrap) trực tiếp vào buffer và chỉ đưa nến `>= target_close_ts` vào vòng replay đồng bộ `bars_by_ts`, tránh kẹt đồng đóng ở mốc quá khứ xa.
   - Đã thêm regression test cho ca `4h` trả `[]` lúc khởi động rồi phục hồi với lịch sử sâu hơn cửa sổ `1h`, xác nhận cả `advice` lẫn checkpoint ở `T+4h`.

### Khắc phục Major
1. **D1/D2 và WP-3 — Không chặn các nến sớm hơn đã sẵn sàng khi mốc đồng đóng cuối batch thiếu khung kia (`engine.py`: `IndicatorOrchestrator._process_asset_close`)**:
   - Khi `is_simul_batch` thiếu `target_close_ts` trên một khung, vẫn cập nhật hàng đợi `_pending_simultaneous_batches` nhưng không `return {}` sớm trước vòng replay; cho phép toàn bộ nến `< target_close_ts` đã sẵn sàng (VD `1h` tại `T+1h`, `T+2h`, `T+3h`) được xử lý ngay vào buffer, `RuleEngine`, `advice`, `SignalOutcomeTracker` (khớp lệnh & SL ngay ở lượt poll đầu tiên) rồi dừng sạch trước `target_close_ts`.
   - Đã thêm regression test kiểm tra market track tạo tại `T` khớp lệnh tại `T+1h` và đóng `CLOSED_SL` tại `T+2h`, checkpoint `1h` tiến tới `T+3h` ngay ở lần poll đầu tiên khi `4h` chưa có `T+4h`.
2. **D1/D2 và WP-DISCORD — Chặn phát lại cảnh báo Discord lịch sử trong lượt retry sau khởi động/hot-reload (`engine.py`: `IndicatorOrchestrator._startup_history_cutoff_ts`, `_init_buffers`, `reload_asset_buffers`, `_process_asset_close`)**:
   - Ghi nhận mốc giới hạn lịch sử `_startup_history_cutoff_ts[(asset, tf)] = max(..., int(obs_ts))` trong `_init_buffers()` và `reload_asset_buffers()`.
   - Trong `_process_asset_close()`, truyền `dispatch_alerts = (ts_step > cutoff_ts)` vào `_evaluate_rules_for_candle()`: các nến lịch sử thuộc mốc khởi động khi retry vẫn dựng đủ `RuleEngine` và `_recent_signals_by_stream` nhưng tắt gửi Discord; các nến live mới (`> cutoff_ts`) gửi Discord bình thường.
   - Đã thêm regression test kiểm chứng cả lượt retry phục hồi `T+4h` (có `BB_BREAKOUT_DOWN` trong lịch sử, 0 cảnh báo Discord) và nến live `T+5h` sau đó (gửi cảnh báo Discord bình thường).

### Khắc phục Minor
- Thêm helper `_push_if_not_older(buf, candle)` trong `IndicatorOrchestrator`, bỏ qua các nến lịch sử cũ hơn `buf.latest.ts` trước khi gọi `buf.push()` trong `reload_asset_buffers()` và `_process_asset_close()` (vẫn giữ dữ liệu cũ cho backfill tracker và vẫn cho phép thay thế nến có timestamp bằng `buf.latest.ts`), loại bỏ hoàn toàn spam `WARNING` trong log khi retry.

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
   - **`149 passed in 42.36s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound12AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 12):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 12):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               |  99 ++++++--
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 195 ++++++++++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
