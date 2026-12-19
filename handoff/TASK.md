# TASK — Phase 4.1: Dynamic Compounding Equity (`15% × Tổng tài sản`) cho `LIVE`, `TESTNET`, và `Paper`

## Mục tiêu & Phạm vi (1 Gói Độc lập)
Chuyển công thức tính khối lượng vào lệnh từ cố định (`15% × 100 = 15 USDT`) sang **lãi kép động (`15% × tổng tài sản thực`)** đồng bộ trên cả 3 chế độ (`LIVE`, `TESTNET`, `Paper`):
1. **`[R1]` Cấu hình**:
   - `ExecutionConfig`: thêm `dynamic_equity: bool = True` (đọc từ `EXECUTION_DYNAMIC_EQUITY`, mặc định **`True`**).
   - `engine.py` `CONFIG`: thêm `EXECUTION_DYNAMIC_EQUITY` (default `"true"`) và `X5DCA_COMPOUNDING_ENABLED` (default `True`).
   - `.env.example`: bổ sung `# EXECUTION_DYNAMIC_EQUITY=true` và `# X5DCA_COMPOUNDING_ENABLED=true`.
2. **`[R2]` Dynamic Live Equity Sizing (`execution/manager.py`) cho cả `LIVE` & `TESTNET`**:
   - Đưa duy nhất **1 lần gọi `get_balance("USDT")`** (qua SSOT `extract_usdt_balance_snapshot()`) lên **trước `build_order_plan()`** trong `_evaluate_signal_intent()`, xóa block gọi `get_balance("USDT")` trùng lặp trong `_submit_exchange_entry_locked()`.
   - Kiểm tra `REJECTED_BALANCE_UNAVAILABLE`, sàn ngắt mạch `REJECTED_EQUITY_FLOOR` (`min_equity_usdt > 0 and equity_usdt < min_equity_usdt`), kiểm tra lại `stale_sec` sau `get_balance`, từ chối `equity_usdt <= 0` khi `dynamic_equity=True`.
   - Khi `dynamic_equity=True`: truyền trực tiếp `sizing_equity = equity_usdt` vào `build_order_plan()`. Sau `build_order_plan()`, kiểm tra `avail_usdt >= (plan.entry_notional_usdt / plan.leverage) * entry_margin_buffer_mult` → thiếu margin trả `REJECTED_INSUFFICIENT_BALANCE`.
   - Giữ nguyên `SHADOW` dùng `EXECUTION_EQUITY_USDT` (`equity_source="config_fixed"`). Bổ sung `equity_source`, `avail_usdt`, `live_equity_usdt` vào `decision_details` và `dynamic_equity` vào `get_status_summary()`.
3. **`[R3]` Lãi kép cho Paper Simulator (`SignalOutcomeTracker` trong `engine.py`)**:
   - Tách 2 helper SSOT: `_compute_current_paper_equity(mark_prices_override=None) -> float` và `_compute_entry_margin(mark_prices_override=None) -> float`.
   - Dùng `_compute_entry_margin()` đồng bộ tại cả `_check_portfolio_eligibility()` lẫn `process_closed_candle()` khi khớp `PENDING_ENTRY`.
   - Zero-lookahead: snapshot `pre_bar_marks = dict(self._latest_mark_prices)` **TRƯỚC** khi cập nhật `self._latest_mark_prices[asset] = float(candle.close)`, và truyền `entry_marks = {**pre_bar_marks, asset: float(actual_entry)}` khi tính margin lúc khớp entry.
   - Không sửa `x5dca_simulation.py` (DCA đã tính theo `25% × initial_notional` thực tế của vị thế).
4. **`[R4]` Bộ kiểm thử & chất lượng code**:
   - Giữ nguyên kịch bản fixed-equity của helper `_make_testnet_config()` trong `test_execution_phase2.py` (`dynamic_equity: bool = False`).
   - Cập nhật `test_r6_2_open_gating_max_positions_dup_funds_and_entry_bar_suppression` trong `test_engine.py` khớp công thức lãi kép 5 lệnh liên tiếp, và bổ sung test lãi kép toàn diện cho `Paper` (`test_engine.py`) + `LIVE` / `TESTNET` / `SHADOW` (`test_execution_phase4_live.py`).
   - Full `python -m pytest -q` pass 100% (`0` failed, `0` skipped) và `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` = `0`.

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Zero-Impact `OFF`, Safe `SHADOW`**: `OFF` không mở DB / không tạo HTTP client; `SHADOW` không gọi private OKX API và dùng `EXECUTION_EQUITY_USDT`.
2. **1 HTTP `get_balance` cho mỗi entry**: không gọi trùng `get_balance("USDT")` ở cả `_evaluate_signal_intent()` và `_submit_exchange_entry_locked()`.
3. **Zero-Lookahead trên Paper**: khi khớp `PENDING_ENTRY` trên nến `[O, H, L, C]`, không được dùng `candle.close` của chính nến đang khớp để tính equity/margin.
4. **Bảo toàn Equity Floor & lệnh bảo vệ**: chạm `min_equity_usdt` chỉ chặn entry mới & DCA mới, tuyệt đối không chặn `TP`, `BE_SL`, `BE_SL_EMERGENCY`, cancel, cleanup.
5. **Single Source of Truth & Zero Secret Leak**: dùng chung `extract_usdt_balance_snapshot()` ở execution và `_compute_current_paper_equity()` / `_compute_entry_margin()` ở Paper; không đọc/in/commit `.env` hay secret.
6. **Không đổi schema DB / không sửa `x5dca_simulation.py`**.

---

## Non-Goals (Không được làm)
- Không sửa `x5dca_simulation.py`, `execution/store.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, `.env`.
- Không chạy lệnh đặt hàng thật lên OKX.
- Không chạy `git push` hoặc lệnh phá hủy.

---

## Definition of Done
1. Đáp ứng 100% `[R1]`–`[R4]` và mọi Invariants.
2. `python -m pytest -q` đạt 100% pass (`0` failed, `0` skipped).
3. `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` trả mã `0`.
4. `handoff/REPORT.md` cập nhật đầy đủ và `handoff/AUDIT.md` đạt `VERDICT: APPROVED`.
