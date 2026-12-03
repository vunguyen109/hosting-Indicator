# REPORT (Executor) — Chặn Xung Đột Đa Khung & Pre-Check Danh Mục (`REJECTED_CONCURRENT_SAME_ASSET`) — Round 1

## Đã làm
- **`[R1]` Chặn xung đột đa khung cùng `(asset, direction)` tại cổng Tracker (`engine.py`)**:
  - Định nghĩa `_ACTIVE_TRACK_STATUSES = ("pending_entry", "open", "partial_tp1", "partial_tp2")` và helper Single Source of Truth `SignalOutcomeTracker._check_portfolio_eligibility(asset, timeframe, direction)`.
  - Gọi helper từ `should_create_track()`: chặn tạo track mới nếu cùng `(asset, direction)` đã có bất kỳ track nào thuộc `_ACTIVE_TRACK_STATUSES` trên bất kỳ khung giờ nào (`REJECTED_CONCURRENT_SAME_ASSET`). Trường hợp ngược chiều vẫn được phép nếu thỏa `[R2]`.
  - Bổ sung truy vấn phòng thủ trực tiếp trên SQLite (`WHERE asset = ? AND direction = ? AND status IN (...) LIMIT 1`) bên trong `maybe_create_track()` để chặn ngay cả khi cache `_active_tracks` chưa đồng bộ.
- **`[R2]` Pre-check giới hạn slot (`MAX_ACTIVE_POSITIONS`) & vốn (`free_cash`) (`engine.py`)**:
  - Bên trong `_check_portfolio_eligibility()`: tính `reserved_slots` gồm cả vị thế đang mở lẫn `PENDING_ENTRY`, từ chối khi `reserved_slots >= MAX_ACTIVE_POSITIONS` (`REJECTED_SLOT_LIMIT`).
  - Tính `req_cash = fixed_margin + fixed_margin * LEVERAGE * TAKER_FEE`, kiểm tra `float(self.free_cash) - pending_cnt * req_cash < req_cash` (`REJECTED_INSUFFICIENT_FUNDS`).
- **`[R3]` Ưu tiên khung `4h` trước `1h` tại các mốc đóng chung (`engine.py`)**:
  - Giữ nguyên hoàn toàn `TIMEFRAME_ORDER = {"1h": 1, "4h": 2}` cho `ConfluenceDecisionEngine._get_relative_tf_label()`.
  - Bổ sung `TRACKER_TF_PRIORITY = {"4h": 1, "1h": 2}` và `_tracker_tf_rank(tf)` dùng đồng nhất tại mọi vòng lặp portfolio/replay/deferred: `_replay_synced_and_backfill_portfolio()` (sắp xếp `ordered_asset_tfs`, `sync_items`, `ordered_tracker_items`), `_flush_deferred_capital_entries()`, `_process_portfolio_close()` (sắp xếp `due_tfs`, `step_items_sorted`, `unsynced_live`).
  - Đồng bộ nhánh `tail_only` trong `_replay_synced_and_backfill_portfolio()` bằng `peer_cutoff = min(non_tail_starts)` (khi `not has_empty_peer`) để khớp chính xác với `boot_cutoff` của `_process_portfolio_close()` giữa các chế độ `restart`/`reload` và `poll`/`recovery`.
- **`[R4]` Không bắn Discord `ORDER_EXPIRED` khi lớp phòng thủ `sim.open_position()` từ chối (`engine.py`)**:
  - Giữ nguyên `sim.open_position()` trong `process_closed_candle()` làm defense-in-depth. Khi `pos is None`, vẫn đóng track `EXPIRED` với note `Từ chối mở vị thế khi khớp Entry ({reason_code}).` nhưng gán `self._last_lifecycle_events = []` và gọi `_commit_or_rollback(finish=True, persist_free_cash=False)` thay vì `_commit_pending_expired()`.
  - Bảo toàn nguyên vẹn `ORDER_EXPIRED` cho lệnh chờ hết hạn 5 nến hoặc bị `INVALIDATED`.
- **`[R5]` Cập nhật test hồi quy & bổ sung suite mới (`test_engine.py`)**:
  - Thêm `_seed_legacy_pending_track()` phục vụ các test mô phỏng track pending tồn đọng trước khi áp gate mới hoặc test thứ tự Pass 3a trước Pass 3b.
  - Cập nhật các cụm test cũ bị tác động trực tiếp (`TestRound29`, `TestRound30` Sub-case B, `TestRound31` dùng truy vấn đa khung `WHERE asset='XAU'`; `test_r6_2`, `test_r6_10`, `test_r6_14`, `_run_shared_close`, `_run_unsynced_vs_sync` và hai ca late-Yahoo kiểm chứng cổng chặn `[R1]`/`[R2]` + tiếp tục verify Pass 3a/3b parity qua `_seed_legacy_pending_track()`).
  - Bổ sung `TestPortfolioConflictAndSlotPrecheck` với 4 test toàn diện (`test_r1_*`, `test_r2_*`, `test_r3_*`, `test_r4_*`) bao gồm `TestServer` mock HTTP thật.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát toàn bộ điểm gọi `TIMEFRAME_ORDER` trong `engine.py`: chỉ còn định nghĩa ở `CONFIG`/`TIMEFRAME_ORDER` và `ConfluenceDecisionEngine._get_relative_tf_label()`; tất cả luồng phân bổ portfolio/replay/deferred/unsynced đều dùng `_tracker_tf_rank`.
- Rà soát cả hai đường chạy `_init_buffers()`/`reload_asset_buffers()` (`_replay_synced_and_backfill_portfolio`) và live poll (`_process_portfolio_close`) đạt kết quả khớp nhau qua `TestRound29`, `TestRound30`, `TestRound31` và `TestPortfolioConflictAndSlotPrecheck.test_r3_*`.
- Đã pass Pre-Audit Gate trước khi commit (`255 passed` toàn suite, `13 passed` simulation, `git diff --check` thoát mã `0`).

## File đã thay đổi
- `engine.py`: Thêm `TRACKER_TF_PRIORITY`, `_tracker_tf_rank`, `_check_portfolio_eligibility`, DB defense-in-depth trong `maybe_create_track`, tắt `ORDER_EXPIRED` khi `open_position() -> None`, cập nhật `_tracker_tf_rank` và đồng bộ `peer_cutoff` cho `tail_only`.
- `test_engine.py`: Thêm `_seed_legacy_pending_track`, cập nhật các test cũ chịu tác động trực tiếp từ `[R1]`–`[R3]` và bổ sung `TestPortfolioConflictAndSlotPrecheck`.

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m py_compile engine.py test_engine.py` -> thoát mã `0`.
- `python -m pytest -q` -> **255 passed in 87.30s (0:01:27)** (242 test từ `test_engine.py` + 13 test từ `test_x5dca_simulation.py`).
- `python -m pytest test_x5dca_simulation.py -q` -> **13 passed in 0.04s**.
- `git diff --check -- engine.py test_engine.py` -> thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Không có. Không chỉnh sửa `x5dca_simulation.py`, schema SQLite hay dữ liệu lịch sử DB cũ trên server theo đúng `Non-Goals`.

## Câu hỏi cho người giám sát
- Không có.
