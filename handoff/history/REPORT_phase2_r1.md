# REPORT (Executor — Phase 2 Round 1)

## Đã làm
- **`[R1]` Cấu hình & Cách ly Credentials (`execution/models.py`, `execution/okx_private.py`)**:
  - Thêm `reconcile_sec: int = 30` (`EXECUTION_RECONCILE_SEC`) và `okx_base_url: str = "https://www.okx.com"` (`EXECUTION_OKX_BASE_URL`) vào `ExecutionConfig`; không lưu secret trong config.
  - Tạo `OKXCredentials` với `__repr__`/`__str__` che secret hoàn toàn và `from_env()` chỉ nạp `OKX_DEMO_API_KEY`, `OKX_DEMO_API_SECRET`, `OKX_DEMO_API_PASSPHRASE` khi `mode == ExecutionMode.TESTNET`.
  - Giữ `LIVE` và `INVALID` fail-closed (`SHADOW_REJECTED` / `REJECTED_MODE_NOT_ENABLED`); từ chối intent `TESTNET` thiếu key với `REJECTED_PREFLIGHT` (`REJECTED_MISSING_CREDENTIALS`).
- **`[R2]` Client OKX V5 Demo (`execution/okx_private.py`, `execution/__init__.py`)**:
  - Bổ sung `format_okx_timestamp()`, `sign_okx_request()` (HMAC-SHA256 Base64, query string nằm trong `requestPath`, `POST` compact JSON), `OKXApiResponse`, và `OKXPrivateClient` ép cứng header `x-simulated-trading: 1` (khởi tạo với `simulated=False` raise `RuntimeError`), hỗ trợ 7 endpoint V5 Demo và DI `requester` cho unit test offline.
  - Phân loại chuẩn `transport_error=True` cho timeout / `aiohttp.ClientError` / `OSError` / HTTP `>= 500` / `429` / payload không hợp lệ.
- **`[R3]` SQLite `execution_orders`, Schema v2 & Commit-Before-Submit (`execution/store.py`, `execution/models.py`)**:
  - Mở rộng `IntentStatus` (`SUBMITTING`, `OPEN_ORDER`, `PARTIALLY_FILLED`, `FILLED`, `ORDER_UNKNOWN`, `CANCEL_PENDING`, `REJECTED_PREFLIGHT`, `REJECTED_EXCHANGE`, `CLOSED_EXCHANGE`), cập nhật `SLOT_HOLDING_STATUSES`, thêm `make_client_order_id()` (`"ind" + sha256[:29]`).
  - Migration SQLite lên `schema_version = '2'` bổ sung bảng `execution_orders` và index, bảo toàn nguyên vẹn dữ liệu Phase 1 và `signal_tracks`.
  - Mở rộng `record_intent_with_slot_check()` hỗ trợ `reject_status` và ghi nguyên tử `SUBMITTING` + dòng `execution_orders` trong cùng transaction `BEGIN IMMEDIATE` trước khi gọi sàn; bổ sung `get_entry_order()`, `list_orders()`, `list_intents_by_statuses()`, `transition_intent_and_order()`, và cập nhật `get_pending_intent()` cho cả `SHADOW_PENDING`, `OPEN_ORDER`, `PARTIALLY_FILLED`.
- **`[R4]` Vòng đời Đặt lệnh Entry `TESTNET` (`execution/manager.py`)**:
  - Tự nhận diện `posMode` (`net_mode` vs `long_short_mode`), thiết lập `set_leverage(mgnMode="isolated", lever=5)` trước khi đặt lệnh (kèm cache và re-check stale signal), đặt `ordType="market"` cho `now` (kèm `get_order` ngay sau đặt) và `ordType="limit"` cho `wait_pullback`, chuyển `REJECTED_EXCHANGE` khi sàn từ chối hoặc `ORDER_UNKNOWN` (giữ slot) khi timeout/HTTP 5xx/`51016`.
- **`[R5]` Hủy Hết hạn 5 Nến / `INVALIDATED` & Race Hủy-đụng-khớp (`execution/store.py`, `execution/manager.py`)**:
  - `evaluate_closed_candle()` tăng đếm nến cho `OPEN_ORDER`/`PARTIALLY_FILLED` (`wait_pullback`) một cách idempotent và chuyển sang `CANCEL_PENDING`.
  - `_process_single_cancellation_locked()` gọi `cancel_order` và luôn kiểm chứng lại `get_order` (kể cả khi gặp `51400`/`51401`/`51603`): chuyển `FILLED` (giữ slot) nếu `filled` hoặc `canceled` với `accFillSz > 0`, chỉ giải phóng slot (`CANCELLED_EXPIRED` / `CANCELLED_INVALIDATED`) khi `accFillSz == 0` hoặc `51603` kèm vị thế `0`.
- **`[R6]` Đối soát Khởi động, Định kỳ & Drift Guard (`execution/manager.py`)**:
  - `reconcile_on_startup()` + `reconcile_and_process_cancellations()` giải quyết `CANCEL_PENDING`, `SUBMITTING`, `ORDER_UNKNOWN`, `OPEN_ORDER`, `PARTIALLY_FILLED`, đồng bộ `FILLED -> CLOSED_EXCHANGE` khi vị thế về `0`, và khóa mở mới tài sản bị lệch vị thế/lệnh ngoại lai (`REJECTED_EXCHANGE_DRIFT`, tự mở lại khi hết lệch). Đảm bảo `on_shadow_track_closed` hoàn toàn là no-op ở `TESTNET`.
- **`[R7]` Kill-Switch & Hook `engine.py` + Cô lập Sandbox Test**:
  - `EXECUTION_KILL_SWITCH` chặn intent mới (`REJECTED_PREFLIGHT`, `REJECTED_KILL_SWITCH`) nhưng không chặn `CANCEL_PENDING` và đối soát.
  - Thêm `_reconcile_execution_if_testnet()`, `_execution_reconcile_loop()` (chỉ bật ở `TESTNET`), gọi `reconcile_on_startup()` trong `run()` và `reconcile_and_process_cancellations()` trước khi flush batch ở `_flush_ready_execution_batches()`, cuối `_process_portfolio_close()`, và trong `finally` của `_finalize_late_yahoo_fetch()`.
  - Cô lập `EXECUTION_MODE="OFF"` trong sandbox đầu file `test_engine.py` và tại `test_execution_phase1.py:test_r6_orchestrator_replay_cutoff_and_live_hook` để bộ test nền tảng không bị `.env` local ảnh hưởng.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ các nhánh xử lý `get_order` giữa 3 luồng (`_submit_testnet_entry_locked` cho lệnh `market`, `_process_single_cancellation_locked` cho `CANCEL_PENDING`, và `_sync_active_order_intent_locked` cho `SUBMITTING`/`ORDER_UNKNOWN`/`OPEN_ORDER`/`PARTIALLY_FILLED`): đều dùng `_extract_order_snapshot()`, `_find_matching_position_sz()`, và giữ slot khi `accFillSz > 0`.
- Rà soát cả 3 luồng kích hoạt execution trong `engine.py`: `_flush_ready_execution_batches()` trước khi flush batch mới, cuối `_process_portfolio_close()`, và `finally` trong `_finalize_late_yahoo_fetch()` đều gọi `_reconcile_execution_if_testnet()`, trong khi `OFF`/`SHADOW` return ngay với chi phí bằng 0.
- Pre-Audit Gate: `python -m pytest -q` pass `292/292`; `git diff --check` thoát mã `0`.

## File đã thay đổi
- `execution/__init__.py`
- `execution/models.py`
- `execution/okx_private.py` *(mới)*
- `execution/store.py`
- `execution/manager.py`
- `engine.py`
- `test_engine.py`
- `test_execution_phase1.py`
- `test_execution_phase2.py` *(mới)*
- `handoff/REPORT.md`
- `handoff/history/REPORT_phase2_r1.md` *(mới)*

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -v test_execution_phase1.py test_execution_phase2.py`: `34 passed in 16.20s` (27 tests Phase 1 + 7 tests Phase 2 offline/deterministic).
- `python -m pytest -q`: `292 passed in 106.23s` (258 tests nền tảng + 27 Phase 1 + 7 Phase 2).
- `git diff --check`: thoát mã `0` (không có trailing whitespace hay conflict marker).

## Chưa làm / hạn chế / chưa test
- Chưa đặt 3 lệnh TP `reduceOnly`, DCA, hay Breakeven SL trên sàn OKX (thuộc Phase 3 ngoài phạm vi).
- Kiểm thử thực hiện 100% offline qua `FakeOKXDemoExchange` để đảm bảo deterministic; chưa thực hiện smoke-test trực tiếp lên OKX Demo thật trong quá trình chạy `pytest`.

## Câu hỏi cho người giám sát
- Không có.
