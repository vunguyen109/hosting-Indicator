# TASK — Phase 1: Execution Gateway Foundation (OFF -> SHADOW · OKX SWAP)

## Mục tiêu & Phạm vi (1 Gói Độc lập — Khuyến nghị diff <= 800 LOC)
- Xây dựng lát cắt độc lập đầu tiên (`execution/` package + hook tối thiểu trong `engine.py`) cho tầng thực thi **OKX SWAP** ở chế độ `OFF` (mặc định) và `SHADOW` (tính sizing `Decimal`, kiểm tra pre-flight/slot/stale/basis/kill-switch, ghi log quyết định vào SQLite và theo dõi hết hạn 5 nến / `INVALIDATED`, **chưa gửi lệnh ra sàn**).
- Bảo toàn 100% hành vi hiện tại khi `EXECUTION_MODE=OFF`.

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Zero-Impact `OFF` Mode**: Mặc định `EXECUTION_MODE="OFF"`. Khi `OFF`, hệ thống không tạo/ghi bảng `execution_*`, không gọi HTTP OKX, và giữ nguyên 100% kết quả của toàn bộ bộ test hiện có (`258/258`).
2. **Single Source of Truth**: Toàn bộ nghiệp vụ nhận intent, kiểm tra pre-flight/slot/sizing/basis/kill-switch và xử lý hủy hết hạn/vô hiệu nằm thống nhất trong `execution/manager.py` (`ExecutionManager`); `engine.py` chỉ gọi hook tối thiểu tại điểm phát tín hiệu live và điểm xử lý nến đóng, cấm copy-paste logic thực thi vào `SignalOutcomeTracker`.
3. **Deterministic Signal Identity (Replay-Safe Idempotency)**: Khóa định danh tín hiệu bắt buộc là `signal_key = f"{asset}:{timeframe}:{int(signal_candle_ts)}:{direction}"` với ràng buộc `UNIQUE(signal_key)` trong SQLite — **tuyệt đối không** dùng `track_id` UUID ngẫu nhiên. Nến replay lịch sử khi khởi động (`int(candle_ts) <= startup_history_cutoff_ts`) tuyệt đối không tạo execution intent.
4. **Decimal Precision & Fail-Closed**: Mọi tính toán hợp đồng (`ctVal`, `lotSz`, `minSz`, `tickSz`), notional và chia ladder 3 TP + DCA phải dùng `decimal.Decimal` (không dùng binary `float` cho phép tính lot/contract). Nếu `EXECUTION_MODE` đặt là `TESTNET` hoặc `LIVE` trong Phase 1, bắt buộc fail-closed (từ chối tạo/gửi lệnh với lý do `MODE_NOT_ENABLED_IN_PHASE1` / `REJECTED_MODE_NOT_ENABLED`, không bao giờ gọi private trade endpoint).
5. **Bảo toàn dữ liệu & phạm vi**: Không thay đổi schema bảng `signal_tracks` / `tracker_meta`, không thay đổi toán học `X5DCASimulator`, không thay đổi format cảnh báo Discord hiện có.

---

## Yêu cầu chi tiết (Đánh mã R1, R2, ... để Auditor trích dẫn)
- **`[R1]` Cấu hình & Chế độ `EXECUTION_MODE`**:
  - Đọc cấu hình trong `CONFIG` / biến môi trường: `EXECUTION_MODE` (mặc định `"OFF"`, hợp lệ: `OFF`, `SHADOW`, `TESTNET`, `LIVE`), `EXECUTION_DB_PATH` (mặc định dùng chung path DB của tracker nếu không set), `EXECUTION_EQUITY_USDT` (mặc định `"100.0"`), `EXECUTION_MAX_BASIS_PCT` (mặc định `"0.015"` = 1.5%), `EXECUTION_STALE_SEC` (mặc định `900`), `EXECUTION_KILL_SWITCH` (mặc định `False`, nhận `"1"/"true"/"yes"`), `EXECUTION_ASSETS` (mặc định đủ 6 mã: `("BTC", "ETH", "XAU", "XAG", "WTI", "BRENT")`).
  - `OFF`: `ExecutionManager` không khởi tạo bảng execution, không gọi HTTP, không làm thay đổi hành vi `engine.py`.
  - `TESTNET` / `LIVE` trong Phase 1: fail-closed (ghi nhận/trả về `REJECTED_MODE_NOT_ENABLED`, không đặt lệnh và không gọi private trade endpoint).

- **`[R2]` Tầng lưu trữ SQLite & Idempotency (`execution/store.py`)**:
  - Tạo 3 bảng riêng `execution_intents`, `execution_decisions`, `execution_meta` (WAL mode, `busy_timeout`).
  - `execution_intents` lưu `signal_key TEXT NOT NULL UNIQUE`, `asset`, `timeframe`, `direction`, `entry_type` (`"now"` hoặc `"wait_pullback"`), `signal_candle_ts`, `planned_entry`, `status`, `reason_code`, `pending_bars_elapsed`, `pending_bar_limit`, `last_evaluated_candle_ts`, `order_plan_json`, `created_at_ts`, `updated_at_ts`.
  - Gọi lại cùng `signal_key` (replay/restart) phải trả về intent hiện có (idempotent no-op), không tạo bản ghi trùng trong `execution_intents` hay `execution_decisions`.

- **`[R3]` Khóa Slot nguyên tử xuyên Timeframe & Ưu tiên `4h` trước `1h` (`execution/store.py` + `execution/manager.py`)**:
  - Trong 1 transaction SQLite (`BEGIN IMMEDIATE`), kiểm tra các intent đang giữ slot (`SHADOW_PENDING`, `SHADOW_APPROVED`):
    - Tối đa **1** intent giữ slot cho mỗi `asset` xuyên cả 2 chiều (`BUY`/`SELL`) và cả 2 khung (`1h`/`4h`); vi phạm -> ghi quyết định `SHADOW_REJECTED` với `reason_code="REJECTED_CONCURRENT_SAME_ASSET"`.
    - Tổng số intent giữ slot trên toàn danh mục tối đa `MAX_ACTIVE_POSITIONS` (5); vi phạm -> `SHADOW_REJECTED` với `reason_code="REJECTED_MAX_SLOTS"`.
  - Cung cấp helper/luồng batch ưu tiên xử lý `4h` trước `1h` khi nhiều tín hiệu xuất hiện cùng mốc nến (đảm bảo khi cùng asset hoặc còn 1 slot cuối, `4h` luôn thắng `1h`).

- **`[R4]` Sizing `Decimal` & Kiểm tra toàn bộ Ladder cho đủ 6 mã OKX (`execution/sizing.py`)**:
  - Map chuẩn 6 mã sang OKX SWAP `instId`: `BTC -> BTC-USDT-SWAP`, `ETH -> ETH-USDT-SWAP`, `XAU -> XAU-USDT-SWAP`, `XAG -> XAG-USDT-SWAP`, `WTI -> CL-USDT-SWAP`, `BRENT -> BZ-USDT-SWAP`.
  - Dùng `Decimal` + `InstrumentSpec(inst_id, ct_val, min_sz, lot_sz, tick_sz, max_lev)`:
    - Tính `target_entry_notional = equity * initial_margin_pct * leverage` (`equity * 0.15 * 5 = 0.75 * equity`), đổi ra số hợp đồng làm tròn **xuống** theo bội số `lot_sz` tại `planned_entry`. Kiểm tra `entry_contracts >= min_sz` và `leverage <= max_lev`.
    - Chia 3 tầng TP (`40%`, `35%`, `25%` của `entry_contracts`): `tp1` và `tp2` làm tròn theo `lot_sz` (`>= min_sz`), `tp3 = entry_contracts - tp1 - tp2` bắt buộc `>= min_sz` và tổng `tp1 + tp2 + tp3 == entry_contracts` (không sót dust).
    - Tính chân DCA `25%` (`dca_notional = actual_entry_notional * 0.25`) tại **giá kích hoạt DCA thực tế** (`entry * (1 - dca_trigger_pct)` cho `BUY`, `entry * (1 + dca_trigger_pct)` cho `SELL`, với `dca_trigger_pct = DCA_MARGIN_LOSS_TRIGGER / LEVERAGE = 0.16`) và kiểm tra `dca_contracts >= min_sz`.
    - Làm tròn toàn bộ giá (`planned_entry`, `tp1_price`, `tp2_price`, `tp3_price`, `dca_trigger_price`) theo `tick_sz`.
    - Nếu bất kỳ điều kiện nào không đạt hoặc spec/giá không hợp lệ -> trả kết quả từ chối tường minh (`REJECTED_MIN_SIZE`, `REJECTED_LADDER_UNSPLITTABLE`, hoặc `REJECTED_INVALID_SPEC`).

- **`[R5]` Client đọc Spec/Ticker công khai OKX & Bộ lọc Stale/Basis (`execution/okx_specs.py` + `execution/manager.py`)**:
  - Viết client read-only không cần API key đọc `GET /api/v5/public/instruments?instType=SWAP` (có TTL cache trong RAM) và `GET /api/v5/market/ticker?instId=...` qua `aiohttp`, có dependency injection cho fetcher để unit test chạy 100% offline/deterministic.
  - Trước khi duyệt intent ở `SHADOW`:
    - **Stale Signal Guard**: Theo chuẩn `close_ts_utc` của `engine.py`, `signal_candle_ts` chính là mốc đóng nến (`candle_close_ts = int(signal_candle_ts)`). Nếu `(now_ts - candle_close_ts) > EXECUTION_STALE_SEC` -> từ chối `REJECTED_STALE_SIGNAL`. Nếu thiếu spec hoặc ticker bid/ask không hợp lệ (`bid <= 0` hoặc `ask < bid`) -> từ chối `REJECTED_MARKET_DATA_UNAVAILABLE`.
    - **Basis Guard**: Tính `okx_mid = (bid + ask) / 2`. Nếu `abs(planned_entry - okx_mid) / okx_mid > max_basis_pct` -> từ chối `REJECTED_BASIS_EXCEEDED` và lưu `signal_price`, `okx_mid`, `basis_pct` vào `execution_decisions.details_json`.

- **`[R6]` Vòng đời Hủy hết hạn 5 nến / `INVALIDATED` ở chế độ `SHADOW` & Điểm nối `engine.py`**:
  - Tạo cấu trúc module:
    - `execution/models.py` (`ExecutionMode`, `IntentStatus`, `InstrumentSpec`, `OrderPlan`)
    - `execution/sizing.py`, `execution/store.py`, `execution/okx_specs.py`, `execution/manager.py`
  - Intent `wait_pullback` được duyệt mang trạng thái `SHADOW_PENDING`; intent `now` được duyệt mang trạng thái `SHADOW_APPROVED`.
  - Qua `ExecutionManager.on_closed_candle(asset, timeframe, candle_ts, latest_advice_validity_status)`:
    - Chống tăng trùng `pending_bars_elapsed` cho cùng `candle_ts` bằng `last_evaluated_candle_ts`.
    - Nếu `latest_advice_validity_status == "INVALIDATED"` -> chuyển `SHADOW_PENDING` sang `CANCELLED_INVALIDATED` và giải phóng slot.
    - Ngược lại tăng `pending_bars_elapsed`; khi `pending_bars_elapsed >= pending_bar_limit` (mặc định 5 từ `TRACK_PENDING_EXPIRY_CANDLES`) -> chuyển sang `CANCELLED_EXPIRED` và giải phóng slot.
    - Tách biệt rõ 2 trạng thái `CANCELLED_INVALIDATED` và `CANCELLED_EXPIRED` (không gộp chung).
  - Trong chế độ `SHADOW` duy nhất, cung cấp hook `on_shadow_track_closed(signal_key, reason)` để giải phóng slot khi track paper kết thúc (tránh kẹt slot khi chạy shadow dài hạn trên server), kèm chú thích rõ Phase 2+ (`TESTNET`/`LIVE`) sẽ không dùng hook này mà dùng fills/reconciliation từ sàn.
  - Nối gọn trong `engine.py` tại `_create_track_and_dispatch_advice` (sau cổng `int(candle_ts) > self._startup_history_cutoff_ts.get((asset, tf), 0)`) và tại luồng nến đóng live trong `IndicatorOrchestrator`.

- **`[R7]` Kill-Switch (`EXECUTION_KILL_SWITCH`)**:
  - Khi kill-switch bật (`True`): mọi intent mới bị từ chối ngay lập tức với `SHADOW_REJECTED` (`reason_code="REJECTED_KILL_SWITCH"`) và không chiếm slot.
  - Kill-switch **tuyệt đối không chặn** `on_closed_candle` hủy các intent `SHADOW_PENDING` đang treo (`CANCELLED_INVALIDATED` / `CANCELLED_EXPIRED` vẫn chạy bình thường và giải phóng slot).

---

## Ngoài phạm vi (Non-Goals)
- Không ký HMAC-SHA256, không gọi private OKX endpoints, không đặt/hủy lệnh thật hay Demo/Testnet trên sàn.
- Không thay đổi giao diện Dashboard Web, không thay đổi format thông báo Discord hiện có.
- Không sửa `X5DCASimulator` hay kế toán paper trong `SignalOutcomeTracker`.
- Không xử lý hồi tố hoặc viết logic suy đoán cho các tổ hợp sự cố đa tầng nằm ngoài `Acceptance Matrix`.

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] `[R1]` Hỗ trợ cấu hình `EXECUTION_MODE` (`OFF` mặc định không chạm DB execution / HTTP; `TESTNET`/`LIVE` fail-closed trả `REJECTED_MODE_NOT_ENABLED`).
- [ ] `[R2]` Tầng SQLite `execution_intents`, `execution_decisions`, `execution_meta` + ràng buộc `UNIQUE(signal_key)` đảm bảo idempotent khi replay/restart.
- [ ] `[R3]` Khóa slot nguyên tử `BEGIN IMMEDIATE` tối đa 1 intent/asset xuyên chiều và khung giờ, tối đa 5 slot, ưu tiên `4h` trước `1h`.
- [ ] `[R4]` Sizing `Decimal` + kiểm tra toàn bộ ladder (Entry + 3 TP + DCA) cho đủ 6 mã OKX SWAP, không sót dust, từ chối tường minh khi không hợp lệ.
- [ ] `[R5]` OKX public spec/ticker client + TTL cache + DI offline test, chặn stale signal / thiếu dữ liệu / basis vượt ngưỡng.
- [ ] `[R6]` Vòng đời `SHADOW_PENDING` tự hủy tách biệt `CANCELLED_EXPIRED` / `CANCELLED_INVALIDATED`, hook `on_shadow_track_closed` và tích hợp tối thiểu vào `engine.py`.
- [ ] `[R7]` `EXECUTION_KILL_SWITCH` chặn intent mới nhưng vẫn cho phép hủy intent đang treo và giải phóng slot.
- [ ] Tạo file test riêng `test_execution_phase1.py` (kèm test tích hợp hook `engine.py` nếu cần) bao phủ `[R1]`..`[R7]`, chạy pass 100%, không để lại `TODO` hay placeholder.
- [ ] Toàn bộ bộ kiểm thử hiện có (`258` tests) + test mới pass 100%.
- [ ] Định dạng & diff sạch (`git diff --check` thoát mã `0`), báo cáo trung thực trong `handoff/REPORT.md`.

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
