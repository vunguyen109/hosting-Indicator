# REPORT (Executor)

## Đã làm
- **`[R1]` HTML/JS Dashboard (`render_dashboard_html()`, `HTML_DASHBOARD`, `/api/snapshot`)**:
  - Thêm hàm SSOT `render_dashboard_html() -> str` trả về `HTML_DASHBOARD` và nối `WebDashboardServer.handle_index()` gọi `render_dashboard_html()` (bảo toàn 100% chữ ký `TestHandleIndexSSOT`, không chứa biến `targetTf`).
  - Cập nhật Advice Card trong `HTML_DASHBOARD` & `renderAdviceCard()`: loại bỏ hoàn toàn hiển thị SL cũ (`1.5 × ATR` / `R:R 1:1 bảo toàn vốn` / `sl_margin_loss_pct`), thay bằng **Ngưỡng DCA (-80% Margin)** (`adviceDcaVal` từ `dca_trigger_price`), **Thanh Lý Proxy (-97.5%)** (`adviceLiqVal` từ `liquidation_proxy_price`), **Hộp Cơ chế SL** (`adviceSlRuleText`: `"Chưa đặt SL cứng trước TP1 · Tự động dời SL về giá vốn bình quân khi chốt TP1"` đọc từ `sl_rule`), và bảng Multi-Tier **TP1 / TP2 / TP3** (`+5% / +7.5% / +10%` margin tại x5, tỷ trọng `40% / 35% / 25%`) hiển thị bất cứ khi nào có `tp_levels`.
  - Bổ sung vào `SignalOutcomeTracker.get_summary()` các trường `avg_roi_margin_pct`, `pending_expired_count`, `total_dca_count`, `tp1_breakeven_sl_count`; mở rộng `/api/snapshot` thêm `"active_tracks"` (danh sách `SignalTrack.to_dict()` đang active có đủ `dca_count`, `avg_entry`, `sl_active`, `sl_price`, `dca_trigger_price`, `liquidation_proxy_price`).
  - Cập nhật `.kpi-grid` với thẻ **Total Equity (USDT)**, **Free Cash (USDT)**, **Net PnL (USDT)**, **Avg ROI Margin (%)**, **Liquidated Count** (tách riêng **Pending Expired**), cùng hàm `renderWalletSummary()` đồng bộ cả `/api/snapshot` và `/api/performance`.
  - Cập nhật bảng `recentTracksTbody` & `renderRecentTracks()`: hiển thị cột **Avg Entry** (`avg_entry`), **DCA** (`dca_count`), **SL Hòa Vốn** (`sl_active`, `sl_price`), **Net PnL / ROI**, và badge trạng thái `liquidated`. Toàn bộ giá trị hiển thị đọc trực tiếp từ payload, không tính lại công thức tài chính ở JS frontend.
- **`[R2]` Thông báo Discord Webhook (`DiscordNotifier` & Orchestrator)**:
  - Thêm `X5DCA_LIFECYCLE_EVENT_TYPES`, `X5DCA_ALERT_SIGNAL_TYPES`, `_redact_discord_embed()`, `DiscordNotifier.format_advice_embed()`, `DiscordNotifier.format_advice_alert()`, `DiscordNotifier.format_lifecycle_embed()`, `DiscordNotifier.format_lifecycle_event()`.
  - Thay SL `1.5 × ATR` trong Discord advice alert/embed bằng `DCA Trigger (-80% margin)`, `Liq Proxy (-97.5% margin)`, `SL Rule: Breakeven sau TP1`, và bảng mục tiêu `TP1 / TP2 / TP3`.
  - Mở rộng `Signal(embed=...)` và `DiscordNotifier.send(..., embed=...)` bảo đảm `redact()` cho cả `content` và toàn bộ trường trong `embeds`, giữ nguyên tương thích 100% với caller không truyền `embed`.
  - Cập nhật `DiscordNotifier._is_suppressed()` và `dispatch_signal()` hỗ trợ khóa chống trùng `(asset, tf, event_type, candle_ts)` cho `X5DCA_ALERT_SIGNAL_TYPES` và không va chạm stream cooldown của `RuleEngine`.
  - Bổ sung theo dõi sự kiện chuyển trạng thái X5-DCA trong `SignalOutcomeTracker.process_closed_candle()` (`DCA_FILLED`, `BREAKEVEN_SL_ACTIVATED`, `LIQUIDATED`) chỉ phát hành vào `_last_lifecycle_events` sau khi SQLite commit thành công (an toàn rollback), kết nối non-blocking qua `IndicatorOrchestrator._dispatch_tracker_lifecycle_events()` & `dispatch_advice_alert()` trong `_process_portfolio_close()` (chỉ dispatch khi `ts_step > cutoff_ts`, dọn sạch khi startup/bootstrap/backfill).
- **`[R3]` Unit & Integration Tests (`test_engine.py`)**:
  - Thêm lớp `TestX5DcaUiAndDiscordAlerts` với 5 test kiểm tra `/api/snapshot`, `render_dashboard_html()` / `HTML_DASHBOARD`, `DiscordNotifier.format_advice_alert` & `format_advice_embed`, luồng dispatch mocked loopback cho `DCA_FILLED` / `BREAKEVEN_SL_ACTIVATED` / `LIQUIDATED` (kèm HTTP `429` retry + `redact()`), chống trùng + rollback safety + startup suppression.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát toàn bộ các đường gọi `process_closed_candle()` và `backfill_active_tracks()`:
  - Live `_process_portfolio_close()` (Pass 3a & 3b) dùng `_consume_tracker_lifecycle_events()` an toàn với cả tracker thật lẫn mock stubs (`_FlakyTracker`, `_StuckTracker`) và chỉ dispatch khi `ts_step > _startup_history_cutoff_ts` và không lỗi DB write.
  - Replay/Startup `_replay_synced_and_backfill_portfolio()` và `backfill_active_tracks()` xóa sạch `_last_lifecycle_events` mà không phát cảnh báo Discord.
  - `_is_stream_or_key_busy()` trong `IndicatorOrchestrator` đồng bộ với `DiscordNotifier._is_suppressed()` cho `X5DCA_ALERT_SIGNAL_TYPES` để không chặn chéo với `RuleEngine`.
- Đã pass Pre-Audit Gate (`python -m pytest -q`: `226 passed`; `python -m pytest test_x5dca_simulation.py -q`: `13 passed`; `git diff --check -- engine.py test_engine.py`: thoát mã `0`) trước khi nộp báo cáo.

## File đã thay đổi
- `engine.py` (+624/-71 lines trên diff từ baseline Task 2 `90d94c0`)
- `test_engine.py` (+246/-0 lines trên diff từ baseline Task 2 `90d94c0`)
- `handoff/REPORT.md`
- `handoff/history/REPORT_x5dca_ui_r1.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **226 passed** (67.84s).
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed** (0.04s).
- `git diff --check -- engine.py test_engine.py`: thoát mã **0** (không lỗi khoảng trắng).

## Chưa làm / hạn chế / chưa test
- Không chạy live UI trên trình duyệt thực hay gọi API thật tới Discord/Binance/TwelveData (tuân thủ `Non-Goals`); hành vi Discord Webhook được kiểm chứng bằng `aiohttp.test_utils.TestServer` loopback và payload/HTML được kiểm chứng trực tiếp bằng unit tests.

## Câu hỏi cho người giám sát
- Không có.
