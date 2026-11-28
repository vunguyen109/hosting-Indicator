# TASK (Tiếp theo sau khi Task 1 `X5-DCA Core` đạt APPROVED)

## Mục tiêu & Phạm vi (Task 2 — Dashboard UI & Discord Alert cho X5-DCA + TP1 Breakeven SL)
- Hiển thị đầy đủ trạng thái ví mô phỏng, DCA, Breakeven SL sau TP1, giá thanh lý proxy (`liquidation_proxy_price`), và cảnh báo Discord cho các sự kiện mới trên hệ thống `engine.py` sau khi Task 1 (`Core Engine & SQLite Tracker`) đã hoàn tất.
- Giữ phạm vi gọn trong **1 PR nhỏ** (`~400–600 LOC` diff), không chỉnh sửa lại công thức kế toán/matching đã kiểm chứng ở Task 1.

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Single Source of Truth**: UI và Discord formatter chỉ đọc dữ liệu đã tính sẵn từ `TradeAdvice.to_dict()`, `SignalTrack.to_dict()`, `get_performance_summary()`, và `/api/snapshot`; tuyệt đối không tự tính lại công thức DCA/Liquidation/PnL ở JS frontend.
2. **Bảo mật Webhook & Secrets**: Mọi payload gửi Discord hoặc log qua `redact()`, không lộ webhook URL hay credentials thật trong HTML/API/log.
3. **Không chặn event loop**: Mọi sự kiện Discord mới (DCA fill, TP1 Breakeven SL activated, Liquidation) đi qua hàng đợi `_notifier` / `_schedule_signal_dispatch` hiện có, tôn trọng rate-limit `429` và cooldown/dedup.

---

## Yêu cầu chi tiết
- **`[R1]` Cập nhật HTML/JS Dashboard (`render_dashboard_html()` & `/api/snapshot`)**:
  - Card khuyến nghị (`TradeAdvice`): bỏ hiển thị mức SL cứng `1.5 × ATR` trước TP1; thay bằng:
    - **Ngưỡng kích hoạt DCA (`dca_trigger_price`, `-80%` margin)**,
    - **Ngưỡng thanh lý tham chiếu (`liquidation_proxy_price`, `-97.5%` margin)**,
    - **Cơ chế SL**: `"Chưa đặt SL cứng trước TP1 · Tự động dời SL về giá vốn bình quân khi chốt TP1"`,
    - **Bảng TP1 / TP2 / TP3** (`+5% / +7.5% / +10%` margin tại x5, tỷ trọng `40% / 35% / 25%`).
  - Bảng `SignalTracker` & Thống kê hiệu năng:
    - Hiển thị các cột/thẻ mới: **Total Equity (USDT)**, **Free Cash (USDT)**, **Net PnL (USDT)**, **Avg ROI Margin (%)**, **Số lần DCA (`dca_count`)**, **Giá vốn bình quân (`avg_entry`)**, **Trạng thái `SL Hòa vốn` (`sl_active`, `sl_price`)**, **Số lệnh Thanh lý (`liquidated_count`)**, tách riêng `pending_expired_count`.
- **`[R2]` Cập nhật thông báo Discord Webhook (`DiscordNotifier`)**:
  - Định dạng lại Discord embed cho tín hiệu vào lệnh mới: thay trường SL `1.5 × ATR` bằng `DCA Trigger (-80% margin)`, `Liq Proxy (-97.5% margin)`, `SL Rule: Breakeven sau TP1`.
  - Gửi thông báo sự kiện vòng đời vị thế (tuân thủ `enabled`, `cooldown`/`dedup` theo khóa `(asset, tf, event_type, candle_ts)`):
    - `DCA_FILLED` (kèm `dca_count`, `dca_fill_price`, `avg_entry` mới, `margin_balance`),
    - `BREAKEVEN_SL_ACTIVATED` (khi chạm TP1: nêu rõ `sl_price = avg_entry` và DCA đã khóa),
    - `LIQUIDATED` (giá thanh lý, `forfeited_margin`, `margin_refund`).
- **`[R3]` Unit & Integration Tests (`test_engine.py`)**:
  - Kiểm tra JSON `/api/snapshot` chứa đủ các trường X5-DCA mới (`total_equity`, `free_cash`, `dca_count`, `avg_entry`, `sl_active`, `sl_price`, `dca_trigger_price`, `liquidation_proxy_price`).
  - Kiểm tra render HTML Dashboard không lỗi, hiển thị đúng nhãn X5-DCA và không chứa giá trị SL `1.5 × ATR` cũ trên advice mới.
  - Kiểm tra `DiscordNotifier` format & dispatch mock cho sự kiện `DCA_FILLED`, `BREAKEVEN_SL_ACTIVATED`, `LIQUIDATED` (kèm retry `429` và redact URL).

---

## Ngoài phạm vi (Non-Goals)
- Không sửa công thức tính DCA, Liquidation, TP/SL hay schema SQLite đã chốt ở Task 1.
- Không gọi live API Discord/Binance/TwelveData trong test.
- Không thêm thư viện JS/CSS bên ngoài hoặc build step frontend.

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] `[R1]..[R3]` hoàn tất sạch, không để lại `TODO` hay placeholder.
- [ ] Toàn bộ test suite (`python -m pytest -q`) pass 100% và `git diff --check` thoát mã `0`.
- [ ] Báo cáo trung thực bằng chứng chạy test trong `handoff/REPORT.md`.

---

## Ràng buộc an toàn
- **TUYỆT ĐỐI KHÔNG** sửa khung kiểm soát: `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`.
- **TUYỆT ĐỐI KHÔNG** đọc, in, log hoặc commit `.env` hay secret thật.
- Không chạy lệnh phá hủy hoặc `git push`. Không tự ý ghi `VERDICT: APPROVED`.

---

## Chính sách Hội tụ (Convergence & Severity Policy)
- Áp dụng **Severity Rubric** và **Two-Phase Audit (`DISCOVERY` → `CONVERGENCE`)** trong `AGENTS.md`.
- Mọi edge-case tổ hợp nằm ngoài `[R1]..[R3]` và `Acceptance Matrix` đưa vào **Deferred Backlog**, không gắn nhãn `Major`.
