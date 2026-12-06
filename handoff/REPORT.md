# REPORT (Executor — Phase 2 Round 2)

## Đã làm
Khắc phục triệt để toàn bộ **1 Blocker và 8 Major** từ [handoff/AUDIT.md](file:///d:/project/hosting-Indicator/handoff/AUDIT.md) (Round 1):

1. **Blocker (`[execution/okx_private.py]`)**:
   - Ép `allow_redirects=False` trong `self._session.request(...)`, xử lý mọi HTTP `3xx` (`300 <= status < 400`) thành `transport_error=True`, và từ chối chạy real HTTP transport nếu `base_url` không phải `https://` (`HTTPS_REQUIRED`), loại bỏ hoàn toàn nguy cơ chuyển tiếp header `OK-ACCESS-*` sang origin khác.
2. **Major 1 (`[execution/manager.py]`, `[R4/R6]`)**:
   - Tách kết quả đối soát thành 3 trạng thái `_RECON_UPDATED`, `_RECON_VERIFIED`, `_RECON_UNVERIFIED`.
   - `reconcile_on_startup()` và `reconcile_and_process_cancellations()` chỉ trả `reconciled=True` (và chỉ mở cổng `_startup_reconciled=True`) khi toàn bộ Step 1 (`CANCEL_PENDING`), Step 2 (`SUBMITTING`/`ORDER_UNKNOWN`/`OPEN_ORDER`/`PARTIALLY_FILLED`), và Step 3 (`get_positions` + `get_pending_orders`) đều được xác minh sạch.
3. **Major 2 (`[execution/manager.py]`, `[R4]`)**:
   - Thêm `_is_timeout_or_transport()` và `_is_ambiguous_place_error()` xử lý mã lỗi `50004` (ở cả `code` và `sCode`) thành kết quả chưa xác định (`ORDER_UNKNOWN` khi đặt lệnh, `_RECON_UNVERIFIED` khi tra cứu), giữ nguyên slot để đối soát lại bằng `cl_ord_id`.
4. **Major 3 (`[execution/okx_private.py]`, `[R2/R4/R6]`)**:
   - Kiểm tra chặt JSON envelope: yêu cầu `code` không rỗng; khi `code == "0"` bắt buộc `data` là `list` các `Mapping`.
   - Kiểm tra hợp đồng tối thiểu cho từng endpoint (`get_account_config` đòi `posMode`, `place_order` đòi `ordId`/`clOrdId`, `get_order` đòi `state`, `set_leverage`/`cancel_order` đòi `data` không rỗng, `get_positions` đòi `instId`), trả `transport_error=True` nếu thiếu trường.
5. **Major 4 (`[execution/manager.py]`, `[R4/R5/R6]`)**:
   - Thay `_safe_decimal` trong `_extract_order_snapshot()` bằng `_parse_non_negative_decimal()` + kiểm tra `state` hợp lệ. Nếu `accFillSz` thiếu, rỗng, âm hoặc không parse được, trả `None` -> chuyển `ORDER_UNKNOWN` (market) hoặc giữ trạng thái `_RECON_UNVERIFIED` (cancel / reconcile), tuyệt đối không suy thành `0`.
6. **Major 5 (`[execution/store.py]`, `[execution/manager.py]`, `[R5/R6]`)**:
   - `close_shadow_intent()` giới hạn nghiêm ngặt trong `_SHADOW_SLOT_HOLDING_STATUSES` (`SHADOW_PENDING`, `SHADOW_APPROVED`).
   - `evaluate_closed_candle()` và `get_pending_intent()` nhận `allowed_statuses` lọc theo mode (`SHADOW` chỉ chạm `SHADOW_*`; `TESTNET` chỉ chạm `OPEN_ORDER` / `PARTIALLY_FILLED`).
7. **Major 6 (`[execution/manager.py]`, `[R6]`)**:
   - Bộ phát hiện drift chỉ coi vị thế mở trên OKX là hợp lệ khi có order `TESTNET` đã có khối lượng khớp thực tế (`filled_sz > 0`, thuộc `FILLED`/`PARTIALLY_FILLED`/`CANCEL_PENDING`), khớp `instId`, chiều/`posSide`, `mgnMode` (`isolated`), và `abs(pos) <= matched_filled_sz`; lệnh `OPEN_ORDER` chưa khớp (`filled_sz=0`) không bao giờ che được vị thế ngoại lai cùng chiều.
8. **Major 7 (`[execution/okx_private.py]`, `[R6]`)**:
   - `get_pending_orders()` đọc hết mọi trang bằng cursor `after` (`limit=100`) và trả `ok=False` với `data=[]` nếu bất kỳ trang nào lỗi hoặc `transport_error`.
9. **Major 8 (`[execution/models.py]`, `[R3]`)**:
   - `make_client_order_id()` băm nguyên văn `f"{role}:{signal_key}"` (`"BTC:1h:1700003600:BUY"`, `"ENTRY"` -> `"indf1518046fd0842de421278829b626"`), vẫn giữ đối soát các lệnh cũ bằng `cl_ord_id` đã lưu trong `execution_orders`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Kiểm tra đồng bộ cả 3 luồng đọc `get_order` (`_submit_testnet_entry_locked` cho `market`, `_process_single_cancellation_locked` cho `CANCEL_PENDING`, `_sync_active_order_intent_locked` cho `SUBMITTING`/`ORDER_UNKNOWN`/`OPEN_ORDER`/`PARTIALLY_FILLED`): đều dùng chung `_extract_order_snapshot()`, `_is_timeout_or_transport()` (kèm `50004`), và `_find_matching_position_sz(..., td_mode=order.td_mode)`.
- Kiểm tra đồng bộ các luồng SQLite chia sẻ giữa `SHADOW` và `TESTNET` (`evaluate_closed_candle`, `get_pending_intent`, `close_shadow_intent`): tất cả đều tách rạch ròi tập trạng thái theo mode.
- Pre-Audit Gate: `python -m pytest -q` pass `293/293`; `git diff --check` thoát mã `0`.

## File đã thay đổi
- `execution/models.py`
- `execution/okx_private.py`
- `execution/store.py`
- `execution/manager.py`
- `test_execution_phase2.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_phase2_r2.md` *(mới)*

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: `293 passed in 94.55s` (258 nền tảng + 27 Phase 1 + 8 Phase 2).
- `git diff --check`: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Không phát sinh ngoài phạm vi Non-Goals của `handoff/TASK.md`.

## Câu hỏi cho người giám sát
- Không có.
