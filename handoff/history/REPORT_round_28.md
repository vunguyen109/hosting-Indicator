# REPORT (Executor — Round 28)

## Đã làm
Khắc phục dứt điểm **1 Major** duy nhất trong `handoff/AUDIT.md` (Round 27 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **D1/D2/D4 — Thống nhất quy tắc replay theo nến của từng khung cho mọi track đang hoạt động (bao gồm `PENDING_ENTRY`) qua cả ba luồng (`engine.py`: `SignalOutcomeTracker.process_closed_candle`, `IndicatorOrchestrator.reload_asset_buffers`, `IndicatorOrchestrator._process_asset_close`)**:
   - **`reload_asset_buffers()`**: Chạy `backfill_active_tracks(asset, tf, raw_bars)` trực tiếp trên lịch sử liên tục đã xác minh của từng khung (`staged_to_push`), thống nhất với `_init_buffers()` cho cả track `PENDING_ENTRY` (market `now` và limit `wait_pullback`) lẫn track đã khớp (`OPEN`, `PARTIAL_TP1`, `PARTIAL_TP2`). Vẫn giữ `synced_bars` (`_trim_unpaired_shared_tail()`) cho `_latest_indicators`, `_compute_advice_for_asset()`, `maybe_create_track()`, và `_last_processed_close_ts`.
   - **`_process_asset_close()`**: Ở cuối chu kỳ (sau `bars_by_ts`), nếu stream không gặp lỗi ghi DB (`tf not in db_halted_tfs`) và vẫn còn active track bất kỳ trong `outcome_tracker._active_tracks` (kể cả `PENDING_ENTRY`), chạy `backfill_active_tracks(asset, tf, raw_to_push_by_tf[tf])` để xử lý khớp lệnh OHLC, SL/TP và pending expiry bằng nến đã settle của riêng khung đó mà không đẩy `_last_processed_close_ts` vượt trước mốc đồng bộ MTF.
   - **`SignalOutcomeTracker.process_closed_candle()`**: Khi một lệnh limit đang chờ (`PENDING_ENTRY`, `entry_type != "now"`) đã được đánh giá OHLC trên nến chưa chạm entry trong lúc chờ khung kia (`int(candle.ts) == int(last_eval) > signal_ts`), lượt poll đồng bộ MTF về sau tại đúng `candle.ts` nếu truyền `latest_advice` có `validity == "invalidated"` sẽ hủy lệnh sang `TrackStatus.INVALIDATED` (`closed_at_ts = int(candle.ts)`) mà không đếm lặp `pending_bars_elapsed`.
   - Test mới trong `TestRound28AuditFixes`:
     - `test_round28_major_pending_market_and_limit_orders_match_across_poll_reload_restart_and_4h_sync`: đối chiếu SQLite trên cả `entry_type="now"` và `entry_type="wait_pullback"` qua `poll`, `reload`, `restart` khi `1h` đóng `1700020800` (`open=99, low=94, close=94.5`) còn `4h` đến muộn -> cả 3 luồng đóng `closed_sl` với `actual_entry=99.0`, giữ `_last_processed_close_ts[("XAU", "1h")] == 1700017200`, và khi `4h` đến ở lượt poll tiếp theo cả `1h`/`4h` tiến lên `1700020800`.
     - `test_round28_major_unfilled_pending_limit_expiry_and_delayed_4h_invalidation_consistent_across_flows`: đối chiếu lệnh limit chưa chạm entry (`low=101 > 100`) qua `poll`, `reload`, `restart` trong cả 3 tình huống: chạm `pending_limit` (`expired`), chưa chạm limit (`pending_bars_elapsed == 1` không đếm lặp khi `4h` đến), và khi `4h` đến kèm MTF advice `invalidated` (đều đóng `invalidated` tại `1700020800`).

### Bảng số liệu Q1 (Fixture UTC 6 nến `1h`, 2 lệnh BUY market: `entry[0]=100.0`, `entry[1]=101.0`, `ATR=2.0`, `leverage=5`)
- Chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- Mô tả hàng `live_default_40_35_25`:
  - Lệnh 1 (`entry=100.0`): `SL=97.0`, `TP1=101.0 (40%) / TP2=101.5 (35%) / TP3=102.0 (25%)` -> chốt 40% tại `TP1=101.0` ở nến index 1 (`high=101.0`), sau đó nến index 2 (`high=109.0, low=94.0`) chạm cả `SL` lẫn `TP2/TP3` -> `status='ambiguous'` (`realized_r = conservative_r = -0.4667R`, `optimistic_r = +0.475R`; bị loại khỏi mẫu `raw`).
  - Lệnh 2 (`entry=101.0`): `SL=98.0`, `TP1=102.01 (40%) / TP2=102.515 (35%) / TP3=103.02 (25%)` -> nến fill index 4 (`high=102.0 < 102.01`) chưa chạm TP1, sau đó gap-through-SL ở nến index 5 (`open=94.0, close=94.5`) -> `status='closed_sl'` (`RealizedR=-2.33R`).

  | Hình học | `closed_count` (`bounds`) | `raw_sample_count` (`paired_clean`) | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `paired_clean_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** (Baseline theo `TASK.md`) | 2 (2) | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** (Phương án thay thế của Executor) | 2 (2) | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** (Phương án thay thế của Executor) | 2 (2) | 1 (1) | 1 (50.0%) | -1.75R | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |
  | **`live_default_40_35_25`** (Đối chứng live `decide()`) | 2 (2) | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.40R | -0.93R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest test_engine.py -k "TestRound28AuditFixes" -q`**: **`2 passed, 186 deselected in 2.13s`**.
2. **`python -m pytest -q`**: **`196 passed in 45.90s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound28AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
