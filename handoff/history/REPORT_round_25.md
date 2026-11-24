# REPORT (Executor — Round 25)

## Đã làm
Khắc phục toàn bộ **2 Major** và **2 Minor** trong `handoff/AUDIT.md` (Round 24 — 0 Blocker):

### Khắc phục Major
1. **D1/D2 — Poll không kẹt vô hạn khi nến lịch sử cần đánh giá đã rơi khỏi cửa sổ buffer 300 nến (`engine.py`: `IndicatorOrchestrator._process_asset_close`)**:
   - Trong Step 2 của `_process_asset_close()`, khi `ind_next is None` (ví dụ nến backfill #2..#51 cũ hơn nến đầu tiên của `CircularBuffer(300)` tại #52), vòng lặp không còn `halted_tfs.add(tf); continue` bỏ qua tracker.
   - Thay vào đó, vẫn chạy `outcome_tracker.process_closed_candle(..., latest_advice=adv_next)` (`adv_next=None`) tuần tự theo `ts_step`, kiểm tra `_stream_write_failed` để đảm bảo rollback an toàn nếu DB lỗi, và tiến `_last_processed_close_ts` sau khi SQLite lưu thành công; chỉ bỏ qua tạo track mới (`maybe_create_track`) khi `adv_next is None`.
   - Test mới: `TestRound25AuditFixes.test_round25_major1_351_bars_beyond_buffer_recovers_sl_at_bar2_after_startup_sqlite_error` — mô phỏng track BUY BTC `1h` với `351` nến sau tín hiệu (`buf` giữ `#52..#351`), làm lỗi ghi SQLite tại nến `#2 (low=94, SL=95)` khi khởi động, xác nhận poll kế tiếp đánh giá tuần tự qua `#2..#351` và đóng `closed_sl` tại đúng nến `#2`.
2. **D1/D2 — Nạp lại cấu hình không fallback sang buffer thô vượt kiểm tra liên tục khi nguồn tạm trả rỗng (`engine.py`: `IndicatorOrchestrator._init_buffers`, `reload_asset_buffers`)**:
   - Dùng trực tiếp `staged_to_push.get((a, t), [])` trong `_init_buffers()` và `staged_to_push.get(tf, [])` trong `reload_asset_buffers()` (bỏ nhánh fallback `or list(buf._buf)` khi `_filter_contiguous_candles` cố tình trả `[]` do thiếu nến kế tiếp từ checkpoint).
   - Chỉ chạy tạo track mới và chỉ tiến `_last_processed_close_ts` khi `bool(full_bars)` là `True`, `backfill_ok` là `True` và `not create_err`.
   - Test mới: `TestRound25AuditFixes.test_round25_major2_xau_reload_empty_fetch_does_not_skip_bar2_sl_with_351_bars` — XAU `1h` với `351` nến sau tín hiệu, lỗi ghi SQLite tại nến `#2 (low=94, SL=95)`, `reload_asset_buffers(["XAU"])` khi nguồn trả `[]` giữ nguyên checkpoint và track; khi nguồn phục hồi, reload tiếp theo đóng đúng `closed_sl` tại nến `#2`.

### Khắc phục Minor
1. **Q1 — Đảm bảo cùng mô hình `entry_type='now'` trên tất cả các hàng trong `compare_tp_sl_geometries()` (`engine.py`: `compare_tp_sl_geometries`)**:
   - Ghi rõ trong docstring rằng `mode='live_decide'` chỉ hỗ trợ `entry_type='now'` và raise `ValueError` nếu fixture có `entry_type != 'now'` (như `wait_pullback`).
   - Test mới: `TestRound25AuditFixes.test_round25_minor1_live_decide_rejects_pullback_fixture_to_enforce_identical_entry_model`.
2. **Q1 — Diễn giải chính xác kết quả từng lệnh của hàng đối chứng live (`handoff/REPORT.md`, `test_engine.py`)**:
   - Hàng `live_default_40_35_25` chạy 2 lệnh BUY market (`entry[0]=100.0`, `entry[1]=101.0`, `ATR=2.0`) trên fixture 6 nến `1h`:
     - Lệnh 1 (`entry=100.0`): `SL=97.0`, `TP1=101.0 (40%) / TP2=101.5 (35%) / TP3=102.0 (25%)` -> chốt 40% tại `TP1=101.0` ở nến fill index 1 (`high=101.0`), sau đó nến index 2 (`high=109.0, low=94.0`) chạm đồng thời `SL` và `TP2/TP3` -> `status='ambiguous'` (`realized_r = conservative_r = -0.4667R`, `optimistic_r = +0.475R`; bị loại khỏi mẫu `raw`).
     - Lệnh 2 (`entry=101.0`): `SL=98.0`, `TP1=102.01 (40%) / TP2=102.515 (35%) / TP3=103.02 (25%)` -> nến fill index 4 (`high=102.0 < 102.01`) chưa chạm TP1, sau đó gap-through-SL ở nến index 5 (`open=94.0, close=94.5`) -> `status='closed_sl'` (`RealizedR=-2.33R`).

### Bảng số liệu Q1 (Fixture UTC 6 nến `1h`, 2 lệnh BUY market: `entry[0]=100.0`, `entry[1]=101.0`, `ATR=2.0`, `leverage=5`)
- Chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- Cả 4 hàng được tính bởi `compare_tp_sl_geometries()` với cùng tập clean chung `paired_clean_sample_count=1` (lệnh 2; lệnh 1 đều `ambiguous` ở cả 4 cấu hình).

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
1. **`python -m pytest test_engine.py -k TestRound25AuditFixes -q`**: **`3 passed, 180 deselected in 1.16s`**.
2. **`python -m pytest -q`**: **`191 passed in 53.65s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound25AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
