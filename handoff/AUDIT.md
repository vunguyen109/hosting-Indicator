VERDICT: APPROVED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt
- **Chế độ kiểm tra**: `MODE: DISCOVERY` (Round 1), đối chiếu trực tiếp `git diff 33b52d2..4d53b61` (commit `4d53b61c2c48b76c87a3870a3c9343bd1b16dbad`) với `handoff/TASK.md`, `handoff/REPORT.md` và mã nguồn thực tế.
- **Đánh giá `[R1]`–`[R4]` & Invariants**:
  - **`[R1]` ĐẠT**: `OKXPublicClient` hỗ trợ `simulated: bool = False`, property `is_simulated`, `request_headers` (`{"x-simulated-trading": "1"}` chỉ khi `simulated=True`, `{}` khi `False`); `_get_json()` truyền header theo từng request (không làm bẩn `aiohttp.ClientSession` dùng chung) và giữ nguyên chữ ký `self._fetcher(url, params)`; `parse_instrument()` đọc `ctMult` (mặc định `1` khi `None`/`""`, reject nếu `<= 0` hoặc lỗi định dạng/non-finite) và tính `ct_val = raw_ct_val * ct_mult`; không có nơi nào khác nhân trùng `ctMult`. `ExecutionManager.__init__()` truyền đúng `simulated=(self.config.mode == ExecutionMode.TESTNET)`.
  - **`[R2]` ĐẠT**: `ExecutionConfig` bổ sung đủ `live_armed`, `min_equity_usdt` (âm/lỗi → `0`), `entry_margin_buffer_mult` (clamp `>= 1.0`), và env override `EXECUTION_MAX_ACTIVE_POSITIONS` (fallback `CONFIG["EXECUTION_MAX_ACTIVE_POSITIONS"]` → `X5DCA_MAX_ACTIVE_POSITIONS`, clamp `>= 1`). `OKXCredentials.from_env()` cô lập tuyệt đối `OKX_DEMO_*` (`TESTNET`) vs `OKX_LIVE_*` (`LIVE` chỉ khi `live_armed=True`), không đọc `OKX_API_*`. `OKXPrivateClient` vẫn fail-closed raise `RuntimeError` nếu `simulated=False` mà thiếu `allow_live=True`, và chỉ gắn `x-simulated-trading: 1` khi `self._simulated=True`. Helper SSOT `extract_usdt_balance_snapshot()` đã re-export tại `execution/__init__.py` và được dùng thống nhất ở cả 3 call-site (`manager.py:481`, `manager.py:1158`, `position_manager.py:1299`).
  - **`[R3]` ĐẠT**: `is_live` (`mode == LIVE and live_armed`), `is_exchange_mode` (`is_testnet or is_live`), fail-closed `REJECTED_MODE_NOT_ENABLED` khi `LIVE` chưa armed (`private_client=None`), kiểm tra chống gắn nhầm `private_client` sai mode trong `ExecutionManager.__init__()`, log prefix động `[Execution.{mode}]`. Cả 3 Guard đều đúng thiết kế:
    - **Guard 1 (Startup)**: `LIVE` bắt buộc `min_equity_usdt > 0`, `posMode in ("net_mode", "long_short_mode")`, `acctLv in ("2", "3", "4")`. `TESTNET` giữ tương thích ngược khi thiếu `acctLv`, chặn nếu `acctLv` hiện diện ngoài `("2", "3", "4")`.
    - **Guard 2 (Reconcile Telemetry)**: Step 4 chạy sau Step 1–3 nên không bao giờ cản trở cancel/TP/BE_SL/cleanup; lỗi balance ở `LIVE` đặt `all_verified = False`.
    - **Guard 3 (Pre-Entry & DCA Equity Floor)**: `REJECTED_LIVE_CONFIG_INVALID` khi `LIVE` thiếu `min_equity_usdt > 0`; `get_balance("USDT")` chạy trước `set_leverage`/submit trả `REJECTED_BALANCE_UNAVAILABLE` / `REJECTED_EQUITY_FLOOR` / `REJECTED_INSUFFICIENT_BALANCE`; idempotency vẫn chặn sớm ở `manager.py:884`; `stale_sec` vẫn được kiểm tra lại sau `get_balance` và `set_leverage` trước `SUBMITTING`; `_equity_floor_breached` tự phục hồi về `False` khi equity `>= min_equity_usdt` ở cả reconcile lẫn pre-entry. DCA dùng `extract_usdt_balance_snapshot()` và trả `DCA_REJECTED_EQUITY_FLOOR` (đặt `dca_trigger_reset=False`, `continue`) mà không chặn `TP`/`BE_SL`/`BE_SL_EMERGENCY`/cancel/cleanup.
    - `engine.py` đã bổ sung đủ 4 khóa `CONFIG`, chuyển toàn bộ 7 gate sang `is_exchange_mode`, đổi `_reconcile_execution_if_exchange()`, và cập nhật `renderExecutionSummary()` đúng chuỗi hiển thị. `.env.example` chỉ chứa placeholder commented, không lộ secret. Không đổi schema DB hay chạm file ngoài phạm vi `Non-Goals`.
  - **`[R4]` & Definition of Done ĐẠT**: Bộ test toàn cục pass `326/326` (`319` test cũ + `7` test mới trong `test_execution_phase4_live.py`, `0` failed, `0` skipped); `git diff --check` thoát mã `0`.

## Blocker (bắt buộc sửa)
- Không có (`0` Blocker).

## Major
- Không có (`0` Major).

## Minor
- [execution/manager.py:144-147] Dùng `getattr(private_client, "_simulated", True)` để kiểm tra cross-mode mismatch → gợi ý ưu tiên public property `is_simulated` đã có trên `OKXPrivateClient` (vd: `getattr(private_client, "is_simulated", getattr(private_client, "_simulated", True))`).
- [engine.py:11987] `logger.warning(... {redact(exc)})`: hàm `redact()` tại `engine.py:576-586` không chứa `OKX_DEMO_*`/`OKX_LIVE_*` trong `dynamic_secrets` (kế thừa từ Phase 2). Dù `OKXPrivateClient` và `ExecutionManager._safe_error_msg()` đã che secret ở tầng API/log/summary, vẫn nên bọc `self.execution_manager._safe_error_msg(redact(exc))` để phòng ngoại lệ bất ngờ lọt credential.
- [test_execution_phase4_live.py:345-510] Chưa có assertion trực tiếp cho: (a) `TESTNET` với `acctLv="1"` (bị chặn) và thiếu `acctLv` (tương thích ngược), (b) `LIVE` với `acctLv in ("3", "4")`, (c) trạng thái `equity_floor_breached` chuyển `True -> False` khi equity hồi phục, (d) `stale_sec` hết hạn sau `get_balance`/`set_leverage`, và (e) nhánh `BE_SL_EMERGENCY`/cancel/cleanup khi chạm equity floor → gợi ý bổ sung khi mở rộng test Phase 4+.
- [execution/manager.py:54-76,385] & [execution/position_manager.py:1] Tên hằng/biến/docstring còn gắn chữ `TESTNET` (`_TESTNET_SLOT_STATUSES`, `_TESTNET_CANDLE_STATUSES`, `held_testnet`) dù đã dùng chung cho cả `LIVE` → gợi ý đổi tên sang `_EXCHANGE_*` / `held_exchange` ở đợt dọn code sau.
- [execution/manager.py:1158-1277] Khi slot đã đầy (3/3 ở `LIVE`), `_submit_exchange_entry_locked()` vẫn gọi `get_balance("USDT")` và `set_leverage()` trước khi `record_intent_with_slot_check` từ chối `REJECTED_MAX_SLOTS` (hành vi `set_leverage` trước slot check kế thừa từ Phase 2/3) → gợi ý kiểm tra số slot khả dụng trước để giảm API call thừa.

## Deferred Backlog (Không chặn APPROVED)
- [execution/okx_private.py:187-191] Trong `extract_usdt_balance_snapshot()`, nếu `details[USDT].eq` có giá trị không rỗng nhưng lỗi định dạng hoặc âm (vd `"bad"`, `"-5"`) thì hàm fallback sang `top.get("totalEq")` thay vì phân biệt `raw_eq in (None, "")` với chuỗi hỏng. Ở `acctLv=2` single-currency cả hai thường cùng âm/lỗi nên fail-closed; ở `acctLv=3/4` multi-currency cần cân nhắc thêm tách bạch `eq` rỗng vs lỗi và lưu ý `totalEq` tính theo USD.
- [execution/okx_specs.py:116-122] `raw_ct_mult` chỉ chứa khoảng trắng (`" "`) bị `_to_decimal()` trả `None` và reject thay vì coi như rỗng (hành vi an toàn/fail-closed).
- [execution/okx_private.py:763-776] `OKXPrivateClient.get_balance("USDT")` chỉ kiểm `availBal` và chưa bắt trường hợp `details=[]` (thiếu dòng USDT) hoặc thiếu `eq`/`totalEq`; hiện an toàn do cả 3 call-site đều đi qua SSOT `extract_usdt_balance_snapshot()`.

## Đã xác minh (lệnh đã chạy, kết quả)
- `git diff 33b52d2..4d53b61 --stat` & `git show --stat 4d53b61`: 11 file thay đổi (`1142 insertions(+), 187 deletions(-)`), đúng phạm vi `TASK.md`; không chạm `execution/store.py`, `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `.env`.
- `git status --short`: ghi nhận `M PROJECT_ARCHITECTURE.md` là thay đổi unstaged có sẵn ngoài commit `4d53b61` (không thuộc diff được audit).
- `git diff --check 33b52d2..4d53b61 -- .env.example execution/ engine.py test_execution_phase4_live.py`: thoát mã `0`, không output lỗi whitespace/conflict.
- `python -m pytest test_execution_phase4_live.py -q`: `7 passed in 3.35s`.
- `python -m pytest -q`: `326 passed in 148.79s (0:02:28)` (`0` failed, `0` skipped).
- Rà soát tĩnh `Select-String` trên `engine.py` và `execution/*.py`: toàn bộ 7 gate runtime trong `engine.py` (`10830`, `10910`, `11970`, `13055`, `13107`, `13413`, `13441`) và các gate trong `execution/manager.py` đã chuyển sang `is_exchange_mode`; không còn sót gate `is_testnet`/`ExecutionMode.TESTNET` sai chỗ; mọi điểm đọc `get_balance("USDT")` đều đi qua `extract_usdt_balance_snapshot()`; `ctMult` chỉ được xử lý duy nhất tại `execution/okx_specs.py:116-136`.
