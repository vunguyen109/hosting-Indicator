# TASK — Hotfix Execution Gateway: Plain Decimal, Reject Logging, Execution Summary & Basis/Pullback Separation

## Mục tiêu & Phạm vi (1 Gói Độc lập)
Khắc phục triệt để 3 lỗi thực tế phát hiện trong dữ liệu production (`/data/signal_tracker.db` từ 06/12–13/12) để đảm bảo Execution Gateway (`EXECUTION_MODE=TESTNET`) gửi lệnh hợp lệ lên OKX V5 Demo ngay sau khi API Key có quyền Trade, đồng thời hiển thị rõ trạng thái trong log & Web UI:
1. **`[R1]` Diệt triệt để Scientific Notation (`2E+1`, `1.7E+2`, `4.66E+4`, `6E+1`)** bằng chuẩn hóa `format_decimal_plain()` ở cả tầng sizing/order-plan/position-manager lẫn tầng HTTP payload của `OKXPrivateClient`.
2. **`[R2]` Bật Log cảnh báo/lỗi & thành công trong `ExecutionManager` + xuất `execution_summary` trên `/api/snapshot`** để mọi quyết định reject/error/unknown/submit đều thấy rõ trên console/`app.log` và Web Dashboard mà không cần mở SQLite.
3. **`[R3]` Tách Basis Check (lệch giá giữa 2 sàn) khỏi khoảng cách Pullback trên `wait_pullback`** bằng trường `reference_price` (`candle.close` nguồn) + trần an toàn pullback `max_pullback_pct` (mặc định `15%`), giữ nguyên 100% tương thích ngược khi `reference_price is None`.
4. **`[R4]` Bổ sung bộ regression tests đầy đủ cho `[R1]–[R3]`**, bảo toàn 100% `312` tests hiện có và `git diff --check` đạt 0 lỗi.

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Zero-Impact `OFF`, Backward-Compatible `SHADOW`, Fail-Closed `LIVE`**:
   - Khi `EXECUTION_MODE=OFF`, `ExecutionManager` không mở SQLite, không khởi tạo HTTP client, và `get_status_summary()` trả `{"mode": "OFF", "enabled": False}` mà **không mở hoặc đọc file DB**.
   - `SHADOW` và `LIVE` (fail-closed) giữ nguyên hành vi hiện hành.
2. **Không sửa toán học & schema ngoài phạm vi**:
   - Không chỉnh sửa `x5dca_simulation.py`, không thay đổi schema bảng `signal_tracks` / `tracker_meta`, không thay đổi format thông báo Discord/Telegram.
   - Không mở rộng thêm bảng hay thay đổi `schema_version` trong `execution/store.py` trừ khi thực sự cần thiết (các yêu cầu `[R1]–[R3]` đều có thể thực hiện không cần migration DB mới).
3. **Bảo mật Secret tuyệt đối**:
   - Không bao giờ đọc, in, log, trả API hoặc commit `.env`, API key, secret, passphrase, hoặc chữ ký OKX. Mọi thông điệp lỗi sàn/transport phải đi qua `_safe_error_msg()` / `redact_okx_secrets()`.
4. **Single Source of Truth**:
   - Tách 1 hàm dùng chung `format_decimal_plain()` tại `execution/sizing.py` (re-export tại `execution/__init__.py`) để toàn bộ `execution/models.py`, `execution/sizing.py`, `execution/manager.py`, `execution/position_manager.py`, và `execution/okx_private.py` dùng thống nhất — tuyệt đối không copy-paste logic format Decimal ở nhiều nơi.
   - Chuẩn hóa đồng bộ đường truyền `reference_price` ở mọi điểm tạo/flush `SignalIntentRequest` trong `engine.py`.
5. **Zero Scientific Notation ra OKX**:
   - Không có bất kỳ chuỗi số học dạng scientific notation (`"E"`/`"e"`) nào trong `OrderPlan.to_json_dict()`, trong `details_json`/`execution_orders`, hoặc trong payload JSON gửi tới OKX (`place_order`, `place_algo_order`, `set_leverage`).

---

## Yêu cầu chi tiết (Đánh mã R1, R2, R3, R4 để Auditor trích dẫn)

### `[R1]` Chuẩn hóa Decimal phẳng (`format_decimal_plain`) — loại bỏ Scientific Notation
- Trong `execution/sizing.py` (và export trong `execution/__init__.py`):
  - Viết helper `format_decimal_plain(val: Any) -> str`:
    - Chuyển `val` (`Decimal` / số / chuỗi số hợp lệ) sang chuỗi thập phân phẳng bằng `format(dec, "f")` (KHÔNG dùng `str(dec.normalize())` vì Python trả `"2E+1"` với bội số của 10!).
    - Nếu có dấu `"."`, cắt bỏ số `"0"` thừa ở cuối phần thập phân và dấu `"."` nếu trống phần thập phân (`"20.00" -> "20"`, `"170.0" -> "170"`, `"46600.0" -> "46600"`, `"0.1500" -> "0.15"`).
    - Chuẩn hóa `"-0"` thành `"0"`.
- Áp dụng `format_decimal_plain()` đồng bộ tại:
  1. `execution/sizing.py`: khi lưu `entry_notional_usdt`, `dca_notional_usdt` hoặc format chuỗi chi tiết trả về trong `build_order_plan()` (lưu ý thuộc tính `Decimal` trong `OrderPlan` vẫn giữ kiểu `Decimal`, chỉ chuẩn hóa khi convert sang chuỗi nếu `Decimal` giữ `2E+1` -> dùng `Decimal(format_decimal_plain(...))` hoặc luôn format bằng `format_decimal_plain()` trong `OrderPlan.to_json_dict()` và các nơi chuyển sang `str`). Khuyến nghị: `floor_to_step()` và `round_to_tick()` giữ trả về `Decimal` sạch không scientific hoặc ở mọi nơi chuyển `Decimal -> str` đều gọi `format_decimal_plain()`! Đặc biệt `OrderPlan.to_json_dict()` trong `execution/models.py` PHẢI dùng `format_decimal_plain()` cho toàn bộ các trường giá, số hợp đồng, notional, và `leverage`.
  2. `execution/manager.py` & `execution/position_manager.py`: mọi chỗ chuyển `sz`, `px`, `filled_sz`, `be_sl_price`, `last_known_avg_px`, `initial_entry_notional`, `lev_str`, `sl_px`, `tp_px`, `tp_sz`, `dca_qty` sang `str` dùng `format_decimal_plain()`.
  3. `execution/okx_private.py` (Defense in Depth): ngay trước khi dựng JSON payload trong `set_leverage()` (`lever`), `place_order()` (`sz`, `px`), và `place_algo_order()` (`sz`, `slTriggerPx`, `slOrdPx`), chuẩn hóa qua `format_decimal_plain()` — riêng `slOrdPx` nếu là sentinel `"-1"` (lệnh Market Algo của OKX) thì giữ nguyên `"-1"`.

### `[R2]` Logging minh bạch trong `ExecutionManager` & `execution_summary` trên `/api/snapshot`
- Trong `execution/manager.py` (dùng logger `IndicatorEngine.Execution.Manager`):
  1. Trong `_evaluate_signal_intent()`: hàm `_reject(...)` PHẢI ghi `logger.warning(...)` kèm `signal_key`, `reason_code`, và các thông tin tóm tắt an toàn (ví dụ `asset`, `tf`, `basis_pct`, `age_sec`, `signal_price`, `okx_mid`) khi từ chối intent (`REJECTED_PREFLIGHT` / `SHADOW_REJECTED`).
  2. Trong `_submit_testnet_entry_locked()`:
     - Khi `set_leverage` lỗi (`REJECTED_SET_LEVERAGE_FAILED`): ghi `logger.error(...)` kèm `signal_key`, `inst_id`, `okx_code`, `okx_msg` (đã qua `_safe_error_msg()`).
     - Khi `place_order` bị sàn từ chối (`REJECTED_EXCHANGE`): ghi `logger.error(...)` kèm `signal_key`, `inst_id`, `side`, `ord_type`, `sz`, `px`, `okx_code`, `okx_msg` (đã qua `_safe_error_msg()`).
     - Khi rơi vào trạng thái không rõ (`ORDER_UNKNOWN` / `EXCHANGE_ORDER_UNKNOWN` / `EXCHANGE_MARKET_QUERY_UNKNOWN`): ghi `logger.warning(...)` kèm `signal_key`, `cl_ord_id`, `err_code`, `msg` (đã redact).
     - Khi đặt lệnh thành công (`OPEN_ORDER` / `FILLED` / `PARTIALLY_FILLED`): ghi `logger.info(...)` kèm `signal_key`, `ord_type`, `ord_id`, `sz`, `px`, `state`.
  3. Trong `_startup_sync_locked()`: khi `sync_ok` là `True` (hoàn tất reconcile khởi động), ghi `logger.info(f"[Execution.TESTNET] Startup reconciliation succeeded (posMode={pos_mode}).")`.
- Thêm `ExecutionManager.get_status_summary() -> dict[str, Any]` trong `execution/manager.py`:
  - Khi `not self.is_enabled` (`OFF`) hoặc `self.store is None`: trả thẳng `{"mode": self.config.mode.value, "enabled": False}` mà **KHÔNG** mở SQLite.
  - Khi `SHADOW` hoặc `TESTNET`: trả dict gồm `mode`, `enabled` (`True`), `kill_switch`, `startup_reconciled`, `pos_mode`, `halted_assets` (`sorted(self._reconcile_halted_assets)`), `active_slot_count`, `status_counts` (đếm số intent theo `status` từ `execution_intents`), và `last_error` (chứa `{signal_key, status, reason_code, updated_at_ts, okx_code, okx_msg}` từ intent gần nhất bị `REJECTED_EXCHANGE` / `REJECTED_PREFLIGHT` / `ORDER_UNKNOWN`, đã bảo đảm an toàn không chứa secret).
- Trong `engine.py` (`DashboardServer.handle_snapshot()`):
  - Bổ sung key `"execution_summary": self.orchestrator.execution_manager.get_status_summary() if getattr(self.orchestrator, "execution_manager", None) is not None else {"mode": "OFF", "enabled": False}` vào payload JSON trả về (chỉ thêm key mới, không sửa các key hiện hữu).

### `[R3]` Tách Basis Check (lệch sàn) khỏi khoảng cách Pullback trên `wait_pullback`
- Trong `execution/models.py`:
  - Thêm field tùy chọn `reference_price: Optional[Decimal] = None` vào `SignalIntentRequest` (giá đóng nến nguồn tại `signal_candle_ts`).
  - Thêm cấu hình `max_pullback_pct: Decimal = Decimal("0.15")` vào `ExecutionConfig` (đọc từ `cfg["execution_max_pullback_pct"]` hoặc env `EXECUTION_MAX_PULLBACK_PCT`, mặc định `Decimal("0.15")`).
- Trong `engine.py`:
  - Cập nhật `_schedule_execution_intent(..., candle_close: Optional[float] = None)`, `_create_track_and_dispatch_advice(..., candle_close: Optional[float] = None)`, và mọi luồng gọi từ `_execute_pass3b_entry` / `_flush_pending_advice_inserts_for_asset` / `_flush_one_deferred_capital_ts`:
    - Khi có `candle_close` trực tiếp (`next_c.close`), truyền vào `reference_price=Decimal(str(candle_close))`.
    - Khi flush từ `_pending_advice_inserts` (không giữ `Candle` trực tiếp), tìm trong `self._bufs.get(asset, {}).get(tf)` nến có `int(bc.ts) == int(candle_ts)` để lấy `bc.close` (nếu không tìm thấy thì `reference_price=None` an toàn).
- Trong `execution/manager.py` (`_evaluate_signal_intent()`):
  - Xác định `basis_ref_dec`:
    - Nếu `request.reference_price` được truyền (`not None`): validate hữu hạn `> 0` (nếu không hợp lệ trả `REJECTED_INVALID_SPEC`), dùng `basis_ref_dec = ref_dec` để tính `basis_pct = abs(basis_ref_dec - okx_mid) / okx_mid` và so với `self.config.max_basis_pct` (`REJECTED_BASIS_EXCEEDED`).
    - Nếu `request.reference_price is None`: giữ nguyên hành vi cũ (`basis_ref_dec = planned_dec`), bảo toàn 100% tương thích ngược với tất cả test hiện có.
  - Nếu `entry_norm == "wait_pullback"` và `request.reference_price is not None`:
    - Kiểm tra thêm khoảng cách điểm chờ `planned_dec` so với `okx_mid`: `pullback_pct = abs(planned_dec - okx_mid) / okx_mid`.
    - Nếu `pullback_pct > self.config.max_pullback_pct` (mặc định `0.15` = 15%): từ chối với reason_code `REJECTED_PULLBACK_OUT_OF_RANGE` kèm chi tiết `signal_price`, `basis_ref_price`, `okx_mid`, `pullback_pct`, `max_pullback_pct`.
    - Như vậy các lệnh `wait_pullback` có giá đóng nến khớp sàn (`basis_pct <= 1.5%`) và điểm chờ EMA20 hợp lý (ví dụ cách `2.84% <= 15%`) sẽ **được phép đặt Limit** thay vì bị `REJECTED_BASIS_EXCEEDED` chặn oan.
  - Ghi `basis_ref_price` (qua `format_decimal_plain`) cùng `signal_price` vào `decision_details`.

### `[R4]` Regression Tests & Chất lượng Code
- Bổ sung file test mới `test_execution_hotfix.py` (hoặc thêm test vào suite `test_execution_phase3.py`) kiểm chứng toàn diện:
  1. `format_decimal_plain()` và toàn bộ đường đi `build_order_plan` -> `OrderPlan.to_json_dict()` -> `OKXPrivateClient` (`place_order`, `place_algo_order`, `set_leverage`) với các giá trị tròn chục kiểu `XAU` (`20`), `XAG` (`170`, `60`, `50`), `WTI` (`90`), `BTC` (`46600`) — khẳng định **zero `"E"`/`"e"`** trong JSON payload gửi OKX và giữ nguyên sentinel `"-1"` cho `slOrdPx`.
  2. `ExecutionManager` ghi log `WARNING` khi reject preflight, log `ERROR` (đã redact secret) khi `OKX_50123` / `set_leverage` fail, log `INFO` khi đặt lệnh thành công & startup reconcile OK; `get_status_summary()` hoạt động chính xác cho `OFF` (zero DB), `SHADOW`, và `TESTNET`; `DashboardServer.handle_snapshot()` trả về `execution_summary`.
  3. `wait_pullback` có `reference_price` khớp `okx_mid` (`basis_pct = 0.2% <= 1.5%`) nhưng `planned_entry` (EMA20) cách `okx_mid` `3%` (`> 1.5%`, `<= 15%`) được phép đặt lệnh `limit`; ngược lại nếu `reference_price` lệch `> 1.5%` vẫn bị `REJECTED_BASIS_EXCEEDED`, nếu `planned_entry` lệch `> 15%` bị `REJECTED_PULLBACK_OUT_OF_RANGE`, và nếu `reference_price is None` vẫn giữ nguyên so `planned_entry` với `max_basis_pct`; kiểm chứng end-to-end luồng `engine.py` truyền `candle.close` vào `reference_price`.

---

## Non-Goals (Không được làm)
- Không triển khai chế độ `LIVE` (Phase 4) hoặc bỏ cơ chế fail-closed cho `LIVE`.
- Không chỉnh sửa `AGENTS.md`, `GEMINI.md`, `scripts/`, `.env`, `PROJECT_ARCHITECTURE.md`, `x5dca_simulation.py`.
- Không thay đổi chiến lược chỉ báo `decide()`, ngưỡng `stale_sec`, hay `X5DCA_MAX_ACTIVE_POSITIONS`.
- Không chạy `git push` hoặc lệnh phá hủy.

---

## Definition of Done
1. Đáp ứng 100% các mục `[R1]`, `[R2]`, `[R3]`, `[R4]` và mọi Bất biến ở trên.
2. `python -m pytest -q` chạy đạt **100% pass** (toàn bộ `312` test cũ + tất cả test mới, `0` failed, `0` skipped).
3. `git diff --check` trả mã `0`.
4. `handoff/REPORT.md` ghi rõ các file/hàm đã sửa, kết quả chạy test thực tế, và `handoff/AUDIT.md` kết luận `VERDICT: APPROVED`.
