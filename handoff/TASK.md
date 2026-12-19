# TASK — Tổng hợp Review Phase 4 + 4.1 + 4.2 (`33b52d2..HEAD`): `EXECUTION_MODE=LIVE`, Dynamic Compounding Equity & `stream_active` Decoupling

## Mục tiêu & Phạm vi (Toàn bộ diff `33b52d2..HEAD`)
Kiểm toán toàn diện gói phát hành lên tài khoản OKX thực (`100 USDT`, 6 cặp SWAP: `BTC,ETH,XAU,XAG,WTI,BRENT`) gồm 3 phần:
- **Phase 4 (`4d53b61`)**: Mở khóa an toàn `EXECUTION_MODE=LIVE` (khóa 2 lớp `EXECUTION_LIVE_ARMED=true`, cô lập `OKX_LIVE_*` vs `OKX_DEMO_*`, vá `OKXPublicClient` header `x-simulated-trading` & `ctVal * ctMult`, 3 lớp bảo vệ tiền thật `acctLv >= 2`, `min_equity_usdt`, pre-entry & DCA equity floor).
- **Phase 4.1 (`f34bb94`)**: Lãi kép động (`15% × tổng tài sản`) đồng bộ trên `LIVE`, `TESTNET` (live OKX equity qua duy nhất 1 lần gọi `get_balance("USDT")`), và `Paper` (`SignalOutcomeTracker` zero-lookahead).
- **Phase 4.2 (`0d43ee7`)**: Tách ràng buộc `stream_active` giữa Paper và Execution Gateway (`has_active_asset_slot()`), cộng cô lập test `test_execution_phase1.py` khỏi biến `.env` local.

---

## Yêu cầu chi tiết (Đánh mã R1..R5 để Auditor trích dẫn)

### `[R1]` Cấu hình & Vá `OKXPublicClient` (`execution/okx_specs.py`, `execution/models.py`, `.env.example`, `engine.py`)
- `OKXPublicClient`: gửi header `x-simulated-trading: 1` đúng khi `simulated=True` (`TESTNET`), bỏ khi `False` (`LIVE`/`SHADOW`), nhân `ctVal * ctMult` (mặc định `1` khi thiếu/rỗng, reject nếu `<= 0` hoặc lỗi định dạng). `ExecutionManager` tự truyền `simulated=(mode == TESTNET)`.
- `ExecutionConfig`: thêm `live_armed` (`EXECUTION_LIVE_ARMED`, default `False`), `dynamic_equity` (`EXECUTION_DYNAMIC_EQUITY`, default `True`), `min_equity_usdt` (`EXECUTION_MIN_EQUITY_USDT`, âm/lỗi → `0`), `entry_margin_buffer_mult` (default `1.05`, clamp `>= 1.0`), và env override `EXECUTION_MAX_ACTIVE_POSITIONS` (fallback `X5DCA_MAX_ACTIVE_POSITIONS`, `>= 1`).
- `engine.py` `CONFIG`: bổ sung `EXECUTION_LIVE_ARMED`, `EXECUTION_DYNAMIC_EQUITY`, `EXECUTION_MIN_EQUITY_USDT`, `EXECUTION_MAX_ACTIVE_POSITIONS`, `EXECUTION_MAX_DCA_PER_POSITION`, `X5DCA_COMPOUNDING_ENABLED` (default `True`).
- `.env.example`: bổ sung mẫu biến cấu hình Phase 4 + 4.1 (commented, không chứa secret).

### `[R2]` Khóa LIVE 2 lớp, cô lập `OKX_LIVE_*`, `simulated=False`, & SSOT Balance Helper (`execution/okx_private.py`, `execution/__init__.py`)
- `OKXCredentials.from_env(mode, env=None, live_armed=False)`: `TESTNET` chỉ đọc `OKX_DEMO_*`; `LIVE` chỉ đọc `OKX_LIVE_*` khi `live_armed=True` (không đọc chéo `OKX_DEMO_*`/`OKX_API_*`).
- `OKXPrivateClient(..., simulated=True, allow_live=False)`: vẫn raise `RuntimeError` nếu `not simulated and not allow_live`; chỉ gắn `x-simulated-trading: 1` khi `self._simulated=True`.
- SSOT `extract_usdt_balance_snapshot(resp)` trả `(avail_usdt, equity_usdt)` (ưu tiên `details[USDT].eq`, fallback `totalEq`), re-export tại `execution/__init__.py`.

### `[R3]` Luồng LIVE, 3 lớp bảo vệ tiền thật & Dynamic Equity Sizing (`execution/manager.py`, `execution/position_manager.py`, `engine.py`)
- `is_live` (`mode == LIVE and live_armed`), `is_exchange_mode` (`is_testnet or is_live`); giữ nguyên fail-closed `REJECTED_MODE_NOT_ENABLED` khi `LIVE` chưa armed; chống gắn nhầm `private_client` sai mode trong `__init__`.
- **Guard 1 (Startup)**: `LIVE` bắt buộc `min_equity_usdt > 0`, `posMode in ("net_mode", "long_short_mode")`, `acctLv in ("2", "3", "4")`. `TESTNET` giữ tương thích ngược khi thiếu `acctLv`, chặn nếu `acctLv` hiện diện nhưng ngoài `("2", "3", "4")`.
- **Guard 2 (Reconcile Telemetry)**: cập nhật balance & `_equity_floor_breached` sau Step 1–3 để không cản trở cancel/TP/BE_SL/cleanup.
- **Guard 3 (Single `get_balance` Pre-Entry Dynamic Sizing + DCA Floor)**:
  - Trong `_evaluate_signal_intent()`: chỉ **1 lần gọi `get_balance("USDT")`** trước `build_order_plan()` (đã xóa block trùng ở `_submit_exchange_entry_locked()`), kiểm tra `REJECTED_BALANCE_UNAVAILABLE` → `REJECTED_EQUITY_FLOOR` → `stale_sec` → `equity_usdt <= 0` → `build_order_plan(equity_usdt=sizing_equity)` → `avail_usdt >= required_margin * entry_margin_buffer_mult`.
  - `SHADOW` giữ `config_fixed` (`EXECUTION_EQUITY_USDT`). Telemetry `equity_source`, `avail_usdt`, `live_equity_usdt`, `dynamic_equity` trên `decision_details` / `get_status_summary()`.
  - `position_manager.py` (`_evaluate_dca_queue`): dùng `extract_usdt_balance_snapshot()`, chặn `DCA_REJECTED_EQUITY_FLOOR` khi chạm sàn mà không bao giờ chặn `TP`, `BE_SL`, `BE_SL_EMERGENCY`, cancel, cleanup.
- `engine.py`: chuyển 7 gate sang `is_exchange_mode`, đổi `_reconcile_execution_if_exchange()`, cập nhật `renderExecutionSummary()` hiển thị đúng `LIVE (Armed · Reconciled)` / `Fail-Closed` / `EQUITY FLOOR TRIPPED`.

### `[R4]` Lãi kép Paper Simulator (`SignalOutcomeTracker` trong `engine.py`)
- 2 helper SSOT: `_compute_current_paper_equity(mark_prices_override=None)` và `_compute_entry_margin(mark_prices_override=None)`.
- Áp dụng đồng bộ tại `_check_portfolio_eligibility()` và `process_closed_candle()`, giữ **zero-lookahead** bằng `pre_bar_marks` snapshot trước khi cập nhật `candle.close` và dùng `actual_entry` của asset đang khớp.
- Không sửa `x5dca_simulation.py`.

### `[R5]` Tách khóa `stream_active` giữa Paper và Execution Gateway (`execution/store.py`, `execution/manager.py`, `engine.py`, `test_execution_phase4_live.py`, `test_execution_phase1.py`)
- `ExecutionStore.has_active_asset_slot(asset, active_statuses=...)` và `ExecutionManager.has_active_asset_slot(asset)` kiểm tra read-only xem `asset` có đang giữ slot hoạt động trong `execution_intents` hay không.
- Trong `engine.py` (`_create_track_and_dispatch_advice()`): khi Paper từ chối với `reject_reason == "stream_active"`, nếu `execution_manager.is_enabled` và `not execution_manager.has_active_asset_slot(asset)`, vẫn chuyển tiếp sang `_schedule_execution_intent(...)` để không bị kẹt oan theo Paper sau restart; ngược lại khi OKX đã giữ slot thì không forward / không spam API.
- Test hồi quy `test_phase42_stream_active_forwards_when_exchange_slot_empty_without_spamming_when_held` và cô lập `_make_shadow_config()` / `test_major7` trong `test_execution_phase1.py` khỏi `.env` local.

---

## Bất biến Kiến trúc (Invariants)
1. `OFF` không mở DB / không tạo HTTP client; `LIVE` chưa armed giữ fail-closed; `SHADOW` dùng `config_fixed`.
2. Cô lập tuyệt đối `OKX_LIVE_*` vs `OKX_DEMO_*`, bỏ `x-simulated-trading` trên `LIVE`, giữ trên `TESTNET`.
3. Chạm `min_equity_usdt` chỉ chặn entry mới & DCA mới, tuyệt đối không chặn `TP`, `BE_SL`, `BE_SL_EMERGENCY`, cancel, cleanup.
4. `1` HTTP `get_balance("USDT")` duy nhất cho mỗi entry.
5. Zero-lookahead trên Paper và không sửa `x5dca_simulation.py` / schema DB.
6. Không đọc, in, log, hay commit `.env` hoặc secret.

---

## Non-Goals
- Không gọi API đặt lệnh lên OKX thật.
- Không sửa `x5dca_simulation.py`, `execution/store.py` schema/migrations, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, `.env`.
- Không chạy `git push`.

---

## Definition of Done
1. Đáp ứng 100% `[R1]`–`[R5]` và mọi Invariants.
2. `python -m pytest -q` pass 100% (`329` tests, `0` failed, `0` skipped).
3. `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` trả mã `0`.
4. `handoff/AUDIT.md` do **Codex CLI** review độc lập đạt `VERDICT: APPROVED`.
