# TASK — Phase 4: `EXECUTION_MODE=LIVE` (100 USDT, 6 Cặp SWAP, Floor 50 USDT) & Vá `OKXPublicClient`

## Mục tiêu & Phạm vi (1 Gói Độc lập)
Mở khóa an toàn chế độ `EXECUTION_MODE=LIVE` cho tài khoản OKX thực vốn `100 USDT` (6 cặp SWAP: `BTC,ETH,XAU,XAG,WTI,BRENT`), đồng thời vá triệt để bug spec Demo/PROD và bổ sung 3 lớp bảo vệ tiền thật:
1. **`[R1]` Vá `OKXPublicClient` (`execution/okx_specs.py`)**: gửi header `x-simulated-trading: 1` đúng khi `TESTNET`, bỏ header khi `LIVE`/`SHADOW`, và nhân `ctVal * ctMult` trong `parse_instrument()`.
2. **`[R2]` Khóa LIVE 2 lớp, cô lập `OKX_LIVE_*`, `simulated=False`, & SSOT Balance Helper**:
   - `ExecutionConfig`: thêm `live_armed`, `min_equity_usdt`, `entry_margin_buffer_mult`, và cho phép env override `EXECUTION_MAX_ACTIVE_POSITIONS`.
   - `OKXCredentials.from_env()`: `LIVE` chỉ đọc `OKX_LIVE_*` khi `live_armed=True` (tuyệt đối không đọc `OKX_DEMO_*`/`OKX_API_*`).
   - `OKXPrivateClient`: hỗ trợ `simulated=False` CHỈ khi `allow_live=True` (vẫn fail-closed raise `RuntimeError` nếu thiếu `allow_live=True`); bỏ hoàn toàn header `x-simulated-trading` khi `simulated=False`.
   - Helper SSOT `extract_usdt_balance_snapshot(resp)` trích `(avail_usdt, equity_usdt)` dùng chung cho `manager.py` và `position_manager.py`.
3. **`[R3]` Mở luồng `LIVE` + 3 lớp bảo vệ tiền thật (`manager.py`, `position_manager.py`, `engine.py`, `.env.example`)**:
   - `is_live` (`mode == LIVE and live_armed`) và `is_exchange_mode` (`is_testnet or is_live`); giữ nguyên fail-closed `REJECTED_MODE_NOT_ENABLED` khi `LIVE` chưa armed.
   - **Guard 1 (Startup Account Guard)**: `LIVE` bắt buộc `min_equity_usdt > 0` và `acctLv in ("2", "3", "4")` + `posMode in ("net_mode", "long_short_mode")`. `TESTNET` giữ tương thích ngược nếu mock cũ không trả `acctLv`, nhưng chặn nếu `acctLv` hiện diện mà không hợp lệ.
   - **Guard 2 (Reconcile Balance Telemetry)**: cập nhật `_last_avail_usdt`, `_last_equity_usdt`, `_equity_floor_breached` sau Step 1–3 để không bao giờ cản trở cancel/TP/BE_SL/cleanup.
   - **Guard 3 (Pre-Entry & DCA Equity Floor Circuit Breaker)**: kiểm tra `equity_usdt >= min_equity_usdt` và `avail_usdt >= required_margin * entry_margin_buffer_mult` trước `set_leverage`/submit ở `LIVE` (hoặc khi `min_equity_usdt > 0`), và chặn DCA mới (`DCA_REJECTED_EQUITY_FLOOR`) khi chạm sàn mà không bao giờ chặn `TP`/`BE_SL`/`BE_SL_EMERGENCY`/cancel/cleanup.
   - Cập nhật `get_status_summary()`, `engine.py` (`CONFIG`, 7 gate `is_exchange_mode`, `_reconcile_execution_if_exchange`, `renderExecutionSummary()`), và `.env.example`.
4. **`[R4]` Bộ kiểm thử offline `test_execution_phase4_live.py`**, bảo toàn 100% `319` test hiện có và `git diff --check` đạt `0`.

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Zero-Impact `OFF`, Backward-Compatible `SHADOW` & `TESTNET`, Fail-Closed Unarmed `LIVE`**:
   - `OFF` không mở SQLite, không tạo HTTP client.
   - `LIVE` không có `EXECUTION_LIVE_ARMED=true` giữ nguyên `private_client = None` và trả `SHADOW_REJECTED` / `REJECTED_MODE_NOT_ENABLED`.
   - `OKXPrivateClient(creds, simulated=False)` không có `allow_live=True` vẫn raise `RuntimeError`.
2. **Cô lập tuyệt đối khóa Demo vs Live**:
   - Không đọc chéo `OKX_DEMO_*` cho `LIVE` hoặc `OKX_LIVE_*`/`OKX_API_*` cho `TESTNET`.
   - Không cho phép gắn `OKXPrivateClient` simulated vào `ExecutionManager` ở `LIVE` hoặc non-simulated vào `TESTNET`.
3. **Bảo toàn lệnh bảo vệ khi chạm Equity Floor / Kill-Switch**:
   - `equity_usdt < min_equity_usdt` CHỈ chặn mở entry mới (`REJECTED_EQUITY_FLOOR`) và DCA mới (`DCA_REJECTED_EQUITY_FLOOR`). TUYỆT ĐỐI không chặn `TP`, `BE_SL`, `BE_SL_EMERGENCY`, hủy lệnh chờ hết hạn/mất hiệu lực, và dọn lệnh sau đóng vị thế.
4. **Single Source of Truth & Zero Secret Leak**:
   - Dùng chung `extract_usdt_balance_snapshot()` ở mọi nơi đọc `get_balance("USDT")`.
   - Dùng chung `is_exchange_mode` ở `manager.py` và `engine.py`.
   - Không đọc, in, log, trả API, hay commit `.env` hoặc bất kỳ API key/secret/passphrase/signature nào.
5. **Không đổi schema DB / không sửa code ngoài phạm vi**:
   - Không thêm migration DB trong `execution/store.py`, không sửa `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, `.env`.

---

## Yêu cầu chi tiết (Đánh mã R1, R2, R3, R4 để Auditor trích dẫn)

### `[R1]` Vá `OKXPublicClient` (`execution/okx_specs.py` & `execution/manager.py`)
- Thêm `simulated: bool = False`, property `is_simulated`, và property `request_headers` (`{"x-simulated-trading": "1"}` khi `simulated=True`, `{}` khi `False`).
- `_get_json()` truyền `headers=self.request_headers or None` vào `self._session.get(...)` (giữ nguyên signature `self._fetcher(url, params)`).
- `parse_instrument()` đọc `ctMult` (mặc định `1` khi thiếu/rỗng; reject nếu `<= 0` hoặc lỗi định dạng) và lưu `ct_val = raw_ct_val * ct_mult`.
- `ExecutionManager.__init__()` tự tạo `OKXPublicClient(simulated=(self.config.mode == ExecutionMode.TESTNET), clock=self._clock)`.

### `[R2]` Khóa LIVE 2 lớp, cô lập `OKX_LIVE_*`, `simulated=False`, & `extract_usdt_balance_snapshot`
- `execution/models.py`: thêm `live_armed: bool = False` (`EXECUTION_LIVE_ARMED`), `min_equity_usdt: Decimal = Decimal("0")` (`EXECUTION_MIN_EQUITY_USDT`, âm/lỗi → `0`), `entry_margin_buffer_mult: Decimal = Decimal("1.05")` (`>= 1.0`), và cho phép env override `EXECUTION_MAX_ACTIVE_POSITIONS` (fallback `X5DCA_MAX_ACTIVE_POSITIONS`, `>= 1`).
- `execution/okx_private.py`:
  - `OKXCredentials.from_env(mode, env=None, live_armed=False)`: `TESTNET` → `OKX_DEMO_*`; `LIVE` (chỉ khi `live_armed=True`) → `OKX_LIVE_*`.
  - `OKXPrivateClient(..., simulated=True, allow_live=False)`: raise `RuntimeError` nếu `not simulated and not allow_live`; chỉ gắn header `x-simulated-trading: 1` khi `self._simulated` là `True`.
  - Thêm `extract_usdt_balance_snapshot(resp: OKXApiResponse) -> Optional[tuple[Decimal, Decimal]]` (re-export tại `execution/__init__.py`).

### `[R3]` Luồng LIVE + 3 lớp bảo vệ tiền thật (`execution/manager.py`, `execution/position_manager.py`, `engine.py`, `.env.example`)
- `execution/manager.py`:
  - Properties `is_live` (`mode == LIVE and live_armed`), `is_exchange_mode` (`is_testnet or is_live`).
  - Guard chống gắn nhầm `private_client._simulated` sai mode trong `__init__`.
  - Log prefix động `[Execution.{self.config.mode.value}]` thay cho `[Execution.TESTNET]`.
  - Guard 1 (`_startup_sync_locked`): `LIVE` yêu cầu `min_equity_usdt > 0` và `acctLv in ("2", "3", "4")`. `TESTNET` giữ tương thích ngược khi thiếu `acctLv`, chặn nếu `acctLv` hiện diện nhưng ngoài `("2", "3", "4")`.
  - Guard 2 (`_reconcile_exchange_locked`): sau Step 1–3, cập nhật balance telemetry & `_equity_floor_breached` qua `extract_usdt_balance_snapshot()`; nếu lỗi đọc balance ở `LIVE` thì đặt `all_verified = False`.
  - Guard 3 (`_evaluate_signal_intent` & `_submit_exchange_entry_locked`): chặn `REJECTED_LIVE_CONFIG_INVALID` nếu `LIVE` thiếu `min_equity_usdt > 0`; trước `set_leverage`/submit, gọi `get_balance("USDT")` → `REJECTED_BALANCE_UNAVAILABLE`, `REJECTED_EQUITY_FLOOR`, `REJECTED_INSUFFICIENT_BALANCE`.
  - `get_status_summary()`: bổ sung `live_armed`, `acct_lv`, `min_equity_usdt`, `last_equity_usdt`, `last_avail_usdt`, `equity_floor_breached`.
- `execution/position_manager.py`:
  - `_evaluate_dca_queue` dùng `extract_usdt_balance_snapshot(bal_resp)`; chặn `DCA_REJECTED_EQUITY_FLOOR` khi `min_equity_usdt > 0 and equity_usdt < min_equity_usdt`; giữ nguyên `DCA_REJECTED_INSUFFICIENT_FUNDS`.
- `engine.py` & `.env.example`:
  - `CONFIG` bổ sung `EXECUTION_LIVE_ARMED`, `EXECUTION_MIN_EQUITY_USDT`, `EXECUTION_MAX_ACTIVE_POSITIONS`, `EXECUTION_MAX_DCA_PER_POSITION`.
  - Chuyển toàn bộ gate `is_testnet` / `mode == TESTNET` trong `engine.py` sang `is_exchange_mode`, đổi `_reconcile_execution_if_testnet` → `_reconcile_execution_if_exchange`.
  - `renderExecutionSummary()` hiển thị đúng `LIVE (Armed · Reconciled)` / `LIVE (Armed · Chưa Reconcile)` / `LIVE (Chặn đặt lệnh (Fail-Closed))` và nối `· EQUITY FLOOR TRIPPED` khi breached.
  - `.env.example` bổ sung block mẫu cấu hình Phase 4 LIVE & TESTNET (commented).

### `[R4]` Bộ kiểm thử offline `test_execution_phase4_live.py`
- Kiểm thử toàn diện `[R1]`–`[R3]`: header & `ctMult` của `OKXPublicClient`, khóa 2 lớp & cô lập key & bỏ `x-simulated-trading` ở LIVE, startup guards (`min_equity_usdt`, `acctLv`), pre-entry guards (`equity_floor`, `insufficient_balance`, `balance_unavailable`, `max_active_positions=3`), DCA equity floor (không chặn TP/BE_SL/emergency/cancel/cleanup), `get_status_summary()`, `renderExecutionSummary()` via Node.js, và tích hợp `Orchestrator`.

---

## Non-Goals (Không được làm)
- Không gọi API đặt lệnh lên OKX thật trong quá trình code/test.
- Không đọc, in, sửa, hay commit `.env`.
- Không sửa `AGENTS.md`, `GEMINI.md`, `scripts/`, `x5dca_simulation.py`, `PROJECT_ARCHITECTURE.md`.
- Không thay đổi chiến lược chỉ báo `decide()` hay schema DB.
- Không chạy `git push` hoặc lệnh phá hủy.

---

## Definition of Done
1. Đáp ứng 100% `[R1]`, `[R2]`, `[R3]`, `[R4]` và tất cả Bất biến.
2. `python -m pytest -q` pass 100% (toàn bộ `319` test cũ + tất cả test mới trong `test_execution_phase4_live.py`, `0` failed, `0` skipped).
3. `git diff --check` trả mã `0`.
4. `handoff/REPORT.md` báo cáo trung thực và `handoff/AUDIT.md` đạt `VERDICT: APPROVED`.
