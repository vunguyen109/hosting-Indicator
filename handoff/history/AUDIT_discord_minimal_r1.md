VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Vòng 1, phạm vi `ce20181..9bb565d`. Cả 229 test đều pass. Luồng lifecycle đã gửi đúng text DCA, SL và hết hạn theo thời gian, đồng thời giữ sự kiện hết hạn đến sau khi ghi SQLite thành công. Còn bốn mục Major liên quan đến whitelist, hai hành vi đã có và độ phủ HTTP theo [R3].

## Blocker (bắt buộc sửa)

Không phát hiện.

## Major

1. [engine.py:11022] [R1] Bật riêng `DISCORD_RULE_SIGNALS_ENABLED` và giữ nguyên whitelist khiến `EMA_CROSS_UP` tạo một HTTP POST dù loại này nằm ngoài danh sách. [engine.py:11689] và [engine.py:5967] cũng gửi trực tiếp banner và cảnh báo đĩa theo cờ riêng. Áp dụng điều kiện thuộc whitelist cho mọi đường gửi Discord, kể cả lần thử lại. Các test cần bật tín hiệu cũ để kiểm tra retry có thể thêm loại đó vào whitelist cục bộ.
2. [engine.py:10991] [REGRESSION] Feed Dashboard mất nhãn độ tin cậy cho khuyến nghị BUY và SELL. Cùng một BUY mức `Cao` và SELL mức `Trung bình`, nội dung feed ở `ce20181` khớp điều kiện tại [engine.py:8037], còn text tối giản ở HEAD khiến cả hai rơi vào nhãn chung `KHUYẾN NGHỊ X5-DCA`. Lưu độ tin cậy từ `TradeAdvice` vào dữ liệu feed và dùng trường đó để hiển thị nhãn. Giữ nội dung webhook ở định dạng tối giản.
3. [engine.py:11013] [REGRESSION] Cờ Discord cũng chặn nhánh Telegram dự phòng. Với `_notifier=None`, có `_tg` và cùng một `EMA_CROSS_UP`, số lần gọi Telegram giảm từ 1 ở `ce20181` xuống 0 ở HEAD. [engine.py:5967] cũng áp cờ Discord khi `DiskWatchdog` nhận một `TelegramDispatcher`. Chọn kênh trước khi áp chính sách Discord và giữ hành vi gửi, thử lại của Telegram.
4. [test_engine.py:11002] [R3] TestServer chỉ xác nhận ba payload thành công gồm DCA, SL và hết hạn theo số nến. BUY được kiểm bằng spy, SELL chưa đi qua webhook trong suite và nhánh `INVALIDATED` dừng ở formatter tại [test_engine.py:11401]. Test tại [test_engine.py:11327] cũng chưa chạy startup mặc định hoặc phát BB/ATR để đếm POST. Bổ sung các ca qua TestServer, kiểm tra số POST cho từng đầu vào, hướng lệnh và JSON chỉ có `content`. Đặt token giả trong một trường thực sự được hiển thị để kiểm tra `redact()` trên payload.

## Minor

Không ghi nhận.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff ce20181..HEAD -- engine.py test_engine.py` đã được đối chiếu với `TASK.md` và `REPORT.md`. `git diff --check ce20181..HEAD -- engine.py test_engine.py` trả mã 0. Hai file trong working tree khớp HEAD.
- `python -B -m pytest -q -p no:cacheprovider --tb=short` trên bản sao nguyên nội dung trong thư mục tạm cho kết quả **229 passed** trong 103,22 giây. Lần chạy đầu từ thư mục tạm trống có 1 lỗi vì test tại [test_engine.py:1310] mở `engine.py` theo đường dẫn tương đối. Lần chạy đủ nguồn đã xác minh lại ca đó.
- `python -B -m pytest test_x5dca_simulation.py -q -p no:cacheprovider` cho kết quả **13 passed**.
- Kiểm tra độc lập bằng `aiohttp.test_utils.TestServer` trên loopback ghi nhận BUY và SELL mỗi loại một POST chỉ chứa `content`. Khi bật riêng cờ rule, server nhận thêm một POST cho EMA ngoài whitelist.
- Đối chiếu cùng đầu vào trên `ce20181` và HEAD xác nhận thay đổi nhãn Dashboard và số lần gọi Telegram nêu ở mục 2 và 3.
