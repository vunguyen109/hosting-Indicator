# REPORT (Executor — Round 18)

## Đã làm
Khắc phục toàn bộ **2 Major** trong `handoff/AUDIT.md` (Round 17 — 0 Blocker, 0 Minor):

### Khắc phục Major
1. **WP-3 — Poll sửa OHLCV nến đã đóng nhưng vẫn công bố advice cũ (`engine.py`: `IndicatorOrchestrator._refresh_published_advice`, `_process_asset_close`)**:
   - Khi `_merge_historical_into_buffer()` làm đổi nội dung cửa sổ buffer (nhánh `not new_closed` hoặc nến cũ hơn checkpoint), `_process_asset_close()` ghi nhận khung đó vào `refresh_tfs`.
   - Cuối lượt xử lý, `_refresh_published_advice()` tính lại advice từ snapshot as-of mới nhất cho toàn bộ khung của tài sản (gồm cả khung tham chiếu MTF), nên `/api/snapshot` không còn dùng advice cache cũ.
   - Không đụng tới checkpoint tracker, track đang mở, hay trạng thái giao cảnh báo.
   - Test mới: nguồn sửa `close` từ `129.5` thành `95.0` trên cùng timestamp. Advice sau poll là đối tượng mới (khác advice trước poll) và khớp `action`, `confidence_score`, `entry_type` với đường hot-reload.
2. **WP-DISCORD — Cảnh báo HTTP 429 vượt ngưỡng chờ bị xóa khi checkpoint tiến (`engine.py`: `DiscordNotifier.send`, `IndicatorOrchestrator._deferred_retries`, `_defer_failed_signal`, `_flush_deferred_retries`, `_dispatch_signal_once`)**:
   - `DiscordNotifier.send()` ghi `last_retry_after_seconds` khi `retry_after` vượt `_max_retry_after_seconds`.
   - Mọi lỗi gửi thật được lưu vào `_deferred_retries[deliv_key] = (due_ts, signal, attempts)` với giờ hết hạn tuyệt đối. Hàng chờ giới hạn 200 mục và tối đa 5 lần thử.
   - `_flush_deferred_retries()` chạy ở đầu mỗi `_process_asset_close()`, tách khỏi checkpoint nến và `_prune_retry_queue_for_stream()`. Mục được dọn khi gửi thành công hoặc đã settle.
   - Test mới: `429` với `retry_after=65` sau khi checkpoint tiến vẫn còn trong hàng chờ. Ở +30 giây không gửi sớm (1 request). Ở +70 giây gửi lại thành công (2 request) và xóa khỏi hàng chờ.

### Bảng số liệu Q1 (Fixture UTC 6 nến `1h`, 2 lệnh BUY market, `entry=100.0`, `ATR=2.0`)
- Chính sách đóng cuối fixture đồng nhất: mark-to-market theo `close` của nến cuối với `status='expired'`.
- **Nguồn cấu hình**:
  - `baseline_1.5_2.0_3.0`: hình học baseline quy định trong `TASK.md` (2 TP chia 50/50).
  - `tight_1.5_1.5_2.5` và `wide_2.0_2.5_4.0`: hai phương án thay thế do Executor chọn trong `compare_tp_sl_geometries()`.
  - `live_default_40_35_25`: đối chứng cấu hình live mặc định của `decide()` (3 TP `101.0 / 101.5 / 102.0`, tỷ lệ `40/35/25`, `SL=97.0`).

  | Hình học | `closed_count` (`bounds`) | `raw_sample_count` (`paired_clean`) | `ambiguous_count` (`rate%`) | `raw_expectancy_r` | `paired_clean_expectancy_r` | `conservative_expectancy_r` | `optimistic_expectancy_r` | `conservative_win_rate` | `optimistic_win_rate` |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | **`baseline_1.5_2.0_3.0`** (Baseline theo `TASK.md`) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.33R | 0.0% | 50.0% |
  | **`tight_1.5_1.5_2.5`** (Phương án thay thế của Executor) | 2 | 1 (1) | 1 (50.0%) | -2.33R | -2.33R | -1.67R | -0.50R | 0.0% | 50.0% |
  | **`wide_2.0_2.5_4.0`** (Phương án thay thế của Executor) | 2 | 1 (1) | 1 (50.0%) | -1.75R | -1.75R | -1.38R | -0.06R | 0.0% | 50.0% |
  | **`live_default_40_35_25`** (Đối chứng live `decide()`) | 2 | 1 (—) | 1 (50.0%) | -1.27R | — | -0.87R | -0.40R | 0.0% | 50.0% |

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

*(Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` có thay đổi cục bộ sẵn trong working tree trước Round 1; Executor không chạm và không stage các file này).*

## Cách kiểm tra / lệnh đã chạy và kết quả
1. **`python -m pytest -q`**: **`167 passed in 48.30s`** (0 failed, 0 skipped, gồm `TestRound2AuditFixes` .. `TestRound18AuditFixes`).
2. **`git diff --check -- engine.py test_engine.py`**: thoát mã `0`.
3. **`git status --porcelain`** (trước commit Round 18): chỉ có `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md`, `scripts/run_loop.sh` (có sẵn từ trước) cùng `engine.py`, `test_engine.py`, `handoff/REPORT.md` do Round này sửa.

## Chưa làm / hạn chế / chưa test
- Chưa gọi live tới Discord Webhook thật hoặc API TwelveData/Binance production (đã kiểm thử bằng mock async, HTTP giả lập và SQLite thực).
- Bộ test đầy đủ ghi SQLite/log ra thư mục tạm; Auditor đã báo chạy bộ đầy đủ cần quyền ghi tệp.

## Câu hỏi cho người giám sát
- Không có.
