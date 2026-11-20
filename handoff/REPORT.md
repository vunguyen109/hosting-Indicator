# REPORT (Executor — Round 4)

## Đã làm
Khắc phục dứt điểm toàn bộ **2 Blocker, 4 Major và 1 Minor** của `handoff/AUDIT.md` (Round 3):

### Khắc phục Blocker
1. **D1/D2 — Phát hiện lỗ hổng nến trên lưới liên tục trước khi tiến checkpoint (`engine.py`: `_process_asset_close`)**:
   - Với tài sản Binance 24/7 (`source == "binance"`), kiểm tra tính liên tục từ `last_proc` theo bước `TF_SECONDS[tf]` trước khi nạp vào `CircularBuffer` và tiến checkpoint. Nếu nến mới hơn (`T+3h`) về trước nến bị thiếu (`T+2h`), engine chỉ nạp phần liên tục và giữ nguyên checkpoint tại `last_proc` để lượt poll kế tiếp nạp và replay đủ `[T+2h, T+3h]` theo đúng thứ tự (không bỏ sót nến chạm SL về trễ).
2. **WP-3 — Scheduler chủ động lấy lại `_pending_simultaneous_batches` & khớp chính xác `== target_close_ts` (`engine.py`: `_asset_scheduler_loop`, `_process_asset_close`)**:
   - `_asset_scheduler_loop()` kiểm tra `self._pending_simultaneous_batches.get(asset)` ở đầu mỗi vòng, ngủ `_pending_batch_retry_seconds` và retry đúng batch `(target_close_ts, due_tfs)` trước khi chuyển sang lịch mới.
   - Với batch đồng thời (`len(due_tfs) > 1`), yêu cầu chính xác `int(c.ts) == int(target_close_ts)` ở mọi khung và tính chỉ báo/MTF đúng tại mốc `target_close_ts` (`_compute_indicators_as_of`).

### Khắc phục Major
1. **D1/D2/D5 — Cô lập trạng thái lỗi ghi SQLite theo từng luồng & phân biệt `ok` / `duplicate` / `error` (`engine.py`: `_save_track_status`, `_stream_write_failed`, `_stream_create_status`, `maybe_create_track`, `_init_buffers`, `_process_asset_close`)**:
   - Tách `_save_track_status()` trả rõ `"ok"`, `"duplicate"`, `"error"`.
   - `process_closed_candle()` reset cờ lỗi ngay đầu hàm và lưu theo từng `(asset, timeframe)` để lỗi ghi ở `BTC 1h` không ảnh hưởng `BTC 4h`.
   - Lỗi ghi khi tạo track mới (`_stream_create_status == "error"`) và lỗi backfill khi startup (`_init_buffers()`) đều hoàn tác/giữ lại checkpoint của riêng luồng lỗi để thử lại ở lượt kế tiếp.
2. **D3/D4 — Thứ tự intrabar ưu tiên sự kiện tại `candle.open` trước `high/low` (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Với lệnh đã mở, kiểm tra `candle.open` xuyên SL **trước** khi xét `ambiguous` (`open <= stop_loss` cho `BUY` / `open >= stop_loss` cho `SELL` → đóng tất định `CLOSED_SL` tại `candle.open`, không ghi `AMBIGUOUS` dù nến sau đó đảo chiều chạm TP).
   - Với lệnh `market` (`entry_type == "now"`) hoặc `limit` khớp ngay tại `candle.open`, xét TP/SL ngay trên chính nến fill; lệnh `limit` khớp thuần intrabar sau lúc mở cửa tiếp tục hoãn TP/SL sang nến kế tiếp để chống look-ahead bias.
3. **D3/T3 — Cấp toàn bộ tỷ trọng còn lại cho bậc TP cuối (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Chuẩn hóa `(pct1, pct2, pct3)` theo số bậc TP cấu hình (`1 TP → 100%`, `2 TP → pct1 + (1 - pct1)`, `3 TP → pct1 + pct2 + (1 - pct1 - pct2)`) và áp dụng đồng nhất cho cả chốt lời thường lẫn tính cận `optimistic_r` của nến ambiguous.
4. **WP-DISCORD — Không bao giờ log response body hoặc raw URL/token (`engine.py`: `redact`, `DiscordNotifier.update_config`, `DiscordNotifier.send`)**:
   - `redact()` tách và ẩn cả phần token riêng lẻ của `DISCORD_WEBHOOK_URL`.
   - `DiscordNotifier.update_config()` dùng thông báo cố định khi từ chối URL sai; `send()` chỉ log mã HTTP status và tên lớp exception (`type(exc).__name__`), tuyệt đối không đưa nội dung response body hay URL vào log.

### Khắc phục Minor & Q1 (tính lại sau khi hoàn thiện Gói 1–3)
- Tính lại so sánh hình học TP/SL (`Q1`) trên fixture UTC có đủ gap xuyên SL và nến ambiguous (chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`):

  | Hình học (`SL / TP1 / TP2` theo ATR) | `closed_count` | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** | 2 | 1 (50.0%) | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** | 2 | 1 (50.0%) | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** | 2 | 1 (50.0%) | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Lưu ý: `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, và `scripts/run_loop.sh` là các thay đổi chưa commit đã có sẵn trong working tree trước Round 1; Executor không chỉnh sửa và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**:
   - **`116 passed in 29.29s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests và `TestRound4AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 4):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
   *(Trong đó chỉ `engine.py`, `test_engine.py` và `handoff/REPORT.md` là thay đổi của Executor; 3 file còn lại có sẵn trong working tree trước vòng 1).*
3. **`git diff --stat`** (trước khi commit Round 4):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 282 +++++++++++++++-------
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 272 ++++++++++++++++++++-
    5 files changed, 851 insertions(+), 442 deletions(-)
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (tất cả được xác minh bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
