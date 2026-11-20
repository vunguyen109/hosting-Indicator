# REPORT (Executor — Round 6)

## Đã làm
Khắc phục triệt để toàn bộ **1 Blocker và 4 Major** trong `handoff/AUDIT.md` (Round 5):

### Khắc phục Blocker
1. **D1/D2 — Tính `limit` động & phân trang tiến (`startTime`) từ checkpoint cũ nhất (kể cả track đang mở > 300 nến) (`engine.py`: `_oldest_checkpoint`, `_compute_fetch_limit`, `_fetch_from_checkpoint`, `BinanceFetcher.fetch_candles`, `_init_buffers`, `reload_asset_buffers`, `_process_asset_close`)**:
   - `_oldest_checkpoint(asset, tf)` lấy mốc nhỏ nhất giữa `_last_processed_close_ts[(asset, tf)]` và `tracker.get_stream_checkpoint(asset, tf)` (track đang mở/chờ).
   - `_compute_fetch_limit()` tính số nến cần tải dựa trên khoảng thời gian từ checkpoint cũ nhất tới hiện tại (không bị giới hạn cứng 10 nến khi gián đoạn dài hơn 10 nến).
   - `_fetch_from_checkpoint()` phân trang tiến theo từng cụm 300 nến (`BinanceFetcher.fetch_candles(..., start_ts_utc=...)` truyền `startTime` cho Binance) khi khoảng cách > 300 nến, đảm bảo không bao giờ bỏ sót hoặc làm đứt chuỗi liên tục khi downtime dài.

### Khắc phục Major
1. **D1/D2 — Bảo vệ tính liên tục (contiguous grid) theo phiên giao dịch cho toàn bộ 4 tài sản BTC, ETH, XAU và OIL (`engine.py`: `_expected_next_session_close_ts`, `_filter_contiguous_candles`, `_init_buffers`, `reload_asset_buffers`, `_process_asset_close`)**:
   - Mở rộng `_filter_contiguous_candles()` không chỉ cho crypto 24/7 mà cho cả **XAU** (bỏ qua khoảng đóng cửa cuối tuần `Fri 22:00 UTC → Sun 22:00 UTC`) và **OIL** (theo đúng phiên NYSE `10:30..16:30 ET` cho `1h` và `13:30, 17:30 ET` cho `4h`).
   - Áp dụng đồng nhất trong `_init_buffers()`, `reload_asset_buffers()` và `_process_asset_close()`: nếu thiếu một nến ở giữa phiên, mọi nến mới hơn phía sau đều bị chặn để chờ backfill đầy đủ, tránh đếm sai hoặc nhảy cóc qua nến kích hoạt SL/TP.
2. **WP-3/D1/D4 — Chốt thứ tự: đánh giá & tạo track tại `T` trước khi xử lý các nến mới hơn (`after_bars` như `T+1h`) (`engine.py`: `_process_asset_close`)**:
   - Trong Phase 2 của `_process_asset_close()`, khi feed trả về đồng thời cả nến `eval_candle` (`T`) lẫn nến mới hơn (`T+1h`, ...), engine chỉ đưa vào tracker tới `eval_candle` (`T`), gọi `decide()` và `maybe_create_track(..., candle_ts=T)` **trước**, sau đó mới chuyển các `after_bars` (`> T`) vào tracker.
   - Đảm bảo không bao giờ tạo track chồng lấn tại `T` hoặc bỏ sót việc đánh giá track mới mở trên nến `T+1h`.
3. **D3/D4/T3 — Tách bạch `position_existed_at_open` khỏi `is_fill_bar` trong `SignalOutcomeTracker.process_closed_candle()` (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Chỉ kiểm tra `open_breached_sl` và `open_tp*` khi `position_existed_at_open` là `True` (lệnh đã khớp từ nến trước đó).
   - Với lệnh `limit` (`wait_pullback`) chỉ mới khớp trong thân nến hiện tại mà giá mở cửa (`open`) đã vượt qua vùng TP (VD: `BUY limit 100, SL 95, TP1 110`, nến `open=112, high=112, low=94`), tuyệt đối không ghi nhận chốt lời tại `open`; thay vào đó ghi nhận `AMBIGUOUS` với `conservative_r=-1.0R`, `optimistic_r=+2.0R`.
4. **WP-2 — Đồng nhất timestamp đóng nến `USO` (`open_ts_utc + TF_SECONDS[interval]`) với lịch poll NYSE (`engine.py`: `_compute_candle_close_ts_utc`, `next_oil_nyse_poll_schedule`)**:
   - `_compute_candle_close_ts_utc()` áp dụng công thức chuẩn `open_ts_utc + TF_SECONDS[interval]` cho tất cả tài sản kể cả `USO` (`1h` mở `15:30 ET` → đóng `16:30 ET`; `4h` mở `13:30 ET` → đóng `17:30 ET`).
   - `next_oil_nyse_poll_schedule()` tạo lịch poll khớp tuyệt đối (`10:30..16:30 ET` cho `1h` và `13:30, 17:30 ET` cho `4h`), loại bỏ hoàn toàn sự lệch 30 phút giữa timestamp nến và lịch scheduler.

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
   - **`125 passed in 37.32s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes`, `TestRound3AuditFixes`, `TestRound4AuditFixes`, `TestRound5AuditFixes`, `TestRound6AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 6):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 6):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 393 ++++++++++++++++++++++---------
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 200 +++++++++++++++-
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
