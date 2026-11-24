# REPORT (Executor — Round 30)

## Đã làm
Khắc phục dứt điểm **2 Major** trong `handoff/AUDIT.md` (Round 29 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **D1/D2/D4 và WP-3 — Cắt đuôi đồng bộ trước mốc đóng chung đầu tiên chưa có dữ liệu khi khung kia rỗng (`engine.py`: `IndicatorOrchestrator._trim_unpaired_shared_tail`, `_replay_synced_and_backfill_asset`, `_init_buffers`, `reload_asset_buffers`)**:
   - Cập nhật `_trim_unpaired_shared_tail(asset, asset_staged, anchor_by_tf=...)`: khi một khung tham chiếu trả rỗng (`[]`) và stream đang có mốc neo trước đó (`anchor_by_tf`), quét **từ trước ra sau** để cắt ngay trước mốc đóng chung **sớm nhất** (`c_ts >= anchor`) còn thiếu khung kia (thay vì cắt tại mốc cuối cùng rồi bỏ lọt các mốc trước đó), đồng thời giữ cơ chế chặn mốc đóng chung cuối khi chưa có bất kỳ track/checkpoint nào (khởi động ngày đầu `tail_only`).
   - Trong `_replay_synced_and_backfill_asset()`: khi `has_empty_peer` và stream đã có neo (`not tail_only`), không replay hoặc đẩy `_last_processed_close_ts` vượt trước mốc neo chưa xác nhận MTF; giữ checkpoint ở mốc đã xác nhận và chuyển toàn bộ nến chưa đồng bộ vào `backfill_active_tracks(..., stop_on_unsynced_unfilled_limit=True)` để track mở/market/chạm entry xử lý OHLC ngay trong khi lệnh limit chưa chạm entry dừng trước mốc chờ advice.
   - Test mới: `TestRound30AuditFixes.test_round30_major1_empty_4h_on_startup_and_reload_holds_before_first_unpaired_shared_close_and_recovers_identically` — kiểm chứng cả trường hợp BUY limit bị hủy tại `04:00` khi `1h` chạy tới `09:00 UTC` và trường hợp `ConfluenceDecisionEngine.decide()` thật tới `08:00 UTC`: với `4h=[]` lúc khởi động, checkpoint giữ `<= 03:00`, limit chưa khớp giữ `pending_entry`, track mở đóng SL ngay, và khi poll nhận lại `4h` cho kết quả SQLite trùng khớp 100% với luồng có sẵn `4h`.

2. **D1/D2 — Khôi phục checkpoint SQLite của track đã đóng trước khi fetch & kiểm tra liên tục khi gián đoạn vượt 300 nến (`engine.py`: `SignalOutcomeTracker.get_stream_last_ts`, `IndicatorOrchestrator._oldest_checkpoint`, `_fetch_from_checkpoint`, `_filter_contiguous_candles`)**:
   - Mở rộng `get_stream_last_ts(asset, tf, clean_only_when_closed=True)` để truy vấn mốc cuối của các track sạch ngay cả khi `_active_tracks` rỗng (chỉ còn track đã đóng trong SQLite).
   - Cập nhật `_oldest_checkpoint()` và `_filter_contiguous_candles()` sử dụng mốc track đã đóng làm neo khi khởi động nguội (`stream_ts == 0` và buffer rỗng):
     - `_fetch_from_checkpoint()` cộng thêm `120` nến warmup khi buffer rỗng và phân trang tiến từ `anchor - 120 * tf_sec` vượt ngưỡng 300 nến, đảm bảo đủ lịch sử tính chỉ báo EMA/ATR/RSI ngay từ mốc bắt đầu khoảng gián đoạn.
     - `_filter_contiguous_candles()` kiểm tra liên tục ngay sau mốc track đã đóng, không cho phép đẩy checkpoint nhảy qua khoảng trống nếu nguồn thiếu nến ngay sau `T`.
   - Test mới: `TestRound30AuditFixes.test_round30_major2_cold_restart_with_only_closed_tracks_paginates_past_300_bars_with_warmup_and_catches_missed_track` — mô phỏng SQLite chỉ còn track đã đóng tại `T`, gián đoạn 310 nến, nguồn giới hạn 300 nến mỗi trang và tín hiệu BUY tại `T+5`: xác nhận khởi động nguội phân trang >1 lượt từ vùng warmup trước `T`, bắt đủ và đóng track `T+5`, đồng thời chặn tiến checkpoint tới `T+310` nếu `[T+1..T+10]` bị thiếu.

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
1. **`python -m pytest test_engine.py -k "TestRound12AuditFixes or TestRound24AuditFixes or TestRound25AuditFixes or TestRound26AuditFixes or TestRound27AuditFixes or TestRound28AuditFixes or TestRound29AuditFixes or TestRound30AuditFixes" -q`**: **`19 passed, 173 deselected in 14.86s`**.
2. **`python -m pytest -q`**: **`200 passed in 57.29s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound30AuditFixes`).
3. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, đồng hồ giả, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor trước đó ghi nhận môi trường audit cần lọc bỏ các test ghi tệp nếu không có quyền ghi đĩa.

## Câu hỏi cho người giám sát
- Không có.
