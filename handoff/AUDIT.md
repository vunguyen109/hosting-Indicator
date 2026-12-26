VERDICT: CHANGES_REQUESTED
MODE: CONVERGENCE
# AUDIT (Auditor)

## Tóm tắt
- Phase 5, vòng 3, HEAD `80dbd93`. Đã đối chiếu 7 Major tại `04bf33c` với diff `5164c73..80dbd93`. Đã khắc phục các mục 1, 3, 4, 5, 6 và 7. Mục 2 còn thiếu kiểm tra phía đóng vị thế khi xác nhận BE SL.
- 0 Blocker, 1 Major, 2 Minor, 1 Deferred Backlog. DoD 2 và 3 đạt. DoD 1 và 4 chưa đạt vì [R2, R3] còn hiển thị sai trạng thái bảo vệ. [R1] giữ kết quả vòng trước, [R4] đã khôi phục các kiểm tra bắt buộc. Không phát hiện thay đổi logic giao dịch, schema hay file cấm trong phạm vi kiểm tra.

## Blocker (bắt buộc sửa)
- Không có.

## Major
1. [execution/manager.py:2503-2517] [engine.py:9953-9957] [R2, R3] **Major 2 vòng 2 chưa khép lại. Lệnh cùng chiều với vị thế vẫn được xác nhận là BE SL.** Hàm đã kiểm tra hợp đồng, khóa tín hiệu, loại conditional và giá kích hoạt. Điều kiện ở dòng 2509 chỉ so sánh `pos_side` khi ENTRY là `long` hoặc `short`. Không có kiểm tra `side` của lệnh đóng. Với sàn giả ở `net_mode`, vị thế ETH BUY 2 hợp đồng, DB dự kiến 1500, conditional cùng mã lệnh có trigger 1510, chỉ đổi `side` từ `sell` sang `buy`. Cả hai lần reconcile đều thành công. Bảng lệnh nhận đúng phía mới nhưng snapshot vị thế vẫn trả `be_sl_active=True`, `be_sl_verified=True`, `be_sl_price="1510"`. UI vì thế vẫn hiện khiên xanh dù lệnh BUY không đóng được LONG. Chỉ xác nhận khi phía lệnh đóng ngược hướng vị thế (SELL cho LONG, BUY cho SHORT) và `pos_side` phù hợp. Khi sai phía, giữ giá dự kiến riêng và hiển thị chưa xác minh. Thêm assertion đổi riêng `side` trong mẫu ETH hiện có, không thay đổi logic đặt/hủy lệnh.

## Minor
1. [test_execution_phase5_dashboard.py:829-848,882-887] [engine.py:8944-8945,9025-9027] [R3, R4] DOM giả luôn trả phần tử nhưng thiếu `remove()`. Đã tái hiện `oldBanner.remove is not a function` trước khi tạo banner. `updateDashboard()` bắt lỗi và điều kiện `global.__lastCreated && ...` cho phép test qua khi chưa render. Bổ sung `remove()` hoặc trả `null` khi chưa có banner, rồi bắt buộc kiểm tra có banner chứa chuỗi đã escape. Probe độc lập đã xác nhận cả bốn nhánh thực tế đều escape đúng.
2. [test_execution_phase5_dashboard.py:925-941] [R3, R4] Ca non-USDT gọi `renderLiveOpenPositions([], ...)` trước 503 nên hàng ETH đã mất trước khi kiểm tra xóa hàng. Nên render lại dữ liệu ETH và xác nhận hàng cùng đường SVG có mặt ngay trước 503, rồi kiểm tra cả hai biến mất. Probe độc lập đã xác nhận giao diện xử lý đúng.

## Deferred Backlog (Không chặn APPROVED)
- [execution/store.py:990-999] [execution/manager.py:2254-2262] [R2] Giữ mục truy vấn toàn bộ intent và order từ vòng trước. Vòng này summary exchange cũng tải toàn bộ để kiểm tra owner rồi bỏ hai danh sách. Khi lịch sử lớn, cân nhắc xác minh owner ngay trong phiên đọc số đếm và giới hạn truy vấn ghép dữ liệu theo khóa cần dùng.

## Đã xác minh (lệnh đã chạy, kết quả)
- Đọc `AGENTS.md`, `handoff/TASK.md`, `handoff/REPORT.md`, mẫu AUDIT và `git show 04bf33c:handoff/AUDIT.md`. Đã xem `git diff 5164c73..80dbd93` theo nhóm file (5 file, +372/−111). Chỉ dùng `git diff --stat 9bf58a4..80dbd93` cho toàn Phase (8 file, +2736/−269), không có file cấm.
- Hồi quy toàn bộ tương đương `python -m pytest -q` bằng `python -B -X utf8 -` và `runpy.run_module('pytest', run_name='__main__', alter_sys=True)` với `sys.argv=['pytest','-q']`. Tắt cache pytest, traceback và tổng hợp cảnh báo. Chặn mạng ngoài, cấu hình thật và ghi vào repo, chuyển file `dashboard.html` giả của test sang thư mục tạm. **337 passed trong 144,20 giây, 0 failed, 0 skipped**, exit 0. Phase 5 dùng sàn giả, DB tạm và DOM giả. Không gọi OKX thật.
- **Mục 1** [execution/manager.py:2239-2262,2356-2368] Hook đã trở lại. Gọi trực tiếp khi LIVE chưa armed bị từ chối. DB khác owner trả 503 ở performance. DB chưa có owner chứa một intent đóng trả 503 ở performance và summary không khả dụng, số slot rỗng ở snapshot.
- **Mục 2** [test_execution_phase5_dashboard.py:637-675] Khi chỉ có DB, giá 1500 là dự kiến, chưa xác minh. Conditional SELL hợp lệ cho LONG ghi nhận 1510. Đã kiểm tra riêng điều kiện khớp phía nêu ở vòng 2 bằng sàn giả qua startup và reconcile, kết quả sai phía ở trên.
- **Mục 3 và 4** [execution/manager.py:899-941,2224-2231,2677-2680] [engine.py:9598-9608,9694-9707,9914-9945] Vị thế BTC-USD-SWAP xuất hiện riêng, không cộng vào KPI USDT. Timeout balance giữ equity 104,55, free cash 67,73, margin 39,64 và mốc ví cũ. Node hiển thị riêng mốc reconcile 23:14:25 UTC và cảnh báo số dư cũ lúc 23:13:25 UTC.
- **Mục 5 và 6** [engine.py:9468-9526,9733-9739,10131-10139] Node độc lập kiểm tra đủ ba bảng có ETH trước 503, KPI, bộ đếm, SVG và timestamp được xóa khi lỗi, ví giữ nguyên, banner lỗi vẫn hiện sau snapshot không có DRIFT và ẩn khi 200. Tên tài sản lạ và bốn nhánh `validity.reason` đều hiển thị chuỗi đã escape. Tooltip Paper không còn nhận markup từ `cumulative_r`.
- **Mục 7** [test_execution_phase5_dashboard.py:456-465,490-496,517-525,721-723,823-825] Đã khôi phục lọc ETH/BUY trên nhiều tài sản (1 vị thế, 3 lệnh, 0 lịch sử đóng, PnL 0, fill rate 100%), kiểm tra cache ngay sau timeout (3 vị thế đóng, PnL 4), BE SL và `halted_assets` ở hai endpoint. `node --check -` qua stdin trả 0.
- `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` và `git diff --check 5164c73..80dbd93 -- . ':!PROJECT_ARCHITECTURE.md'` đều trả 0. Chỉ ghi `handoff/AUDIT.md`, không sửa mã hoặc test, không commit hay push.
