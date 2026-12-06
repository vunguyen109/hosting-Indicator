# TASK — Phase 3: Execution Gateway TESTNET (Vòng đời Vị thế X5-DCA · 3 TP, DCA có trần & Breakeven SL)

## Mục tiêu & Phạm vi (1 Gói Độc lập)
- Nâng cấp tầng `execution/` trên OKX V5 Demo (`EXECUTION_MODE=TESTNET`) từ quản lý Entry đơn thuần (Phase 2) sang quản trị **đầy đủ vòng đời vị thế X5-DCA** ngay sau khi Entry khớp (`FILLED`):
  1. Tự động đặt 3 lệnh TP Limit `reduceOnly=True` (`40% / 35% / 25%`, fallback `3 -> 2 -> 1` chân nếu partial fill nhỏ) theo **`avgPx` và `pos` thực tế trên sàn OKX**.
  2. Thực thi **DCA tự động có trần** (`EXECUTION_MAX_DCA_PER_POSITION=2`, tối đa 1 lần/nến, hysteresis reset, kiểm tra số dư `USDT`, kiểm tra lại `TP1` trước khi gửi DCA) và tự động hủy bộ TP cũ để đặt lại bộ 3 TP thế hệ mới (`G{k}`).
  3. **Khóa DCA vĩnh viễn** từ lần khớp `TP1` đầu tiên (`accFillSz > 0`) và đặt lệnh **Conditional Stop Market `reduceOnly=True` (`BE_SL`)** tại điểm hòa vốn `avgPx` với `EXECUTION_SL_TRIGGER_PX_TYPE="mark"` (kèm `BE_SL_EMERGENCY` Market `reduceOnly` nếu giá đã xuyên qua breakeven).
  4. Dọn sạch toàn bộ lệnh con còn mở (`TP*`, `DCA_*`, `BE_SL` algo) trước khi chuyển `FILLED -> CLOSED_EXCHANGE` và giải phóng slot, kèm Drift Guard nhận diện algo orders.
- Bảo toàn 100% hành vi hiện tại của `OFF`, `SHADOW`, và toàn bộ `295` tests hiện có (`258` nền tảng + `27` Phase 1 + `10` Phase 2).

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Zero-Impact `OFF`, Backward-Compatible `SHADOW`, Fail-Closed `LIVE`**: `OFF` và `SHADOW` giữ nguyên 100% hành vi; `LIVE` và mọi giá trị mode lạ vẫn fail-closed (`SHADOW_REJECTED` / `REJECTED_MODE_NOT_ENABLED`). Không chỉnh sửa toán học `x5dca_simulation.py`, không chạm `signal_tracks` / `tracker_meta`, không thay đổi format Discord.
2. **Cách ly Demo Credentials & Bảo mật Truyền tải**: Mọi API mới (Algo + Balance) đi qua `OKXPrivateClient._request()` duy nhất (`x-simulated-trading: 1`, `allow_redirects=False`, yêu cầu `HTTPS`, kiểm tra envelope chặt, lọc `redact_okx_secrets` toàn bộ secret/chữ ký phản chiếu).
3. **Độ chính xác `Decimal` tuyệt đối**: Toàn bộ tính toán hợp đồng TP `reduceOnly`, DCA, và làm tròn giá theo `tick_sz`/`lot_sz` dùng `decimal.Decimal` (zero unallocated dust).
4. **Commit-Before-Submit & Deterministic Client IDs**: Mọi lệnh con (`TP1_G*`, `TP2_G*`, `TP3_G*`, `DCA_*`, `BE_SL`, `BE_SL_EMERGENCY`) đều dùng `cl_ord_id` / `algo_cl_ord_id = make_client_order_id(signal_key, role)` (`<= 32` ký tự `a-z0-9`) và phải lưu vào `execution_orders` trong SQLite trước khi gửi HTTP ra sàn.
5. **Khóa DCA Một Chiều & Chống Race TP1-vs-DCA**: Khi `TP1` đã có `accFillSz > 0`, `dca_locked=True` là vĩnh viễn (không bao giờ mở lại). Trước khi gửi bất kỳ lệnh `DCA_*` nào bắt buộc query lại `TP1` trên OKX.
6. **Dọn sạch Lệnh con trước khi Nhả Slot**: Không được chuyển `FILLED -> CLOSED_EXCHANGE` hay giải phóng slot chừng nào vẫn còn lệnh TP thường hoặc lệnh `BE_SL` algo đang `live`/`unknown`/`cancelling` trên sàn.
7. **Kill-Switch Chính xác**: `EXECUTION_KILL_SWITCH=True` chặn mọi Entry mới **và chặn mọi DCA mới**, nhưng **TUYỆT ĐỐI KHÔNG CHẶN** đặt/quản lý TP `reduceOnly`, đặt `BE_SL`, `BE_SL_EMERGENCY`, hủy Entry quá hạn, hoặc dọn lệnh con khi đóng vị thế.

---

## Yêu cầu chi tiết (Đánh mã R1, R2, ... để Auditor trích dẫn)
- **`[R1]` Cấu hình Phase 3 & Mở rộng Client OKX V5 Demo (`execution/models.py` + `execution/okx_private.py`)**:
  - `ExecutionConfig`: thêm `max_dca_per_position: int = 2` (`EXECUTION_MAX_DCA_PER_POSITION`, `>= 0`) và `sl_trigger_px_type: str = "mark"` (`EXECUTION_SL_TRIGGER_PX_TYPE`, hợp lệ `{"mark", "last", "index"}`). `ExecutionIntent` thêm `position_state: Optional[dict[str, Any]] = None`.
  - `OKXPrivateClient`: tổng quát `_request()` hỗ trợ body JSON dạng `dict` và `list[dict]`; thêm `reduce_only: bool = False` vào `place_order`; thêm 5 phương thức mới (`place_algo_order`, `cancel_algo_orders` chia chunk tối đa 10 phần tử/lần, `get_algo_order`, `get_pending_algo_orders` phân trang cursor `after` bằng `algoId`, `get_balance`), áp dụng strict envelope validation và `redact_okx_secrets`.

- **`[R2]` Migration SQLite `schema_version = '3'` & Quản lý Lệnh con (`execution/store.py`)**:
  - Nâng cấp an toàn từ v2 lên `'3'`: thêm cột `position_state_json TEXT` trên `execution_intents`, giữ nguyên toàn bộ dữ liệu Phase 1 & Phase 2 và bảng `signal_tracks`.
  - Bổ sung `upsert_child_order()` (idempotent theo `cl_ord_id` trong `BEGIN IMMEDIATE`), `update_order_by_cl_ord_id()`, `get_order_by_role()`, `get_order_by_cl_ord_id()`, `update_position_state()`, và ghi nhận `pending_dca_candle` vào `evaluate_closed_candle()` chỉ khi `FILLED` nằm trong `allowed_statuses` (`TESTNET` khi có `candle_ohlc`).

- **`[R3]` Sizing `Decimal` cho TP Ladder động & DCA (`execution/sizing.py`)**:
  - Thêm `build_tp_ladder_for_position(...) -> list[tuple[str, Decimal, Decimal]]`: tính giá TP từ `avg_entry_px` thực tế, chia `40%/35%/25%` theo `position_contracts` (tự động fallback về 2 chân `(TP1, TP3)` hoặc 1 chân `(TP1)` nếu vị thế khớp một phần quá nhỏ không chia đủ 3 chân `>= min_sz`, đảm bảo tổng luôn bằng `position_contracts` và không sót dust).
  - Thêm `compute_dca_order_qty(...) -> Optional[Decimal]`: tính số hợp đồng DCA (`initial_notional * dca_notional_pct / (trigger_price * ct_val)`), làm tròn xuống `lot_sz` và kiểm tra `>= min_sz`.

- **`[R4]` Đặt & Tự phục hồi 3 Lệnh TP `reduceOnly` (`execution/position_manager.py`)**:
  - Ngay khi vị thế xác nhận `FILLED` (`pos > 0`), lấy `avgPx` và `pos` thực tế trên sàn OKX, Commit-Before-Submit & đặt 3 lệnh TP `limit` với `reduceOnly=True` cho thế hệ hiện tại (`TP{1..3}_G{gen}`) trên đủ 6 mã OKX SWAP (`BTC`, `ETH`, `XAU`, `XAG`, `WTI`, `BRENT`).
  - Tự phục hồi khi mất mạng/timeout giữa chừng ở một chân TP: chu kỳ reconcile kế tiếp đồng bộ và đặt bù phần còn thiếu mà không trùng lệnh nhờ `clOrdId` xác định; khi nâng thế hệ `G{k}` sau DCA, hủy hết TP thế hệ cũ trước khi đặt thế hệ mới.

- **`[R5]` Khớp TP1 → Khóa DCA Vĩnh viễn & Đặt Breakeven SL trên sàn (`execution/position_manager.py`)**:
  - Ngay khi phát hiện bất kỳ lệnh `TP1_G*` nào có `accFillSz > 0` (khớp một phần hoặc khớp hết), ghi ngay `dca_locked = True` (không bao giờ đảo ngược) và khóa `be_sl_price = round_to_tick(pre_tp1_avg_px, tick_sz)`.
  - Đặt lệnh Conditional Stop Market `reduceOnly=True` (`BE_SL`, `slOrdPx="-1"`, `slTriggerPxType=config.sl_trigger_px_type`) trực tiếp trên OKX cho toàn bộ `pos` còn lại (không bị chặn bởi `kill_switch`).
  - Nếu giá thị trường đã xuyên qua `be_sl_price` (`BUY`: `bid <= sl_px`, `SELL`: `ask >= sl_px`) hoặc sàn trả mã lỗi trigger vượt ngưỡng (`51006`/`51277`/`51279`/`51280`) -> gửi ngay Market `reduceOnly=True` (`BE_SL_EMERGENCY`) để đóng bảo vệ vị thế.

- **`[R6]` Thực thi DCA có Trần, Kiểm tra Số dư & Chống Race (`execution/position_manager.py`)**:
  - Tại mỗi nến đóng ở `TESTNET` (chỉ khi `not kill_switch`, `not dca_locked`, `dca_count < max_dca_per_position`, không có lệnh DCA đang pending/unknown, `last_dca_candle_ts != candle_ts`, và thỏa hysteresis `dca_trigger_reset`):
  - Khi giá chạm ngưỡng lỗ margin `>= 80%` (`16%` tại `5x`): bắt buộc query lại `TP1_G{gen}` qua `get_order` trước khi gửi DCA (nếu `TP1` đã khớp hoặc query chưa xác minh thì hủy bỏ DCA); kiểm tra số dư `USDT` qua `get_balance("USDT")`; Commit-Before-Submit `DCA_{k}` (`market`, `reduceOnly=False`); sau khi `DCA_{k}` khớp -> tăng `dca_count` & `tp_generation`, hủy TP cũ và đặt lại bộ 3 TP mới theo `avgPx` & `pos` mới trên OKX.

- **`[R7]` Dọn Lệnh Con, Drift Guard Mở rộng & Kiểm thử (`execution/manager.py` + `test_execution_phase2.py` + `test_execution_phase3.py`)**:
  - Khi `pos == 0` trên OKX (do khớp TP3, dính `BE_SL`, thanh lý, hoặc đóng ngoài): hủy toàn bộ lệnh `TP*` và `BE_SL` algo còn treo và xác nhận tất cả đã terminal trước khi chuyển `CLOSED_EXCHANGE` và giải phóng slot.
  - Mở rộng Drift Guard đọc cả `get_pending_algo_orders(ord_type="conditional", inst_type="SWAP")`, đối chiếu `algoClOrdId` hợp lệ và tính vị thế ròng giải thích được từ `sum(ENTRY+DCA) - sum(TP+BE_SL_EMERGENCY)`.
  - Cập nhật simulator trong `test_execution_phase2.py` hỗ trợ route Algo/Balance mà giữ nguyên 100% assertion Phase 2; tạo `test_execution_phase3.py` kiểm thử offline/deterministic toàn diện `[R1]`..`[R7]` qua đủ 6 mã OKX SWAP.

---

## Ngoài phạm vi (Non-Goals)
- Không kích hoạt `EXECUTION_MODE=LIVE` (thuộc **Phase 4**).
- Không dùng WebSocket private stream.
- Không thay đổi giao diện Dashboard Web, format cảnh báo Discord, schema `signal_tracks`/`tracker_meta`, hay toán học `X5DCASimulator`.

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] `[R1]` `EXECUTION_MAX_DCA_PER_POSITION` + `EXECUTION_SL_TRIGGER_PX_TYPE` + 5 API OKX V5 Demo Algo/Balance (`x-simulated-trading: 1`, HTTPS, no-redirect, secret redaction).
- [ ] `[R2]` Migration SQLite `schema_version = '3'` (`position_state_json`), `upsert_child_order` & helpers giữ nguyên dữ liệu v1/v2.
- [ ] `[R3]` `build_tp_ladder_for_position` (kèm fallback 3->2->1 chân, zero dust) & `compute_dca_order_qty` thuần `Decimal` cho đủ 6 mã OKX SWAP.
- [ ] `[R4]` Tự đặt 3 TP `reduceOnly` theo `avgPx` & `pos` thực tế + tự phục hồi chân TP lỗi mạng + rollover `G{k}` sau DCA.
- [ ] `[R5]` Khớp TP1 khóa DCA vĩnh viễn + đặt `BE_SL` conditional market `reduceOnly` tại `mark` price + `BE_SL_EMERGENCY` fallback khi giá vượt ngưỡng.
- [ ] `[R6]` DCA có trần (`max_dca_per_position=2`), hysteresis, check số dư `USDT`, chặn race TP1-vs-DCA, kill-switch chặn DCA nhưng không chặn TP/BE_SL/cleanup.
- [ ] `[R7]` Hủy sạch lệnh con trước `CLOSED_EXCHANGE`, Drift Guard nhận diện Algo + vị thế ròng, `test_execution_phase3.py` pass 100% offline/deterministic.
- [ ] Toàn bộ test cũ + Phase 1 + Phase 2 + Phase 3 pass 100%, không `TODO`/placeholder, `git diff --check` thoát mã `0`, báo cáo trung thực trong `handoff/REPORT.md`.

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
