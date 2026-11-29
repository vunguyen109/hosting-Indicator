# REPORT (Executor) — Round 2

## Đã làm
- **Major 1 (`[engine.py:11022, 11689, 5967]` `[R1]`) — Áp dụng `DISCORD_ALERT_WHITELIST` nghiêm ngặt trên mọi luồng Discord**:
  - Thêm hằng số `_DEFAULT_DISCORD_ALERT_WHITELIST`, `_RULE_ENGINE_SIGNAL_TYPES` và helper dùng chung `_is_discord_signal_allowed(signal_type, flag_key=None)` tại `engine.py:459-484`.
  - Thêm `_active_dispatch_channel()` và `_is_signal_dispatch_allowed()` trong `IndicatorOrchestrator` (`engine.py:10708-10729`), áp dụng đồng bộ cho `_evaluate_rules_for_candle` (bao gồm nhánh retry `_pending_retry_by_candle`), `_schedule_signal_dispatch`, `_flush_deferred_retries` (pop & skip tránh busy-spin), `_dispatch_signal_once`, `dispatch_advice_alert`, `_dispatch_tracker_lifecycle_events`.
  - Áp dụng `_is_discord_signal_allowed("ENGINE_STARTED", flag_key="DISCORD_STARTUP_ALERT_ENABLED")` tại `IndicatorOrchestrator.run()` và `_is_discord_signal_allowed("DISK_ALERT", flag_key="DISCORD_DISK_ALERT_ENABLED")` tại `DiskWatchdog.run()`. Ngay cả khi bật `DISCORD_RULE_SIGNALS_ENABLED=True` / `DISCORD_DISK_ALERT_ENABLED=True` / `DISCORD_STARTUP_ALERT_ENABLED=True`, tín hiệu ngoài `DISCORD_ALERT_WHITELIST` vẫn bị chặn hoàn toàn trên Discord.
- **Major 2 (`[engine.py:10991]` `[REGRESSION]`) — Khôi phục badge độ tin cậy `BUY`/`SELL` trên Dashboard Signals Feed**:
  - Bổ sung trường tùy chọn `confidence: Optional[str] = None` và `confidence_score: Optional[int] = None` vào `Signal` và `Signal.to_dict()` (`engine.py:819-837`).
  - Nạp `confidence` / `confidence_score` từ `TradeAdvice` trong `dispatch_advice_alert()`, giữ nguyên text Discord tối giản (không chứa độ tin cậy).
  - Cập nhật JS `signalsFeedBox` trong `HTML_DASHBOARD` (`engine.py:8067-8079`) đọc `s.confidence` (vẫn tương thích fallback `msgStr`) để hiển thị `🟢 ĐỘ TIN CẬY: CAO` / `🟡 ĐỘ TIN CẬY: TRUNG BÌNH`.
- **Major 3 (`[engine.py:11013]` `[REGRESSION]`) — Tách luồng `TelegramDispatcher` khỏi các cờ chặn của Discord**:
  - Xác định kênh đích (`discord` vs `telegram`) trước khi kiểm tra cờ Discord. Khi `self._notifier is None and self._tg is not None` (hoặc `isinstance(self._notifier, TelegramDispatcher)` trong `IndicatorOrchestrator` / `DiskWatchdog.run()`), toàn bộ luồng dispatch, retry và cảnh báo ổ đĩa Telegram giữ nguyên hành vi bất kể `DISCORD_*` flags = `False` hay `DISCORD_ALERT_WHITELIST`.
- **Major 4 (`[test_engine.py]` `[R3]`) — Mở rộng test HTTP `TestServer` và hồi quy Round 2**:
  - Cập nhật 9 bài test legacy (gắn flag Discord) và 7 bài test low-level transport (`TestRound17`/`TestRound18`/`TestRound20`/`TestRound21`/`TestRound22` gọi trực tiếp `_dispatch_signal_once`, `_schedule_signal_dispatch` hoặc `_deferred_retries`) để opt-in tạm `DISCORD_ALERT_WHITELIST` và `DISCORD_RULE_SIGNALS_ENABLED` trong `try/finally`.
  - Bổ sung `test_minimal_discord_http_testserver_full_coverage_and_redaction` (kiểm tra `ADVICE_BUY`, `ADVICE_SELL`, `DCA_FILLED`, `BREAKEVEN_SL_ACTIVATED`, `ORDER_EXPIRED` qua `INVALIDATED` trên `TestServer` với JSON chỉ có `{"content"}`, không `embeds`; kiểm chứng `redact()` che token ngay trong field được render qua `TestServer`; xác nhận `0` POST với mặc định cho `IndicatorOrchestrator.run()` startup, `BB_BREAKOUT_UP`/`ATR_SPIKE`, `DiskWatchdog`, `OPEN`, `LIQUIDATED`), `test_major1_whitelist_enforced_even_when_feature_flags_enabled`, `test_major2_dashboard_signals_feed_preserves_confidence_badges` (kèm thực thi JS bằng Node), và `test_major3_telegram_fallback_unaffected_by_discord_suppression`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã kiểm tra mọi đường gửi/dispatch/retry/startup/disk cho cả Discord và Telegram fallback trong `engine.py`.
- Đã pass toàn bộ Pre-Audit Gate trước khi commit Round 2.

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_discord_minimal_r2.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **233 passed in 54.14s**.
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed in 0.04s**.
- `git diff --check -- engine.py test_engine.py`: thoát mã **0**.

## Chưa làm / hạn chế / chưa test
- Không gửi live HTTP request tới Discord webhook hoặc sàn thật (`Non-Goals`); xác minh HTTP qua `aiohttp.test_utils.TestServer`.

## Câu hỏi cho người giám sát
- Không có.
