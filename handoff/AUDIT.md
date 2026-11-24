VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md`, `handoff/REPORT.md` vòng 21 và `git diff 09f0ab8..HEAD` tại `e547571`. Bốn test vòng 21 đều đạt trong môi trường kiểm tra chỉ đọc. Còn 3 Major đã được tái hiện, liên quan đến xử lý nến trùng, đổi webhook khi đang có cảnh báo chờ gửi lại và che token trong log.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:7994–7995, 8042–8057, 8454–8456] **WP-2 / D1–D4 — Poll giữ bản nến cũ khi cùng một phản hồi chứa hai bản có chung timestamp.** Đường fetch một trang chuyển thẳng danh sách nến vào bộ lọc. Bộ lọc nhận bản đầu tiên và tăng `expected_ts`, khiến bản sau cùng timestamp bị bỏ qua trước khi tới `CircularBuffer.push()`. Probe qua `_process()` với một lệnh BUY đã mở và SL 95 cho thấy tracker xử lý bản có low 99 thay cho bản cập nhật có low 94. Lượt poll tiếp theo sửa được buffer, nhưng checkpoint đã qua nến đó nên tracker vẫn giữ lệnh mở. Chuẩn hóa theo timestamp và giữ bản cuối trong phản hồi trước khi lọc lưới và đánh giá tracker. Thêm test ở mức poll với hai bản nến khác OHLC, kiểm tra cả buffer lẫn kết quả SL.

- [engine.py:8573–8594, 8653–8669, 8811–8815, 7742–7746] **WP-DISCORD — Hàng đợi vẫn áp hạn `429` của webhook cũ sau khi đổi đích.** Hạn theo URL trong `DiscordNotifier` được ghi đúng. Hàng đợi lại lưu hạn đó thành `due_ts` của tín hiệu mà không lưu đích đã tạo hạn. Probe cho webhook A trả `429` tại `t=1000` với `retry_after=65`. Sau khi đổi sang B tại `t=1001`, B nhận ngay một tín hiệu mới, còn tín hiệu đang chờ chỉ được gửi tới B tại `t=1065`. Gắn thời gian chờ do `429` với webhook tương ứng. Khi đổi đích, đánh thức vòng retry để tính lại lịch theo webhook đang cấu hình, đồng thời giữ số lần thử và thời gian chờ do các lỗi khác. Thêm test đổi URL qua luồng cấu hình sau khi tín hiệu đã vào hàng đợi.

- [engine.py:468–496, 7716–7725, 197–210] [test_engine.py:5154–5186] **WP-DISCORD — Lỗi lưu cấu hình có thể ghi token của URL đang được cập nhật ra log.** `redact()` nhận diện URL đầy đủ và token của cấu hình đang hoạt động. Tại thời điểm lưu thất bại, token mới chưa có trong `CONFIG` hoặc biến môi trường. Test hiện có mô phỏng `PermissionError` chứa riêng token mới và xác nhận HTTP 500 đã che token, nhưng log mức ERROR vẫn chứa nguyên token giả lập. Chỉ ghi loại lỗi và thông tin cố định ở các nhánh lỗi lưu cấu hình, hoặc truyền các giá trị nhạy cảm đang cập nhật vào cơ chế che log trước khi ghi. Bổ sung assertion cho cả log và nội dung phản hồi.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD` và `git diff --check 09f0ab8..HEAD` thoát mã 0. Các sửa đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit được giao.
- Chạy hai tệp test qua `python -B` và `pytest -q`, tắt cache, chặn đọc `.env` của dự án và chặn ghi tệp. Dùng SQLite trong RAM. Kết quả **162 passed, 15 skipped, 1 deselected in 21.70s**. Một ca được loại vì cần ghi tệp cấu hình để hoàn tất request HTTP, 15 ca được bỏ qua khi chạm chốt chặn ghi tệp. Kết quả **178 passed** trong REPORT chưa được xác minh đầy đủ.
- Chạy riêng `-k TestRound21AuditFixes` với cùng chế độ SQLite trong RAM. Kết quả **4 passed, 174 deselected in 0.08s**. Hai probe độc lập tái hiện nến trùng và đổi webhook khi đang có tín hiệu chờ. Test lỗi lưu cấu hình xác nhận token giả lập xuất hiện trong log dù test báo pass.
- Biên dịch cú pháp bằng `compile()` trong bộ nhớ thành công cho cả 8 tệp Python Git theo dõi. Môi trường thiếu Ruff và Flake8.
