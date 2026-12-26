# REPORT (Executor)

## Đã làm (Khắc phục toàn bộ 7 Major từ Round 2 `04bf33c`)
- **Major 1 (`execution/manager.py`, `[R2, REGRESSION]`)**: Khôi phục lời gọi `self._verify_db_owner_for_hook()` trong `get_live_dashboard_snapshot()`. Trong `get_status_summary()`, tách helper dùng chung `_summary_unavailable()` (đặt `open_positions_count`, `non_usdt_positions_count`, `open_orders_count` về `None` cùng `summary_available=False`) và kiểm tra đồng nhất `self.store.read_dashboard_snapshot_ro(self.config.mode.value)` khi `self.is_exchange_mode`, đảm bảo `/api/snapshot` và `/api/performance` cùng fail-closed trên DB thiếu/sai owner (giữ nguyên chính sách nhận DB cũ lúc startup). Đồng thời bổ sung `last_balance_sync_ts`, `balance_stale`, `non_usdt_positions`, `non_usdt_positions_count`, `partial_closed_positions` vào `_degraded_payload()` để khớp schema trả về.
- **Major 2 (`execution/manager.py`, `engine.py`, `[R2, R3]`)**: Tách bạch `be_sl_verified` / `be_sl_active` (chỉ `True` khi tồn tại lệnh conditional `BE_SL` khớp signal/hợp đồng/phía với `trigger_px` thực trên OKX), `be_sl_price` (lấy từ `trigger_px` sống trên sàn) và `be_sl_planned_price` (giá lưu trong DB nếu chưa xác minh trên sàn). `renderLiveOpenPositions()` hiển thị xanh `🛡️` chỉ khi `be_sl_verified && be_sl_price`, hiển thị cảnh báo hổ phách `⚠️ Chưa xác minh (DB: ...)` khi chỉ có `be_sl_planned_price`, còn lại hiển thị `Chưa bật`.
- **Major 3 (`execution/manager.py`, `engine.py`, `[R2, R3, REGRESSION]`)**: Bổ sung `non_usdt_positions_count` trong cả `get_status_summary()` và `get_live_dashboard_snapshot()`. Thêm `#liveNonUsdtNotice` trong `#liveOpenPositionsSection` và cập nhật bộ đếm/thông báo trạng thái trống khi `non_usdt_positions.length > 0`, hiển thị rõ mã `inst_id`, đơn vị và trạng thái `DRIFT/ngoài phạm vi USDT` mà vẫn giữ tách biệt hoàn toàn khỏi KPI USDT và logic chặn giao dịch.
- **Major 4 (`execution/manager.py`, `engine.py`, `[R2, R3]`)**: Thêm `_last_balance_sync_ts` và `_balance_stale`. Khi `get_balance("USDT")` lỗi/timeout: đặt `_balance_stale = True`, **không** cập nhật `_last_balance_sync_ts`, giữ nguyên `_last_in_use_margin_usdt` trước đó (chỉ fallback `sum_margin` nếu chưa từng có giá trị), vẫn cập nhật vị thế/lệnh/UPL bình thường. Expose cả hai trường ở `get_status_summary()`, `wallet`, và `get_live_dashboard_snapshot()`. `renderExecutionSummary()` và `renderAccountWalletSummary()` hiển thị cảnh báo `⚠️ Số dư cũ` kèm mốc thời gian đồng bộ ví thành công gần nhất.
- **Major 5 (`engine.py`, `[R3]`)**: Tách riêng `#livePerfErrorBanner` khỏi `#liveDriftAlert` để `applyPerformanceViewMode()` (được gọi từ `updateDashboard()`) không xóa banner lỗi `503` khi `halted_assets` rỗng. `renderPerformanceUnavailable()` xóa/đặt `--` cho toàn bộ KPI theo bộ lọc, `sampleWarningBadge`, `perfLastUpdated`, `#equitySvg`, `#liveNonUsdtNotice` và các dòng/bộ đếm bảng (không đụng KPI ví do `execution_summary` quản lý), đồng thời giữ nguyên danh sách `halted_assets` từ `cachedSnapshot.execution_summary` khi vẽ `#liveDriftAlert`. `renderPerformance()` ẩn `#livePerfErrorBanner` khi nhận phản hồi `200` trở lại.
- **Major 6 (`engine.py`, `[R3, Invariant 4]`)**: Escape HTML (`escapeHtml()`) cho `assetName` trong bảng chỉ báo, toàn bộ 4 banner `validity.reason` và `newZoneStr`, đồng thời chuẩn hóa `cumulative_r` trong SVG Paper thành số hữu hạn (`safeR`).
- **Major 7 (`test_execution_phase5_dashboard.py`, `[R4, REGRESSION]`)**: Khôi phục kiểm tra `node --check -` qua stdin; khôi phục ca lọc `get_live_dashboard_snapshot(asset="ETH", direction="BUY")` trên mẫu nhiều tài sản (kiểm tra vị thế, lệnh con, lịch sử đóng và KPI); bổ sung kiểm tra giữ cache `closed_positions` ngay sau timeout, fault injection cho `GET:/api/v5/account/balance` xác nhận `balance_stale=True` và giữ nguyên `last_balance_sync_ts` (bổ sung `_pop_fault` cho nhánh mock balance và lấy `ok_bal_ts` ngay trước bước tăng đồng hồ), xác nhận `be_sl_verified=False` cho DB-only vs override `trigger_px="1510"`, khôi phục assertion `halted_assets`, kiểm tra trực tiếp `get_live_dashboard_snapshot()` ở LIVE chưa armed và tính nhất quán `/api/snapshot` + `/api/performance` trên DB chưa có owner; mở rộng Node DOM harness kiểm tra XSS tên tài sản lạ, `validity.reason`, `cumulative_r` Paper SVG, nhãn BE SL chưa xác minh, cảnh báo non-USDT, và hành vi `503` xóa KPI/timestamp/rows + giữ `#livePerfErrorBanner` qua `applyPerformanceViewMode()` + phục hồi `200`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã rà soát đồng bộ kiểm tra quyền sở hữu DB giữa `get_status_summary()` (`/api/snapshot`) và `get_live_dashboard_snapshot()` (`/api/performance`) qua `_verify_db_owner_for_hook()` + `read_dashboard_snapshot_ro(self.config.mode.value)`, và dùng chung helper `_summary_unavailable()`.
- Đã rà soát đồng bộ các trường `last_balance_sync_ts`, `balance_stale`, `non_usdt_positions_count` giữa `get_status_summary()`, `wallet`, `_degraded_payload()`, `get_live_dashboard_snapshot()`, `renderExecutionSummary()`, và `renderAccountWalletSummary()`.
- Đã rà soát đồng bộ vòng đời `#livePerfErrorBanner` và `#liveDriftAlert` trong `applyPerformanceViewMode()`, `renderPerformanceUnavailable()`, và `renderPerformance()`.
- Pre-Audit Gate: `python -m pytest -q` đạt `337 passed in 134.46s`, `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` thoát mã `0`.

## File đã thay đổi
- `execution/manager.py`
- `engine.py`
- `test_execution_phase5_dashboard.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q test_execution_phase5_dashboard.py` → `5 passed in 5.54s`.
- `python -m pytest -q` → `337 passed in 134.46s (0:02:14)` (exit code `0`, `0 failed`, `0 skipped`).
- `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` → exit code `0` (chỉ có cảnh báo LF/CRLF của Git trên Windows).

## Chưa làm / hạn chế / chưa test
- Giữ nguyên mục Deferred Backlog từ Round 1/2 (truy vấn SQL có giới hạn khi lịch sử rất lớn).
- Không sửa `.env`, `PROJECT_ARCHITECTURE.md`, `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, schema/migration DB; chưa chạy `git push`.

## Câu hỏi cho người giám sát
- Không có.
