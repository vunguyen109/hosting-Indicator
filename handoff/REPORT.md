# REPORT (Executor)

## Đã làm (Round 2 — Khắc phục 8 `Major` & 2 `Minor` từ Codex Audit Round 1 `9ffe0ae`)
- **Major 1 (`execution/store.py`, `execution/manager.py`, `engine.py`)**:
  - Thêm `_connect_readonly()`, `_table_exists_ro()`, `_inspect_owner_rows()`, `check_mode_owner()`, và `claim_mode_owner()` dùng khóa `execution_owner_mode` trong `execution_meta` hiện có (không đổi schema DB).
  - Trong `ExecutionManager.__init__()`: kiểm tra read-only `check_mode_owner(mode)`, từ chối (`_db_owner_ok = False`, `REJECTED_DB_MODE_MISMATCH`, `reconcile_on_startup() -> False`) nếu DB thuộc mode khác hoặc chứa active/unowned rows xung đột; vẫn cho phép nâng cấp legacy DB có `SHADOW_CLOSED` lịch sử sang `TESTNET` (nhưng `LIVE` vẫn từ chối nếu có bất kỳ exchange intent nào chưa gắn `owner_mode='LIVE'`).
  - Trong `engine.py`: tách mặc định `EXECUTION_DB_PATH` theo mode khi không cấu hình tường minh (`*_testnet.db`, `*_live.db`; giữ `SHADOW` fallback về `tracker_db` cho `test_major7`).
  - `has_active_asset_slot()` chỉ đếm trạng thái thuộc đúng mode (`_active_mode_slot_statuses()`).
- **Major 2 (`execution/manager.py`)**:
  - Luôn lấy đúng 1 snapshot `get_balance("USDT")` cho mỗi entry đủ điều kiện ở **mọi `is_exchange_mode`** (`LIVE` và `TESTNET`, kể cả khi `dynamic_equity=False` và `min_equity_usdt=0`); `dynamic_equity` chỉ chọn nguồn vốn tính kích thước (`exchange_live` vs `config_fixed`).
  - Guard 2 (Step 4 reconcile) luôn cập nhật `_last_avail_usdt` / `_last_equity_usdt` / `_equity_floor_breached` cho cả `TESTNET` và `LIVE`.
- **Major 3 (`execution/models.py`, `execution/__init__.py`, `execution/manager.py`, `execution/position_manager.py`)**:
  - Tách SSOT `is_equity_floor_breached(equity_usdt, min_equity_usdt)` dùng `<=` (`min_equity_usdt > 0 and equity_usdt <= min_equity_usdt`) áp dụng đồng bộ cả 3 nơi (reconcile telemetry, pre-entry, DCA) và cập nhật log `<=` / phục hồi `>`.
- **Major 4 (`execution/manager.py`)**:
  - Kiểm tra `"acctLv" in cfg_row` tường minh: `TESTNET` chỉ bỏ qua khi thiếu khóa hẳn; nếu khóa hiện diện với giá trị `""`, `null`, `0`, `"1"`, `False` đều từ chối khởi động.
- **Major 5 (`engine.py`)**:
  - Thêm `entry_marks_override` vào `SignalOutcomeTracker.process_closed_candle()`, chụp chung `replay_step_open_marks` / `live_step_open_marks` / `deferred_open_marks` **trước** Pass 3a tại mỗi `ts_step`, và chỉ cập nhật `actual_entry` thực của lệnh khớp trong Pass 3b (zero-lookahead giữa các tài sản cùng nến, giữ tương thích stub tracker trong test qua `getattr(..., "_latest_mark_prices", None)`).
- **Major 6 (`execution/store.py`, `execution/manager.py`)**:
  - Thêm read-only `check_slot_conflict()` chạy **trước HTTP** (`get_spec`/`get_ticker`/`get_balance`) ở `is_exchange_mode` (sau idempotency, `stale_sec`, `planned_entry`), giữ nguyên kiểm tra nguyên tử khi ghi DB.
- **Major 7 (`execution/store.py`, `execution/manager.py`)**:
  - `has_active_asset_slot()` dùng `_connect_readonly()` (`file:...?mode=ro`, `uri=True`), không tạo file/thư mục, không đặt WAL hay upsert `execution_meta`; nếu DB lỗi/corrupt thì `ExecutionManager.has_active_asset_slot()` log `WARNING` và trả `True` (fail-closed).
- **Major 8 (`execution/models.py`)**:
  - Parse `x5_max_pos = max(1, _parse_int(c.get("X5DCA_MAX_ACTIVE_POSITIONS", 5), 5))` trước và dùng làm fallback cho `EXECUTION_MAX_ACTIVE_POSITIONS` khi sai định dạng (thay vì mặc định cứng `5`).
- **Minor 1 (`engine.py`)**: bổ sung `Mapping` vào `from typing import Any, Mapping, Optional`.
- **Minor 2 (`test_execution_phase1.py`)**: cô lập `DOTENV_PATH` và `LOG_FILE` sang thư mục tạm trong `test_blocker_import_engine_empty_stale_sec_off_mode`.
- **Regression tests**: thêm `test_codex_r1_majors_1_2_3_4_6_7_8_regressions` (`test_execution_phase4_live.py`) và case 6 cross-asset zero-lookahead + `typing.get_type_hints` (`test_engine.py`).

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã kiểm tra đồng bộ cả 3 nơi dùng `is_equity_floor_breached()`, cả 3 đường Pass 3b Paper (live, replay, deferred), và tách `owner_mode` tại mọi điểm vào (`__init__`, `_startup_sync_locked`, `_reconcile_exchange_locked`, `_evaluate_signal_intent`, `has_active_asset_slot`).
- Pre-Audit Gate đạt: **`330 passed in 100.55s` (`0` failed, `0` skipped)** và `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` exit `0`.

## File đã thay đổi
- `execution/models.py`
- `execution/__init__.py`
- `execution/store.py`
- `execution/manager.py`
- `execution/position_manager.py`
- `engine.py`
- `test_execution_phase1.py`
- `test_execution_phase4_live.py`
- `test_engine.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **`330 passed in 100.55s (0:01:40)`** (`0` failed, `0` skipped).
- `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'`: exit `0`.

## Chưa làm / hạn chế / chưa test
- Chưa chạy `git push`. Không chạm `.env`, `PROJECT_ARCHITECTURE.md`, `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`.

## Câu hỏi cho người giám sát
- Không có.
