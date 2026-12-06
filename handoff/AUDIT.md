VERDICT: CHANGES_REQUESTED
MODE: CONVERGENCE
# AUDIT (Auditor)

## Tóm tắt

Bản sửa tại `56dbb2e` xử lý bốn tình huống TESTNET nêu trong audit vòng 2. Cả 294 test đều pass. Còn một Major do nhánh replay thêm trong vòng này làm thay đổi thời điểm giải phóng slot của SHADOW, vi phạm DoD [R7].

## Blocker (bắt buộc sửa)

Không ghi nhận.

## Major

1. [engine.py:10611] [R7] [REGRESSION] **Replay nến chưa đồng bộ làm hết hạn lệnh SHADOW sớm hơn Phase 1.** Khi không có paper track hoạt động, nhánh mới gọi `get_pending_intent()` cho cả SHADOW. Hàm này trả về `SHADOW_PENDING` tại [execution/manager.py:1334], nên nhánh replay chuyển nến sang bộ đếm hết hạn. Đã chạy cùng một lệnh BTC 1h `wait_pullback` và cùng năm nến chưa đồng bộ qua `_replay_synced_and_backfill_portfolio()`. Với engine tại `c23f2c4`, sau replay lệnh vẫn là `SHADOW_PENDING`, bộ đếm bằng 0 và giữ 1 slot. Với engine tại `56dbb2e`, lệnh thành `CANCELLED_EXPIRED`, bộ đếm bằng 5 và còn 0 slot. Giới hạn nhánh mới tại dòng 10611 cho `ExecutionMode.TESTNET`. Bổ sung test chạy qua hàm replay thực tế ở cả hai mode để kiểm tra trạng thái, bộ đếm và slot.

## Minor

Không ghi nhận.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đối chiếu `git diff c23f2c4..HEAD` với bốn Major trong `handoff/history/AUDIT_phase2_r2.md` và báo cáo executor. Đã kiểm tra DoD trên `git diff c911ec3..HEAD` theo `handoff/TASK.md`.
- **Major 1 và 2 vòng trước [R5/R6].** Private client kiểm tra giá trị `pos` tại [execution/okx_private.py:490]. Cả ba đường đối soát phân biệt vị thế chưa xác minh với 0. Hai nhánh `51603` tại [execution/manager.py:524] và [execution/manager.py:671] giới hạn lượng khớp quy cho lệnh. Test xác nhận vị thế 3.36 trên lệnh 1.68 khiến BTC bị khóa vì drift.
- **Major 3 vòng trước [R5/R6].** [engine.py:13120] đối soát trước khi khởi tạo buffer và xử lý hủy sau replay. Test restart khôi phục `ORDER_UNKNOWN` thành `OPEN_ORDER` rồi hủy ở nến thứ năm. Test dùng `_fake_init_buffers` tại [test_execution_phase2.py:1300], nên chưa bao phủ ảnh hưởng lên SHADOW của nhánh replay thực tế. Phép so sánh ở mục Major đã kiểm tra nhánh đó.
- **Major 4 vòng trước [R1].** [execution/okx_private.py:286] và [execution/okx_private.py:308] lọc credential và chữ ký phản chiếu trong `msg` và `sMsg`. Test với credential giả kiểm tra log account config, thông điệp lỗi của order và dữ liệu decision trong SQLite.
- Các test [R1]–[R7] tại [test_execution_phase2.py:291] kiểm tra credentials, chữ ký và header demo, migration và commit trước HTTP, đặt lệnh, hủy, đối soát và kill-switch. Test Phase 1 tại [test_execution_phase1.py:204] kiểm tra fail-closed cho `LIVE` và mode lạ. Kết quả chạy độc lập `python -B -m pytest -p no:cacheprovider -q` là **294 passed in 112.62s**.
- `git diff --check c911ec3..HEAD`, `git diff --check c23f2c4..HEAD` và `git diff --check` đều thoát mã 0. Trước khi ghi audit, `git status --porcelain` chỉ liệt kê `D handoff/AUDIT.md`.
