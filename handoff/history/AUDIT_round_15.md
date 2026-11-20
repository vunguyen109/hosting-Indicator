VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md`, `handoff/REPORT.md` vòng 15 và diff `09f0ab8..e64aa4d`. Cả 160 ca kiểm thử đều đạt. Còn 2 Major về nến bù trong buffer MTF và hàng chờ cảnh báo, cùng 1 Minor về tài liệu vận hành.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:8196–8206, 8483–8487, 8622–8631, 8687–8709] **WP-3 — Khi buffer đã có 60 nến, nến bù vẫn bị bỏ qua dù nguồn đã trả về.** Ca mới ở [test_engine.py:6038–6087] chỉ khởi tạo buffer có 5 nến. Đường poll chỉ gọi `_merge_historical_into_buffer()` khi `len(buf) < 60`. Từ 60 nến trở lên, `_push_if_not_older()` bỏ qua mọi nến cũ hơn đỉnh buffer. Đường hot reload cũng dùng hàm này để nạp lịch sử. Qua `_init_buffers()` và poll chung BTC `1h`/`4h`, buffer `1h` có đúng 60 nến và thiếu nến tại `T−2h`. Lượt poll trả về nến đó trong cửa sổ 5 nến, nhưng buffer vẫn thiếu và checkpoint tiến đến `T`. Tại cùng mốc `T`, EMA50 và ATR lần lượt là `100.00` và `2.00`, trong khi buffer đầy đủ cho `102.17` và `9.55`. Snapshot sai này cũng được dùng khi quyết định cho khung `4h`. Hãy hợp nhất nến lịch sử đã trả về theo timestamp trong cửa sổ giữ lại ở cả poll và hot reload. Tính lại snapshot và khởi tạo lại trạng thái RuleEngine theo thứ tự nến khi nội dung cửa sổ đổi, kể cả khi buffer đã đầy và độ dài giữ nguyên. Bổ sung ca hồi quy có từ 60 nến trở lên và đối chiếu snapshot tại mốc đồng đóng với lịch sử đầy đủ.
- [engine.py:4042–4049, 7729–7730, 8392–8408, 8431–8448, 8734] **WP-DISCORD — Hàng chờ retry tích lũy cả tín hiệu bị cooldown hoặc dedup chặn.** `dispatch_signal()` trả `False` cho cả kết quả chặn có chủ đích lẫn lỗi gửi. Orchestrator chỉ xóa mục khỏi `_pending_retry_signals` khi gửi thành công và chỉ thử lại khi replay đúng timestamp. Sau khi checkpoint tiến, mục cũ vẫn nằm trong dict và mỗi lần đánh giá nến lại sao chép rồi quét toàn bộ dict. Probe dùng `DiscordNotifier` ở chế độ console với cooldown mặc định và hai tín hiệu cùng luồng trên mỗi nến. Sau 1.000 nến, còn đúng 1.000 mục bị chặn trong hàng chờ, trong khi `alert_history` đã dừng ở giới hạn 200. Điều này xảy ra trong vận hành bình thường, kể cả khi gửi cảnh báo hoạt động ổn định. Hãy phân biệt tín hiệu đã giao, tín hiệu bị chặn theo chính sách và lỗi gửi có thể thử lại. Dọn mục khi checkpoint tiến qua nến nếu retry chỉ dành cho replay, đồng thời đặt giới hạn kích thước hoặc thời gian lưu. Tra cứu theo nến thay vì quét toàn bộ hàng chờ và bổ sung ca hồi quy lâu dài dùng notifier thật ở chế độ console hoặc HTTP giả lập.

## Minor

- [README.md:6, 36, 58, 138–139] **WP-DISCORD — Phần mở đầu và sơ đồ vẫn trình bày Telegram như một kênh cảnh báo tùy chọn của dịch vụ.** `run()` luôn tạo `_notifier` và `_dispatch_signal_once()` chỉ dùng Telegram khi `_notifier` không tồn tại. Khi thiếu URL Discord, notifier chuyển sang console. Hãy mô tả luồng vận hành là Discord Webhook hoặc console và ghi rõ các biến Telegram được giữ cho tương thích cấu hình cũ.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã chạy `git diff 09f0ab8..HEAD`, kiểm tra diff riêng của vòng 15 và đối chiếu mã nguồn, test, README với REPORT. Các thay đổi cục bộ sẵn có ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit. `git diff --check 09f0ab8..HEAD` báo hai dấu cách cuối dòng tại `README.md:4`, dùng để ngắt dòng Markdown.
- Chạy toàn bộ `test_engine.py` và `test_x5dca_simulation.py` bằng `python -B` và `pytest -q -p no:cacheprovider` trong thư mục tạm, với SQLite, log, state và dotenv thử nghiệm. Kết quả **160 passed in 46.44s**, mã thoát 0. Môi trường dùng Python 3.12.9 và aiohttp 3.13.3. Phiên bản aiohttp 3.9.5 được ghim trong `requirements.txt` và các API production chưa được xác minh.
- Chạy hai probe độc lập với nến UTC và dữ liệu giả lập, xác nhận các hành vi ở hai mục Major. Probe in được kết quả trước khi Windows báo lỗi dọn thư mục tạm do log còn mở. Kiểm tra cú pháp bằng `compile()` trong bộ nhớ đạt cho cả 8 file Python được Git theo dõi. Repo dùng Python trực tiếp và không có bước build riêng. Ruff không có trong môi trường.
