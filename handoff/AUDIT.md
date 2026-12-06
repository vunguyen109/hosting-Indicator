VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu toàn bộ diff `c911ec3..a0c9061` với TASK và REPORT. Cả 293 test đều pass. Diff xác nhận private client chặn redirect và đường đặt lệnh commit `SUBMITTING` cùng dòng order trước HTTP. Bốn phát hiện dưới đây còn vi phạm tiêu chí nghiệm thu.

## Blocker (bắt buộc sửa)

Không ghi nhận Blocker.

## Major

1. [execution/manager.py:144] [R5/R6] **Slot bị nhả khi chưa xác minh được vị thế bằng 0.** Với BTC đang `FILLED`, positions trả đúng instrument nhưng `pos=""`, còn pending orders rỗng. Hàm tính khối lượng bỏ qua dòng lỗi và trả 0. Dòng 366 ghi `CLOSED_EXCHANGE` trước khi dòng 413 phát hiện dữ liệu hỏng. Kiểm tra offline cho kết quả `reconciled=False`, BTC bị khóa vì drift nhưng slot toàn danh mục đã được giải phóng. Nhánh xử lý `51603` sau hủy cũng dùng hàm này. Cần phân biệt khối lượng chưa xác định với 0 đã xác nhận và giữ nguyên intent cho đến lần đối soát hợp lệ.

2. [execution/manager.py:652] [R6] **Khối lượng vị thế ngoại lai bị ghi thành khối lượng khớp của lệnh.** Khi truy vấn lệnh trả `51603`, nhánh này chép toàn bộ vị thế cùng chiều vào `filled_sz`. Đã tái hiện với lệnh 1.68 hợp đồng và vị thế 3.36 hợp đồng. SQLite ghi lệnh khớp 3.36, đối soát trả `True` và danh sách asset bị khóa rỗng. Đường hủy ở dòng 510 cũng ghi như vậy. Giữ slot khi có vị thế, giới hạn phần có thể quy cho lệnh theo `sz` đã đặt và khóa asset vì drift khi vị thế vượt phần giải thích được.

3. [engine.py:13109] [R5/R6] **Lệnh limit có thể sống quá năm nến sau restart.** `_init_buffers()` phát lại nến trước khi gọi `reconcile_on_startup()`. Nếu sàn đã nhận lệnh nhưng phản hồi đặt lệnh bị mất, SQLite còn `ORDER_UNKNOWN`. Bộ lọc nến TESTNET bỏ qua trạng thái này. Kiểm tra offline theo đúng thứ tự khởi động cho thấy sau năm nến và một lần đối soát thành công, intent trở thành `OPEN_ORDER` với `pending_bars_elapsed=0`. Một nến `INVALIDATED` trong khoảng đó cũng bị bỏ qua. Cần khôi phục trạng thái lệnh trước khi phát lại nến, hoặc lưu các nến cần đánh giá rồi xử lý sau khi xác nhận lệnh đang mở. Bổ sung test restart qua cả ranh giới đối soát và phát lại nến.

4. [execution/manager.py:1152] [R1] **Nội dung lỗi từ private API đi thẳng vào SQLite và log.** Nhánh từ chối lưu nguyên văn `sMsg`/`msg` vào decision và `last_error_msg` ở dòng 1156. Nhánh account config ở dòng 290 cũng log nguyên văn `msg`. Đã cho requester offline trả lại passphrase giả trong `sMsg` và xác nhận `execution_orders.last_error_msg` bằng đúng giá trị giả đó. Chỉ lưu mã lỗi đã kiểm tra và thông điệp nội bộ, hoặc lọc tập trung các credential và chữ ký của request trước khi chuyển dữ liệu cho manager. Phép thử chỉ dùng credential giả.

## Minor

Không ghi nhận mục riêng.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận mục riêng.

## Đã xác minh

- Đã đọc `handoff/TASK.md`, `handoff/REPORT.md`, mẫu audit và chạy `git diff c911ec3..HEAD`. HEAD là `a0c9061`, diff gồm 14 file.
- Chạy `python -B -m pytest -q -p no:cacheprovider` trên bản sao mã Python từ HEAD trong thư mục tạm, tách biệt với `.env` và dữ liệu workspace. Kết quả **293 passed in 111.85s**.
- Đã xác minh bốn đường lỗi ở trên bằng private requester giả và SQLite tạm. Một lượt kiểm tra kết thúc với lỗi dọn thư mục tạm trên Windows do logger còn mở file, sau khi đã in kết quả đối chiếu. Lượt kiểm tra riêng cho restart đã đóng logger và thoát mã 0.
- `git diff --check c911ec3..HEAD` và `git diff --check` đều thoát mã 0. `git status --porcelain` trước khi ghi báo cáo chỉ ghi nhận `handoff/AUDIT.md` đang bị xóa trong working tree.
