# REPORT (Executor — Round 5)

## Đã làm
Khắc phục triệt để toàn bộ **2 Blocker và 3 Major** còn lại trong `handoff/AUDIT.md` (Round 4):

### Khắc phục Blocker
1. **WP-2/WP-3 — Lịch XAU bỏ qua cuối tuần & giới hạn TTL/số lần retry cho batch đồng thời (`engine.py`: `_is_xau_weekend_closed_close_ts`, `_next_asset_schedule`, `_asset_scheduler_loop`, `_process_asset_close`)**:
   - `_next_asset_schedule("XAU")` bỏ qua hoàn toàn khoảng đóng cửa cuối tuần Metals (`Fri 22:00 UTC → Sun 22:00 UTC`), lập lịch thẳng sang phiên mở lại (`Sun 23:00 UTC` / `Mon 00:00 UTC`).
   - `_pending_simultaneous_batches` lưu `(target_close_ts, due_tfs, attempts, first_deferred_ts)` kèm giới hạn `_pending_batch_max_attempts = 6` và `_pending_batch_ttl_seconds = 300s` (cùng kiểm tra phiên XAU) để tự động hủy batch lỗi thời/không có phiên giao dịch, không bao giờ làm kẹt scheduler sang phiên thứ Hai.
2. **D1/D2 — Kiểm tra tính liên tục đồng nhất cho startup (`_init_buffers`), hot-reload (`reload_asset_buffers`) và live poll (`_process_asset_close`) (`engine.py`: `_filter_contiguous_candles`)**:
   - Dùng chung `_filter_contiguous_candles()` cho cả 3 đường chạy: với tài sản 24/7 Binance có track đang mở (neo từ `last_evaluated_candle_ts` kể cả lúc cold startup), không nạp nến mới hơn (`T+3h`) qua lỗ hổng nến thiếu (`T+2h`).
   - Cả `_init_buffers()` lẫn `reload_asset_buffers()` chỉ cập nhật `_last_processed_close_ts` sau khi backfill và tạo track ghi SQLite thành công.

### Khắc phục Major
1. **WP-3 — Xác nhận độ sẵn sàng của batch đồng thời SAU KHI lọc liên tục (`engine.py`: `_process_asset_close`)**:
   - Chạy `_filter_contiguous_candles()` cho toàn bộ khung đến hạn trước khi kiểm tra đủ nến `target_close_ts`. Nếu 1 khung có `T` trong response nhưng thiếu `T-1h` (bị chặn ngoài buffer), batch đồng thời vẫn được giữ lại để retry và tuyệt đối không gọi `decide()` cho khung kia bằng snapshot cũ.
2. **D1/D2/D5 — Giữ lại advice chưa ghi được do lỗi SQLite & reset `_stream_create_status` cho mọi lần gọi (`engine.py`: `maybe_create_track`, `_pending_advice_inserts`, `_process_asset_close`, `_init_buffers`, `reload_asset_buffers`)**:
   - `maybe_create_track()` luôn reset `_stream_create_status[(asset, tf)] = "skipped"` ngay đầu hàm (kể cả khi advice là `WAIT` không đủ điều kiện).
   - Khi chèn track mới thất bại (`"error"`), lưu `(candle_ts, advice)` vào `_pending_advice_inserts[(asset, tf)]` và tự động thử chèn lại ở lượt poll kế tiếp **trước** khi xử lý nến mới hơn (`T+2h`).
3. **D3/D4/T3 — Thứ tự intrabar: TP ở `candle.open` trước `high/low` & SL cùng phía sau limit fill trong nến (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Với lệnh đã mở, kiểm tra chạm TP ngay tại `candle.open` trước khi xét `high/low` (VD: `BUY 100, SL 95, TP1 110`, nến `open=110, high=112, low=94` → đóng tất định `CLOSED_TP3` `+2.0R`, không gán `AMBIGUOUS`).
   - Với lệnh `limit` khớp trong nến (`wait_pullback`), nếu giá xuyên tiếp sang SL cùng phía (`BUY limit 100, SL 95, open=102, high=104, low=94`) → ghi nhận tất định `CLOSED_SL` (`-1.0R`), và chỉ gán `AMBIGUOUS` nếu cả TP lẫn SL đều bị xuyên trong nến.

### Tính lại Q1 sau khi hoàn thiện Gói 1–3
- Fixture UTC 6 nến (`1h`), 2 lệnh BUY market (có đủ nến ambiguous và gap xuyên SL, `ATR=2.0`), chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`:

  | Hình học (`SL / TP1 / TP2` theo ATR) | `closed_count` | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** | 2 | 1 (50.0%) | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** | 2 | 1 (50.0%) | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** | 2 | 1 (50.0%) | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**:
   - **`121 passed in 39.35s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes`, `TestRound3AuditFixes`, `TestRound4AuditFixes`, `TestRound5AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 5):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 5):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 356 +++++++++++++++++++++-------
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 231 +++++++++++++++++-
    5 files changed, 895 insertions(+), 431 deletions(-)
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
