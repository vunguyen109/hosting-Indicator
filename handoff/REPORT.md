# REPORT (Executor)

## Đã làm
- **`[R1]` Cấu hình (`execution/models.py`, `engine.py`, `.env.example`)**:
  - Thêm `dynamic_equity: bool = True` vào `ExecutionConfig`, đọc từ `EXECUTION_DYNAMIC_EQUITY` (default `True`).
  - Thêm `X5DCA_COMPOUNDING_ENABLED` (default `True`) và `EXECUTION_DYNAMIC_EQUITY` (default `"true"`) vào `CONFIG` trong `engine.py`.
  - Bổ sung `# EXECUTION_DYNAMIC_EQUITY=true` và `# X5DCA_COMPOUNDING_ENABLED=true` vào `.env.example`.
- **`[R2]` Dynamic Live Equity Sizing cho cả `LIVE` & `TESTNET` (`execution/manager.py`)**:
  - Đưa duy nhất **1 lần gọi `get_balance("USDT")`** (qua SSOT `extract_usdt_balance_snapshot()`) lên trước `build_order_plan()` trong `_evaluate_signal_intent()`; xóa bỏ hoàn toàn block gọi `get_balance("USDT")` trùng lặp trong `_submit_exchange_entry_locked()`.
  - Kiểm tra lần lượt: `REJECTED_BALANCE_UNAVAILABLE`, sàn ngắt mạch `REJECTED_EQUITY_FLOOR` (`min_equity_usdt > 0 and equity_usdt < min_equity_usdt`), `REJECTED_STALE_SIGNAL` sau HTTP `get_balance`, từ chối `equity_usdt <= 0` khi `dynamic_equity=True`.
  - Khi `dynamic_equity=True`: truyền trực tiếp `sizing_equity = equity_usdt` vào `build_order_plan()`. Sau `build_order_plan()`, kiểm tra `avail_usdt >= (plan.entry_notional_usdt / plan.leverage) * entry_margin_buffer_mult` (trả `REJECTED_INSUFFICIENT_BALANCE` trước khi gọi `set_leverage`/`place_order`).
  - `SHADOW` giữ nguyên `config_fixed` (`EXECUTION_EQUITY_USDT`). Bổ sung `equity_source`, `avail_usdt`, `live_equity_usdt` vào `decision_details` và `dynamic_equity` vào `get_status_summary()`.
- **`[R3]` Lãi kép cho Paper Simulator (`SignalOutcomeTracker` trong `engine.py`)**:
  - Bổ sung 2 helper SSOT: `_compute_current_paper_equity(mark_prices_override=None)` (`free_cash + locked_margin + unrealized_pnl`) và `_compute_entry_margin(mark_prices_override=None)`.
  - Áp dụng đồng bộ `_compute_entry_margin()` tại cả `_check_portfolio_eligibility()` lẫn `process_closed_candle()` khi khớp `PENDING_ENTRY`.
  - Zero-lookahead: snapshot `pre_bar_marks = dict(self._latest_mark_prices)` trước khi cập nhật `candle.close` và truyền `entry_marks = {**pre_bar_marks, asset: float(actual_entry)}` khi tính margin lúc khớp lệnh.
  - Không sửa `x5dca_simulation.py` (DCA tự scale theo `25% × initial_notional` thực của vị thế).
- **`[R4]` Kiểm thử (`test_execution_phase2.py`, `test_execution_phase4_live.py`, `test_engine.py`)**:
  - Cập nhật `_make_testnet_config()` trong `test_execution_phase2.py` thêm `dynamic_equity: bool = False` để giữ nguyên kịch bản fixed-equity của bộ test Phase 2/3/Hotfix cũ.
  - Thêm `test_phase41_dynamic_equity_sizing_live_testnet_and_shadow` trong `test_execution_phase4_live.py` kiểm chứng `LIVE` (`100 -> 200 -> 70`, 1 call balance/entry, `availBal` reject, `initial_entry_notional` DCA base), `TESTNET` (default dynamic `400 -> 2.12` vs `dynamic_equity=false -> 0.53`), và `SHADOW` (`config_fixed`).
  - Thêm `test_r6_paper_compounding_sizing_growth_drawdown_upl_and_zero_lookahead` trong `test_engine.py` kiểm chứng growth (`150 -> 22.5`, DCA `28.125`), drawdown (`70 -> 10.5`), open `uPL` + zero-lookahead, `equity <= 0` reject, và `X5DCA_COMPOUNDING_ENABLED=False`.
  - Cập nhật 6 test legacy fixed-margin trong `test_engine.py` (`test_major3_partial_tp_on_expiry_bar_consistent_for_open_and_intrabar_on_1h_and_4h`, `test_r6_2`, `test_r6_11`, `test_r6_13`, `test_r6_14`, `test_r2_slot_and_reserved_cash_precheck`) khớp chính xác toán học lãi kép.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã đồng bộ nguồn tính margin ở cả `LIVE`, `TESTNET` (`_evaluate_signal_intent` qua `extract_usdt_balance_snapshot()`) và `Paper` (`_check_portfolio_eligibility` + `process_closed_candle` qua `_compute_entry_margin()`).
- Bảo toàn 100% logic DCA, `TP`, `BE_SL`, `BE_SL_EMERGENCY`, cancel, cleanup, và invariant `1` lần gọi `get_balance("USDT")` cho mỗi entry.
- Đã pass Pre-Audit Gate (`328 passed`, `0` failed, `0` skipped; `git diff --check` trả `0`).

## File đã thay đổi
- `handoff/TASK.md`
- `handoff/REPORT.md`
- `execution/models.py`
- `execution/manager.py`
- `engine.py`
- `.env.example`
- `test_execution_phase2.py`
- `test_execution_phase4_live.py`
- `test_engine.py`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **`328 passed in 151.71s (0:02:31)`** (`0` failed, `0` skipped).
- `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'`: exit `0`.

## Chưa làm / hạn chế / chưa test
- Chưa chạy `git push`, chưa chạm `.env`, `x5dca_simulation.py`, `execution/store.py`, `PROJECT_ARCHITECTURE.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`.

## Câu hỏi cho người giám sát
- Không có.
