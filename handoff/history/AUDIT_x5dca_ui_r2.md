VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

- Vòng 2, phạm vi `90d94c0..7e37042` trên `engine.py` và `test_engine.py`. Cả 227 kiểm thử đều pass. Còn hai mục Major tái hiện được, ảnh hưởng đến cảnh báo DCA [R2] và số liệu hiệu năng trên dashboard [R1].
- Đã xác nhận các ca hồi quy vòng 1 về retry tạo track, phân biệt hai DCA khác nến, số dư DCA trước khi chốt TP1 cùng nến và thanh lý khi thiếu nến 4h. Test loopback đã kiểm tra trực tiếp các trường trong embed của cả ba loại sự kiện [R3].

## Blocker (bắt buộc sửa)

- Không phát hiện.

## Major

1. [engine.py:11175] [R2] **Mất cảnh báo DCA đã commit khi nến kế tiếp trong cùng lượt backfill ghi lỗi.** Tracker giữ các sự kiện đã ghi thành công tại [engine.py:3513]. Khi một nến sau ghi lỗi, hai nhánh live tại [engine.py:11175] và [engine.py:11185] lấy rồi bỏ cả danh sách. Đã tái hiện trên track XAU/1h có cờ `suspect_tz`, với checkpoint của luồng đi trước checkpoint của track. SQLite ghi `dca_count=1` tại nến `1700013600`. Chỉ lần lưu nến `1700017200` bị giả lập lỗi. Lần poll kế tiếp xử lý thành công nến đó, nhưng notifier nhận **0** cảnh báo. **Cách sửa** là chuyển các sự kiện đã commit qua `_dispatch_live_tracker_events()` ngay sau mỗi lượt backfill live, kể cả khi lô dừng giữa chừng. Giữ cơ chế dừng và thử lại nến lỗi. Test cần xác nhận DCA của nến đầu được gửi đúng một lần sau hai lượt poll.
2. [engine.py:8474] [R1] **Phản hồi hiệu năng cũ có thể ghi đè KPI của tài sản đang chọn.** Khi chuyển bộ lọc từ BTC sang ETH, phản hồi ETH đến trước và thẻ Liquidated Count hiển thị đúng `0`. Phản hồi BTC đến sau làm thẻ đổi thành `2` dù nút ETH vẫn được chọn. Net PnL, Avg ROI Margin và Pending Expired cũng nhận dữ liệu qua cùng lời gọi tại [engine.py:8537]. Việc tách cập nhật từ snapshot đã sửa được lỗi vòng 1, nhưng hai yêu cầu tới `/api/performance` vẫn có thể trả về ngược thứ tự. **Cách sửa** là gắn số thứ tự cho mỗi lần tải và chỉ cho lần mới nhất cập nhật `cachedPerfJsonStr` cùng giao diện. Thêm test trả hai phản hồi theo thứ tự ngược với lúc gửi.

## Minor

- [engine.py:7935] [R1 – giao diện] Dòng tín hiệu gắn nhãn “ĐỘ TIN CẬY: VỪA” mặc định cho cả khuyến nghị có nội dung “Cao 5/5” và sự kiện vòng đời. Nên lấy độ tin cậy từ khuyến nghị hoặc ẩn nhãn khi sự kiện không có trường này.

## Deferred Backlog (Không chặn APPROVED)

- [engine.py:7702] [R1 – ngoài phạm vi thẻ và bảng] Marker đã có đúng chiều BUY/SELL và đã loại sự kiện vòng đời. Việc lọc chỉ theo tài sản và gắn mọi marker vào `lastBar.time` tại [engine.py:7710] vẫn kế thừa cách đặt marker cũ. Trên chart BTC/1h, BUY của BTC/4h tại `14400` và SELL của BTC/1h tại `18000` cùng xuất hiện trên nến `21600`. Nên lọc thêm timeframe, đối chiếu `s.ts` với thời gian nến đang hiển thị và sắp marker theo thời gian trước khi vẽ.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đọc `AGENTS.md`, `handoff/TASK.md`, `handoff/REPORT.md`, audit vòng 1 và mẫu báo cáo. Chạy `git diff 90d94c0..HEAD -- engine.py test_engine.py`; đối chiếu các nhánh tracker, notifier, API và JavaScript với yêu cầu.
- `python -B -m pytest -q -p no:cacheprovider --tb=line` trên bản sao bốn file Python trong thư mục tạm đạt **227 passed in 91.46s**. Bộ test bao gồm simulator, snapshot, dashboard và webhook loopback trả HTTP 429.
- Kiểm tra bổ sung bằng Python với SQLite tạm và notifier giả đã xác nhận checkpoint, số DCA trong DB và số lần gửi sau retry. Lần chạy thăm dò đầu tiên đã khiến logger của engine ghi thêm vào `logs/app.log` trong workspace và gặp lỗi dọn DB tạm trên Windows. Lần xác minh lại đã chuyển log sang thư mục tạm, đóng kết nối và kết thúc với mã 0.
- `node -` biên dịch JavaScript nhúng và chạy các hàm dashboard với DOM cùng phản hồi HTTP giả. Đã xác nhận kết quả bộ lọc, marker và nhãn độ tin cậy nêu trên. Chưa chạy trình duyệt thực.
- `git diff --check 90d94c0..HEAD -- engine.py test_engine.py` trả mã **0**. `git diff --check` trên toàn working tree trả mã **1** do khoảng trắng cuối dòng có sẵn tại [PROJECT_ARCHITECTURE.md:3] và [PROJECT_ARCHITECTURE.md:5], ngoài diff được giao.
