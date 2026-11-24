# REPORT (Executor — Round 27)

## Đã làm
Khắc phục dứt điểm **2 Major** trong `handoff/AUDIT.md` (Round 26 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **D1/D2 — Đồng bộ đánh giá SL/TP/expiry theo nến của từng khung cho track đã khớp trên cả ba luồng (`engine.py`: `IndicatorOrchestrator._init_buffers`, `reload_asset_buffers`, `_process_asset_close`)**:
   - **`reload_asset_buffers()`**: Chạy `backfill_active_tracks(asset, tf, synced_bars)` cho track chưa khớp và khi track đang hoạt động ở trạng thái đã khớp (`TrackStatus.OPEN`, `PARTIAL_TP1`, `PARTIAL_TP2`), tiếp tục chạy `backfill_active_tracks(asset, tf, raw_bars)` trên lịch sử liên tục `staged_to_push` chưa bị cắt bởi `_trim_unpaired_shared_tail()`. Đồng thời vẫn giữ `synced_staged` làm nguồn cho `_latest_indicators`, `_compute_advice_for_asset()`, `maybe_create_track()`, và `_last_processed_close_ts`.
   - **`_init_buffers()`**: Tách rõ `raw_bars = staged_to_push[(a, t)]` cho `backfill_active_tracks()` và `synced_bars = synced_by_asset[a][t]` cho `last_confirmed_ts`, `synced_to_tail`, `maybe_create_track()` và `_last_processed_close_ts`.
   - **`_process_asset_close()`**: Lưu `raw_to_push_by_tf[tf] = list(to_push)` ngay sau `_filter_contiguous_candles()` (trước khi cắt `blocked_ts`, trì hoãn `target_deferred`, hoặc dừng tại `missing_co`), theo dõi lỗi ghi DB riêng qua `db_halted_tfs`. Sau vòng lặp `bars_by_ts`, nếu một stream có track đã khớp (`OPEN`, `PARTIAL_TP1`, `PARTIAL_TP2`) và `tf not in db_halted_tfs`, gọi `backfill_active_tracks(asset, tf, raw_to_push_by_tf[tf])` để đóng SL/TP/expiry ngay theo nến đã settle của riêng khung đó mà vẫn giữ `_last_processed_close_ts` ở mốc đồng bộ hai khung chờ khung kia cho MTF advice và `maybe_create_track()`.
   - Test mới: `TestRound27AuditFixes.test_round27_major1_open_track_closes_sl_on_1h_when_4h_delayed_across_reload_poll_and_restart` — đối chiếu SQLite giữa `_init_buffers()`, `reload_asset_buffers(["XAU"])`, và `_process_asset_close("XAU", ["1h", "4h"], target_close_ts=1700020800)` khi XAU `1h` BUY đã khớp (`actual_entry=100.0`, `stop_loss=95.0`) có nến `1700020800` (`low=94.0`) trong khi `4h` thiếu `1700020800`: cả ba luồng đều đóng `closed_sl` tại `1700020800` với `_last_processed_close_ts[("XAU", "1h")] == 1700017200`, và lượt poll sau khi `4h` có `1700020800` đưa checkpoint lên `1700020800`.

2. **D4 — Khớp lệnh limit theo OHLC trước khi kiểm tra vô hiệu hóa advice tại đóng nến (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Đưa điều kiện khớp OHLC (`filled`, `actual_entry`, `filled_at_open`) và xử lý gap-through-SL/SL/TP của nến lên **trước** nhánh kiểm tra `AdviceValidityStatus.INVALIDATED`.
   - Chỉ kiểm tra `latest_advice.validity` để hủy `INVALIDATED` trong nhánh `else:` (`not filled`, khi giá trong nến chưa chạm `planned_entry`), ngay trước kiểm tra hết hạn `pending_bars_elapsed >= pending_limit`. Nhờ đó `process_closed_candle(..., latest_advice=...)` khi limit khớp tại open/intrabar cho cùng kết quả `closed_sl` với `backfill_active_tracks()` sau restart.
   - Test mới: `TestRound27AuditFixes.test_round27_major2_limit_order_fill_precedes_close_advice_invalidation` — kiểm chứng BUY limit (`open=99, low=94, close=94.5`) khớp ở `99.0` và đóng `closed_sl` trùng khớp SQLite với `backfill_active_tracks`, SELL limit (`open=101, high=106, close=105.5`) khớp ở `101.0` và đóng `closed_sl`, và BUY limit chưa chạm (`low=101 > 100`) vẫn bị hủy `invalidated` (`actual_entry=None`).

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
1. **`python -m pytest -q`**: **`194 passed in 45.40s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound27AuditFixes`).
2. **`python -m pytest test_engine.py -k "TestRound27AuditFixes" -q`**: **`2 passed, 184 deselected in 0.92s`**.
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
