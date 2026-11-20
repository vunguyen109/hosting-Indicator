# REPORT (Executor — Round 9)

## Đã làm
Khắc phục triệt để toàn bộ **1 Blocker, 3 Major và 1 Minor** trong `handoff/AUDIT.md` (Round 8):

### Khắc phục Blocker
1. **WP-3 — Đồng bộ Phase 2B theo thứ tự timestamp chung trên tất cả khung đến hạn (`engine.py`: `IndicatorOrchestrator._process_asset_close`)**:
   - Thay vì duyệt hết `after_bars` của từng khung theo thứ tự `due_tfs`, Phase 2B gom toàn bộ `after_bars` theo `ts_step` tăng dần (`bars_by_ts: dict[int, list[tuple[str, Candle]]]`).
   - Tại mỗi mốc `ts_step`: **Bước 1** đẩy toàn bộ nến cùng đóng vào buffer và tính `_compute_indicators_as_of(buf, ts_step)` cho mọi khung; **Bước 2** mới gọi `_compute_advice_for_asset()`, `process_closed_candle()`, `maybe_create_track()`.
   - Đã thêm regression test chạy cả 2 thứ tự `["1h", "4h"]` và `["4h", "1h"]` qua **hai mốc đóng chung** (`T` và `T+4h`), xác nhận `advice` của cả `1h` lẫn `4h` tại cả 2 mốc đều trùng khớp tuyệt đối.

### Khắc phục Major
1. **WP-2 — Áp dụng thời gian chờ settle `20s` của TwelveData cho mọi nhánh poll kể cả khi có `target_close_ts` (`engine.py`: `IndicatorOrchestrator._process_asset_close`)**:
   - Với `cfg.get("source") == "twelvedata"`, `_process_asset_close()` luôn sử dụng `obs_ts = self._effective_observed_ts(cfg, now_ts=now_utc)` (`now_utc - 20s`), tuyệt đối không dùng `max(now_utc, target_close_ts)`.
   - Đã thêm regression test poll XAU trễ đến `T+1h+5s` (nến `T+1h` bị giữ lại, checkpoint không tiến) và đến `T+1h+20s` (nến `T+1h` được nhận và checkpoint tiến sang `T+1h`).
2. **WP-2/D1/D2 — Rollback RAM và giữ checkpoint stream khi ghi SQLite thất bại trong `quarantine_suspect_tz_track()` (`engine.py`: `SignalOutcomeTracker.quarantine_suspect_tz_track`, `IndicatorOrchestrator._filter_contiguous_candles`)**:
   - `quarantine_suspect_tz_track()` lưu snapshot `status`, `closed_at_ts`, `result_note` và tự động rollback về trạng thái `open` trong RAM nếu `_save_track()` trả `False` hoặc ném ngoại lệ.
   - `_filter_contiguous_candles()` kiểm tra giá trị trả về của `quarantine_suspect_tz_track()`; nếu `False` thì trả `([], [])` để không nạp buffer và không tiến `_last_processed_close_ts`, tự động thử lại ở lần poll kế tiếp.
   - Đã thêm regression test giả lập lỗi ghi SQLite lần đầu (RAM vẫn `open`, checkpoint không tiến) rồi thành công ở lần poll kế tiếp (cách ly sạch và stream phục hồi).
3. **Q1/T3 — Minh bạch cỡ mẫu `raw_sample_count` và bổ sung chỉ số ghép cặp cùng tập lệnh sạch (`engine.py`: `SignalOutcomeTracker.get_performance_summary`, `compare_tp_sl_geometries`)**:
   - `get_performance_summary()` trả thêm `raw_sample_count` (= số lệnh đã đóng không `ambiguous`).
   - `compare_tp_sl_geometries()` trả thêm `raw_sample_count`, `bounds_sample_count`, và bộ chỉ số ghép cặp trên đúng cùng một tập tín hiệu sạch chung giữa mọi hình học (`paired_clean_sample_count`, `paired_clean_win_rate`, `paired_clean_expectancy_r`).
   - Đã thêm regression test với fixture sửa `high=104.5` (Baseline có 1 ambiguous → `raw_sample_count=1`, Wide có 0 ambiguous → `raw_sample_count=2`, `bounds_sample_count=2`, `paired_clean_sample_count=1`).

### Khắc phục Minor — Bảng số liệu Q1 (làm rõ cấu hình TASK vs cấu hình live mặc định)
- Fixture UTC 6 nến (`1h`), 2 lệnh BUY market (`entry=100.0`, `ATR=2.0`, có đủ nến ambiguous và gap xuyên SL), chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- Ba hàng đầu là **3 hình học ATR quy định trong `TASK.md`** (2 TP, chia tỷ lệ 50/50 qua `compare_tp_sl_geometries()`). Hàng thứ tư là **hàng đối chứng tái hiện cấu hình live mặc định của `decide()`** cho BTC `1h` ở `entry=100.0, ATR=2.0` (3 TP tại `101.0 / 101.5 / 102.0`, tỷ lệ `40/35/25`, `SL=97.0`):

  | Hình học | `closed_count` (`bounds`) | `raw_sample_count` (`paired_clean`) | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `paired_clean_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** (TASK: 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** (TASK: 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** (TASK: 2 TP 50/50) | 2 | 1 (1) | 1 (50.0%) | -1.75R | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |
  | **`live_default_40_35_25`** (Đối chứng live `decide()`: 3 TP `101/101.5/102`, `SL=97`) | 2 | 1 (—) | 1 (50.0%) | -1.27R | — | -0.87R | -0.40R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**:
   - **`139 passed in 44.55s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound9AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 9):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 9):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 114 ++++++---
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 233 ++++++++++++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
