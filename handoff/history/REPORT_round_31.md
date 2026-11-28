# REPORT (Executor — Round 31)

## Đã làm
Khắc phục dứt điểm **2 Major** trong `handoff/AUDIT.md` (Round 30 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **WP-3/D1/D2 — Chặn mọi mốc đóng chung thiếu nến khung kia trong vùng chưa xử lý kể cả khi khung kia bắt đầu muộn (`engine.py`: `IndicatorOrchestrator._trim_unpaired_shared_tail`, `_process_asset_close`)**:
   - Trong `_trim_unpaired_shared_tail(asset, asset_staged, anchor_by_tf=...)`, với mọi nến ở hoặc sau mốc neo đã có (`tf_anchor > 0 and c_ts >= tf_anchor`), bất kỳ mốc đóng chung nào thiếu khung tham chiếu (`c_ts not in avail_by_tf[rtf]`) đều bị chặn ngay từ mốc sớm nhất — không phụ thuộc `c_ts >= min_ts_by_tf[rtf]` (bao gồm cả trường hợp khung `4h` chỉ trả về nến muộn như `[08:00]` mà thiếu `04:00`).
   - Trong nhánh bootstrap của `_process_asset_close()` khi một khung chưa từng có buffer phục hồi cùng lượt với khung còn lại đang replay từ neo sớm hơn, giới hạn `boot_cutoff = min(boot_cutoff, min(peer_starts))` để cả hai khung cùng bước vào `bars_by_ts` tại đúng mốc đồng bộ chung sớm nhất (`04:00`), không bỏ qua các quyết định trung gian.
   - Test mới: `TestRound31AuditFixes.test_round31_major1_late_starting_4h_window_holds_earlier_shared_close_0400_and_recovers_tracks_on_poll` — dùng `ConfluenceDecisionEngine.decide()` thật: khởi động chỉ nhận `4h=[08:00]` (thiếu `04:00`) giữ checkpoint `1h <= 03:00`, khi poll nhận lại đầy đủ `4h` bắt đủ các track tại `04:00`/`05:00` trùng khớp 100% với luồng khởi động đầy đủ.

2. **D1/D2 — Khôi phục checkpoint SQLite của track đã đóng trong `_effective_stream_checkpoint()` để poll phục hồi không bootstrap nhảy cóc (`engine.py`: `IndicatorOrchestrator._effective_stream_checkpoint`)**:
   - Trong `_effective_stream_checkpoint(asset, tf, buf)`, khi `stream_cp == 0`, `active_tr is None`, và buffer vẫn rỗng (`buf is None or buf.latest is None`), truy vấn `self.outcome_tracker.get_stream_last_ts(asset, tf, clean_only_when_closed=True)` để trả về mốc track sạch đã đóng gần nhất (`T`) thay vì `0`.
   - Nhờ đó, sau lần startup gặp lỗi thiếu đoạn `[T+1..T+10]` làm buffer rỗng, lượt poll phục hồi nhận đầy đủ `[T-120..T+310]` dùng `last_proc = T != 0`, khởi tạo chỉ báo cho `<= T`, rồi replay tuần tự toàn bộ `[T+1..T+310]` qua `RuleEngine`, `decide()` và `OutcomeTracker` thay vì chạy nhánh bootstrap nhảy thẳng tới `T+310`.
   - Test mới: `TestRound31AuditFixes.test_round31_major2_poll_recovery_after_empty_startup_buffer_with_closed_track_replays_from_sqlite_checkpoint` — khởi động với SQLite chỉ có track đóng tại `T` và nguồn chỉ trả `[T+11..T+310]` (buffer startup rỗng `0` nến, `_effective_stream_checkpoint` trả `T`), sau đó poll phục hồi nhận đủ lịch sử: tạo và đóng SL đúng track `T+5 -> T+6`, tiến checkpoint lên `T+310`.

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
1. **`python -m pytest test_engine.py -k "TestRound12AuditFixes or TestRound13AuditFixes or TestRound30AuditFixes or TestRound31AuditFixes" -q`**: **`11 passed, 183 deselected in 5.35s`**.
2. **`python -m pytest -q`**: **`202 passed in 60.88s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound31AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
