# REPORT (Executor — Round 29)

## Đã làm
Khắc phục dứt điểm **2 Major** trong `handoff/AUDIT.md` (Round 28 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **D1/D2/D4 — Tạm dừng backfill trước nến chưa đồng bộ không chạm entry cho lệnh limit chờ (`engine.py`: `SignalOutcomeTracker.backfill_active_tracks`, `IndicatorOrchestrator._replay_synced_and_backfill_asset`, `IndicatorOrchestrator._process_asset_close`)**:
   - Bổ sung tham số `stop_on_unsynced_unfilled_limit: bool = False` trong `SignalOutcomeTracker.backfill_active_tracks()`. Khi các luồng điều phối (`_init_buffers`, `reload_asset_buffers`, `_process_asset_close`) backfill phần đuôi chưa đồng bộ MTF (`unsynced_tail`), nếu track vẫn ở `PENDING_ENTRY` với `entry_type != "now"` và nến chưa đồng bộ không chạm `planned_entry` (`BUY: low <= planned_entry`, `SELL: high >= planned_entry`), vòng backfill dừng (`break`) ngay trước nến đó, giữ nguyên trạng thái `pending_entry` trong SQLite (không đếm sai `pending_bars_elapsed`, không đóng `expired` sớm, và không cho nến sau khớp nhầm).
   - Khi khung tham chiếu (`4h`) đến muộn sau nhiều nến (`04:00, 05:00, 06:00`), `_process_asset_close()` replay theo thứ tự thời gian với `latest_advice` MTF đầy đủ tại từng mốc: hủy `invalidated` (hoặc `expired` nếu chạm ngưỡng `pending_limit`) ngay tại mốc `04:00` trước khi xét các nến tiếp theo, cho kết quả trùng khớp hoàn toàn giữa `4h` đến đúng lúc và `4h` đến muộn qua cả `poll`, `reload` và `restart`.
   - Test: cập nhật `TestRound28AuditFixes` và thêm `TestRound29AuditFixes.test_round29_major1_limit_order_defers_unfilled_unsynced_bar_so_late_4h_after_multiple_1h_cancels_before_fill_or_expires` (kiểm chứng `invalidated` tại `04:00`, `expired` tại `04:00` với `pending_limit=1`, và khớp `05:00 -> closed_sl` khi không bị hủy, trên `poll`, `reload`, `restart` cả khi `4h` đến đúng lúc lẫn sau `06:00`).

2. **D1/D2 — Replay theo thứ tự thời gian các nến đã đồng bộ qua cả reload và restart (`engine.py`: `SignalOutcomeTracker.get_stream_last_ts`, `IndicatorOrchestrator._replay_synced_and_backfill_asset`, `_init_buffers`, `reload_asset_buffers`)**:
   - Thêm `SignalOutcomeTracker.get_stream_last_ts(asset, timeframe)` để xác định mốc đã đánh giá gần nhất trong SQLite (`_active_tracks` hoặc `signal_tracks`) khi khởi động lạnh (`_init_buffers`) hoặc reload chưa có checkpoint RAM.
   - Hợp nhất logic catch-up của `_init_buffers()` và `reload_asset_buffers()` vào `_replay_synced_and_backfill_asset()`:
     - Replay toàn bộ nến đã đồng bộ MTF chưa xử lý (`synced_staged`) theo thứ tự thời gian tăng dần của `close_ts_utc` qua tất cả timeframe của asset với buffer tạm giữ đúng cửa sổ as-of tại mỗi mốc (tính chỉ báo as-of, cập nhật `RuleEngine` với `dispatch_alerts=False` để tắt phát cảnh báo lịch sử, tính advice MTF qua `_compute_advice_for_asset`, cập nhật `process_closed_candle(..., latest_advice=adv_next)`, gọi `maybe_create_track` tuân thủ ràng buộc chống trùng D5, và chỉ commit `_last_processed_close_ts` sau chu kỳ nếu không gặp lỗi ghi DB).
     - Sau replay đồng bộ, khôi phục `CircularBuffer` đã đồng bộ và backfill phần đuôi chưa đồng bộ cho các track còn mở/chờ bằng `stop_on_unsynced_unfilled_limit=True`.
   - Test mới: `TestRound29AuditFixes.test_round29_major2_reload_and_restart_replay_synced_bars_and_create_intermediate_tracks_like_poll` — dùng `ConfluenceDecisionEngine.decide()` thật trên 2 khung `1h` + `4h` XAU: track cũ đóng SL tại `04:00`, advice BUY tại `04:00` tạo track trung gian ở `04:00`, nến `05:00` đánh giá track mới; kết quả SQLite (`signal_candle_ts, status, actual_entry, closed_at_ts`), `closed_count`, `ambiguous_count`, checkpoint đều khớp 100% giữa `poll`, `reload` và `restart`, với 0 cảnh báo webhook lịch sử phát ra khi `reload`/`restart`.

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
1. **`python -m pytest test_engine.py -k "TestRound24AuditFixes or TestRound25AuditFixes or TestRound26AuditFixes or TestRound27AuditFixes or TestRound28AuditFixes or TestRound29AuditFixes" -q`**: **`14 passed, 176 deselected in 9.40s`**.
2. **`python -m pytest -q`**: **`198 passed in 52.27s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound29AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
