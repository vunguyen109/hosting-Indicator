# REPORT (Executor — Round 10)

## Đã làm
Khắc phục triệt để toàn bộ **1 Blocker, 3 Major và 1 Minor** trong `handoff/AUDIT.md` (Round 9):

### Khắc phục Blocker
1. **WP-3 — Đối chiếu lịch khung cùng đóng ở mọi mốc replay và poll đơn khung bị trễ (`engine.py`: `IndicatorOrchestrator._expected_co_closing_tfs`, `_process_asset_close`)**:
   - Thêm `_expected_co_closing_tfs(asset, close_ts_utc, active_tfs)` xác định chính xác tập khung đang hoạt động cùng đóng tại mỗi mốc `close_ts_utc` (theo chu kỳ 24/7 cho BTC/ETH, phiên Metals cho XAU, và phiên NYSE cho OIL).
   - Ở cả nhánh poll đơn khung bị trễ (Phase 1) lẫn nhánh replay bắt kịp nhiều nến (Phase 2B): trước khi xử lý bất kỳ mốc đóng chung nào (ví dụ `T+4h`), bắt buộc xác minh toàn bộ khung cùng đóng đều đã có nến tại mốc đó (trong batch hiện tại hoặc đã nằm trong buffer). Nếu thiếu khung nào (ví dụ `4h` về muộn), tự động dừng trước mốc đó, không đẩy buffer / không tính advice / không tiến checkpoint, và đưa mốc đó vào `_pending_simultaneous_batches` để đồng bộ ở lượt poll tiếp theo.
   - Đã thêm regression test cho cả 2 kịch bản: nến `4h` về muộn tại `T+4h` trong batch đồng thời và poll đơn khung `1h` chạy trễ qua `T+4h`.

### Khắc phục Major
1. **WP-3 / WP-DISCORD — Chạy `RuleEngine.evaluate()` và cập nhật lịch sử tín hiệu theo đúng thứ tự nến trong luồng replay (`engine.py`: `IndicatorOrchestrator._evaluate_rules_for_candle`, `_process_asset_close`)**:
   - Với poll đơn khung bắt kịp nhiều nến mới, đặt `eval_ts = int(new_closed[0].ts)` để toàn bộ nến từ `new_closed[0]` đến `new_closed[-1]` đều đi qua đầy đủ `_evaluate_rules_for_candle()` → `_compute_advice_for_asset()` → `SignalOutcomeTracker` theo đúng trình tự thời gian.
   - Trong Phase 2B, gọi `_evaluate_rules_for_candle()` ở Bước 1 trước khi tính `advice` ở Bước 2. Khởi động `_init_buffers()` không gọi `_process_asset_close()`, đảm bảo không phát lại cảnh báo Discord lịch sử.
   - Đã thêm regression test so sánh poll đúng lịch từng nến (`T..T+4h`) với poll bắt kịp trong một batch trên cùng chuỗi nến có `BB_BREAKOUT_DOWN` tại `T+3h`: lịch sử tín hiệu và `advice` tại `T+4h` khớp tuyệt đối.
2. **WP-2 — Luôn dùng mốc quan sát thực tế `_effective_observed_ts()` cho cả Binance và TwelveData (`engine.py`: `IndicatorOrchestrator._process_asset_close`)**:
   - Loại bỏ `max(eff_obs, int(target_close_ts))`; `_process_asset_close()` luôn truyền `obs_ts = self._effective_observed_ts(cfg, now_ts=now_utc)` cho cả fetcher lẫn bộ lọc liên tục.
   - Đã thêm regression test poll Binance chạy sớm tại `T-1s` qua `BinanceFetcher` thực: nến đóng tại `T` bị lọc bỏ, checkpoint giữ nguyên ở `T-1h`, và chỉ được nhận khi đồng hồ đạt `T`.
3. **WP-DISCORD — Ghi `.env` nguyên tử, không nuốt lỗi I/O và chỉ áp dụng cấu hình RAM sau khi lưu đĩa thành công (`engine.py`: `_update_dotenv`, `DashboardServer.handle_save_config`)**:
   - `_update_dotenv()` ghi nguyên tử qua `tempfile.mkstemp` + `os.replace`, dọn file tạm nếu lỗi, log đã `redact()` và ném lại ngoại lệ.
   - `POST /api/config` gọi `_update_dotenv()` **trước** khi cập nhật `CONFIG` và `DiscordNotifier` / `TwelveDataFetcher` / `TelegramDispatcher`. Nếu ghi đĩa lỗi, trả HTTP `500` với thông báo lỗi đã loại bỏ secret và giữ nguyên toàn bộ cấu hình cũ đang chạy.
   - Đã thêm regression test giả lập `PermissionError` chứa token webhook khi gọi `POST /api/config`: trả HTTP `500`, không lộ token trong response, và `CONFIG` + `DiscordNotifier` vẫn giữ webhook cũ.

### Khắc phục Minor — Bảng số liệu Q1 (phân tách rõ nguồn hình học)
- Fixture UTC 6 nến (`1h`), 2 lệnh BUY market (`entry=100.0`, `ATR=2.0`, có đủ nến ambiguous và gap xuyên SL), chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- **Nguồn cấu hình**:
  - `baseline_1.5_2.0_3.0`: hình học baseline quy định trong `TASK.md` (2 TP chia 50/50).
  - `tight_1.5_1.5_2.5` và `wide_2.0_2.5_4.0`: hai phương án thay thế do Executor thiết kế trong `compare_tp_sl_geometries()` để đối chiếu với baseline.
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
   - **`143 passed in 41.11s`** (0 failed, 0 skipped — bao gồm toàn bộ regression tests gốc + `TestWP2AndTrackerAndMTFAndDiscordAndQ1`, `TestRound2AuditFixes` .. `TestRound10AuditFixes`).
2. **`git status --porcelain`** (trước khi commit Round 10):
   ```text
    M PROJECT_ARCHITECTURE.md
    M engine.py
    M handoff/TASK.md
    M scripts/run_loop.sh
    M test_engine.py
   ```
3. **`git diff --stat`** (trước khi commit Round 10):
   ```text
    PROJECT_ARCHITECTURE.md | 610 +++++++++++++++++++++---------------------------
    engine.py               | 202 ++++++++++++----
    handoff/TASK.md         | 110 ++++++++-
    scripts/run_loop.sh     |  19 +-
    test_engine.py          | 243 +++++++++++++++++++
   ```

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử đầy đủ bằng local `aiohttp.test_utils.TestServer`, mock async và SQLite thực).

## Câu hỏi cho người giám sát
- Không có.
