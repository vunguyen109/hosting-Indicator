VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu TASK và REPORT vòng 13 với diff đến commit `cd2a4a8`. Bộ test hiện có qua đủ 153 ca. Các probe độc lập tái hiện 3 lỗi Major ảnh hưởng đến kết quả MTF lúc khôi phục, thứ tự ghi track và trạng thái lệnh tại nến hết hạn. Có thêm 2 mục Minor về cảnh báo gửi lặp và tài liệu cấu hình.

## Blocker (bắt buộc sửa)

Không có.

## Major

- [engine.py:7958–7962, 8409–8414, 8532–8552, 8630–8655] [test_engine.py:5656] **WP-3. Khung hồi phục có sẵn vài nến vẫn bỏ mất lịch sử vừa tải.** `_process_asset_close()` yêu cầu 300 nến khi buffer có dưới 60 nến, nhưng chỉ nạp lại lịch sử nếu buffer rỗng. Với 5 nến 4h lúc startup, lượt retry tại mốc đồng đóng nhận đủ lịch sử và nến mới. `_push_if_not_older()` bỏ toàn bộ nến cũ hơn `buf.latest`, khiến buffer chỉ tăng lên 6. Engine vẫn chốt checkpoint tại mốc đó, với EMA chậm và ATR của 4h đều là `None` và advice 1h có `mtf_agreement=None`. Hãy hợp nhất lịch sử đã xác nhận với buffer theo timestamp trước khi replay, giữ thứ tự và checkpoint hiện có. Thêm ca hồi quy dùng buffer có sẵn 5 nến và nguồn trả đúng giới hạn, kiểm tra chỉ báo cùng kết quả MTF của batch.
- [engine.py:2752–2765, 8108–8128] [test_engine.py:5770] **D1/D2. Startup có thể chèn track hồi tố trước một track đã ghi.** Truy vấn trong `maybe_create_track()` chỉ phát hiện track bắt đầu trước hoặc đúng mốc advice. Nếu DB đã có track 1h tín hiệu tại T+4h, đóng tại T+5h, còn khung 4h thiếu nến T+4h lúc restart, startup lùi advice 1h về T+3h và vẫn chấp nhận một BUY hợp lệ tại đó. Probe khớp track mới tại T+4h và xác nhận nó vẫn mở sau T+5h, chồng lên track đã đóng trong DB. Hãy giữ thứ tự ghi track bằng checkpoint lưu trong DB cho từng luồng, hoặc từ chối tạo track tại mốc cũ hơn một track đã ghi trên cùng luồng. Thêm ca restart có track đã đóng bắt đầu sau mốc advice bị lùi.
- [engine.py:3145–3191, 3279–3314, 3384–3399] **D3/V3. TP một phần trên nến hết hạn cho hai kết quả tùy điểm chạm.** Ở nến thứ 72 sau khi khớp BUY tại 100 với SL 95, TP1 110 và TP2 120, lệnh chạm TP1. Khi nến mở cửa đúng 110, nhánh xử lý giá mở tiếp tục đến expiry, đóng phần còn lại tại 107 và ghi `expired` với `+1.64R`. Khi nến mở tại 108 rồi chạm cùng TP1 trong phiên, nhánh intrabar ghi `partial_tp1` với `+0.80R` và giữ phần còn lại. Cả hai ca có cùng giá khớp TP1. Hãy ghi nhận TP đã khớp trên nến hiện tại cho cả hai nhánh và chỉ áp dụng expiry trên nến đủ hạn mà không có TP hoặc SL mới, theo TASK. Thêm kiểm thử chạm TP một phần tại giá mở và trong phiên trên nến hạn của 1h và 4h.

## Minor

- [engine.py:8360–8375, 8620–8643] **WP-DISCORD. Replay sau lỗi SQLite có thể gửi lại tín hiệu đã giao.** `_evaluate_rules_for_candle()` khử trùng lịch sử theo loại tín hiệu và timestamp, nhưng vẫn gọi notifier ngoài điều kiện đó. Probe qua đường poll làm ghi SQLite thất bại sau khi đã gửi `BB_BREAKOUT_UP`. Lượt poll sau một giờ phát cùng tín hiệu lần thứ hai, trong khi lịch sử chỉ có một mục cho nến đó. Hãy theo dõi kết quả giao theo `(asset, timeframe, signal_type, candle_ts)` để bỏ qua tín hiệu đã giao và vẫn cho thử lại tín hiệu gửi lỗi.
- [README.md:6, 57–72, 135–136] **WP-DISCORD. Hướng dẫn vận hành vẫn chỉ cấu hình Telegram.** `run()` dùng `DiscordNotifier` cho cảnh báo, còn README hướng dẫn người vận hành nhập token và chat ID Telegram. Hãy cập nhật phần cấu hình và ví dụ khởi chạy sang `DISCORD_WEBHOOK_URL`.

## Đã xác minh (lệnh đã chạy, kết quả)

- Chạy `git diff 09f0ab8..HEAD`, đối chiếu thêm `git diff bab1381..HEAD`. Vòng 13 thay đổi `engine.py`, `test_engine.py` và `handoff/REPORT.md`. Các thay đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit. Các bản audit cũ thuộc lịch sử review.
- Chạy cả hai file test với `python -B`, `pytest -q -p no:cacheprovider` và đường dẫn SQLite, log, state, dotenv trong thư mục tạm. Một ca kiểm tra mã nguồn được trỏ tới đường dẫn tuyệt đối của `engine.py`. Kết quả **153 passed in 44.06s** trên Python 3.12.9 và aiohttp 3.13.3. `requirements.txt` ghim aiohttp 3.9.5, phiên bản này chưa được xác minh trong lượt audit.
- Chạy 4 probe độc lập với nến UTC giả lập, SQLite tạm và mock gửi Discord. Cả 4 tái hiện kết quả ghi ở trên. Kiểm thử HTTP dùng mock và máy chủ thử nghiệm cục bộ.
- `git diff --check 09f0ab8..HEAD` đạt. `compile()` trong bộ nhớ đạt cho cả 8 file Python được Git theo dõi.
- Lượt chạy kiểm thử ban đầu dùng đường dẫn log mặc định của engine và ghi thêm vào `logs/app.log`. Lượt xác minh cuối chuyển log và cơ sở dữ liệu sang thư mục tạm.
