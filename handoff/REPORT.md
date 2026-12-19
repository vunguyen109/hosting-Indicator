# REPORT (Executor)

## Đã làm
- **`[R1]` Vá `OKXPublicClient` (`execution/okx_specs.py`, `execution/manager.py`)**:
  - Bổ sung tham số `simulated: bool = False`, property `is_simulated`, và property `request_headers` (`{"x-simulated-trading": "1"}` khi `simulated=True`, `{}` khi `False`).
  - `_get_json()` truyền `headers=self.request_headers or None` vào `self._session.get(...)` (giữ nguyên tương thích chữ ký `self._fetcher(url, params)`).
  - `parse_instrument()` đọc `ctMult` (mặc định `1` khi thiếu/rỗng; trả `None` nếu `<= 0` hoặc lỗi định dạng) và lưu `ct_val = raw_ct_val * ct_mult`.
  - `ExecutionManager.__init__()` tự tạo `OKXPublicClient(clock=self._clock, simulated=(self.config.mode == ExecutionMode.TESTNET))`.
- **`[R2]` Khóa LIVE 2 lớp, cô lập `OKX_LIVE_*`, `simulated=False`, & SSOT Balance Helper (`execution/models.py`, `execution/okx_private.py`, `execution/__init__.py`)**:
  - `ExecutionConfig`: thêm `live_armed` (`EXECUTION_LIVE_ARMED`, mặc định `False`), `min_equity_usdt` (`EXECUTION_MIN_EQUITY_USDT`, âm/lỗi → `0`), `entry_margin_buffer_mult` (`EXECUTION_ENTRY_MARGIN_BUFFER_MULT`, mặc định `1.05`, clamp `>= 1.0`), và cho phép env override `EXECUTION_MAX_ACTIVE_POSITIONS` (fallback `X5DCA_MAX_ACTIVE_POSITIONS`, `>= 1`).
  - `OKXCredentials.from_env(mode, env=None, live_armed=False)`: `TESTNET` chỉ đọc `OKX_DEMO_*`; `LIVE` chỉ đọc `OKX_LIVE_*` khi `live_armed=True` (tuyệt đối không đọc chéo `OKX_DEMO_*` hay `OKX_API_*`).
  - `OKXPrivateClient(..., simulated=True, allow_live=False)`: vẫn fail-closed raise `RuntimeError` nếu `not simulated and not allow_live`; chỉ gắn header `x-simulated-trading: 1` khi `self._simulated` là `True`.
  - Bổ sung helper SSOT `extract_usdt_balance_snapshot(resp)` trả `(avail_usdt, equity_usdt)` (ưu tiên `details[USDT].eq`, fallback `totalEq`) và re-export tại `execution/__init__.py`.
- **`[R3]` Mở luồng `LIVE` + 3 lớp bảo vệ tiền thật (`execution/manager.py`, `execution/position_manager.py`, `engine.py`, `.env.example`)**:
  - Thêm properties `is_live` (`mode == LIVE and live_armed`) và `is_exchange_mode` (`is_testnet or is_live`); guard chống gắn nhầm `private_client._simulated` sai mode trong `ExecutionManager.__init__()`.
  - Chuyển toàn bộ gate `is_testnet` / `mode == TESTNET` trong `manager.py` và `engine.py` sang `is_exchange_mode`; đổi `_reconcile_execution_if_testnet` → `_reconcile_execution_if_exchange`; chuẩn hóa log prefix động `[Execution.{self.config.mode.value}]`.
  - **Guard 1 (`_startup_sync_locked`)**: `LIVE` bắt buộc `min_equity_usdt > 0` và `acctLv in ("2", "3", "4")`. `TESTNET` giữ tương thích ngược khi thiếu `acctLv`, chặn nếu `acctLv` hiện diện nhưng ngoài `("2", "3", "4")`.
  - **Guard 2 (`_reconcile_exchange_locked`)**: sau Step 1–3, cập nhật `_last_avail_usdt`, `_last_equity_usdt`, `_equity_floor_breached` qua `extract_usdt_balance_snapshot()`; nếu lỗi đọc balance ở `LIVE` thì đặt `all_verified = False`.
  - **Guard 3 (`_evaluate_signal_intent` & `_submit_exchange_entry_locked`)**: chặn `REJECTED_LIVE_CONFIG_INVALID` nếu `LIVE` có `min_equity_usdt <= 0`; trước `set_leverage`/submit, gọi `get_balance("USDT")` → `REJECTED_BALANCE_UNAVAILABLE` / `REJECTED_EQUITY_FLOOR` / `REJECTED_INSUFFICIENT_BALANCE`.
  - `position_manager.py` (`_evaluate_dca_queue`): dùng `extract_usdt_balance_snapshot(bal_resp)`, chặn `DCA_REJECTED_EQUITY_FLOOR` khi `min_equity_usdt > 0 and equity_usdt < min_equity_usdt` mà không chạm bất kỳ luồng `TP` / `BE_SL` / `BE_SL_EMERGENCY` / cancel / cleanup nào.
  - `engine.py`: bổ sung `EXECUTION_LIVE_ARMED`, `EXECUTION_MIN_EQUITY_USDT`, `EXECUTION_MAX_ACTIVE_POSITIONS`, `EXECUTION_MAX_DCA_PER_POSITION` vào `CONFIG`; cập nhật `renderExecutionSummary()` hiển thị đúng `LIVE (Armed · Reconciled)` / `LIVE (Armed · Chưa Reconcile)` / `LIVE (Chặn đặt lệnh (Fail-Closed))` và nối `· EQUITY FLOOR TRIPPED` khi breached.
  - `.env.example`: bổ sung block mẫu cấu hình Phase 4 LIVE & TESTNET (commented).
- **`[R4]` Bộ kiểm thử offline `test_execution_phase4_live.py`**: 7 test deterministic kiểm thử đầy đủ `[R1]`–`[R3]`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã đồng bộ hóa mọi gate `is_testnet`/`mode == TESTNET` trong cả `execution/manager.py` lẫn `engine.py` sang `is_exchange_mode` (`reconcile_on_startup`, `reconcile_and_process_cancellations`, `_evaluate_signal_intent`, `on_closed_candle`, `get_pending_intent`, `get_active_candle_intent`, `_reconcile_execution_if_exchange`, candle sync hooks, startup reconcile, và periodic reconcile loop).
- Đã hợp nhất logic parse `get_balance("USDT")` qua SSOT `extract_usdt_balance_snapshot()` ở cả `execution/manager.py` (reconcile + pre-entry) và `execution/position_manager.py` (DCA queue).
- Đã pass Pre-Audit Gate (`319/319` test cũ pass + `7/7` test mới pass; `git diff --check` trên toàn bộ file thuộc phạm vi trả `0`).

## File đã thay đổi
- `handoff/TASK.md`
- `handoff/REPORT.md`
- `execution/okx_specs.py`
- `execution/models.py`
- `execution/okx_private.py`
- `execution/__init__.py`
- `execution/manager.py`
- `execution/position_manager.py`
- `engine.py`
- `.env.example`
- `test_execution_phase4_live.py`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: `319` test hiện có đều pass (`5 failed, 321 passed in 152.11s` — 5 fail chỉ do `FakeOKXLiveExchange` mới viết trong `test_execution_phase4_live.py`).
- Sau khi sửa test helper trong `test_execution_phase4_live.py` (không sửa thêm source code):
  - `python -m pytest test_execution_phase4_live.py -q`: `7 passed in 3.12s`.
- `git diff --check -- .env.example engine.py execution/ handoff/TASK.md`: `DIFF_EXIT=0` (chỉ warning LF/CRLF; không có trailing whitespace hay lỗi conflict).

## Chưa làm / hạn chế / chưa test
- Chưa test kết nối thực với `OKX_LIVE_*` (ngoài phạm vi code/offline tests theo `Non-Goals`; người dùng sẽ thiết lập Sub-account `100 USDT`, `acctLv=2`, `net_mode`, API Trade-only + IP Whitelist trên Botkeep).
- Không chạy `git push`, không chạm `.env`, `PROJECT_ARCHITECTURE.md`, `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`.

## Câu hỏi cho người giám sát
- Không có.
