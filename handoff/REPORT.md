# REPORT (Executor) — Minimal Discord Alerts (Round 3)

## Đã làm
- **Major 1 (`[engine.py]` `DiscordNotifier.dispatch_signal` — `[R1]`)**:
  - Bổ sung kiểm tra `_is_discord_signal_allowed(sig.signal_type, flag_key=("DISCORD_RULE_SIGNALS_ENABLED" if is_rule else None))` ngay đầu `DiscordNotifier.dispatch_signal()` trước các nhánh `_is_suppressed`, console log và HTTP POST.
  - Khi bị chặn bởi whitelist/policy mặc định (vd `EMA_CROSS_UP`, `BB_BREAKOUT_UP`, `ATR_SPIKE`, `LIQUIDATED`, `ORDER_FILLED`), hàm ghi nhận outcome `"suppressed"` (`_record_outcome(sig, "suppressed")`), trả về `False` và phát sinh `0` HTTP POST kể cả khi gọi trực tiếp trên `DiscordNotifier`.
  - Cập nhật 4 unit test transport gọi trực tiếp `DiscordNotifier.dispatch_signal()` trên rule signals (`test_discord_notifier_http_errors_and_dedup`, `test_discord_notifier_concurrent_stream_dedup`, `test_round24_minor1_...`, `test_discord_lifecycle_dedup_rollback_and_startup_suppression`) để opt-in tường minh `DISCORD_ALERT_WHITELIST` + `DISCORD_RULE_SIGNALS_ENABLED=True` trong `try/finally`.
  - Bổ sung `test_round3_major1_direct_discord_notifier_blocks_rule_and_non_whitelist_with_testserver` kiểm chứng `TestServer` thật nhận `0` POST cho `EMA_CROSS_UP` và `LIQUIDATED` dưới config mặc định, và `1` POST cho `DCA_FILLED`.
- **Major 2 (`[engine.py]` Channel-aware Telegram vs Discord formatting — `[REGRESSION]`)**:
  - Thêm `DiscordNotifier.format_telegram_advice_alert()` và `DiscordNotifier.format_telegram_lifecycle_event()` bảo toàn nguyên vẹn định dạng chi tiết cũ (`DCA Trigger (-80% margin)`, `Liq Proxy (-97.5% margin)`, `Liquidation Price`, `forfeited_margin=$...`, `margin_refund=$...`).
  - Trong `_dispatch_tracker_lifecycle_events()` và `dispatch_advice_alert()`, chọn formatter dựa trên `self._active_dispatch_channel() == "telegram"`, giữ nguyên format tối giản cho Discord/Web.
  - Bổ sung `test_round3_major2_telegram_channel_preserves_detailed_liquidation_and_advice` xác nhận message gửi tới `TelegramDispatcher.send()` cho `LIQUIDATED` giữ đủ `Liquidation Price`, `78.9605`, `forfeited_margin=$12.3400`, `margin_refund=$0.0500` và `ADVICE_BUY` giữ đủ Risk fields.
- **Major 3 (`[engine.py]` Local `[SIGNAL DETECTED]` logging — `[R1]`)**:
  - Trong `_evaluate_rules_for_candle()` và `_record_and_schedule_x5_signal()`, khi tín hiệu mới `(sig.signal_type, sig.ts)` được ghi nhận cục bộ nhưng không gửi ra kênh ngoài (`not will_external` — bao gồm cả khi bị lọc khỏi Discord hoặc chạy Web/Console mode không cấu hình webhook/telegram), vẫn ghi log `>> [SIGNAL DETECTED] [{sig.asset} {sig.timeframe}] {sig.signal_type} @ {sig.price:.4f}`.
  - Bổ sung `test_round3_major3_local_signal_detected_logs_preserved_when_suppressed_or_empty_webhook` xác nhận `assertLogs` ghi nhận đủ cả `EMA_CROSS_UP` lẫn `LIQUIDATED @ 78.9605` trong cả chế độ Web/Console (empty webhook) lẫn chế độ Discord webhook bật (`0` HTTP POST ra `TestServer`).

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã rà soát cả 2 nhánh tạo/ghi tín hiệu của `IndicatorOrchestrator`:
  1. `_evaluate_rules_for_candle` (rule engine signals, chỉ log `[SIGNAL DETECTED]` khi `dispatch_alerts=True` và không dispatch ra ngoài — tránh spam khi backfill lịch sử).
  2. `_record_and_schedule_x5_signal` + `_dispatch_tracker_lifecycle_events` + `dispatch_advice_alert` (X5-DCA advice & lifecycle events).
- Xác nhận toàn bộ `251` test trong `test_engine.py`, `13` test trong `test_x5dca_simulation.py` và `git diff --check -- engine.py test_engine.py` đều pass với 0 lỗi trước khi nộp báo cáo.

## File đã thay đổi
- `engine.py`: Thêm `format_telegram_advice_alert`, `format_telegram_lifecycle_event`, policy check trong `DiscordNotifier.dispatch_signal`, chọn formatter theo `_active_dispatch_channel()`, và log `[SIGNAL DETECTED]` cục bộ khi `not will_external`.
- `test_engine.py`: Cập nhật 4 test transport rule signal trực tiếp và bổ sung 3 regression test Round 3 (`test_round3_major1_*`, `test_round3_major2_*`, `test_round3_major3_*`).

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m py_compile engine.py test_engine.py` -> exit `0`.
- `python -m pytest -q` -> `251 passed in 86.91s (0:01:26)`.
- `python -m pytest test_x5dca_simulation.py -q` -> `13 passed in 0.03s`.
- `git diff --check -- engine.py test_engine.py` -> exit `0` (0 lỗi khoảng trắng/xung đột).

## Chưa làm / hạn chế / chưa test
- Không có. Toàn bộ 3 mục Major của Round 2 Audit đã được xử lý và kiểm chứng bằng unit/integration tests dùng `aiohttp.test_utils.TestServer` và `assertLogs`.

## Câu hỏi cho người giám sát
- Không có.
