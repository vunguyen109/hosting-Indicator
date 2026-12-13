VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Đã rà soát toàn bộ 10 file trong diff `9aedd94..ea3d84e` và đối chiếu với `TASK.md`, `REPORT.md`. Cả 317 test đều đạt. Các payload đặt lệnh đã dùng số thập phân phẳng và snapshot đã có `execution_summary`. Tuy nhiên, engine vẫn có thể duyệt tín hiệu khi giá đóng nến nguồn đáng lẽ phải khiến nó bị từ chối. Các mục Major dưới đây còn chặn Definition of Done.

## Blocker (bắt buộc sửa)

Không phát hiện Blocker.

## Major

1. [engine.py:11832] [engine.py:11844] [R3] Engine chỉ truyền giá đóng nến cho `wait_pullback`, đồng thời biến giá đã có nhưng bằng 0 hoặc không hữu hạn thành `None`. Kiểm tra với `planned_entry = okx_mid = 3730` cho thấy tín hiệu `now` có close `4000` vẫn thành `SHADOW_APPROVED` dù basis vượt 1,5%. Tín hiệu `wait_pullback` có close `0` thành `SHADOW_PENDING` thay vì `REJECTED_INVALID_SPEC`. Truyền close cho cả hai loại lệnh, kể cả khi lấy từ buffer. Chỉ dùng `None` khi thực sự thiếu nến hoặc giá. Cho manager kiểm tra tính hợp lệ trước khi tính basis.

2. [execution/position_manager.py:79] [execution/position_manager.py:102] [execution/position_manager.py:1305] [R1] Hai hàm đọc snapshot đã parse `avgPx` và `actualPx` nhưng lại trả chuỗi gốc. Cả hai đều trả `4.66E+4` trong kiểm tra trực tiếp. Các nhánh ghi tại [execution/manager.py:1295] và [execution/position_manager.py:357] dùng chính các giá trị đó cho quyết định hoặc lệnh trong SQLite. Sự kiện DCA thiếu tiền cũng dùng `str()` cho số dư và margin. Dùng `format_decimal_plain()` cho giá đã parse và hai số tiền trước khi ghi.

3. [execution/models.py:176] [REGRESSION] Việc chèn `max_pullback_pct` trước `stale_sec` đổi nghĩa các tham số vị trí của `ExecutionConfig`. Với lời gọi cũ truyền `60` ở vị trí thứ sáu, kết quả thực tế là `stale_sec=900` và `max_pullback_pct=60`. Tín hiệu quá hạn 60 giây có thể tiếp tục được xét, còn trần pullback bị nâng lên 6.000%. Đặt trường mới ở cuối dataclass hoặc khai báo riêng trường này là keyword-only để giữ chữ ký cũ.

4. [execution/manager.py:1026] [R2] Nhánh SHADOW trả ngay intent sau khi store kiểm tra slot. Khi đã có lệnh cùng tài sản, store trả `SHADOW_REJECTED / REJECTED_CONCURRENT_SAME_ASSET` nhưng logger của manager ghi 0 cảnh báo. Nhánh hết slot đi qua cùng lệnh return. Dùng cờ `created_new` và ghi WARNING với `signal_key`, `intent.reason_code` khi store vừa tạo một intent bị từ chối.

5. [execution/manager.py:1223] [execution/manager.py:1306] [R2] Dòng INFO cho limit thiếu trạng thái mở lệnh. Dòng INFO cho market chỉ ghi khối lượng đã khớp và giá khớp trung bình. Với lệnh khớp một phần, người vận hành không biết khối lượng đã gửi. Ghi đủ `signal_key`, `ord_type`, `ord_id`, `sz`, `px` và `state` từ lệnh đã gửi và kết quả cập nhật. Giữ riêng `filled_sz` và `avg_px` để đối chiếu.

6. [execution/store.py:735] [R2] Truy vấn `last_error` lấy thêm `SHADOW_REJECTED` ngoài ba trạng thái mà TASK liệt kê. Với DB chỉ có một lần SHADOW từ chối, kết quả thực tế đã trả lỗi này. Trên DB dùng qua nhiều chế độ, một lần SHADOW từ chối mới hơn có thể che lỗi TESTNET gần nhất. Giới hạn bộ lọc ở `REJECTED_EXCHANGE`, `REJECTED_PREFLIGHT` và `ORDER_UNKNOWN`. Vẫn đếm `SHADOW_REJECTED` trong `status_counts`.

7. [engine.py:8525] [R2] Dashboard tải snapshot và hiển thị `tracker_summary` nhưng không đọc `execution_summary` ở bất kỳ vị trí nào trong giao diện. Người vận hành mở Dashboard vẫn không thấy trạng thái execution hoặc lý do từ chối như mục tiêu R2 yêu cầu. Hiển thị mode, số slot, số intent theo trạng thái và lỗi gần nhất từ trường đã có. Dùng `textContent` cho thông điệp lỗi của sàn.

8. [execution/models.py:149] [execution/sizing.py:8] [R1] Bất biến 4 yêu cầu định nghĩa helper dùng chung ở `execution/sizing.py`. Hiện `sizing.py` nhập helper từ `models.py`. Chuyển định nghĩa duy nhất sang `sizing.py`, cập nhật re-export và xử lý phụ thuộc vòng, chẳng hạn bằng import cục bộ trong `OrderPlan.to_json_dict()`.

9. [test_execution_hotfix.py:61] [test_execution_hotfix.py:211] [test_execution_hotfix.py:289] [test_execution_hotfix.py:375] [R4] Suite mới thiếu ca WTI `90` trên payload, lỗi `set_leverage` có kiểm tra log ERROR và che secret, cùng summary SHADOW. Ca pullback cách khoảng 3% dừng ở `SHADOW_PENDING`. Phần kiểm tra engine gọi trực tiếp hàm cuối và tại dòng 384 còn yêu cầu `reference_price=None` cho `now` dù đã truyền close. Bổ sung các ca còn thiếu và chạy nến qua Pass 3b, hai lối flush, manager và HTTP giả lập. Với pullback hợp lệ, xác nhận request là `limit` đúng giá. Với `now`, xác nhận close đi tới bước kiểm tra basis.

## Minor

- [execution/manager.py:1417] [R2] Khi đọc SQLite lỗi, API vẫn trả các giá trị mặc định `active_slot_count=0`, `status_counts={}`, `last_error=null`. Giao diện có thể hiểu nhầm là hệ thống đang rảnh. Gợi ý báo rõ số liệu tạm thời chưa đọc được.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận thêm.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 9aedd94..HEAD` bao phủ 10 file. `git diff --check 9aedd94..HEAD` và `git diff --check` đều trả mã 0.
- `python -m pytest -q -p no:cacheprovider --tb=line` đạt **317 passed in 134.84s**, 0 failed, 0 skipped. Đã chạy toàn bộ suite trên bản sao tạm của mã Python được Git theo dõi, tắt ghi bytecode và cache, không nạp `.env` hay dùng DB của dự án.
- Đã chạy kiểm tra Python độc lập với ticker giả lập và SQLite tạm cho hai trường hợp giá nến ở mục 1, bộ đọc snapshot ở mục 2, chữ ký constructor ở mục 3 và trạng thái SHADOW ở mục 4 và 6.
