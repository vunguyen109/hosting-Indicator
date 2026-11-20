# REPORT (Executor — Round 13)

## Đã làm
Khắc phục triệt để toàn bộ **1 Blocker và 3 Major** trong `handoff/AUDIT.md` (Round 12):

### Khắc phục Blocker
1. **WP-3 — Kiểm tra chính xác sự hiện diện của từng timestamp đồng đóng trên toàn bộ phạm vi giao nhau lúc startup/reload (`engine.py`: `IndicatorOrchestrator._trim_unpaired_shared_tail`)**:
   - Thay vì chỉ kiểm tra `c_ts > max_ts_by_tf[rtf]`, `_trim_unpaired_shared_tail()` kiểm tra mọi mốc đồng đóng `c_ts >= min_ts_by_tf[rtf]` không tồn tại trong `avail_by_tf[rtf]` (bao gồm cả lỗ hổng nội bộ như `4h` có `[T, T+8h]` nhưng thiếu `T+4h`, cũng như trường hợp `rtf` trả `[]`).
   - Tìm mốc đồng đóng thiếu sớm nhất `earliest_blocked_ts` trên toàn bộ tài sản, cắt đồng loạt tất cả các khung về `< earliest_blocked_ts`, và xếp `(earliest_blocked_ts, earliest_req_tfs)` vào `_pending_simultaneous_batches` để tính lại advice đồng bộ cho cả 2 khung khi nến thiếu đến bù.
   - Đã thêm regression test cho kịch bản `4h` có `[T, T+8h]` thiếu `T+4h` lúc startup và phục hồi đồng bộ cả `1h`/`4h` khi `T+4h` đến bù.

### Khắc phục Major
1. **WP-3 — Yêu cầu đủ cửa sổ lịch sử (`min_limit=300`) khi khung có buffer rỗng (`< 60` nến) phục hồi (`engine.py`: `IndicatorOrchestrator._process_asset_close`)**:
   - Trong `_fetch_one(tf)`, truyền `min_limit = 300 if (buf_cur is None or len(buf_cur) < 60) else 5` vào `_fetch_from_checkpoint()`, đảm bảo khung phục hồi sau khi trả `[]` tải đủ nến để tính đầy đủ `ema_slow`, `atr` và `mtf_agreement` (đồng thời vẫn phân trang từ checkpoint nếu có active track cũ hơn 300 nến).
   - Đã sửa mock trong test Round 12 tôn trọng `limit` và thêm regression test mới với nguồn 80 nến `4h`, xác nhận `requested_limit >= 60`, `ema_slow is not None`, `atr is not None` và `mtf_agreement is not None`.
2. **D1/D2 và WP-DISCORD — Dựng lại trạng thái `RuleEngine._prev` và lịch sử conflict ở chế độ im lặng lúc startup, hot-reload và bootstrap (`engine.py`: `IndicatorOrchestrator._seed_rules_from_buffer`, `_evaluate_rules_for_candle`, `_init_buffers`, `reload_asset_buffers`, `_process_asset_close`)**:
   - Thêm `_seed_rules_from_buffer()` chạy `_evaluate_rules_for_candle(..., dispatch_alerts=False)` trên 4 nến đóng gần nhất của buffer lúc startup, hot-reload và bootstrap khung rỗng; đồng thời khử trùng tín hiệu theo `(signal_type, ts)` trong `_recent_signals_by_stream`.
   - Đã thêm regression test xác nhận startup không gửi cảnh báo Discord nào (0 alert), `RuleEngine._prev["BTC"]["1h"]` đã được dựng, và nến live đầu tiên phát đầy đủ `EMA_CROSS_UP`, `RSI_OVERBOUGHT`, `ATR_SPIKE`.
3. **D1/D2 — Từ chối tạo track hồi tố chồng lấn khoảng hoạt động của track trước đó (`engine.py`: `SignalOutcomeTracker.maybe_create_track`)**:
   - Trong `maybe_create_track()`, kiểm tra SQLite trước khi tạo track mới: nếu đã tồn tại track trên cùng `(asset, timeframe)` thỏa `COALESCE(signal_candle_ts, created_at_ts) <= candle_ts AND (closed_at_ts IS NULL OR closed_at_ts > candle_ts)`, từ chối tạo track hồi tố (trả `None`, giữ `_stream_create_status = "skipped"`).
   - Đã thêm regression test cho kịch bản startup backfill đóng track `[T..T+4h]` tại `T+4h` trong khi advice `1h` dừng ở `T+3h`: SQLite chỉ có duy nhất 1 track gốc đóng tại `T+4h`, tuyệt đối không tạo thêm track chồng lấn tại `T+3h`.

### Bảng số liệu Q1 (Fixture UTC 6 nến `1h`, 2 lệnh BUY market, `entry=100.0`, `ATR=2.0`)
- Chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- **Nguồn cấu hình**:
  - `baseline_1.5_2.0_3.0`: hình học baseline quy định trong `TASK.md` (2 TP chia 50/50).
  - `tight_1.5_1.5_2.5` và `wide_2.0_2.5_4.0`: hai phương án thay thế do Executor chọn trong `compare_tp_sl_geometries()` để đối chiếu với baseline.
  - `live_default_40_35_25`: hàng đối chứng tái hiện cấu hình live mặc định của `decide()` cho BTC `1h` ở `entry=100.0, ATR=2.0` (3 TP tại `101.0 / 101.5 / 102.0`, tỷ lệ `40/35/25`, `SL=97.0`).

  | Hình học | `closed_count` (`bounds`) | `raw_sample_count` (`paired_clean`) | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `paired_clean_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** (Baseline theo `TASK.md`, 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** (Phương án thay thế do Executor chọn, 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** (Phương án thay thế do Executor chọn, 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -1.75R | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |
  | **`live_default_40_35_25`** (Đối chứng live `decide()`: 3 TP `101/101.5/102`, `SL=97`) | 2 | 1 (—) | 1 (50.0%) | -1.27R | — | -0.87R | -0.40R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**:
   - **`153 passed in 43.01s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound13AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 13):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 13):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 146 ++++++++----
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 244 ++++++++++++++++++-
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
