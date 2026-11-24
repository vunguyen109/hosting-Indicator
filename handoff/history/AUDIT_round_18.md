VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md`, `handoff/REPORT.md` vòng 18 và `git diff 09f0ab8..HEAD` tại `c566a75`. Ca hồi quy sửa OHLCV cùng timestamp xác nhận advice được tính lại và khớp với hot reload trên các trường được kiểm tra. Còn 2 Major trong cơ chế retry Discord.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:3985–4019, 8495–8508, 8532–8547, 8574–8588] **WP-DISCORD — Hai đường gửi lại có thể vi phạm `retry_after`.** Probe qua `_process_asset_close()` với HTTP giả lập trả `429` và `retry_after=65` cho thấy sau một lần ghi tracker thất bại, checkpoint giữ nguyên và cùng cảnh báo được gửi lại ở giây 30. Đường replay theo nến bỏ qua hạn đã lưu trong `_deferred_retries`. Ở ca khác, ba phản hồi `429` với `retry_after=20` đến ở giây 0, 20 và 40. Lần gửi kế tiếp diễn ra ở giây 45 vì `send()` bỏ mất hạn của phản hồi cuối khi hết lượt thử nội bộ. Hãy giữ thời điểm gửi sớm nhất cho mọi phản hồi `429` kết thúc lượt gửi và kiểm tra hạn tại điểm gửi chung cho cả replay theo nến và hàng chờ. Thêm hai ca hồi quy qua luồng poll để kiểm tra số request trước và sau hạn.

- [engine.py:8465–8475, 8642, 8745, 8933–8964, 9044–9058; test_engine.py:6544–6604] **WP-DISCORD — Cảnh báo đến hạn vẫn chờ poll nến tiếp theo.** Luồng chạy thật chỉ xả hàng chờ sau khi hoàn thành fetch nến. Với cấu hình mặc định và đồng hồ tại thứ Bảy 21/11/2026 lúc 12:00:35 UTC, lịch của các tài sản đang bật cho thấy lần poll sớm nhất còn 3.570 giây. Cảnh báo có `retry_after=65` vì thế có thể bị trễ thêm ít nhất 3.505 giây sau hạn chờ. Test vòng 18 gọi trực tiếp `_flush_deferred_retries()` ở giây 70 nên không đi qua lịch chạy này. Hãy cho tác vụ retry của notifier tự thức theo mốc đến hạn, độc lập với fetch nến, và quản lý tác vụ đó trong vòng đời `run()`. Thêm ca kiểm thử có đồng hồ giả chạy qua tác vụ retry khi toàn bộ scheduler nến đang ngủ.

## Minor

- [engine.py:7754, 8744–8771] `_advice_refresh_streams` được khởi tạo nhưng không có nơi đọc hoặc ghi sau đó. Hãy xóa trường này vì `refresh_tfs` đã quản lý việc tính lại advice trong mỗi lượt poll.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff --check 09f0ab8..HEAD` thoát mã 0. `git status --porcelain` trước khi ghi audit ghi nhận các thay đổi cục bộ có sẵn tại `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh`. Các file này nằm ngoài diff commit. Lịch sử Git xác nhận các thay đổi của `handoff/AUDIT.md` trong phạm vi review thuộc các commit Auditor.
- Chạy hai tệp test bằng `python -B` và `pytest -q` với cache tắt, SQLite trong RAM và bộ lọc bỏ qua các ca cần ghi file. Kết quả **153 passed, 14 deselected in 22.80s**, gồm cả hai ca vòng 18. Kết quả **167 passed** của REPORT chưa được xác minh độc lập vì 14 ca còn lại dùng file fixture hoặc log trên đĩa.
- Hai probe HTTP giả lập qua `_process_asset_close()` xác nhận các mốc gửi sớm. Probe lịch UTC qua `_next_asset_schedule()` xác nhận lần poll sớm nhất sau 3.570 giây. Các probe chạy với dữ liệu giả lập, không gọi API production hoặc đọc `.env`.
- `compile()` trong bộ nhớ đạt cho cả 8 tệp Python được Git theo dõi. Môi trường không có Ruff hoặc Flake8. Repo không có bước build riêng.
