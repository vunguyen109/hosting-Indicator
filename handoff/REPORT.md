# REPORT (Executor)

## Đã làm
- **Major 1 (`[REGRESSION]`, cô lập DB chéo LIVE ↔ TESTNET & DB cũ chưa có owner)**
  - `execution/store.py` (`_inspect_owner_rows`): từ chối mode ngoài `("SHADOW", "TESTNET", "LIVE")` và từ chối tự nhận DB chưa có `execution_owner_mode` nhưng đang chứa `active_exchange_statuses` ở **cả `TESTNET` và `LIVE`** (vẫn giữ `TESTNET` hỗ trợ lịch sử `SHADOW_CLOSED`/`SHADOW_REJECTED` và `LIVE` chặn toàn bộ `all_exchange_statuses`).
  - `execution/manager.py`: thêm `_verify_db_owner_for_hook()` (chỉ đọc) và chặn đồng bộ tại `_evaluate_signal_intent()` (trước `get_intent_by_signal_key()`), `on_closed_candle()`, `on_shadow_track_closed()`, `get_pending_intent()`, `get_active_candle_intent()`, `has_active_asset_slot()`, và `get_status_summary()`. Khi sai/chưa xác minh owner, không đọc/ghi DB ngoại lai và `get_status_summary()` trả `summary_available=False`, `active_slot_count=None`, `status_counts=None`, `last_error=None`.
- **Major 2 (`[R3]`, chặn `equity_usdt <= 0` khi `TESTNET` dùng vốn cố định)**
  - `execution/manager.py`: đưa kiểm tra `if equity_usdt <= Decimal("0"):` ra **ngoài** nhánh `if self.config.dynamic_equity:` (ngay sau `post_bal_age_sec > stale_sec`). Chỉ dùng cờ `dynamic_equity` để chọn vốn sizing (`exchange_live` vs `config_fixed`). Cả `eq=0, availBal=0` và `eq=0, availBal=100` đều bị chặn `REJECTED_INSUFFICIENT_BALANCE` với `0` lần gọi `build_order_plan`, `set_leverage`, hay `place_order`.
- **Major 3 (`[R4]`, zero-lookahead vốn đầu nến Paper trên live/replay/backfill/deferred)**
  - `engine.py` (`SignalOutcomeTracker`): thêm `_open_bar_snapshots_by_ts`, `_get_or_create_open_bar_snapshot(candle_ts)` (kèm fallback `later_ts` khi deferred entry tại `T` được flush sau Pass 3a của `T+3600` mà asset mở không có nến tại `T`), và `_compute_open_bar_snapshot_equity(snap, mark_prices_override=None)`.
  - Chụp snapshot trước khi cập nhật `_latest_mark_prices[asset]` trong `process_closed_candle()`. Khi khớp `PENDING_ENTRY`, tính margin từ snapshot đầu nến, rồi ghi nhận `filled_entries`, `entry_fees_paid`, và `last_known_free_cash` sau khi commit. Sau khi nhánh open-track commit (Pass 3a), chỉ đồng bộ `last_known_free_cash` (giữ nguyên `free_cash`, `marks`, `open_positions` đầu nến). Khi phát hiện ghi đè `self.free_cash` trực tiếp từ bên ngoài (unit test), đồng bộ lại `snap` từ `_active_tracks` hiện hành.
  - Gỡ bỏ các dict tạm `replay_step_open_marks` / `live_step_open_marks` / `deferred_open_marks` ở orchestrator và đoạn so sánh `after_tr`/`cur_tr` sai trong `_execute_pass3b_entry`.
  - Cập nhật 2 kỳ vọng 8 chữ số thập phân trong `test_r6_13` (`85.8257498` → `85.98417531`) và `test_r6_14` (`25.75465439` → `25.91307991`) phản ánh đúng chênh lệch `+0.15842551` khi bỏ lookahead hậu TP3 trong Pass 3a; giữ nguyên parity live/replay và swapped.
- **Major 4 (`[REGRESSION]`, lỗi SQLite tạm thời làm khóa đối soát vĩnh viễn)**
  - `execution/store.py` (`claim_mode_owner`): không nuốt `sqlite3.Error` thành `(False, ...)` để lỗi tạm thời nổi lên cho `ExecutionManager`.
  - `execution/manager.py`: thêm `_is_transient_sqlite_error()` (`OperationalError` chứa `locked`/`busy`/`timeout`/`i/o`), tách `_db_owner_ok` thành `_db_owner_confirmed_mismatch` + `_db_owner_claimed` + `@property def _db_owner_ok`. Lỗi tạm thời chỉ chặn lượt hiện tại (`REJECTED_DB_UNAVAILABLE` trên entry, `reconciled=False` trên reconcile) và tự phục hồi ở lượt kế tiếp; lỗi sai owner xác nhận hoặc DB hỏng vẫn fail-closed vĩnh viễn.
- **Major 5 (`[REGRESSION]`, mode sai `SHADWO` chiếm quyền DB)**
  - `execution/store.py` (`claim_mode_owner`): từ chối `exp not in ("SHADOW", "TESTNET", "LIVE")` trước khi đụng DB.
  - `execution/manager.py`: `__init__` chỉ gọi `check_mode_owner()` với mode hợp lệ (`SHADOW`/`TESTNET`/`LIVE`); `_evaluate_signal_intent()` kiểm tra `not self._is_valid_active_mode` và trả `ExecutionIntent` `SHADOW_REJECTED` / `REJECTED_MODE_NOT_ENABLED` ngay trong bộ nhớ trước khi kiểm tra hay claim DB.
- **Minor (`test_execution_phase1.py:611-630`, `[R5]`)**
  - Vá `os.path.exists` và `builtins.open` ngay trong đoạn `-c` subprocess trước `import engine` để chặn cả đường dẫn `.env` theo `cwd` và theo thư mục module `engine.py`, fail ngay nếu có lần mở file `.env` thật.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã rà soát đồng bộ toàn bộ đường đọc/ghi owner DB: `__init__`, `_verify_db_owner_for_hook()`, `_ensure_db_owner_claimed()`, `_evaluate_signal_intent()`, `on_closed_candle()`, `on_shadow_track_closed()`, `get_pending_intent()`, `get_active_candle_intent()`, `has_active_asset_slot()`, `get_status_summary()`, và `ExecutionStore._inspect_owner_rows()`/`claim_mode_owner()`.
- Đã rà soát đồng bộ toàn bộ luồng định giá đầu nến Paper qua một nguồn sự thật duy nhất (`_get_or_create_open_bar_snapshot` trong `SignalOutcomeTracker`): direct call, `backfill_active_tracks()`, `_process_portfolio_close()` (live), `_replay_synced_and_backfill_portfolio()` (replay), và `_flush_one_deferred_capital_ts()` (deferred).
- Đã pass Pre-Audit Gate: `python -m pytest -q` đạt `332 passed in 96.88s (0:01:36)`, `0 failed`, `0 skipped`; `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` trả mã `0`.

## File đã thay đổi
- `execution/store.py`
- `execution/manager.py`
- `engine.py`
- `test_execution_phase1.py`
- `test_execution_phase4_live.py`
- `test_engine.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q` → `332 passed in 96.88s (0:01:36)` (exit code `0`, `0` failed, `0` skipped).
- `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` → exit code `0` (0 lỗi whitespace).
- Đã thêm test hồi quy:
  - `test_execution_phase4_live.py::Phase4LiveExecutionTests::test_codex_r2_majors_1_2_4_5_regressions`
  - `test_engine.py::TestX5DCAEngineIntegration::test_r6_15_open_bar_snapshot_zero_lookahead_without_manual_marks`
- Không đọc/in/commit `.env` hay secret; không chạm `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`, hay schema/migration DB.

## Chưa làm / hạn chế / chưa test
- Giữ nguyên mục Deferred Backlog `execution/okx_private.py` (`eq < 0` fallback sang `totalEq`).
- Chưa test đặt lệnh thật trên OKX (đúng Non-Goals); chưa chạy `git push`.

## Câu hỏi cho người giám sát
- Không có.
