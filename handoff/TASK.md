# TASK — Chặn Xung Đột Đa Khung & Pre-Check Danh Mục Cho `SignalOutcomeTracker` (`REJECTED_CONCURRENT_SAME_ASSET`)

## Mục tiêu & Phạm vi
- Chấm dứt triệt để tình trạng tạo track `PENDING_ENTRY` trùng lặp gây spam lỗi `"Từ chối mở vị thế khi khớp Entry (REJECTED_CONCURRENT_SAME_ASSET: ...)"`, rác bảng `SignalTracker` và spam cặp tin Discord *Mở lệnh -> Hết hạn*.
- Đồng bộ quy tắc quản trị rủi ro giữa cổng tạo track (`SignalOutcomeTracker`) và máy mô phỏng khớp lệnh (`X5DCASimulator`):
  1. Chặn ngay tại cổng `should_create_track()` / `maybe_create_track()` khi cùng một cặp `(asset, direction)` đang có track active (`PENDING_ENTRY`, `OPEN`, `PARTIAL_TP1`, `PARTIAL_TP2`) ở bất kỳ khung giờ nào (`1h` hoặc `4h`).
  2. Áp dụng pre-check **slot (`MAX_ACTIVE_POSITIONS`)** và **vốn khả dụng (`free_cash`)** trước khi tạo `PENDING_ENTRY` mới.
  3. Ưu tiên xử lý khung **`4h` trước `1h`** tại mọi mốc nến đóng chung và khi giải phóng hàng đợi vốn.
  4. Nếu lớp phòng thủ sâu `sim.open_position()` vẫn trả `None` (`REJECTED_*`), **KHÔNG** phát sự kiện Discord `ORDER_EXPIRED`.

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Single Source of Truth (Eligibility Gate)**: Toàn bộ điều kiện hợp lệ ở cấp portfolio (`[R1]` trùng `(asset, direction)` + `[R2]` đủ slot và vốn) phải nằm trong **một helper dùng chung duy nhất** (ví dụ `SignalOutcomeTracker._check_portfolio_eligibility(asset, timeframe, direction)`), gọi từ `should_create_track()` và được khóa phòng thủ tầng DB trong `maybe_create_track()` — tuyệt đối không copy-paste điều kiện rải rác.
2. **Bảo toàn ngữ nghĩa `TIMEFRAME_ORDER`**: Giữ nguyên `TIMEFRAME_ORDER = {"1h": 1, "4h": 2}` phục vụ `ConfluenceDecisionEngine._get_relative_tf_label()`. Tách riêng hằng/helper ưu tiên xử lý portfolio (ví dụ `TRACKER_TF_PRIORITY = {"4h": 1, "1h": 2}` và `_tracker_tf_rank(tf)`) dùng đồng nhất cho mọi điểm sắp xếp `sync_items`, `ordered_tracker_items`, `step_items_sorted`, `unsynced_live`, `_pending_advice_inserts` và `_flush_deferred_capital_entries()`.
3. **Bảo toàn schema SQLite & dữ liệu lịch sử server**: Không thay đổi schema DB, không xóa/ẩn hay migrate phá hủy các dòng `EXPIRED` / `REJECTED_*` cũ đang lưu trên server. Không sửa file `x5dca_simulation.py`.

---

## Yêu cầu chi tiết
- **`[R1]` Chặn xung đột đa khung cùng `(asset, direction)` tại cổng Tracker (`engine.py`)**:
  - Track đang active thuộc các trạng thái `_ACTIVE_TRACK_STATUSES = ("PENDING_ENTRY", "OPEN", "PARTIAL_TP1", "PARTIAL_TP2")`.
  - Khi `(asset, direction)` đã có ít nhất 1 track active trên bất kỳ khung giờ nào khác (vd đã có `ETH 4h SELL` ở `OPEN` hoặc `PENDING_ENTRY`, nay nhận advice `ETH 1h SELL`), `should_create_track()` trả về `False` và `maybe_create_track()` trả về `None` (`_stream_create_status[(asset, timeframe)] = "skipped"`), ghi log rõ nguyên nhân skip, không insert vào SQLite và không gọi `dispatch_advice_alert()`.
  - Bảo toàn check phòng thủ trực tiếp trên SQLite bên trong `maybe_create_track()` (`WHERE asset = ? AND direction = ? AND status IN (...) LIMIT 1`) để chặn kể cả trường hợp bất đồng bộ cache `_active_tracks`.
  - Trường hợp **ngược chiều** trên cùng `asset` (vd `OPEN BUY` trên `4h`, phát sinh `SELL` trên `1h`) **vẫn được phép** tạo track (khớp đúng luật `open_position()` trong `x5dca_simulation.py`) nếu thỏa `[R2]`.

- **`[R2]` Pre-check giới hạn slot (`MAX_ACTIVE_POSITIONS`) & vốn (`free_cash`) trước khi tạo `PENDING_ENTRY` (`engine.py`)**:
  - Đếm số track đang chiếm chỗ từ `_active_tracks`: `reserved_slots = count(OPEN, PARTIAL_TP1, PARTIAL_TP2, PENDING_ENTRY)`.
  - Nếu `reserved_slots >= sim_cfg.MAX_ACTIVE_POSITIONS`: từ chối tạo track mới (`should_create_track() -> False`, `maybe_create_track() -> None`).
  - Tính vốn giữ chỗ mỗi lệnh: `fixed_margin = INITIAL_EQUITY * INITIAL_MARGIN_PCT`, `req_cash = fixed_margin + fixed_margin * LEVERAGE * TAKER_FEE`. Số lượng track đang chờ `pending_cnt = count(PENDING_ENTRY)`.
  - Vốn khả dụng sau giữ chỗ = `float(self.free_cash) - pending_cnt * req_cash`. Nếu `< req_cash`: từ chối tạo track mới tại cổng Tracker.

- **`[R3]` Ưu tiên khung `4h` trước `1h` tại các mốc đóng chung (`engine.py`)**:
  - Định nghĩa `TRACKER_TF_PRIORITY = {"4h": 1, "1h": 2}` + helper `_tracker_tf_rank(tf)`.
  - Áp dụng đồng nhất `_tracker_tf_rank` (giữ `TIMEFRAME_ORDER` nguyên vẹn cho `ConfluenceDecisionEngine`) tại:
    - `_replay_synced_and_backfill_portfolio()` (`sync_items`, `ordered_tracker_items`, thứ tự khung trong `_pending_advice_inserts`),
    - `_process_portfolio_close()` (`step_items_sorted`, `unsynced_live`),
    - `_flush_deferred_capital_entries()`.
  - Bảo đảm khi cả `4h` và `1h` của cùng `asset` cùng phát sinh tín hiệu cùng chiều ở mốc đóng chung (`00:00`, `04:00`, `08:00`, `12:00`, `16:00`, `20:00 UTC`), track `4h` luôn được tạo/khớp trước và track `1h` bị `[R1]` chặn sạch.

- **`[R4]` Không bắn `ORDER_EXPIRED` khi lớp phòng thủ `sim.open_position()` từ chối (`engine.py`)**:
  - Giữ nguyên lời gọi `sim.open_position()` bên trong `process_closed_candle()` làm lớp phòng thủ sâu (defense-in-depth).
  - Nếu `pos is None` (`REJECTED_*`): vẫn đóng track thành `EXPIRED` với `result_note = f"Từ chối mở vị thế khi khớp Entry ({reason_code})."` và persist an toàn qua `_commit_or_rollback(finish=True, persist_free_cash=False)`, nhưng **gán `self._last_lifecycle_events = []`** (tuyệt đối không gọi `_commit_pending_expired()`) để không gửi thông báo Discord `ORDER_EXPIRED`.
  - Lệnh chờ bị hết hạn tự nhiên (`pending_bars_elapsed >= pending_limit`) hoặc bị `INVALIDATED` trước khi khớp vẫn phát `ORDER_EXPIRED` như bình thường.

- **`[R5]` Unit & Integration Tests (`test_engine.py`)**:
  - Test `[R1]`: `ETH 4h SELL` ở trạng thái `OPEN` hoặc `PENDING_ENTRY` -> `ETH 1h SELL` bị chặn tại `maybe_create_track()` (`None`, 0 dòng mới trong DB, 0 cảnh báo Discord), kiểm tra cả lớp chặn SQLite fallback và cho phép ngược chiều (`BUY` khi đang có `SELL`).
  - Test `[R2]`: Đủ 5 vị thế active (`OPEN` + `PENDING_ENTRY`) hoặc thiếu `free_cash` sau trừ giữ chỗ `PENDING_ENTRY` -> từ chối tạo track thứ 6 / thiếu vốn ngay tại cổng `maybe_create_track()`.
  - Test `[R3]`: Chạy `_process_portfolio_close` và `_replay_synced_and_backfill_portfolio` tại nến đóng chung `4h` + `1h` với tín hiệu cùng chiều -> chỉ tạo track `4h`, `1h` không tạo dòng rác; đồng thời xác nhận `ConfluenceDecisionEngine._get_relative_tf_label()` giữ nguyên câu mô tả `4 giờ (dài hạn hơn)` / `1 giờ (ngắn hạn hơn)`.
  - Test `[R4]`: Kích hoạt phòng thủ `sim.open_position() -> None` (track pre-seeded trong DB bị từ chối khi khớp) -> xác nhận track chuyển `EXPIRED` với note `REJECTED_*`, `consume_lifecycle_events() == []`, 0 HTTP POST tới `TestServer` Discord; trong khi timeout 5 nến và `INVALIDATED` vẫn phát `ORDER_EXPIRED`.
  - **Cập nhật các test cũ chịu tác động trực tiếp từ cổng `[R1]`/`[R2]` trong `test_engine.py`** (giữ nguyên ý đồ test gốc mà vẫn kiểm chứng đúng luật mới):
    - `test_engine.py:10231-10259`: tách rõ kiểm chứng (a) `maybe_create_track()` chặn ngay tại cổng và (b) track pre-seeded khi bị `sim.open_position() -> None` vẫn chuyển `EXPIRED` với `REJECTED_*` và không phát `ORDER_EXPIRED`.
    - `test_engine.py:10808-10881` (`_run_shared_close`, `_run_unsynced_vs_sync`) và `test_engine.py:12961, 13047`: cập nhật cách seed track chờ (`PENDING_ENTRY` hợp lệ trước khi đóng slot hoặc khác chiều / qua helper DB của tracker) để giữ nguyên kiểm thử thứ tự Pass 3a trước Pass 3b và giải phóng vốn Yahoo muộn.

---

## Ngoài phạm vi (Non-Goals)
- Không sửa logic hay luật giao dịch bên trong `x5dca_simulation.py`.
- Không chạy script xóa, ẩn hoặc sửa các dòng lịch sử `REJECTED_*` cũ trong SQLite trên server.
- Không thay đổi giao diện Web Dashboard (`HTML_DASHBOARD`) hoặc logic phân tích `ConfluenceDecisionEngine` ngoài phạm vi Tracker gate & priority sort.

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] `[R1]..[R5]` hoàn tất sạch, không để lại `TODO` hay placeholder.
- [ ] Toàn bộ test suite (`python -m pytest -q`, `python -m pytest test_x5dca_simulation.py -q`) pass 100%, không làm hỏng test hồi quy cũ.
- [ ] `git diff --check` thoát mã `0`, báo cáo trung thực trong `handoff/REPORT.md`.

---

## Ràng buộc an toàn
- **TUYỆT ĐỐI KHÔNG** sửa `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, `x5dca_simulation.py`.
- **TUYỆT ĐỐI KHÔNG** đọc, in, log hoặc commit `.env` hay secret thật. Không chạy lệnh phá hủy hoặc `git push`.

---

## Lệnh kiểm tra bắt buộc trước khi nộp `handoff/REPORT.md`
```bash
python -m pytest -q
python -m pytest test_x5dca_simulation.py -q
git diff --check
git status --porcelain
```

---

## Chính sách Hội tụ (Convergence & Severity Policy)
- Áp dụng **Severity Rubric** và **Two-Phase Audit (`DISCOVERY` → `CONVERGENCE`)** trong `AGENTS.md`.
- Mọi edge-case tổ hợp nằm ngoài `[R1]..[R5]` và `Acceptance Matrix` đưa vào **Deferred Backlog**, không gắn nhãn `Major`.
