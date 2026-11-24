VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md`, `handoff/REPORT.md` vòng 22 và `git diff 09f0ab8..HEAD` tại `5cf08af`. Bản sửa nến trùng giữ đúng bản OHLCV cuối trong cùng lượt poll. Các ca hồi quy vòng 22 đều đạt với dữ liệu giả lập. Ba phép thử bổ sung xác nhận 3 Major.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:4457–4479, 4693–4706, 4820–4826, 7995–8008, 8082–8095] **WP-2 / D1–D3 — Tracker bỏ qua nến XAU 4h có giao dịch khi mốc đóng rơi vào cuối tuần.** Theo lịch hiện có, phiên thứ Sáu kết thúc lúc 22:00 UTC. Nến mở lúc 20:00 UTC có phần giao dịch trước giờ nghỉ và mang timestamp đóng 00:00 UTC thứ Bảy theo quy ước `open + 4h`. Trong phép thử qua TwelveData giả lập và `_process()`, fetcher trả nến này với low 94, nhưng bộ lọc lưới nhảy thẳng từ 20:00 thứ Sáu đến 00:00 thứ Hai. Track BUY có SL 95 vẫn `open` dù checkpoint đã tiến tới thứ Hai. Hãy dùng cùng quy tắc xét khoảng mở–đóng có giao với phiên XAU cho fetch, lịch poll và backfill, đồng thời giữ bộ lọc nến synthetic phẳng. Thêm test poll và restart với nến giao phiên chạm SL.

- [engine.py:3969–3989, 4057–4091, 8582–8588, 8877–8886] [test_engine.py:7519–7606] **WP-DISCORD — Đổi URL vẫn để cảnh báo đang chờ bên trong `send()` ngủ theo hạn của webhook cũ.** Với HTTP giả lập, A trả `429` tại giây 1000 với `retry_after=45`. `POST /api/config` đổi sang B tại giây 1001 và trả 200, nhưng tín hiệu vẫn nằm trong tác vụ gửi đang ngủ. B chỉ nhận POST tại giây 1045. Vòng retry được đánh thức khi đổi URL, nhưng tín hiệu này chưa vào hàng đợi. Test hiện tại dùng 65 giây nên đi qua nhánh đưa tín hiệu vào hàng đợi ngay. Hãy đưa cả lượt chờ ngắn do `429` về hàng đợi gắn với URL hoặc cho phép thay đổi cấu hình đánh thức riêng lượt chờ đó. Thêm test đổi A sang B trong lúc `send()` đang đợi và xác nhận A vẫn giữ giới hạn của nó.

- [engine.py:197–210, 468–499, 3877–3906, 7735–7743] [test_engine.py:7634–7648] **WP-DISCORD — Bộ lọc che log bỏ sót token webhook hợp lệ theo validator nếu token bắt đầu bằng `YOUR_` hoặc `your_`.** Validator kiểm tra tiền tố placeholder trên toàn URL, còn `redact()` áp dụng điều kiện này cả cho token đã tách từ URL hợp lệ. Với token giả lập có tiền tố đó và `PermissionError` chỉ mang token, lỗi qua `POST /api/config` trả 500 đã che dữ liệu, nhưng cả cảnh báo stdout lẫn log ERROR đều chứa token. Hãy luôn che token được tách từ URL đã qua xác thực hoặc chỉ ghi loại lỗi cố định ở cả hai nhánh lưu cấu hình. Thêm assertion cho stdout, log ERROR và phản hồi bằng fixture có tiền tố này.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD` và `git diff --check 09f0ab8..HEAD` thoát mã 0. Đã đối chiếu riêng `git diff HEAD^..HEAD` cho vòng 22. Các thay đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit được giao.
- Chạy hai tệp test bằng `python -B` và pytest `-q` trong chế độ chỉ đọc, với SQLite trong RAM, tắt cache và chặn truy cập `.env` của dự án. Lượt cuối ghi nhận **167 passed, 13 skipped, 1 deselected in 22.82s**. Một ca cần lưu cấu hình thật được loại khỏi lượt chạy và 13 ca chạm chốt chặn ghi tệp được bỏ qua. Một test dựa vào thời gian thực thất bại ở lượt trước và đạt khi chạy riêng lẫn khi chạy lại bộ test. Kết quả **181 passed** trong REPORT chưa được xác minh đầy đủ.
- Chạy nhóm test vòng 22, test log khi ghi cấu hình lỗi và test retry không chặn giữa các tài sản. Kết quả **5 passed, 168 deselected in 0.23s**. Ca lỗi ghi dùng tệp tạm và `fdopen` giả lập trong bộ nhớ. Ba phép thử độc lập ở trên dùng dữ liệu, thời gian và HTTP giả lập.
- Biên dịch cú pháp bằng `compile()` trong bộ nhớ thành công cho cả 8 tệp Python Git theo dõi. Môi trường thiếu Ruff và Flake8, đồng thời đang dùng `aiohttp 3.13.3`, trong khi `requirements.txt` ghim `3.9.5`.
