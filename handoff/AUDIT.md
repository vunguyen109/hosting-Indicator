VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Task 3 còn ba mục Major, đều tái hiện tại cả `99b7318` và HEAD `3a868cf`. Bộ test đạt 233/233 tại commit Task 3 và 248/248 tại HEAD. Các số dòng bên dưới tham chiếu HEAD.

| Major ở Round 1 | Kết quả xác minh trên HEAD |
|---|---|
| 1. Whitelist Discord | Đã chặn ở orchestrator, kể cả khi bật riêng các cờ rule, startup và disk. Vẫn gửi được tín hiệu ngoài whitelist qua phương thức công khai `DiscordNotifier.dispatch_signal()`. Xem Major 1. |
| 2. Nhãn độ tin cậy trên Dashboard | Đã đóng. Feed nhận `confidence` từ `TradeAdvice`. Test chạy JavaScript bằng Node xác nhận cả nhãn BUY mức Cao và SELL mức Trung bình. Webhook vẫn dùng text tối giản. [engine.py:8324] [test_engine.py:11957] |
| 3. Telegram dự phòng | Đã khôi phục việc gửi rule và cảnh báo đĩa. Test xác nhận Telegram nhận một lần cho mỗi sự kiện. Kiểm tra nội dung thanh lý phát hiện một hồi quy cùng kênh. [test_engine.py:12002] Xem Major 2. |
| 4. Độ phủ HTTP | Đã đóng các ca thiếu của Round 1. TestServer nhận BUY, SELL và `ORDER_EXPIRED` từ `INVALIDATED`. Suite còn kiểm tra hết hạn theo số nến, startup, BB/ATR, JSON chỉ có `content`, token giả được che trong trường hiển thị và DCA gửi lại sau HTTP 429. [test_engine.py:11116] [test_engine.py:11618] [test_engine.py:11814] |

## Blocker (bắt buộc sửa)

Không phát hiện.

## Major

1. [engine.py:5221] [R1] **Whitelist chưa áp dụng tại `DiscordNotifier.dispatch_signal()`.** Với whitelist và các cờ mặc định, cùng hai tín hiệu `EMA_CROSS_UP` và `LIQUIDATED` tạo 0 POST qua orchestrator nhưng tạo 2 POST khi gọi phương thức này trực tiếp trên cùng notifier. Test tại [test_engine.py:11497] thậm chí yêu cầu gửi EMA thành công ở cấu hình mặc định. Áp dụng điều kiện whitelist và cờ rule trước khi gửi HTTP tại notifier, ghi nhận kết quả bị chặn để tránh retry. Cho các test vận chuyển cần EMA bật quyền gửi một cách tường minh và thêm ca TestServer kỳ vọng 0 POST ở cấu hình mặc định.

2. [engine.py:11343] [REGRESSION] **Telegram mất số tiền ký quỹ bị mất và được hoàn khi thanh lý.** Với cùng lệnh BUY BTC 1h, nhánh `_notifier=None` có `_tg` vẫn gọi Telegram đúng một lần. Ở `ce20181`, tin chứa giá thanh lý `$78.9605`, `forfeited_margin=$14.9704` và `margin_refund=$0.0000`. Ở cả hai bản sau, Telegram chỉ nhận loại sự kiện, mã, khung giờ, hướng và giá vì dùng text rút gọn của Discord tại [engine.py:4979]. Chọn formatter theo kênh để giữ các số tiền đã có trong tin Telegram. Bổ sung assertion trên chính nội dung truyền vào `TelegramDispatcher.send()`.

3. [engine.py:11351] [engine.py:11441] [R1] **Bộ lọc Discord làm mất bản ghi chi tiết ở chế độ Web & Console.** Khi webhook trống, `ce20181` ghi hai dòng `[SIGNAL DETECTED]` cho EMA và thanh lý, kèm mã, khung giờ và giá. Cùng đầu vào trên HEAD, feed vẫn có cả hai sự kiện nhưng log chỉ còn tên EMA và dòng kết sổ của tracker. Giá thanh lý `78.9605` biến mất khỏi log. Ghi nhận sự kiện cục bộ trước khi lọc kênh HTTP, giữ giá và ngữ cảnh cho mỗi sự kiện. Kiểm tra đồng thời nội dung log và số POST bằng 0.

## Minor

Không ghi nhận.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đọc `handoff/TASK.md`, `handoff/REPORT.md`, `handoff/history/AUDIT_discord_minimal_r1.md` và đối chiếu toàn bộ `git diff ce20181..99b7318 -- engine.py test_engine.py`. Đã kiểm tra lại các đường gọi Task 3 sau thay đổi `99b7318..3a868cf`. Hai file nguồn trong working tree khớp HEAD.
- Chạy toàn bộ suite qua `pytest.main(["-q", "-p", "no:cacheprovider", "--tb=short"])` bằng `python -B` trong thư mục tạm chỉ chứa mã nguồn và test, với kết nối mạng giới hạn ở loopback. `99b7318` đạt **233 passed trong 75,54 giây**, khớp số test trong REPORT. `3a868cf` đạt **248 passed trong 97,25 giây**. Cả hai lần đều gồm `test_x5dca_simulation.py`.
- `git diff --check ce20181..99b7318 -- engine.py test_engine.py` và `git diff --check ce20181..HEAD -- engine.py test_engine.py` đều thoát mã 0.
- [R2] Đối chiếu điểm phát sự kiện sau khi lưu SQLite tại [engine.py:3814] và [engine.py:4024]. Các test kiểm tra rollback, khóa bốn thành phần và cutoff lịch sử đều pass. Payload từ tracker thật qua TestServer có giá DCA, `(+25% lệnh)`, TP mới và các TP còn lại khi kích hoạt SL.
- Kiểm tra độc lập dùng TestServer loopback cho Major 1. Với Major 2 và 3, đã dùng cùng chuỗi nến tạo thanh lý trên `ce20181`, `99b7318` và `3a868cf`, thu nội dung gửi Telegram bằng hàm thay thế và thu log từ logger của engine.
