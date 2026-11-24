# REPORT (Executor — Round 24)

## Đã làm
Khắc phục toàn bộ **2 Major** và **2 Minor** trong `handoff/AUDIT.md` (Round 23 — 0 Blocker):

### Khắc phục Major
1. **D1/D2 — Poll không bỏ sót nến chạm SL trong buffer sau lỗi ghi SQLite lúc khởi động (`engine.py`: `IndicatorOrchestrator._process_asset_close`, `reload_asset_buffers`)**:
   - Hợp nhất toàn bộ nến đã xác nhận trong `buf._buf` với danh sách `candles` vừa fetch theo timestamp (nến từ nguồn ghi đè khi trùng timestamp) trước khi gọi `_filter_contiguous_candles()`. Nhờ đó, nếu `_init_buffers()` đã nạp `T+2h` vào buffer nhưng ghi SQLite bị lỗi và poll kế tiếp nguồn trả thiếu `T+2h` (`[T+1h, T+3h, T+4h]`), `T+2h` vẫn có mặt trong lưới liên tục.
   - Khi `_last_processed_close_ts` đang là `0` và stream đang có track `"clean"` trong `outcome_tracker._active_tracks`, neo `last_proc` bằng `min(buf.latest.ts, track_cp)` (thay vì nhảy theo `buf.latest.ts` vượt checkpoint thực của track), đồng thời giữ nguyên `last_proc = 0` cho track `"suspect_tz"` để luồng quarantine lịch sử lệch múi giờ vẫn hoạt động bình thường.
   - Ở nhánh `if not new_closed:`, `backfill_active_tracks()` chỉ đánh giá `to_push` đã kiểm tra liên tục và kiểm tra `last_backfill_ok` trước khi coi bước xử lý hoàn tất.
   - Test mới: `TestRound24AuditFixes.test_round24_major1_startup_backfill_sqlite_error_then_poll_missing_sl_candle_recovers_from_buffer` — tái hiện track BUY BTC `1h` tại `T`, fail SQLite tại `T+2h (low=94, SL=95)`, poll kế tiếp thiếu `T+2h` vẫn hợp nhất từ buffer và đóng đúng `closed_sl` tại `T+2h`.
2. **Q1 — Chạy lại chính xác 4 hàng so sánh trên cùng fixture 6 nến `1h` và 2 lệnh BUY market (`engine.py`: `compare_tp_sl_geometries`; `test_engine.py`: `TestRound24AuditFixes.test_round24_major2_q1_four_rows_including_live_decide_match_exact_metrics`)**:
   - Bổ sung hỗ trợ `"mode": "live_decide"` ngay trong `compare_tp_sl_geometries()` để chạy trực tiếp công thức TP/SL của `ConfluenceDecisionEngine.decide()` qua cùng `SignalOutcomeTracker` trên cùng fixture 6 nến (`1700000000 .. 1700018000`) và 2 lệnh BUY `entry_type="now"` (`entry[0]=100.0`, `entry[1]=101.0`, `ATR=2.0`):
     - Lệnh 1 (`entry=100.0`): `SL=97.0`, `TP1=101.0 (40%) / TP2=101.5 (35%) / TP3=102.0 (25%)` -> nến index 2 (`high=109, low=94`) `ambiguous` (`raw=-0.47R`, `conservative=-1.00R`, `optimistic=+0.45R`).
     - Lệnh 2 (`entry=101.0`): `SL=98.0`, `TP1=102.01 (40%) / TP2=102.515 (35%) / TP3=103.02 (25%)` -> nến fill index 4 (`high=102.0 < TP1 102.01`) chưa chạm TP1, sau đó gap-through-SL ở nến index 5 (`open=94.0, close=94.5`) -> `closed_sl` với `RealizedR=-2.33R`.
   - Lệnh tự kiểm lại 4 hàng: `python -m pytest test_engine.py -k test_round24_major2_q1_four_rows_including_live_decide_match_exact_metrics -q` (hoặc gọi `compare_tp_sl_geometries(candles_q1, entries_q1, geometries=[..., {"name": "live_default_40_35_25", "mode": "live_decide"}])`).

### Khắc phục Minor
1. **WP-DISCORD — Tính cooldown/dedup và timestamp `alert_history` từ lúc gửi thành công (`engine.py`: `DiscordNotifier.dispatch_signal`)**:
   - Cập nhật `sent_ts = time.time()` sau khi `await self.send(sig.message)` hoàn tất, dùng `sent_ts` cho `_last_sent_by_key`, `_last_sent_by_stream` và `alert_history["ts"]`.
   - Test mới: `TestRound24AuditFixes.test_round24_minor1_cooldown_and_dedup_start_from_delivery_success_ts`.
2. **WP-DISCORD — Tách Future đánh thức đổi URL khỏi `CancelledError` (`engine.py`: `DiscordNotifier._sleep_until_or_url_change`, `_wake_url_change_waiters`)**:
   - `_sleep_until_or_url_change()` chờ `wake_fut` (`Future`) riêng được resolve bằng `set_result(True)` khi đổi URL thay vì cancel `sleep_task` qua cờ, nên việc gọi `send_task.cancel()` trong cùng lượt event loop luôn ném `CancelledError` đúng chuẩn và không POST nhầm sang URL mới.
   - Test mới: `TestRound24AuditFixes.test_round24_minor2_url_switch_and_cancel_in_same_turn_propagates_cancellation`.

### Bảng số liệu Q1 (Fixture UTC 6 nến `1h`, 2 lệnh BUY market: `entry[0]=100.0`, `entry[1]=101.0`, `ATR=2.0`, `leverage=5`)
- Chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- Cả 4 hàng được tính bởi chính `compare_tp_sl_geometries()` với cùng tập clean chung `paired_clean_sample_count=1` (lệnh 2; lệnh 1 đều `ambiguous` ở cả 4 cấu hình).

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
1. **`python -m pytest test_engine.py -k "TestRound24AuditFixes or TestRound19AuditFixes or TestRound23AuditFixes" -q`**: **`10 passed, 170 deselected in 1.42s`**.
2. **`python -m pytest test_engine.py -k "TestRound9AuditFixes or TestRound24AuditFixes" -q`**: **`8 passed, 172 deselected in 2.14s`**.
3. **`python -m pytest -q`**: **`188 passed in 50.11s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound24AuditFixes`).
4. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
