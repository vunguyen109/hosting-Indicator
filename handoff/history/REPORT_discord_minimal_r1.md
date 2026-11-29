# REPORT (Executor)

## Đã làm
- **`[R1]` Whitelist tuyệt đối cho Discord (`engine.py`)**:
  - Thêm các cấu hình mặc định trong `CONFIG`:
    - `DISCORD_ALERT_WHITELIST = ("ADVICE_BUY", "ADVICE_SELL", "BREAKEVEN_SL_ACTIVATED", "ORDER_EXPIRED", "DCA_FILLED")`
    - `DISCORD_RULE_SIGNALS_ENABLED = False`
    - `DISCORD_STARTUP_ALERT_ENABLED = False`
    - `DISCORD_DISK_ALERT_ENABLED = False`
  - `_evaluate_rules_for_candle()` vẫn ghi `_recent_signals` / `_recent_signals_by_stream` cho Dashboard và Conflict Engine nhưng chỉ dispatch Discord nếu `DISCORD_RULE_SIGNALS_ENABLED=True` (mặc định tắt).
  - `IndicatorOrchestrator.run()` tắt banner `**[ENGINE STARTED]**` trừ khi bật `DISCORD_STARTUP_ALERT_ENABLED`.
  - `DiskWatchdog.run()` giữ `logger.critical` và chỉ gửi Discord khi bật `DISCORD_DISK_ALERT_ENABLED`.
  - `_dispatch_tracker_lifecycle_events()` và `dispatch_advice_alert()` lọc gửi qua `DISCORD_ALERT_WHITELIST` (không gửi `LIQUIDATED`, không gửi khi khớp lệnh `OPEN`), ép `embed=None` (text thuần, không embed).
- **`[R2]` Sự kiện `ORDER_EXPIRED`, `% lệnh DCA` & Text Formatter tối giản (`engine.py`)**:
  - Thêm helper `_commit_pending_expired()` trong `SignalOutcomeTracker.process_closed_candle()` cho các đường kết thúc `PENDING_ENTRY` (`EXPIRED`, `INVALIDATED`, từ chối mở vị thế khi chạm entry) để phát sự kiện `ORDER_EXPIRED` rollback-safe sau khi commit SQLite.
  - Bổ sung `"dca_pct"` (`round(DCA_NOTIONAL_PCT * 100.0, 2)` = `25.0`) và `"tp_levels"` (TP mới sau DCA reset ladder) vào sự kiện `DCA_FILLED`; bổ sung `"tp_levels"` còn lại (chưa hit) vào sự kiện `BREAKEVEN_SL_ACTIVATED`.
  - Cập nhật `DiscordNotifier.format_advice_alert()` và `DiscordNotifier.format_lifecycle_event()` xuất text ngắn gọn, qua `redact()`, đúng đủ 4 loại thông báo lệnh (`🟢/🔴 MỞ LỆNH`, `🛡️ ĐẶT SL`, `⌛ HẾT HẠN`, `🔄 DCA #N` ghi rõ `(+25% lệnh)` + `TP mới`), ẩn dòng `TP:` nếu không còn TP nào và loại bỏ toàn bộ trường thừa (`DCA Trigger`, `Liq Proxy`, `Margin Balance`, `forfeited_margin`, `margin_refund`, `SL Rule`).
- **`[R3]` Unit & Integration Tests (`test_engine.py`)**:
  - Cập nhật 9 bài test cũ chuyên kiểm tra retry 429 / checkpoint cho `RuleEngine` hoặc `DiskWatchdog` để bật tạm `DISCORD_RULE_SIGNALS_ENABLED=True` / `DISCORD_DISK_ALERT_ENABLED=True` / `DISCORD_STARTUP_ALERT_ENABLED=True` cục bộ trong `try/finally` (không đổi mặc định production `False`).
  - Cập nhật `TestX5DcaUiAndDiscordAlerts` và thêm `TestMinimalDiscordAlerts` kiểm chứng format text tối giản không embed cho đủ 4 loại (gồm `(+25% lệnh)`), chặn toàn bộ tin nhiễu (`RuleEngine`, `DiskWatchdog`, `LIQUIDATED`, khớp `OPEN`), `ORDER_EXPIRED` (cả hết hạn 5 nến & bị `INVALIDATED`), rollback-safe, `429` retry, dedup 4-tuple và `redact()`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ toàn bộ điểm gửi Discord trong `engine.py` (`_evaluate_rules_for_candle`, `IndicatorOrchestrator.run`, `DiskWatchdog.run`, `_dispatch_tracker_lifecycle_events`, `dispatch_advice_alert`) và toàn bộ 3 nhánh kết thúc `PENDING_ENTRY` chưa khớp trong `process_closed_candle`.
- Đã pass Pre-Audit Gate (`python -m pytest -q`: `229 passed`; `python -m pytest test_x5dca_simulation.py -q`: `13 passed`; `git diff --check -- engine.py test_engine.py`: thoát mã `0`).

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_discord_minimal_r1.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **229 passed** (55.72s).
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed** (0.06s).
- `git diff --check -- engine.py test_engine.py`: thoát mã **0**.

## Chưa làm / hạn chế / chưa test
- Không gửi live HTTP request tới webhook Discord thật hoặc sàn thật (tuân thủ `Non-Goals`), toàn bộ luồng webhook được kiểm chứng qua `aiohttp.test_utils.TestServer`.

## Câu hỏi cho người giám sát
- Không có.
