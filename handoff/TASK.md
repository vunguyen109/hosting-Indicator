# TASK — Phase 2: Execution Gateway TESTNET (OKX V5 Demo Entry & Expiry Lifecycle)

## Mục tiêu & Phạm vi (1 Gói Độc lập)
- Nâng cấp tầng `execution/` từ Phase 1 (`OFF -> SHADOW`) sang **Phase 2 (`TESTNET`)**: ký xác thực OKX V5 Demo (`x-simulated-trading: 1`), tự động nhận diện `posMode`, thiết lập `ISOLATED` + đòn bẩy `5x`, đặt lệnh Entry thực tế (`market` cho `now`, `limit` cho `wait_pullback`) với Commit-Before-Submit và `clOrdId` xác định, hủy phần lệnh Limit chưa khớp khi hết 5 nến đóng hoặc `INVALIDATED`, xử lý timeout `ORDER_UNKNOWN`, race hủy-đụng-khớp và đồng bộ trạng thái khi khởi động / định kỳ.
- Bảo toàn 100% hành vi hiện tại của `OFF` (mặc định), `SHADOW`, toàn bộ bộ kiểm thử nền tảng (`258` tests) và Phase 1 (`26` tests + thu hẹp `TESTNET` khỏi `test_r1_testnet_and_live_fail_closed_in_phase1`).

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Zero-Impact `OFF` & Backward-Compatible `SHADOW`**: `EXECUTION_MODE=OFF` giữ nguyên hành vi zero-DB/zero-HTTP; `SHADOW` giữ nguyên 100% luồng và kế toán shadow của Phase 1; toàn bộ `258` test nền tảng và các test `SHADOW`/`OFF` Phase 1 phải pass 100%.
2. **Fail-Closed `LIVE` & `INVALID`**: `EXECUTION_MODE=LIVE` và mọi giá trị mode không hợp lệ trong Phase 2 bắt buộc tiếp tục fail-closed (`SHADOW_REJECTED` với `reason_code="REJECTED_MODE_NOT_ENABLED"`), tuyệt đối không khởi tạo/gọi private client ở chế độ Live.
3. **Cách ly tuyệt đối Demo Credentials & Header Simulated**: Chế độ `TESTNET` **CHỈ** đọc `OKX_DEMO_API_KEY`, `OKX_DEMO_API_SECRET`, `OKX_DEMO_API_PASSPHRASE` (tuyệt đối không đọc `OKX_API_*` hay `OKX_LIVE_*`), **BẮT BUỘC** ép header `x-simulated-trading: 1` trên mọi private HTTP request (từ chối chạy nếu `simulated=False`), và **TUYỆT ĐỐI KHÔNG** in, log, `__repr__`, hay serialize bất kỳ secret/passphrase/signature nào vào log hoặc SQLite.
4. **Commit-Before-Submit & Deterministic `clOrdId`**: Mọi lệnh đặt ra sàn phải dùng `clOrdId` xác định theo `signal_key` (`<= 32` ký tự chữ-số thường `a-z0-9`) và phải ghi nguyên tử `SUBMITTING` + dòng `execution_orders` trong SQLite (`BEGIN IMMEDIATE`) **trước khi** gửi HTTP `POST /api/v5/trade/order`, đảm bảo crash/timeout/restart không bao giờ mở trùng lệnh.
5. **Fail-Safe Slot Preservation**: Các trạng thái `SUBMITTING`, `ORDER_UNKNOWN`, `CANCEL_PENDING`, `OPEN_ORDER`, `PARTIALLY_FILLED`, `FILLED` (cùng `SHADOW_PENDING`, `SHADOW_APPROVED`) đều giữ slot; trong `TESTNET`, slot **KHÔNG BAO GIỜ** được giải phóng bởi `on_shadow_track_closed` hay lỗi mạng tạm thời — chỉ giải phóng khi có trạng thái kết thúc đã xác nhận từ sàn (`REJECTED_EXCHANGE`, `CANCELLED_EXPIRED`/`CANCELLED_INVALIDATED` với `accFillSz == 0`, hoặc `CLOSED_EXCHANGE`).
6. **An toàn Race Hủy-đụng-khớp & Partial Fill**: Khi hủy lệnh `OPEN_ORDER` / `PARTIALLY_FILLED`, **BẮT BUỘC** tra cứu lại `GET /api/v5/trade/order` sau `cancel-order`; nếu `state == "filled"` hoặc (`state == "canceled"` và `accFillSz > 0`) thì **CHUYỂN SANG `FILLED` và GIỮ NGUYÊN SLOT** (không giải phóng slot).

---

## Yêu cầu chi tiết (Đánh mã R1, R2, ... để Auditor trích dẫn)
- **`[R1]` Cấu hình & Cách ly Credentials (`execution/models.py` + `execution/okx_private.py`)**:
  - `ExecutionConfig`: thêm `reconcile_sec: int = 30` (đọc `EXECUTION_RECONCILE_SEC`, tối thiểu `1`) và `okx_base_url: str = "https://www.okx.com"` (đọc `EXECUTION_OKX_BASE_URL`, chuẩn hóa bỏ `/` cuối); **không** lưu API secret/passphrase trong `ExecutionConfig`.
  - `OKXCredentials.from_env(mode, env)`: chỉ nạp khi `mode == ExecutionMode.TESTNET`, chỉ đọc `OKX_DEMO_API_KEY`, `OKX_DEMO_API_SECRET`, `OKX_DEMO_API_PASSPHRASE` (nếu thiếu một trong ba hoặc rỗng trả `None`). Override `__repr__` / `__str__` để che hoàn toàn secret.
  - `LIVE` và `INVALID` tiếp tục fail-closed (`SHADOW_REJECTED` / `REJECTED_MODE_NOT_ENABLED`). Nếu `TESTNET` thiếu credentials -> từ chối intent mới với `REJECTED_PREFLIGHT` (`reason_code="REJECTED_MISSING_CREDENTIALS"`).

- **`[R2]` OKX V5 Demo Private REST Client (`execution/okx_private.py`)**:
  - Hàm `format_okx_timestamp(ts_sec)` xuất chuẩn UTC ISO-8601 millisecond (`YYYY-MM-DDTHH:MM:SS.mmmZ`) và `sign_okx_request(timestamp, method, request_path, body, api_secret)` tính `Base64(HMAC-SHA256(secret, timestamp + METHOD + requestPath + body))` (`requestPath` bao gồm query string đã encode khi có `params`, `POST` dùng compact JSON `separators=(",", ":")`, `sort_keys=True`).
  - `OKXPrivateClient`: từ chối khởi tạo (`RuntimeError`) nếu `simulated=False`; bắt buộc đính kèm `OK-ACCESS-KEY`, `OK-ACCESS-SIGN`, `OK-ACCESS-TIMESTAMP`, `OK-ACCESS-PASSPHRASE`, `Content-Type: application/json`, `x-simulated-trading: 1`. Hỗ trợ DI `requester` bất đồng bộ để chạy 100% unit/integration test offline deterministic.
  - Phân loại lỗi chuẩn: timeout (`asyncio.TimeoutError`/`TimeoutError`), lỗi kết nối (`aiohttp.ClientError`/`OSError`), HTTP `>= 500` hoặc `429` hoặc payload JSON không hợp lệ -> `OKXApiResponse(ok=False, ..., transport_error=True)`. Hỗ trợ đầy đủ 7 API: `get_account_config`, `set_leverage`, `place_order`, `cancel_order`, `get_order`, `get_pending_orders`, `get_positions`.

- **`[R3]` SQLite `execution_orders`, Schema v2 & Commit-Before-Submit (`execution/store.py`)**:
  - Migration an toàn từ `schema_version = 1` lên `'2'`: tạo bảng `execution_orders` (`id`, `intent_id`, `signal_key`, `role`, `inst_id`, `cl_ord_id UNIQUE`, `ord_id`, `side`, `pos_side`, `ord_type`, `td_mode`, `px`, `sz`, `filled_sz`, `avg_px`, `exchange_state`, `last_error_code`, `last_error_msg`, `created_at_ts`, `updated_at_ts`) cùng các index cần thiết mà không mất dữ liệu Phase 1 hay chạm bảng `signal_tracks`.
  - Bổ sung `IntentStatus` (`SUBMITTING`, `OPEN_ORDER`, `PARTIALLY_FILLED`, `FILLED`, `ORDER_UNKNOWN`, `CANCEL_PENDING`, `REJECTED_PREFLIGHT`, `REJECTED_EXCHANGE`, `CLOSED_EXCHANGE`) và cập nhật `SLOT_HOLDING_STATUSES`.
  - Thêm `make_client_order_id(signal_key, role="ENTRY")` -> `"ind" + sha256(f"{role}:{signal_key}")[:29]`.
  - `record_intent_with_slot_check()` hỗ trợ `reject_status` (`REJECTED_PREFLIGHT` cho `TESTNET`) và `initial_order`: chỉ khi qua được slot lock nguyên tử (`BEGIN IMMEDIATE`) mới ghi `SUBMITTING` + chèn dòng `execution_orders`; nếu trùng tài sản hoặc đủ slot thì ghi từ chối và không tạo `execution_orders`.
  - Bổ sung `get_entry_order`, `list_orders`, `list_intents_by_statuses`, cập nhật `get_pending_intent` trả intent `wait_pullback` đang chờ (`SHADOW_PENDING`, `OPEN_ORDER`, `PARTIALLY_FILLED`), và helper nguyên tử `transition_intent_and_order`.

- **`[R4]` Vòng đời Đặt lệnh Entry `TESTNET` (`execution/manager.py`)**:
  - Chặn đặt lệnh mới nếu chưa chạy `reconcile_on_startup()` thành công (`REJECTED_PREFLIGHT`, `REJECTED_RECONCILE_REQUIRED`) hoặc asset đang bị khóa do sai lệch sàn (`REJECTED_EXCHANGE_DRIFT`).
  - Tự động đọc `posMode` từ `GET /api/v5/account/config`: `net_mode` (`pos_side=None`) vs `long_short_mode` (`"long"` cho `BUY`, `"short"` cho `SELL`).
  - Gọi `set_leverage(inst_id, str(plan.leverage), mgn_mode="isolated", pos_side=...)` trước khi đặt lệnh lần đầu (có cache trong RAM và reset khi reconcile startup); nếu thất bại -> ghi `REJECTED_EXCHANGE` (`REJECTED_SET_LEVERAGE_FAILED`). Re-check stale signal ngay sau `set_leverage`.
  - Commit `SUBMITTING` + `execution_orders` rồi gọi `place_order`:
    - `entry_type="now"` -> `ordType="market"`, `tdMode="isolated"`, `sz=str(plan.entry_contracts)`, sau đó gọi ngay `get_order` để cập nhật `FILLED` / `PARTIALLY_FILLED` / `OPEN_ORDER` / `REJECTED_EXCHANGE` (nếu `canceled` với `accFillSz == 0`) / `ORDER_UNKNOWN` (nếu query lỗi transport).
    - `entry_type="wait_pullback"` -> `ordType="limit"`, `px=str(plan.entry_price)` -> chuyển `OPEN_ORDER` (`exchange_state="live"`).
    - `transport_error=True` hoặc `s_code == "51016"` -> chuyển `ORDER_UNKNOWN` (giữ slot); lỗi sàn xác định khác -> `REJECTED_EXCHANGE` (giải phóng slot).

- **`[R5]` Hủy Hết hạn 5 Nến / `INVALIDATED` & Xử lý Race (`execution/store.py` + `execution/manager.py`)**:
  - Trong `evaluate_closed_candle()`, các intent `wait_pullback` ở `OPEN_ORDER` hoặc `PARTIALLY_FILLED` chống đếm trùng cùng `candle_ts` bằng `last_evaluated_candle_ts`; khi `validity_status == "INVALIDATED"` hoặc `pending_bars_elapsed + 1 >= pending_bar_limit` -> chuyển sang `CANCEL_PENDING` với `reason_code` tương ứng (`CANCELLED_INVALIDATED` / `CANCELLED_EXPIRED`) trong SQLite.
  - `reconcile_and_process_cancellations()` xử lý các intent `CANCEL_PENDING`: gọi `cancel_order`, sau đó **luôn** gọi `get_order` (kể cả khi gặp `51400`/`51401`/`51603` hoặc lỗi cancel):
    - `state == "filled"` -> `FILLED` (`FILLED_BEFORE_CANCEL`, giữ slot).
    - `state == "canceled"` và `accFillSz > 0` -> `FILLED` (`PARTIALLY_FILLED_REMAINDER_CANCELLED`, giữ slot).
    - `state == "canceled"` và `accFillSz == 0` -> chốt `CANCELLED_INVALIDATED` hoặc `CANCELLED_EXPIRED` (giải phóng slot).
    - `51603` -> kiểm tra `get_positions`: nếu có vị thế mở -> `FILLED`, nếu vị thế `0` -> chốt lý do hủy và giải phóng slot.
    - Còn `live` / `partially_filled` hoặc lỗi transport -> giữ nguyên `CANCEL_PENDING` để retry ở chu kỳ sau.

- **`[R6]` Đối soát Khởi động, Định kỳ & Phát hiện Vị thế/Lệnh Ngoại lai (`execution/manager.py`)**:
  - `reconcile_on_startup()` lấy `account/config` và đồng bộ toàn bộ `CANCEL_PENDING`, `SUBMITTING`, `ORDER_UNKNOWN`, `OPEN_ORDER`, `PARTIALLY_FILLED`, `FILLED` với OKX trước khi cho phép mở lệnh mới.
  - Với `SUBMITTING`/`ORDER_UNKNOWN`/`OPEN_ORDER`/`PARTIALLY_FILLED`: cập nhật trạng thái thật từ `get_order`; nếu `51603` trên `SUBMITTING`/`ORDER_UNKNOWN` -> `REJECTED_EXCHANGE` (`ORDER_NOT_FOUND_ON_EXCHANGE`), trên `OPEN_ORDER`/`PARTIALLY_FILLED` -> kiểm tra positions (`FILLED` nếu `pos > 0`, `CLOSED_EXCHANGE` nếu `0`).
  - Với `FILLED`: đối chiếu `get_positions` + `get_pending_orders` (chỉ chuyển `CLOSED_EXCHANGE` khi cả vị thế `0` và không còn pending order cùng `cl_ord_id`, và chỉ khi cả 2 API sync thành công).
  - Kiểm tra **Untracked Exchange Drift**: nếu phát hiện vị thế khác `0` hoặc pending order thuộc `EXECUTION_ASSETS` trên OKX không nằm trong `execution_orders` đang active -> đưa asset đó vào `_reconcile_halted_assets`, chặn mở mới (`REJECTED_EXCHANGE_DRIFT`) và log `ERROR`; tự động gỡ khóa khi sai lệch trên sàn hết. `on_shadow_track_closed` hoàn toàn không tác động khi `mode == TESTNET`.

- **`[R7]` Kill-Switch & Tích hợp Tối thiểu vào `engine.py`**:
  - `EXECUTION_KILL_SWITCH=True` chặn mọi intent `TESTNET` mới ngay từ pre-flight (`REJECTED_PREFLIGHT`, `REJECTED_KILL_SWITCH`) nhưng **không bao giờ chặn** `on_closed_candle`, `reconcile_on_startup` hay `reconcile_and_process_cancellations` hủy lệnh `CANCEL_PENDING` và đồng bộ trạng thái.
  - Nối gọn trong `engine.py`: chạy `await self.execution_manager.reconcile_on_startup()` lúc khởi động `run()` và chạy tác vụ nền `_execution_reconcile_loop` **chỉ khi** `mode == TESTNET`; gọi `await self.execution_manager.reconcile_and_process_cancellations()` ngay trước khi flush batch tín hiệu mới trên mỗi `ts_step` trong `_process_portfolio_close` (và sau vòng tail/late Yahoo) để slot vừa hủy ở nến `T` được giải phóng kịp thời trước tín hiệu mới ở nến `T`.

---

## Ngoài phạm vi (Non-Goals)
- Không đặt/quản lý 3 lệnh TP `reduceOnly`, DCA, hay Breakeven SL trên sàn OKX (thuộc **Phase 3**).
- Không kích hoạt `EXECUTION_MODE=LIVE` (thuộc **Phase 4**).
- Không dùng WebSocket private channel (Phase 2 dùng REST polling + reconcile định kỳ).
- Không thay đổi Dashboard Web, format thông báo Discord, schema `signal_tracks`/`tracker_meta`, hay toán học `X5DCASimulator`.

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] `[R1]` Hỗ trợ `TESTNET` với `OKX_DEMO_*` cách ly hoàn toàn và che secret; `LIVE`/`INVALID` fail-closed.
- [ ] `[R2]` `execution/okx_private.py` ký HMAC-SHA256 chuẩn OKX V5, ép cứng `x-simulated-trading: 1`, hỗ trợ DI test offline.
- [ ] `[R3]` Migration SQLite `schema_version = 2`, bảng `execution_orders`, deterministic `cl_ord_id`, Commit-Before-Submit nguyên tử.
- [ ] `[R4]` `posMode` + `set_leverage(isolated, 5)` + đặt lệnh `market`/`limit` + xử lý `REJECTED_EXCHANGE` vs `ORDER_UNKNOWN`.
- [ ] `[R5]` Hủy 5 nến / `INVALIDATED` qua `CANCEL_PENDING`, xử lý chuẩn `51400`/`51401`/`51603`, timeout retry, `filled`, và `partially_filled + canceled -> FILLED` giữ slot.
- [ ] `[R6]` `reconcile_on_startup()` + periodic reconciliation + `CLOSED_EXCHANGE` + Untracked Exchange Drift Guard (`REJECTED_EXCHANGE_DRIFT`).
- [ ] `[R7]` `EXECUTION_KILL_SWITCH` và hook tối thiểu trong `engine.py` (`OFF`/`SHADOW` bảo toàn nguyên vẹn).
- [ ] Tạo `test_execution_phase2.py` bao phủ đầy đủ `[R1]`..`[R7]` (100% offline/deterministic) + cập nhật `test_execution_phase1.py:203` thu hẹp fail-closed Phase 1 sang `("LIVE", "UNKNOWN_MODE")`.
- [ ] Toàn bộ test (`258` nền tảng + `27` Phase 1 + toàn bộ test Phase 2) pass 100%, không `TODO`/placeholder, `git diff --check` thoát mã `0`, báo cáo trung thực trong `handoff/REPORT.md`.

---

## Ràng buộc an toàn
- **TUYỆT ĐỐI KHÔNG** sửa khung kiểm soát: `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`.
- **TUYỆT ĐỐI KHÔNG** đọc, in, log hoặc commit `.env` hay bất kỳ secret thật nào.
- Không chạy lệnh phá hủy (`rm -rf`, `git push --force`, `git push`).
- Không tự ý ghi `VERDICT: APPROVED`.

---

## Lệnh kiểm tra bắt buộc trước khi nộp `handoff/REPORT.md`
```bash
python -m pytest -q
git diff --check
git status --porcelain
```

---

## Chính sách Hội tụ (Convergence & Severity Policy)
- Áp dụng **Severity Rubric** và **Two-Phase Audit (`DISCOVERY` → `CONVERGENCE`)** được quy định trong `AGENTS.md`.
- Các edge-case suy biến nằm ngoài `[R1]..[Rn]` và `Acceptance Matrix` được ghi nhận vào mục **Deferred Backlog** của `AUDIT.md` để xử lý ở task sau, **KHÔNG gắn nhãn `Major` để chặn `APPROVED`**.
