VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md` và REPORT vòng 28 với diff `09f0ab8..05b69eb`. Hai test mới đạt trong SQLite RAM. Còn hai lỗi Major khiến trạng thái lệnh và mẫu thống kê thay đổi theo thời điểm nến `4h` đến hoặc theo luồng khôi phục.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:2885–2981, 3102–3119, 8430–8435, 8534–8539, 9402–9447] **D1/D2/D4 — Backfill có thể khớp lệnh limit sau một mốc đáng lẽ đã hủy lệnh.** Poll có đủ hai khung áp dụng advice vô hiệu hóa ngay khi nến đóng mà lệnh chưa khớp. Các luồng backfill chạy OHLC qua nhiều nến thiếu advice, rồi chỉ có thể áp dụng advice đến muộn nếu nến đó trùng `last_evaluated_candle_ts` và lệnh còn `pending_entry`. Với BUY limit XAU `1h` tại 100, SL 95, nến 04:00 UTC có low 101 và advice giả lập `invalidated`. Nến 05:00 mở 99, low 94. Poll có nến `4h` đúng lúc ghi `invalidated` tại 04:00 với `actual_entry=NULL`. Khi `4h` đến sau 05:00, cả poll, reload và restart đều ghi `closed_sl` tại 05:00 với `actual_entry=99`. → Dùng chung thứ tự xử lý theo nến. Nếu một lệnh limit chưa chạm entry và còn chờ advice ở mốc đóng, giữ trạng thái có thể khôi phục đủ để áp dụng quyết định đó trước khi chốt kết quả của các nến sau. Thêm test đối chiếu nến `4h` đến đúng lúc và đến sau ít nhất hai nến `1h`, gồm cả trường hợp chạm ngưỡng expiry.
- [engine.py:8430–8460, 8534–8566, 9402–9435] **D1/D2 — Reload và restart bỏ qua cơ hội tạo track giữa các nến đã xác nhận.** Poll xử lý theo thứ tự nến và thử tạo track ngay sau khi track cũ kết thúc. Reload và restart backfill track cũ hết lịch sử rồi chỉ xét advice ở nến cuối, sau đó lưu checkpoint qua các nến bị bỏ qua. Tái hiện với cùng dữ liệu OHLC hai khung và `ConfluenceDecisionEngine.decide()` thật. Track XAU `1h` cũ đóng SL lúc 04:00 UTC trong cả ba luồng. Advice BUY tại 04:00 có điểm 5 và entry 156.6569. Poll tạo track này, khớp và ghi `ambiguous` lúc 05:00. Reload và restart thiếu hẳn bản ghi đó nên `closed_count` và `ambiguous_count` khác nhau. → Áp dụng cùng chính sách tạo track theo nến đã đồng bộ ở cả ba luồng. Dùng luồng replay theo thứ tự nến cho các mốc chưa xử lý, giữ ràng buộc D5 và tắt phát cảnh báo lịch sử khi khởi động.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD`, `git diff HEAD^..HEAD -- engine.py test_engine.py` và `git diff --check 09f0ab8..HEAD`. Kiểm tra whitespace đạt. Các sửa đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài dải commit.
- Chạy pytest qua `python -B` với SQLite RAM, tắt cache và chặn đọc `.env` của dự án. Lượt cuối đạt **178 passed, 17 skipped, 1 deselected in 20.39s**. Các ca bỏ qua hoặc loại khỏi lượt chạy cần ghi tệp. Ca bị loại là test tích hợp POST cấu hình hợp lệ cần lưu cấu hình. Lượt lọc vòng 26–28 đạt **5 passed, 191 deselected in 0.24s**. Môi trường audit dùng `aiohttp 3.13.3`, còn `requirements.txt` ghim `3.9.5`. Kết quả **196 passed** trong REPORT chưa được xác minh với lưu trữ trên đĩa.
- Tái hiện độc lập hai lỗi Major qua các luồng điều phối với nguồn OHLC giả lập và truy vấn trực tiếp SQLite RAM. Biên dịch cú pháp trong bộ nhớ đạt cho cả 8 tệp Python do Git theo dõi.
- Logger tự khởi tạo khi import engine ở lượt kiểm thử đầu và ghi thêm vào `logs/app.log`. Các lượt kiểm tra sau đã vô hiệu hóa bước khởi tạo logger ghi tệp.
