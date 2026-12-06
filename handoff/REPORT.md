# REPORT (Executor — Phase 2 Round 4)

## Đã làm
Khắc phục triệt để mục **Major 1 (`[engine.py:10611] [R7] [REGRESSION]`)** từ [handoff/AUDIT.md](file:///d:/project/hosting-Indicator/handoff/AUDIT.md) (Round 3):

1. **Giới hạn nhánh replay nến chưa đồng bộ sang `TESTNET` (`engine.py`)**:
   - Trong `_replay_synced_and_backfill_portfolio()` (`engine.py:10611`): thêm điều kiện `self.execution_manager.is_testnet` cho nhánh `elif` gọi `_sync_execution_after_closed_candle()` khi không có paper track đang hoạt động trong `outcome_tracker._active_tracks`.
   - Đảm bảo `SHADOW` (và `OFF`) giữ nguyên 100% hành vi của Phase 1 (`c23f2c4`), không hết hạn sớm `SHADOW_PENDING` trên các nến chưa đồng bộ; đồng thời `TESTNET` vẫn đồng bộ đầy đủ 5 nến cho `OPEN_ORDER` / `PARTIALLY_FILLED` khi restart.
2. **Test hồi quy trực tiếp qua `_replay_synced_and_backfill_portfolio()` (`test_execution_phase2.py`)**:
   - Bổ sung `test_round4_replay_unsynced_pending_intent_scoped_to_testnet_only`: chạy 5 nến chưa đồng bộ khi không có paper track cho cả 2 mode `SHADOW` (giữ `SHADOW_PENDING`, `pending_bars_elapsed=0`, giữ 1 slot) và `TESTNET` (tăng `pending_bars_elapsed=5`, chuyển `CANCEL_PENDING` -> `CANCELLED_EXPIRED`, giải phóng 0 slot).

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát nhánh anh em `unsynced_live` trong `_process_portfolio_close()` (`engine.py:12780`): chỉ gọi `_run_backfill_and_sync_execution()` khi có paper track trong `_active_tracks`, không gọi nhánh `SHADOW` ngoài paper track.
- Pre-Audit Gate: `python -m pytest -q` pass `295/295`; `git diff --check` thoát mã `0`.

## File đã thay đổi
- `engine.py`
- `test_execution_phase2.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_phase2_r4.md` *(mới)*

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: `295 passed in 101.71s` (258 nền tảng + 27 Phase 1 + 10 Phase 2).
- `git diff --check`: thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Không phát sinh ngoài phạm vi Non-Goals của `handoff/TASK.md`.

## Câu hỏi cho người giám sát
- Không có.
