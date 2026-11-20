VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md`, `handoff/REPORT.md` vòng 17 và `git diff 09f0ab8..HEAD` tại `ea3adad`. Ba ca hồi quy vòng 17 đạt. Hai phép thử độc lập qua luồng poll phát hiện 2 Major ảnh hưởng đến advice công bố và retry cảnh báo Discord.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:8722–8727, 8743–8747, 8808–8817, 7372–7419; test_engine.py:6296–6348] **WP-3 — Poll sửa nến đã đóng nhưng vẫn công bố advice cũ.** Khi nguồn trả OHLCV đã sửa tại timestamp bằng checkpoint, `_process_asset_close()` cập nhật buffer, snapshot chỉ báo và lịch sử RuleEngine. Nhánh `not new_closed` sau đó thoát khỏi luồng tính advice. `/api/snapshot` lấy advice từ cache cũ và dùng giá mới để tính trường `validity`. Trong phép thử BTC `1h`, nguồn sửa giá close từ `129.5` thành `95.0` tại cùng timestamp. Sau poll, snapshot có close `95.0` nhưng advice vẫn là `BUY` với điểm `1`. Hot reload với đúng dữ liệu đó tính ra `WAIT` với điểm `2`. Test vòng 17 kiểm tra close trong buffer và snapshot, nên vẫn đạt. Hãy tính lại advice công bố sau khi hợp nhất các snapshot đã sửa, kể cả advice của khung tham chiếu phần lịch sử vừa đổi nếu nằm trong cửa sổ as-of. Giữ nguyên checkpoint tracker và trạng thái giao cảnh báo trong lượt tính lại. Thêm ca đối chiếu payload advice qua poll và hot reload khi timestamp giữ nguyên.
- [engine.py:3999–4017, 8449–8456, 8494–8500, 8538–8547, 8833–8834; test_engine.py:4653–4715, 6423–6485] **WP-DISCORD — Cảnh báo HTTP 429 vượt ngưỡng chờ bị xóa khi checkpoint tiến.** Khi `retry_after` vượt 60 giây, `send()` kết thúc lượt HTTP và orchestrator xếp mục vào hàng chờ theo timestamp nến. Hàng chờ chỉ được đọc khi RuleEngine đánh giá lại đúng timestamp đó. Poll đã chốt checkpoint sẽ bỏ qua nến cũ, rồi xóa mục khi xử lý nến mới. Với HTTP mock trả `429` và `retry_after=65`, phép thử gọi `_process_asset_close()` ba lần. Lượt đầu xếp mục vào hàng chờ với một request. Poll lại cùng nến vẫn có một request. Sau khi đồng hồ tiến một giờ, poll nến kế tiếp xóa mục và tổng request vẫn là một. Test vòng 17 gọi trực tiếp `_dispatch_signal_once()` để thử lại nên bỏ qua checkpoint. Hãy lưu thời điểm retry từ `retry_after` và sử dụng hàng chờ có giới hạn, được xử lý độc lập với checkpoint nến. Thêm test qua luồng poll hoặc scheduler để kiểm tra không gửi sớm và gửi lại khi đã hết hạn chờ.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD --check` thoát mã 0. `git status --porcelain` trước khi ghi audit cho thấy ba thay đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh`. Ba tệp này nằm ngoài diff commit.
- Chạy `python -B` với `pytest -q -p no:cacheprovider` trên hai nhóm đã chọn. Nhóm chạy trực tiếp có **16 passed**. Nhóm dùng SQLite trong RAM có **11 passed**, gồm cả 3 ca vòng 17 và các ca MTF, fill/SL/expiry, Discord HTTP giả lập và so sánh Q1. Môi trường dùng Python 3.12.9, aiohttp 3.13.3 và pytest 8.2.2. Chưa xác minh độc lập kết quả **165 passed** trong REPORT vì bộ đầy đủ ghi fixture SQLite và tệp cấu hình thử nghiệm ra đĩa.
- Hai probe qua `_process_asset_close()` xác nhận kết quả ở mục Major với nến UTC và HTTP mock. Các phép thử chạy từ thư mục con không có `.env` và không gọi API production.
- `compile()` trong bộ nhớ đạt cho cả 8 tệp Python được Git theo dõi. Không có Ruff hoặc Flake8 trong môi trường. Repo chạy Python trực tiếp và không có bước build riêng.
