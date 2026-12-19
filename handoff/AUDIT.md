VERDICT: APPROVED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt
- Chế độ audit: `MODE: DISCOVERY` (Round 1), đối chiếu trực tiếp `git diff 9dc06ff..f34bb94` trên Phase 4.1 (Dynamic Compounding Equity cho `LIVE`, `TESTNET`, và `Paper`).
- **`[R1]` ĐẠT**: `ExecutionConfig.dynamic_equity` default `True` (đọc từ `EXECUTION_DYNAMIC_EQUITY` qua `parse_bool_flag`), `engine.py` `CONFIG` bổ sung `X5DCA_COMPOUNDING_ENABLED` (default `True`, parse từ env sang `bool`) và `EXECUTION_DYNAMIC_EQUITY` (default `"true"`), `.env.example` bổ sung 2 dòng comment mẫu tương ứng.
- **`[R2]` ĐẠT**: `_evaluate_signal_intent()` trong `execution/manager.py` gọi duy nhất **1 lần `get_balance("USDT")`** qua SSOT `extract_usdt_balance_snapshot()` trước `build_order_plan()`; block gọi trùng trong `_submit_exchange_entry_locked()` đã được xóa bỏ hoàn toàn. Thứ tự kiểm tra khớp đúng đặc tả (`REJECTED_BALANCE_UNAVAILABLE` → `REJECTED_EQUITY_FLOOR` → `stale_sec` sau HTTP → `equity_usdt <= 0` khi `dynamic_equity=True` → `build_order_plan(equity_usdt=sizing_equity)` → `avail_usdt >= required_margin`). `SHADOW` giữ nguyên `config_fixed` (không gọi private API); telemetry `equity_source`, `avail_usdt`, `live_equity_usdt` và `get_status_summary()["dynamic_equity"]` đầy đủ.
- **`[R3]` ĐẠT**: Đã tách 2 helper SSOT `_compute_current_paper_equity()` và `_compute_entry_margin()` trong `SignalOutcomeTracker`, áp dụng đồng bộ tại `_check_portfolio_eligibility()` và `process_closed_candle()`. Đảm bảo **zero-lookahead** bằng `pre_bar_marks = dict(self._latest_mark_prices)` trước khi cập nhật `candle.close` và `entry_marks[str(asset).upper()] = float(actual_entry)`. Xử lý an toàn `equity <= 0` (`REJECTED_INSUFFICIENT_FUNDS`, không rò rỉ `free_cash`, không emit `ORDER_EXPIRED`), hỗ trợ `X5DCA_COMPOUNDING_ENABLED=False`, và giữ nguyên `x5dca_simulation.py`.
- **`[R4]` & Invariants / Non-Goals / DoD ĐẠT**: Toàn bộ 6 test legacy trong `test_engine.py` đã được kiểm toán công thức toán học (khớp chính xác tới 8 chữ số thập phân: `85.8257498`, `40.89833897`, `25.75465439`), `_make_testnet_config` giữ `dynamic_equity: bool = False`, không chạm bất kỳ file thuộc Non-Goals (`x5dca_simulation.py`, `execution/store.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, `.env` — lưu ý `PROJECT_ARCHITECTURE.md` đã dirty sẵn ngoài commit `f34bb94`). `python -m pytest -q` pass `328/328` (`0` failed, `0` skipped) và `git diff --check` trả `0`.
- Tổng hợp: **0 Blocker**, **0 Major**, **4 Minor**, **2 Deferred Backlog**.

## Blocker (bắt buộc sửa)
- Không có.

## Major
- Không có.

## Minor
- [test_engine.py:10374-10382] Case 3 của `test_r6_paper_compounding_sizing_growth_drawdown_upl_and_zero_lookahead` mở `ETH` trên nến `open=100, close=140` khi chỉ có `BTC` đang mở (không có vị thế `ETH 4h SELL` ngược chiều mở sẵn). Dù code sản xuất trong `engine.py:3989,4098-4099` đã zero-lookahead đúng, assertion hiện tại chưa thể fail nếu ai đó vô tình bỏ snapshot `pre_bar_marks` → Gợi ý bổ sung sub-case có sẵn `ETH 4h SELL` đang mở trước khi khớp `ETH 1h BUY` ở nến `open=100, close=140` (và 1 case `wait_pullback` để khóa hồi quy).
- [engine.py:3411] `_compute_entry_margin()` dùng `bool(self.config.get("X5DCA_COMPOUNDING_ENABLED", True))`. Dù `CONFIG` đã parse env thành `bool` ở `engine.py:384`, nếu test hoặc caller truyền `config={"X5DCA_COMPOUNDING_ENABLED": "false"}` (kiểu string như `EXECUTION_DYNAMIC_EQUITY`), `bool("false")` sẽ thành `True` → Gợi ý dùng helper parse bool nhất quán (vd: tái sử dụng `parse_bool_flag` nếu phù hợp).
- [test_execution_phase4_live.py:617-633] Test `test_phase41_dynamic_equity_sizing_live_testnet_and_shadow` đã kiểm chứng tốt growth/drawdown/1-call balance/avail reject/TESTNET/SHADOW, nhưng chưa assert trực tiếp giá trị `avail_usdt` và `live_equity_usdt` trong `decision_details`, chưa có sub-case `TESTNET` `dynamic_equity=True` + `equity_usdt <= 0` (`non_positive_live_equity`), và chưa có sub-case `stale_sec` vượt ngưỡng ngay sau `get_balance("USDT")` (`REJECTED_EQUITY_FLOOR` và `REJECTED_BALANCE_UNAVAILABLE` đã có test ở dòng `422` và `443`) → Gợi ý bổ sung assertions khi mở rộng test ở phase sau.
- [execution/manager.py:1171-1192] Nhánh reject `REJECTED_INSUFFICIENT_BALANCE` (dòng `1189`) giữ khóa `"equity_usdt"` (nhất quán schema cũ) thay vì bổ sung `"live_equity_usdt"`, và nhánh `REJECTED_MIN_SIZE` (dòng `1173`) chỉ bổ sung `"equity_source"` mà không kèm `avail_usdt`/`live_equity_usdt` → Gợi ý đồng bộ telemetry trên các nhánh reject nếu UI/log cần tra cứu trực tiếp.

## Deferred Backlog (Không chặn APPROVED)
- [engine.py:3989-3996] Khi `_commit_or_rollback()` thất bại do lỗi ghi SQLite lúc khớp `PENDING_ENTRY`, `self._latest_mark_prices[asset]` / `_latest_mark_ts[asset]` đã được cập nhật lên `candle.close` (hành vi pre-existing vì cache mark cập nhật trước cả `if not track:`). Khi retry cùng nến đó, `entry_marks[str(asset).upper()] = float(actual_entry)` vẫn ngăn lookahead cho chính `asset`; ghi nhận để xem xét rollback đồng bộ mark cache trên lỗi DB ở phase sau.
- [engine.py:3391,3993,4099] `self._latest_mark_prices` ghi key theo `asset` gốc trong khi `_compute_current_paper_equity()` và `entry_marks` tra theo `str(...).upper()`. Toàn codebase hiện giữ quy ước uppercase nên không phát sinh lỗi thực tế; có thể chuẩn hóa `.upper()` tại điểm ghi ở phase sau.

## Đã xác minh (lệnh đã chạy, kết quả)
- `git diff --stat 9dc06ff..f34bb94; git log --oneline 9dc06ff..f34bb94; git status -s`: 9 file thay đổi (`.env.example`, `engine.py`, `execution/manager.py`, `execution/models.py`, `handoff/REPORT.md`, `handoff/TASK.md`, `test_engine.py`, `test_execution_phase2.py`, `test_execution_phase4_live.py`), commit `f34bb94`; `PROJECT_ARCHITECTURE.md` ở trạng thái modified sẵn ngoài commit.
- `git diff --check 9dc06ff..f34bb94 -- . ':!PROJECT_ARCHITECTURE.md'`: exit `0` (không có lỗi whitespace).
- `git diff 9dc06ff..f34bb94` (kiểm tra toàn bộ code & test files) + kiểm toán công thức Python độc lập cho `test_r6_13`, `test_r6_14`, `test_execution_phase4_live.py`: khớp chính xác (`85.8257498`, `40.89833897`, `25.75465439`; `ETH eq=100/200/400 -> 0.53/1.06/2.12`, `BTC eq=100 -> 0.16`, `XAU eq=70 -> 13`, `eq=200 margin*1.05 = 31.50`).
- `Select-String` kiểm tra toàn bộ call site `get_balance`, `extract_usdt_balance_snapshot`, `build_order_plan`, `dynamic_equity`, `X5DCA_COMPOUNDING_ENABLED`, `EXECUTION_DYNAMIC_EQUITY`, `_equity_floor_breached`, `_latest_mark_prices`: xác nhận chỉ còn 1 lần gọi `get_balance("USDT")` cho mỗi entry trong `execution/manager.py:1092` (và 1 lần trong `reconcile_on_startup`/reconcile tại `execution/manager.py:480`), không chạm logic bảo vệ `TP`/`BE_SL`/`cancel`/`cleanup`.
- `python -m pytest test_execution_phase4_live.py -q`: `8 passed in 4.72s`.
- `python -m pytest test_execution_phase2.py test_execution_phase3.py test_execution_phase4_live.py test_execution_hotfix.py -q`: `38 passed in 24.77s`.
- `python -m pytest test_engine.py -k "compounding or test_r6_2 or test_r6_11 or test_r6_13 or test_r6_14 or test_major3_partial_tp or test_r2_slot" -q`: `7 passed, 243 deselected in 6.29s`.
- `python -m pytest -q`: `328 passed in 120.42s (0:02:00)` (`0` failed, `0` skipped).
