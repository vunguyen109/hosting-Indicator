# REPORT (Executor — Round 26)

## Đã làm
Khắc phục dứt điểm **1 Major** duy nhất trong `handoff/AUDIT.md` (Round 25 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **D1/D2 — Giới hạn checkpoint luồng và tạo track theo đuôi đoạn liên tục đã xác minh; kiểm tra liên tục từ checkpoint riêng của track (`engine.py`: `IndicatorOrchestrator._effective_stream_checkpoint`, `_init_buffers`, `reload_asset_buffers`, `_process_asset_close`)**:
   - Thêm helper `_effective_stream_checkpoint(asset, tf, buf)` dùng chung cho cả `_process_asset_close()` và `reload_asset_buffers()`: nếu stream đang có track `"clean"` trong `outcome_tracker._active_tracks` với checkpoint `track_cp < stream_cp` (hoặc `stream_cp == 0`), neo bộ lọc liên tục bắt đầu từ `track_cp` (`min(stream_cp, track_cp)`), đồng thời giữ đường quarantine khi track mang `data_quality == "suspect_tz"`.
   - Trong `_init_buffers()` và `reload_asset_buffers()`, tính `last_confirmed_ts = int(full_bars[-1].ts)` (nến cuối của đoạn liên tục `synced_staged` / `staged_to_push` đã kiểm tra và backfill thành công):
     - Chỉ gán `_last_processed_close_ts` bằng `min(buf_latest_ts, last_confirmed_ts)` (không bao giờ nhảy tới `rel_buf.latest.ts` `#351` khi nguồn chỉ trả một phần tới `#2`).
     - Chỉ tạo track mới tại `buf.latest` khi `last_confirmed_ts >= buf_latest_ts` (buffer và nguồn đã đồng bộ liên tục tới đuôi).
   - Test mới: `TestRound26AuditFixes.test_round26_major_partial_reload_then_empty_poll_then_recovery_closes_bar3_sl` — mô phỏng chuỗi `init` fail SQLite ở `#2` (`351` nến sau tín hiệu, `buf` giữ `#52..#351`) -> `reload_asset_buffers(["XAU"])` tải một phần tới `#2` (checkpoint chỉ dừng ở `#2`, không nhảy `#351`) -> poll rỗng (`candles=[]`, track vẫn `open` chờ `#3` chứ không `expired` ở `#122`) -> poll phục hồi xử lý `#3 (low=94, SL=95)` và đóng `closed_sl` tại đúng `#3`.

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
1. **`python -m pytest test_engine.py -k "TestRound26AuditFixes or TestRound25AuditFixes" -q`**: **`4 passed, 180 deselected in 2.93s`**.
2. **`python -m pytest -q`**: **`192 passed in 43.34s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound26AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
