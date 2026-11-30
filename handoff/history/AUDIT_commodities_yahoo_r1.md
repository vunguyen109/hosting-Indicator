VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu toàn bộ diff `9002f32..439d7a1` của `engine.py` và `test_engine.py` với `TASK.md` và `REPORT.md`. Có **1 Blocker và 5 Major**. Cả 238 test hiện có đều pass. Các kiểm tra bổ sung tái hiện được lỗi khởi động, lỗi xử lý nến và ảnh hưởng của Yahoo lên lịch xử lý tài sản khác.

Cấu hình, symbol, routing và settle offset của ba mã Yahoo đúng yêu cầu. Dashboard đáp ứng [R3], gồm cả nhãn lịch sử `OIL`. Diff giữ nguyên schema SQLite, nguồn Binance/TwelveData của BTC, ETH, XAU và `requirements.txt`.

## Blocker (bắt buộc sửa)

- [engine.py:5980] [BLOCKER] Một timestamp không hữu hạn trong phản hồi HTTP 200 làm dừng khởi động. Với `timestamp: [1e309, 1795435200]` và OHLCV hợp lệ, bộ giải mã JSON trả về `inf` cho phần tử đầu. `int(raw_ts)` phát sinh `OverflowError`, thoát khỏi parser ở [engine.py:6103] và truyền đến `_init_buffers()`. Đã tái hiện qua TestServer. `run()` chờ hàm này ở [engine.py:11976] trước khi tạo scheduler. **Cách sửa:** kiểm tra timestamp hữu hạn, nguyên và đúng lưới trước khi dùng, bắt lỗi chuyển đổi từng dòng rồi tiếp tục xử lý các dòng hợp lệ. Thêm test xác nhận dòng thứ hai vẫn được nạp và khởi động hoàn tất.

## Major

1. [engine.py:10772] [R2] Khi đóng cửa cuối tuần, bước ghép khung chỉ xét lịch CME cho `XAU`. Lúc **00:00 UTC thứ Bảy**, nến `4h` mở lúc 20:00 thứ Sáu có hai giờ giao dịch, còn nến `1h` mở lúc 23:00 nằm trọn trong giờ đóng cửa. Với cùng dữ liệu, `_expected_co_closing_tfs()` trả về `['4h']` cho XAU nhưng trả về `['1h', '4h']` cho cả XAG, WTI và BRENT. `_trim_unpaired_shared_tail()` loại nến `4h` hợp lệ cùng các nến sau đó và xếp hàng chờ một nến `1h` sẽ không xuất hiện. **Cách sửa:** dùng `_CME_WEEKEND_CLOSED_ASSETS` khi xác định các khung cùng đóng và trong nhánh hủy batch tại [engine.py:11496]. Kiểm thử cả startup/reload lẫn poll tại mốc này.

2. [engine.py:11404] [R2 / Bất biến 3] Khi Yahoo chậm hoặc timeout, vòng xử lý danh mục chờ toàn bộ request Yahoo, kể cả fallback và retry, trước khi xử lý nến BTC, ETH, XAU đã có. Trong phép thử một nến BTC và một request WTI đang chờ, BTC đã trả dữ liệu nhưng buffer vẫn có 0 nến. Ngay sau khi cho WTI trả về danh sách rỗng, BTC mới có 1 nến. Với cấu hình thực tế, mỗi lần gọi host có timeout 15 giây và sáu lượt fetch Yahoo ở mốc cùng đóng `1h/4h` dùng chung lock. **Cách sửa:** tách thời gian chờ và retry của Yahoo khỏi đường xử lý nguồn đã sẵn sàng. Giữ thứ tự xử lý danh mục xác định và chống ghi trùng khi Yahoo trả dữ liệu muộn. Thêm test giữ phản hồi Yahoo bằng một event và xác nhận nguồn khỏe tiến checkpoint trong lúc đó.

3. [engine.py:6062] [R1] Nếu `start_ts_utc` nằm giữa bucket `4h`, `period1` cắt mất các nến đầu bucket. Bộ resample vẫn gắn giờ mở của nguyên bucket. Cùng dữ liệu thứ Hai, bucket 12:00–16:00 UTC có `open=100, volume=100` khi fetch đầy đủ nhưng thành `open=101, volume=90` khi bắt đầu backfill lúc 13:00. Hai nến mang cùng timestamp đóng. **Cách sửa:** lùi đầu truy vấn tới giờ mở của bucket đầu tiên cần trả, tổng hợp trước rồi lọc theo mốc đóng và `limit`. Kiểm tra OHLCV tại cùng timestamp phải giống nhau giữa hai cách fetch.

4. [engine.py:5989] [R1] Parser đổi volume `null` hoặc thiếu thành `0.0`, đồng thời nhận volume âm rồi ép thành `0.0` ở [engine.py:6010]. Với ba nến trong phiên có volume lần lượt là `null`, `-7`, `0`, cả ba đều được phát hành với volume bằng 0. Hai dòng đầu làm sai cả tập nến `1h` lẫn dữ liệu đầu vào của `4h`. **Cách sửa:** yêu cầu volume hiện diện, hữu hạn và không âm trước khi phát hành. Giữ số 0 thực để áp dụng đúng điều kiện lọc nến phẳng cuối tuần. Kiểm thử riêng trường hợp volume hỏng với OHLC vẫn hợp lệ.

5. [test_engine.py:12125] [R4] Test fallback của Yahoo luôn trả HTTP 429 từ host đầu. [R4] yêu cầu kiểm thử cả HTTP 500. Kiểm tra độc lập cho thấy 500 hiện chuyển sang host thứ hai thành công, nhưng suite vẫn sẽ pass nếu sau này fallback chỉ còn hỗ trợ 429. **Cách sửa:** chạy cùng kịch bản TestServer cho cả 429 và 500, xác nhận thứ tự gọi hai host và nến nhận được trong từng trường hợp.

## Minor

Không có mục riêng.

## Deferred Backlog (Không chặn APPROVED)

Không có mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 9002f32..439d7a1 -- engine.py test_engine.py` đã được đọc đầy đủ. `HEAD` là `439d7a1`. Các file Python dùng để kiểm thử khớp commit này.
- Chạy pytest trên bản sao mã nguồn trong thư mục tạm, tắt bytecode và cache, dùng TestServer cục bộ cho Yahoo. `python -B -m pytest -p no:cacheprovider -q --tb=line` đạt **238 passed in 77.57s**. Chạy riêng cùng tùy chọn với `test_x5dca_simulation.py` đạt **13 passed in 0.07s**. Số test pass khớp báo cáo executor. Môi trường audit dùng Python 3.12.9, pytest 8.2.2 và aiohttp 3.13.3. Phiên bản pin `aiohttp==3.9.5` chưa được chạy lại trong môi trường này.
- Các phép thử độc lập trong bộ nhớ và qua TestServer cục bộ cho kết quả nêu tại Blocker và Major. Riêng phép thử HTTP 500 ghi nhận thứ tự host `1 → 2` và nhận được nến từ host thứ hai.
- `git diff --check 9002f32..439d7a1` và biến thể giới hạn hai file Python đều thoát mã **0**. Trước khi ghi audit, `git diff --check` trên working tree thoát mã **1** do khoảng trắng cuối dòng trong thay đổi có sẵn ở [PROJECT_ARCHITECTURE.md:3] và [PROJECT_ARCHITECTURE.md:5]. File này nằm ngoài diff được giao.
