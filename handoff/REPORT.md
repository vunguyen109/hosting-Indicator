# REPORT (Executor)

## Đã làm (Khắc phục toàn bộ 13 Major + 1 Minor từ Round 1 `02846f1`)
- **Major 1 (`execution/okx_private.py`, `[R1]`)**: Trong `get_positions_history()`, ánh xạ lỗi `resp.transport_error and resp.msg == "MALFORMED_OKX_DATA"` từ `_request()` sang `_invalid_envelope(resp.http_status, "INVALID_POSITIONS_HISTORY_DATA")` (giữ nguyên HTTP status và các lỗi vận chuyển khác).
- **Major 2 (`execution/okx_private.py`, `execution/manager.py`, `[R1, Invariant 4]`)**: Redact trực tiếp trường `code` trong `_request()` và redact toàn bộ chuỗi `code=... msg=...` trước khi log cảnh báo trong `_reconcile_exchange_locked()` (cả balance và positions-history).
- **Major 3 (`execution/manager.py`, `[R2]`)**: Tách `_last_pos_history_attempt_ts` / `_pos_history_attempted_once` khỏi `_last_pos_history_fetch_ts`; ghi nhận mốc thử **trước khi `await`**, tránh storm khi lỗi/timeout nhưng vẫn cho `closed_positions > 0` gọi làm mới ngay và giữ cache cũ khi lỗi.
- **Major 4 (`execution/manager.py`, `[R2]`)**: `_extract_usdt_frozen_bal()` chỉ đọc `frozenBal` (chấp nhận mọi giá trị hữu hạn `>= 0` kể cả `0`, không rơi sang `imr`/`ordFrozen`); publish cache vị thế/lệnh/margin/UPL cùng `_last_reconcile_ts` sau khi xử lý xong `get_balance("USDT")` để tránh ghép số dư cũ với mốc thời gian mới.
- **Major 5 (`execution/store.py`, `[R2]`)**: `_connect_readonly()` kiểm tra sự tồn tại `-wal`/`-shm`; khi không có sidecar thì mở `?mode=ro&immutable=1` để tuyệt đối không tạo file phụ trên DB WAL đã đóng sạch; khi có sidecar thì mở `?mode=ro` để thấy đầy đủ bản ghi WAL đã commit. Bọc `self._lock` cho tất cả các hàm đọc `_ro`, `check_mode_owner`, `check_slot_conflict`, và `has_active_asset_slot`.
- **Major 6 (`execution/store.py`, `execution/manager.py`, `[R2]`)**: Thêm `ExecutionStore.read_dashboard_snapshot_ro(expected_mode)` yêu cầu dòng `execution_owner_mode` hiện hữu và khớp đúng `expected_mode` trong **cùng 1 phiên đọc**. `get_live_dashboard_snapshot()` dùng hàm này và trả payload degraded (`summary_available=False` → HTTP `503`) với DB chưa có owner hoặc sai owner, giữ nguyên chính sách nhận DB cũ lúc startup.
- **Major 7 (`execution/manager.py`, `[R2]`)**: Đối chiếu vị thế mở với `ENTRY` order thực (`inst_id`, `td_mode/mgn_mode`, `pos_side/side`, `net_filled > 0`, loại trừ `CANCEL_PENDING` chưa khớp). Chỉ gắn `TP*`/`BE_SL` đúng `signal_key` và `pos_side`. Xác định `direction_hint` cho lệnh con theo intent cha / `pos_side` / `reduce_only` (hỗ trợ đúng hedge-mode `posSide=long, reduceOnly=false`).
- **Major 8 (`execution/manager.py`, `[R2]`)**: Thêm `_is_usdt_margined_swap(inst_id, ccy)`; giữ nguyên `inst_id` thay vì cắt thành base asset cho non-USDT; tách `non_usdt_positions` khỏi tổng margin/UPL/KPI USDT; phân loại chính xác mã `type` của OKX V5 `positions-history` (`1=partial`, `2=close`, `3=liquidated`, `4=partial_liquidated`, `5=partial_adl`, `6=adl`; chỉ tính `is_full_close` vào `closed_positions`, ghép `CLOSED_EXCHANGE` và KPI).
- **Major 9 (`execution/manager.py`, `[R2]`)**: `total_fees_paid` chỉ cộng phần `fee`/`fundingFee` âm (giữ nguyên dấu cho `net_fees_usdt`, hoàn phí dương không làm tăng tổng phí đã trả). `entry_fill_rate_pct` chỉ lấy mẫu số từ các intent có `ENTRY` order thực (loại `REJECTED_SET_LEVERAGE_FAILED`) và tính cả lệnh khớp một phần (`filled_sz > 0`).
- **Major 10 (`engine.py`, `[R3, R4, REGRESSION]`)**: Trong `/api/snapshot` ở chế độ `LIVE`/`TESTNET`, trả `tracker_summary = None` và `active_tracks = []` (không query Paper). Ngoài exchange mode, khôi phục mặc định/fallback `limit=20` cho `/api/performance`.
- **Major 11 (`engine.py`, `[R3]`)**: Tách `applyPerformanceViewMode()` gọi ngay từ `updateDashboard()` lẫn `renderPerformance()`; ở exchange mode **không** gọi `renderAccountWalletSummary()` từ `/api/performance` để phản hồi đến muộn không ghi đè `execution_summary`; xử lý payload HTTP `503` trong `fetchPerformanceData()` bằng `renderPerformanceUnavailable()` để xóa dữ liệu cũ, hiện lỗi và tự phục hồi khi nhận HTTP `200`.
- **Major 12 (`engine.py`, `[R3, Invariant 4]`)**: Escape HTML (`escapeHtml()`) cho mọi trường động còn lại trong Signals Feed, Advice Card (label, TP row, `data-raw` copy button, reasoning) và bảng Paper (`created_at_str`, `asset`, `timeframe`, `direction`, `confidence`, `result_note`, `status label`).
- **Minor (`engine.py`, `[R3]`)**: Chú thích Win Rate ở exchange mode dùng mẫu số `closed_count` thay vì `win_count + loss_count`.
- **Major 13 (`test_execution_phase5_dashboard.py`, `[R4]`)**: Mở rộng bộ test lên 5 test bao phủ đầy đủ: exact `INVALID_POSITIONS_HISTORY_DATA`, redaction HTTP 200 trong cả `code`/`msg` và log, throttle timeout tại t+60s/t+61s & refresh ngay khi `closed_positions > 0`, `frozenBal="0"` & fallback USDT margin (bỏ qua `imr`/`ordFrozen`), loại `BTC-USD-SWAP` và `type` `1/4/5`, hoàn phí dương, `REJECTED_SET_LEVERAGE_FAILED`, lọc `timeframe=4h`, kiểm tra sidecar WAL đóng & đọc WAL sống, matching nghiêm ngặt LONG/SHORT/CANCEL_PENDING/hedge-mode, 2 endpoint LIVE trả 0 dòng Paper & `OFF` mặc định `limit=20`, DB khác owner thật + DB chưa owner có `CLOSED_EXCHANGE` trả `503`, và Node DOM harness kiểm tra XSS, 503 recovery, stale wallet protection, và nhãn lệnh hòa.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã rà soát đồng bộ toàn bộ hàm đọc DB (`check_mode_owner`, `check_slot_conflict`, `has_active_asset_slot`, `list_*_ro`, `read_dashboard_snapshot_ro`) qua `_connect_readonly()` + `self._lock`.
- Đã rà soát đồng bộ `/api/snapshot` và `/api/performance` + client JS (`updateDashboard`, `fetchPerformanceData`, `renderPerformance`, `applyPerformanceViewMode`, `renderPerformanceUnavailable`).
- Pre-Audit Gate: `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` trả mã `0`; `test_execution_phase5_dashboard.py` pass `5/5`; full `python -m pytest -q` chạy `336 passed, 1 flaky timing failure` (`TestRound20AuditFixes.test_round20_major2_nonblocking_staggered_assets_and_zero_spin_same_stream`, file không đụng tới trong Phase 5) và re-run ngay lập tức đạt `1 passed in 0.81s`.

## File đã thay đổi
- `execution/okx_private.py`
- `execution/store.py`
- `execution/manager.py`
- `engine.py`
- `test_execution_phase5_dashboard.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q test_execution_phase5_dashboard.py` → `5 passed in 3.82s`.
- `python -m pytest -q` → `336 passed, 1 failed` (`test_round20_major2_nonblocking_staggered_assets_and_zero_spin_same_stream`, asyncio 80ms timing flake).
- `python -m pytest -q test_engine.py -k test_round20_major2_nonblocking_staggered_assets_and_zero_spin_same_stream` → `1 passed in 0.81s`.
- `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` → exit code `0`.

## Chưa làm / hạn chế / chưa test
- Giữ nguyên mục Deferred Backlog từ Round 1 (truy vấn SQL có giới hạn khi lịch sử rất lớn).
- Không sửa `.env`, `PROJECT_ARCHITECTURE.md`, `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, schema/migration DB; chưa chạy `git push`.

## Câu hỏi cho người giám sát
- Không có.
