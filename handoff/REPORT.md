# REPORT (Executor — Round 14)

## Đã làm
Khắc phục triệt để toàn bộ **3 Major và 2 Minor** trong `handoff/AUDIT.md` (Round 13 — 0 Blocker):

### Khắc phục Major
1. **WP-3 — Hợp nhất lịch sử đã xác nhận vào buffer có sẵn `< 60` nến trước khi replay (`engine.py`: `IndicatorOrchestrator._merge_historical_into_buffer`, `_process_asset_close`)**:
   - Thêm `_merge_historical_into_buffer(buf, historical_bars)` để hợp nhất các nến lịch sử cũ hơn vừa tải theo đúng thứ tự timestamp tăng dần (giữ bản mới nhất nếu trùng timestamp, không làm mất nến mới và không phát cảnh báo lùi timestamp).
   - Khi buffer của một khung có dưới 60 nến (VD startup chỉ có 5 nến `4h`), lượt retry tải đủ cửa sổ lịch sử sẽ hợp nhất vào buffer, tính lại chỉ báo và seed `RuleEngine` trước khi chạy replay đồng bộ.
   - Đã thêm regression test dùng buffer có sẵn 5 nến `4h` và nguồn tôn trọng `limit` (80 nến `4h`), xác nhận sau lượt retry `len(buf_4h) >= 60`, `ema_slow is not None`, `atr is not None` và `mtf_agreement is not None`.
2. **D1/D2 — Chặn chèn track hồi tố cũ hơn hoặc chồng lấn bất kỳ track nào đã ghi trên cùng luồng (`engine.py`: `SignalOutcomeTracker.maybe_create_track`)**:
   - Mở rộng kiểm tra SQLite trong `maybe_create_track()`: từ chối tạo track mới tại `candle_ts` nếu trên cùng `(asset, timeframe)` đã tồn tại bản ghi thỏa `COALESCE(signal_candle_ts, created_at_ts) >= candle_ts OR closed_at_ts IS NULL OR closed_at_ts > candle_ts`.
   - Đã thêm regression test restart khi DB đã có track đã đóng `[T+4h..T+5h]` và khung `4h` thiếu `T+4h` khiến startup lùi advice `1h` về `T+3h`: khẳng định SQLite giữ nguyên đúng 1 track gốc tại `T+4h`, không tạo track hồi tố tại `T+3h`.
3. **D3/V3 — Đồng nhất xử lý TP một phần trên nến hết hạn giữa giá mở cửa và intrabar (`engine.py`: `SignalOutcomeTracker.process_closed_candle`)**:
   - Đặt cờ `tp_hit_this_bar = True` khi nhánh `open_tp1`/`open_tp2`/`open_tp3` khớp TP tại `candle.open`, và chỉ áp dụng expiry trên nến đủ hạn (72 cho `1h`, 18 cho `4h`) khi `not is_fill_bar and not tp_hit_this_bar`.
   - Đã thêm regression test cho cả khung `1h` (nến 72) và `4h` (nến 18) chạm TP1 một phần tại `candle.open=110` và intrabar (`open=108, high=111`): cả hai cùng giữ `PARTIAL_TP1` với `+0.80R`.

### Khắc phục Minor
1. **WP-DISCORD — Không gửi lặp cảnh báo đã giao thành công khi replay sau lỗi SQLite (`engine.py`: `IndicatorOrchestrator._delivered_signal_keys`, `_dispatch_signal_once`, `_evaluate_rules_for_candle`)**:
   - Theo dõi kết quả gửi thành công theo `(asset, timeframe, signal_type, candle_ts)` trong `_delivered_signal_keys` (giới hạn 2000 khóa gần nhất). Chỉ bỏ qua tín hiệu đã giao thành công; tín hiệu gửi thất bại vẫn được thử lại ở lần poll sau.
   - Đã thêm regression test mô phỏng gửi `BB_BREAKOUT_UP` thành công rồi lỗi ghi SQLite, xác nhận lượt poll sau không phát trùng tín hiệu lần thứ hai.
2. **WP-DISCORD — Cập nhật tài liệu vận hành (`README.md`)**:
   - Cập nhật phần giới thiệu, yêu cầu tối thiểu và bảng biến môi trường trong `README.md` sang `DISCORD_WEBHOOK_URL` làm kênh cảnh báo chính (cùng `ADMIN_TOKEN`), giữ Telegram ở vai trò legacy tùy chọn.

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
- `README.md`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**:
   - **`157 passed in 47.82s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound14AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 14):
   ```text
    M PROJECT_ARCHITECTURE.md
    M README.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 14):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    README.md               |  23 +-
    engine.py               |  95 ++++++--
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 205 ++++++++++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
