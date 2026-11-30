# TASK — Tối giản thông báo Discord Webhook (`Minimal Discord Alerts`)

## Mục tiêu & Phạm vi
- Tinh gọn hoàn toàn thông báo gửi lên Discord Webhook để loại bỏ nhiễu, **CHỈ gửi đúng 4 loại sự kiện lệnh bằng định dạng text ngắn gọn (không embed)**:
  1. **Mở lệnh (`ADVICE_BUY` / `ADVICE_SELL`)**: Mã + khung giờ, `BUY` / `SELL`, `Entry`, `TP` (`TP1 | TP2 | TP3`).
  2. **Đặt SL & điều chỉnh TP nếu có (`BREAKEVEN_SL_ACTIVATED`)**: Mã + khung giờ, `BUY` / `SELL`, `Entry`, `SL`, và các mức `TP` còn lại (nếu có).
  3. **Lệnh hết hạn (`ORDER_EXPIRED`)**: Mã + khung giờ, `BUY` / `SELL`, `Entry`.
  4. **DCA (`DCA_FILLED`)**: Mã + khung giờ, `BUY` / `SELL`, `Entry`, `Mức DCA` **kèm ghi rõ bằng bao nhiêu `% lệnh`** (vd: `(+25% lệnh)` theo `DCA_NOTIONAL_PCT`), và các mức `TP mới` sau khi reset TP ladder.
- **Không gửi** lên Discord: thông báo khớp lệnh (`PENDING_ENTRY` -> `OPEN`), tín hiệu chỉ báo (`EMA_CROSS`, `RSI`, `BB_BREAKOUT`, `ATR_SPIKE`), `LIQUIDATED`, banner khởi động `ENGINE STARTED`, và `DiskWatchdog` (nhưng vẫn giữ nguyên ghi nhận `_recent_signals` cho Web Dashboard, `ConfluenceDecisionEngine`, `SignalOutcomeTracker` và log server).

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Single Source of Truth**: Mọi giá trị `Entry`, `TP`, `SL`, `Mức DCA`, `% lệnh DCA` đọc trực tiếp từ `TradeAdvice`, `SignalTrack` và `X5SimConfig` (`DCA_NOTIONAL_PCT`); không hard-code % hoặc tính lệch công thức Task 1.
2. **Bảo mật Webhook & Secrets**: Mọi nội dung gửi Discord hoặc log qua `redact()`, không lộ webhook URL hay secret thật.
3. **Không chặn event loop & chống trùng**: Toàn bộ 4 loại thông báo đều đi qua `_notifier` / `_schedule_signal_dispatch`, tuân thủ `enabled`, `429` retry, startup history cutoff và khóa chống trùng 4 thành phần `(asset, tf, event_type, candle_ts)`.
4. **Rollback Safety**: Sự kiện `ORDER_EXPIRED`, `DCA_FILLED`, `BREAKEVEN_SL_ACTIVATED` chỉ được phát hành sau khi SQLite commit thành công.

---

## Yêu cầu chi tiết
- **`[R1]` Whitelist tuyệt đối cho Discord (`engine.py`)**:
  - Thêm các cờ mặc định trong `CONFIG`:
    - `DISCORD_ALERT_WHITELIST = ("ADVICE_BUY", "ADVICE_SELL", "BREAKEVEN_SL_ACTIVATED", "ORDER_EXPIRED", "DCA_FILLED")`
    - `DISCORD_RULE_SIGNALS_ENABLED = False`
    - `DISCORD_STARTUP_ALERT_ENABLED = False`
    - `DISCORD_DISK_ALERT_ENABLED = False`
  - Chỉ dispatch lên Discord các sự kiện thuộc `DISCORD_ALERT_WHITELIST`. Tắt gửi rule signals, startup banner, `DiskWatchdog`, `LIQUIDATED` và khớp lệnh `OPEN` lên Discord trong cấu hình mặc định (giữ nguyên Web Dashboard & log).
- **`[R2]` Sự kiện `ORDER_EXPIRED`, dữ liệu TP/`% lệnh` & Text Formatter tối giản không Embed (`engine.py`)**:
  - `SignalOutcomeTracker.process_closed_candle()` phát hiện và phát sự kiện `ORDER_EXPIRED` rollback-safe khi `PENDING_ENTRY` chuyển sang `EXPIRED` hoặc `INVALIDATED`.
  - Bổ sung `tp_levels` (còn lại / mới sau reset) và `dca_pct` (`DCA_NOTIONAL_PCT * 100`) vào payload sự kiện `DCA_FILLED` / `BREAKEVEN_SL_ACTIVATED`.
  - Cập nhật `DiscordNotifier.format_advice_alert()` và `DiscordNotifier.format_lifecycle_event()` xuất text ngắn gọn, dễ đọc, **không đính kèm `embeds`** (`embed=None` khi gửi), hiển thị đúng các trường yêu cầu (trong đó `DCA_FILLED` ghi rõ `(+25% lệnh)` theo `dca_pct`), không chứa các trường thừa (`DCA Trigger`, `Liq Proxy`, `Margin Balance`, `forfeited_margin`, `margin_refund`, `SL Rule`).
- **`[R3]` Unit & Integration Tests (`test_engine.py`)**:
  - Kiểm chứng format text tối giản (không chứa `embeds`, không có thông tin thừa) cho cả 4 loại thông báo, bao gồm hiển thị `(% lệnh)` trong `DCA_FILLED` và `TP mới`.
  - Kiểm chứng whitelist mặc định chặn mọi tin nhiễu (`EMA_CROSS`, `RSI`, `BB`, `ATR`, `LIQUIDATED`, khớp lệnh `OPEN`, startup, `DiskWatchdog` = 0 HTTP POST), trong khi `ORDER_EXPIRED` (hết hạn & bị vô hiệu), `ADVICE_BUY/SELL`, `BREAKEVEN_SL_ACTIVATED`, `DCA_FILLED` gửi đầy đủ qua `TestServer` mock kèm `429` retry, dedup 4-tuple, rollback safety và `redact()`.

---

## Ngoài phạm vi (Non-Goals)
- Không sửa công thức tính DCA, Liquidation, TP/SL trong `x5dca_simulation.py` hay schema SQLite.
- Không sửa giao diện Dashboard UI đã chốt ở Task 2 (ngoại trừ fallback hiển thị gọn nếu `ORDER_EXPIRED` xuất hiện trong feed).
- Không gọi live API Discord/Binance/TwelveData trong test.

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] `[R1]..[R3]` hoàn tất sạch, không để lại `TODO` hay placeholder.
- [ ] Toàn bộ test suite (`python -m pytest -q`) pass 100% và `git diff --check` trên phạm vi sửa thoát mã `0`.
- [ ] Báo cáo trung thực bằng chứng chạy test trong `handoff/REPORT.md`.

---

## Ràng buộc an toàn
- **TUYỆT ĐỐI KHÔNG** sửa `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`.
- **TUYỆT ĐỐI KHÔNG** đọc, in, log hoặc commit `.env` hay secret thật. Không chạy lệnh phá hủy hoặc `git push`.

---

## Chính sách Hội tụ (Convergence & Severity Policy)
- Áp dụng **Severity Rubric** và **Two-Phase Audit (`DISCOVERY` → `CONVERGENCE`)** trong `AGENTS.md`.
- Mọi edge-case tổ hợp nằm ngoài `[R1]..[R3]` và `Acceptance Matrix` đưa vào **Deferred Backlog**, không gắn nhãn `Major`.
