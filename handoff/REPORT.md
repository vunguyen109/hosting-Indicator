# REPORT (Executor) — Phase 1 Round 1

## Đã làm
- **`[R1]` Cấu hình & Chế độ `EXECUTION_MODE`** (`execution/models.py`, `execution/manager.py`, `engine.py`):
  - Bổ sung cấu hình `EXECUTION_MODE` (mặc định `"OFF"`), `EXECUTION_DB_PATH`, `EXECUTION_EQUITY_USDT`, `EXECUTION_MAX_BASIS_PCT`, `EXECUTION_STALE_SEC`, `EXECUTION_KILL_SWITCH`, `EXECUTION_ASSETS` trong `CONFIG` và `ExecutionConfig.from_config_and_env`.
  - Khi `OFF`, `ExecutionManager` đặt `store=None` và `okx_client=None` (không tạo bảng SQLite, không gọi HTTP).
  - Khi đặt `TESTNET`, `LIVE`, hoặc giá trị không hợp lệ trong Phase 1, hệ thống fail-closed ngay từ đầu và ghi nhận/trả về `REJECTED_MODE_NOT_ENABLED`, không gọi private trade endpoints.
- **`[R2]` Tầng lưu trữ SQLite & Idempotency** (`execution/store.py`, `execution/models.py`):
  - Khởi tạo 3 bảng `execution_intents`, `execution_decisions`, `execution_meta` ở chế độ WAL với `busy_timeout=5000`.
  - Dùng khóa định danh tất định `signal_key = f"{asset}:{timeframe}:{int(signal_candle_ts)}:{direction}"` kèm `UNIQUE(signal_key)` (không dùng UUID ngẫu nhiên). Khi replay/restart cùng `signal_key`, trả về bản ghi hiện có và không tạo bản ghi trùng trong `execution_intents` hay `execution_decisions`.
- **`[R3]` Khóa Slot nguyên tử & Ưu tiên `4h` trước `1h`** (`execution/store.py`, `execution/manager.py`, `engine.py`):
  - Trong `BEGIN IMMEDIATE` (`record_intent_with_slot_check`), kiểm tra tối đa 1 intent giữ slot (`SHADOW_PENDING`, `SHADOW_APPROVED`) cho mỗi `asset` xuyên cả 2 chiều và 2 timeframe (`REJECTED_CONCURRENT_SAME_ASSET`), đồng thời tối đa `MAX_ACTIVE_POSITIONS=5` (`REJECTED_MAX_SLOTS`).
  - `ExecutionManager.process_signal_batch` và `IndicatorOrchestrator._capture_execution_batch` gom và sắp xếp batch theo `(signal_candle_ts, timeframe_rank(tf), asset_rank)` đảm bảo `4h` luôn chạy trước `1h` khi cùng asset hoặc tranh slot cuối.
- **`[R4]` Sizing `Decimal` & Kiểm tra toàn bộ Ladder OKX SWAP** (`execution/sizing.py`):
  - Map đủ 6 mã (`BTC-USDT-SWAP`, `ETH-USDT-SWAP`, `XAU-USDT-SWAP`, `XAG-USDT-SWAP`, `CL-USDT-SWAP`, `BZ-USDT-SWAP`).
  - Dùng hoàn toàn `decimal.Decimal` để tính `entry_contracts` làm tròn xuống theo `lot_sz`, kiểm tra 3 tầng TP (`40/35/25%`, tổng khớp `entry_contracts`, mỗi chân `>= min_sz`, không sót dust), kiểm tra chân DCA `25%` tại đúng `dca_trigger_price` (`±16%`), làm tròn mọi giá theo `tick_sz`, và từ chối tường minh (`REJECTED_MIN_SIZE`, `REJECTED_LADDER_UNSPLITTABLE`, `REJECTED_INVALID_SPEC`).
- **`[R5]` Client công khai OKX V5 & Bộ lọc Stale/Basis** (`execution/okx_specs.py`, `execution/manager.py`):
  - Viết `OKXPublicClient` read-only đọc `GET /api/v5/public/instruments?instType=SWAP` (TTL cache RAM) và `GET /api/v5/market/ticker?instId=...` qua `aiohttp`, hỗ trợ dependency injection `fetcher` và `clock` để chạy test offline 100%.
  - Kiểm tra `Stale Signal Guard` theo chuẩn `close_ts_utc` (`candle_close_ts = int(signal_candle_ts)`), kiểm tra `bid/ask` hợp lệ (`REJECTED_MARKET_DATA_UNAVAILABLE`), và kiểm tra `Basis Guard` ghi `signal_price`, `okx_mid`, `basis_pct` vào `execution_decisions.details_json`.
- **`[R6]` Vòng đời Hủy hết hạn 5 nến / `INVALIDATED` & Điểm nối `engine.py`** (`execution/store.py`, `execution/manager.py`, `engine.py`):
  - Tách biệt rõ `CANCELLED_EXPIRED` (sau 5 nến đóng) và `CANCELLED_INVALIDATED` (khuyến nghị vô hiệu hóa), chống tăng trùng bằng `last_evaluated_candle_ts`.
  - Cung cấp hook chỉ dành cho chế độ shadow `on_shadow_track_closed` giải phóng slot khi track paper đóng.
  - Nối tối thiểu trong `engine.py`: chỉ tạo intent với nến live (`int(candle_ts) > _startup_history_cutoff_ts`) tại `_create_track_and_dispatch_advice`, đồng bộ nến đóng tại `_sync_execution_after_closed_candle` (gọi từ Pass 3a và `_execute_pass3b_entry`), đính kèm session ở `_init_session` và đóng sạch ở `run()` `finally`.
- **`[R7]` Kill-Switch (`EXECUTION_KILL_SWITCH`)** (`execution/manager.py`):
  - Chặn mọi intent mới ngay lập tức với `REJECTED_KILL_SWITCH` không chiếm slot, nhưng vẫn cho phép `on_closed_candle` hủy các `SHADOW_PENDING` đang treo và giải phóng slot.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ cả 2 nhánh xử lý nến đóng live trong `IndicatorOrchestrator._process_portfolio_close` (Pass 3a cho vị thế đang mở tại `engine.py` và Pass 3b `_execute_pass3b_entry` cho lệnh chờ/mới): cả hai cùng gọi helper duy nhất `_sync_execution_after_closed_candle`, đều có cổng `ts_step > _startup_history_cutoff_ts` để không chạm nến replay khởi động.
- Rà soát đường replay khởi động (`_init_buffers` / `reload_asset_buffers`): không gọi `_create_track_and_dispatch_advice` hay `_sync_execution_after_closed_candle`, bảo toàn bất biến replay lịch sử.
- Đã pass Pre-Audit Gate (`python -m pytest -q` -> `267 passed` và `git diff --check` -> mã thoát `0`).

## File đã thay đổi
- `execution/__init__.py` (mới)
- `execution/models.py` (mới)
- `execution/sizing.py` (mới)
- `execution/okx_specs.py` (mới)
- `execution/store.py` (mới)
- `execution/manager.py` (mới)
- `engine.py` (thêm cấu hình `CONFIG`, tích hợp `ExecutionManager` trong `IndicatorOrchestrator`, `_capture_execution_batch`, `_schedule_execution_intent`, `_sync_execution_after_closed_candle`, cleanup khi đóng)
- `test_execution_phase1.py` (mới — 9 test cases bao phủ `[R1]`..`[R7]`)
- `handoff/REPORT.md`, `handoff/history/REPORT_phase1_r1.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
1. `python -m py_compile engine.py execution/__init__.py execution/models.py execution/sizing.py execution/okx_specs.py execution/store.py execution/manager.py` -> thoát mã `0`.
2. `python -m pytest -v test_execution_phase1.py` -> `9 passed in 1.14s`.
3. `python -m pytest -q` -> `267 passed in 102.33s` (258 tests cũ + 9 tests mới).
4. `git diff --check` -> thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Chưa kết nối private/Demo/Live OKX API (nằm ngoài phạm vi Phase 1 theo `Non-Goals`).
- Chưa chạy test thực tế qua mạng live tới `www.okx.com` từ `OKXPublicClient` trong bộ pytest (test dùng fetcher giả lập offline từ payload thực đo OKX để đảm bảo tính tất định và không phụ thuộc mạng).

## Câu hỏi cho người giám sát
- Không có.
