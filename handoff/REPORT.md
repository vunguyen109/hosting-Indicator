# REPORT (Executor — Round 11)

## Đã làm
Khắc phục triệt để toàn bộ **1 Blocker và 2 Major** trong `handoff/AUDIT.md` (Round 10):

### Khắc phục Blocker
1. **WP-3 — Hợp nhất toàn bộ nến mới chưa xử lý theo mốc thời gian tăng dần trong `_process_asset_close()` (`engine.py`: `IndicatorOrchestrator._process_asset_close`)**:
   - Loại bỏ hoàn toàn sự tách biệt Phase 2A / Phase 2B nhảy thẳng tới `target_close_ts`. Toàn bộ `new_closed` của các khung trong `due_tfs` được gom vào `bars_by_ts` và duyệt tuần tự từ mốc đóng sớm nhất đến muộn nhất.
   - Tại mỗi mốc `ts_step`: kiểm tra đủ các khung cùng đóng qua `_expected_co_closing_tfs()` → đẩy nến vào buffer & tính `_compute_indicators_as_of()` & chạy `_evaluate_rules_for_candle()` cho mọi khung cùng đóng → tính `_compute_advice_for_asset()`, cập nhật `SignalOutcomeTracker` và tiến `_last_processed_close_ts`.
   - Đã thêm regression test đặt `target_close_ts = T+4h` (mốc đóng chung cuối batch) ở cả 2 thứ tự `["1h", "4h"]` và `["4h", "1h"]`, xác nhận tín hiệu `BB_BREAKOUT_DOWN` tại `T+3h` và `advice` của cả `1h`/`4h` tại `T+4h` khớp tuyệt đối với poll từng mốc đúng lịch.

### Khắc phục Major
1. **WP-3 — Kiểm tra đủ nến cùng đóng trước khi công bố advice, tạo track hoặc tiến checkpoint trong khởi động và hot-reload (`engine.py`: `IndicatorOrchestrator._trim_unpaired_shared_tail`, `_init_buffers`, `reload_asset_buffers`)**:
   - Thêm `_trim_unpaired_shared_tail()` chạy trước khi đẩy buffer / tính indicator / tính advice / tạo track / chốt checkpoint trong cả `_init_buffers()` và `reload_asset_buffers()`.
   - Khi một khung (VD `1h`) đã có nến tại mốc giao nhau (`T+4h`) nhưng khung cùng đóng (`4h`) mới dừng ở `T`, cắt phần đuôi `>= T+4h` khỏi buffer/advice/checkpoint (dừng `1h` ở `T+3h`), đưa `(T+4h, ["1h", "4h"])` vào `_pending_simultaneous_batches`, vẫn giữ danh sách đầy đủ `staged_to_push` để backfill các track đang hoạt động, và giữ chế độ im lặng tuyệt đối cho cảnh báo Discord lịch sử.
   - Đã thêm regression test cho cả `_init_buffers()` và `reload_asset_buffers()` với nến `4h` về muộn và spy xác nhận 0 cảnh báo Discord lịch sử.
2. **WP-DISCORD — Không nuốt lỗi đọc tệp cấu hình cũ trong `_update_dotenv()` (`engine.py`: `_update_dotenv`)**:
   - Mở tệp `.env` trực tiếp bằng `open(filepath, "r", encoding="utf-8")` và chỉ bắt `FileNotFoundError` cho trường hợp tạo mới. Mọi lỗi đọc khác (`PermissionError`, `OSError`, `UnicodeDecodeError`) nổi thẳng về `POST /api/config` trả HTTP `500` trước khi tạo file tạm hay sửa `CONFIG`/notifier.
   - Đã thêm regression test giả lập `PermissionError` chỉ ở bước đọc trên tệp `.env` thật đã tồn tại (`HOST`, `ADMIN_TOKEN`, webhook cũ), xác nhận trả HTTP `500`, tệp `.env` trên đĩa giữ nguyên toàn bộ khóa cũ, và `CONFIG` + `DiscordNotifier` giữ nguyên webhook cũ.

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
   - **`146 passed in 42.76s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound11AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 11):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 11):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 233 +++++++++---------
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 202 ++++++++++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
