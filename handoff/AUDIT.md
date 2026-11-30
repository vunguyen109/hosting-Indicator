VERDICT: CHANGES_REQUESTED
MODE: CONVERGENCE
# AUDIT (Auditor)

## Tóm tắt

Vòng 3 đã khắc phục B1, M1, M3, M4 và M5. Còn **một Major thuộc M2**. Đường poll đã giữ được thứ tự đóng trước, mở sau. Đường replay lúc khởi động vừa thay đổi vẫn ghi hai kết quả SQLite khác nhau cho BTC khi chỉ thay đổi thời điểm WTI trả về.

| Mục vòng 2 | Kết quả xác minh |
|---|---|
| B1 | Parser kiểm tra kiểu trước khi đọc các mảng Yahoo. Test phản hồi có timestamp dạng số và payload sai kiểu đi qua fetcher và kiểm tra khởi động [engine.py:5955], [test_engine.py:12537]. |
| M1 | Warmup Yahoo có thời gian chờ giới hạn. Retry Yahoo chạy nền. Test xác nhận scheduler khởi động và checkpoint BTC tiến khi WTI vẫn bị giữ [test_engine.py:12620]. |
| M2 | Test so sánh SQLite và tiền khả dụng qua poll đạt [test_engine.py:12726]. Cùng dữ liệu qua warmup tái hiện lỗi bên dưới. |
| M3 | Callback tạo batch pending khởi chạy retry riêng. Test nhận nến WTI 4h và xóa pending trước TTL trong lúc lịch chính chờ kỳ sau [engine.py:11869], [test_engine.py:12822]. |
| M4 | Khi fetch đồng bộ phát sinh ngoại lệ, nhánh xử lý hủy hoặc thu hồi task Yahoo rồi xóa cờ in-flight. Test xác nhận vòng kế tiếp cập nhật lại cả BTC và WTI [engine.py:11695], [test_engine.py:12908]. |
| M5 | Điều kiện 58 ngày dùng mốc yêu cầu gốc. Chỉ sau khi chọn nhánh mới căn đầu bucket cho period1. Test kiểm tra tham số HTTP ở hai phía biên [engine.py:6081], [test_engine.py:12954]. |

## Blocker (bắt buộc sửa)

Không còn Blocker.

## Major

1. **M2 — WTI về muộn lúc khởi động làm lệnh BTC hết hạn.** [engine.py:10621] [engine.py:10574] [REGRESSION] [R2 / Bất biến 3]. Trước vòng sửa, warmup gom các tài sản vào một lần replay. Sau vòng sửa, khi WTI quá thời gian chờ, lần replay đầu xét lệnh BTC ngay khi năm vị thế còn mở. Callback sau đó replay riêng WTI. Khóa tuần tự hóa hai lần replay nhưng quyết định của BTC đã được ghi trước khi xử lý nến WTI cùng timestamp.

   Dùng lại fixture M2 tại [test_engine.py:12726] với cùng năm vị thế, lệnh mua BTC đang chờ và nến WTI chạm TP3. Chạy qua `_init_buffers()` cho BTC và WTI khung 1h, chỉ thay đổi thời điểm giải phóng event của WTI giữa hai lần chạy. Đọc trạng thái từ SQLite sau khi hoàn tất cả tác vụ nền và đối chiếu `free_cash` của tracker:

   | WTI trong warmup | WTI trong SQLite | BTC trong SQLite | free_cash |
   |---|---|---|---:|
   | Về trong thời gian chờ | closed_tp3 | open | 25.82853625 |
   | Về sau thời gian chờ | closed_tp3 | expired | 40.86603625 |

   **Cách sửa gợi ý.** Cho buffer và scheduler nguồn khỏe tiếp tục như hiện tại. Trong replay khởi động, hoãn quyết định dùng vốn tại timestamp có vị thế Yahoo còn chờ đánh giá. Khi nến về, xử lý các lệnh đóng cùng timestamp trước khi xét các lệnh mở theo thứ tự danh mục. Bổ sung biến thể warmup vào test M2 và so sánh trạng thái SQLite cùng số dư sau khi tác vụ nền kết thúc.

## Minor

Không có.

## Deferred Backlog (Không chặn APPROVED)

Không có mục mới.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đối chiếu audit vòng 2, TASK và REPORT với `git diff c70ef39..4a662cc -- engine.py test_engine.py` cho vòng sửa và `git diff 9002f32..4a662cc -- engine.py test_engine.py` cho DoD. HEAD là `4a662cc`. Hai file Python trong working tree khớp HEAD.
- [R1], [R3], [R4] đã có cấu hình nguồn và symbol, fetcher và bộ lọc nến UTC, fallback, thay đổi Dashboard giữ nhãn lịch sử OIL và các test tương ứng. [R2] có routing, settle 20 giây, lịch CME và reload TwelveData theo nguồn đang bật. Bất biến 3 còn vi phạm tại replay khởi động như mô tả ở M2. Diff tổng không đổi schema SQLite hoặc requirements.txt.
- Chạy trên bản sao nguồn trong thư mục tạm với Python 3.12.9, pytest 8.2.2 và aiohttp 3.13.3. Chưa kiểm chứng bằng aiohttp 3.9.5. `python -B -m pytest -p no:cacheprovider -q --tb=line` đạt **248 passed in 90.31s**. `python -B -m pytest -p no:cacheprovider test_x5dca_simulation.py -q --tb=line` đạt **13 passed in 0.07s**. Số test đạt khớp REPORT. Phép đối chiếu warmup M2 độc lập chạy trong bộ nhớ và dùng SQLite tạm.
- `git diff --check` trên hai file Python của vòng sửa và của diff tổng đều sạch. Khi chạy trực tiếp trên working tree trước khi ghi audit, lệnh trả mã 1 do khoảng trắng cuối dòng có sẵn tại [PROJECT_ARCHITECTURE.md:3] và [PROJECT_ARCHITECTURE.md:5]. File này nằm ngoài cả hai diff được giao.
