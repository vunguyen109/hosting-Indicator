VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Round 2 còn **1 Blocker và 5 Major** trên diff `9002f32..c70ef39`. Cả 242 test đều pass. Các phép thử bổ sung tái hiện được lỗi dừng khởi động, kết quả vị thế BTC thay đổi theo độ trễ Yahoo và lỗi điều phối retry.

| Phát hiện Round 1 | Kết quả đối chiếu Round 2 |
|---|---|
| Blocker, timestamp `1e309` | Đã sửa đúng ca gốc. Parser bỏ dòng không hữu hạn, giữ dòng hợp lệ và `run()` vào được scheduler trong test [test_engine.py:12164]. B1 bên dưới là lỗi khác ở cấp cấu trúc phản hồi. |
| Major 1, ghép nến cuối tuần | Đã sửa. Tại 00:00 UTC thứ Bảy, cả bốn mã CME chỉ chờ `4h`. Test kiểm tra cả giữ nến WTI khi khởi tạo và tiến checkpoint khi poll [test_engine.py:12330]. |
| Major 2, Yahoo chậm ảnh hưởng nguồn khỏe | Đã sửa cho một lần poll hỗn hợp ở cấp buffer và checkpoint [test_engine.py:12381]. Khởi động, retry và thứ tự ghi nhận vị thế vẫn có lỗi M1–M3 bên dưới. |
| Major 3, backfill giữa bucket `4h` | Đã sửa OHLCV của ca gốc. Truy vấn bắt đầu lúc 13:00 lấy đủ dữ liệu từ 12:00, cùng kết quả với fetch đầy đủ [test_engine.py:12259]. M5 liên quan riêng đến điều kiện chọn loại truy vấn. |
| Major 4, volume lỗi | Đã sửa. Parser loại volume thiếu, null, âm hoặc không hữu hạn và giữ số 0 hợp lệ [engine.py:5991], [engine.py:6001]. |
| Major 5, thiếu test fallback HTTP 500 | Đã sửa. TestServer chạy cả 429 và 500, kiểm tra thứ tự hai host và nến nhận được ở cả hai lần fetch [test_engine.py:12102]. |

Đã đối chiếu nguồn và symbol của sáu tài sản, settle offset, reload TwelveData và các thay đổi Dashboard theo [R3], gồm cả nhãn lịch sử `OIL`. Diff giữ nguyên schema SQLite và `requirements.txt`.

## Blocker (bắt buộc sửa)

1. **B1. Phản hồi Yahoo sai kiểu làm dừng toàn bộ engine khi khởi động.** [engine.py:5974] [BLOCKER] TestServer trả HTTP 200 với `timestamp` là một số nguyên thay vì mảng, các cột OHLCV là mảng một phần tử. `len(timestamps)` phát sinh `TypeError`. Lời gọi parser ở [engine.py:6116] nằm ngoài khối bắt lỗi HTTP. Trong phép thử qua `IndicatorOrchestrator.run()`, ngoại lệ thoát ra và scheduler chưa khởi chạy. **Cách sửa:** kiểm tra kiểu của các container và cột Chart trước khi dùng `get`, chỉ mục hoặc `len`. Cô lập phản hồi sai cấu trúc tại fetcher, ghi lỗi qua `redact()` và kiểm thử rằng scheduler vẫn khởi động.

## Major

1. **M1. Yahoo vẫn có thể giữ scheduler của BTC, ETH và XAU.** [engine.py:10517] [R2 / Bất biến 3] Khi giữ fetch Yahoo đầu tiên bằng một event, các fetch nguồn khỏe đã trả về nhưng `run()` vẫn chờ `_init_buffers()` ở [engine.py:12088], chưa chạy scheduler. Vấn đề cũng có ở đường retry đang vận hành. Nếu chỉ WTI có batch pending, [engine.py:11960] chờ retry và [engine.py:11466] chờ toàn bộ fetch Yahoo. Trong phép thử giữ phản hồi WTI, scheduler chỉ gọi hai khung WTI. **Cách sửa:** tách warmup và retry Yahoo khỏi vòng lập lịch nguồn khỏe. Kiểm thử hai đường vào với Yahoo bị giữ qua giờ poll của nguồn khác.

2. **M2. Độ trễ Yahoo làm thay đổi vị thế BTC ghi vào SQLite.** [engine.py:11488] [REGRESSION] Callback ở [engine.py:11374] replay riêng từng tài sản. Quy tắc đóng vị thế trước khi xét lệnh mở ở cùng timestamp chỉ còn hiệu lực trong từng batch. Đã chạy hai lần cùng dữ liệu, với năm vị thế đang mở, WTI đạt TP3 và BTC chờ mở tại cùng mốc đóng nến. Khi WTI trả kịp, SQLite ghi WTI `closed_tp3`, BTC `open`, tiền khả dụng `25.82853625`. Khi giữ WTI qua cửa sổ chờ rồi trả đúng nến ấy, SQLite ghi WTI `closed_tp3`, BTC `expired / REJECTED_SLOT_LIMIT`, tiền khả dụng `40.86603625`. **Cách sửa:** cho buffer và chỉ báo nguồn khỏe tiến độc lập, đồng thời điều phối các quyết định dùng chung vốn theo timestamp và thứ tự đóng trước, mở sau. Thêm test so sánh trạng thái SQLite và tiền khả dụng giữa hai thứ tự nhận dữ liệu.

3. **M3. Batch Yahoo thiếu nến được tạo quá muộn để scheduler retry.** [engine.py:11977] [REGRESSION] Trong phép thử qua `_portfolio_scheduler_loop()`, BTC hoàn tất, scheduler bắt đầu ngủ **3.600 giây**, sau đó WTI trả về chỉ có nến `1h` ở mốc cùng đóng `1h/4h`. Callback ghi batch pending ở [engine.py:11621] nhưng không đánh thức scheduler. Cửa sổ retry là 5 giây, TTL là 300 giây. Đến lần thức kế tiếp, batch đã đủ điều kiện bị xóa ở [engine.py:11948] trước khi retry. **Cách sửa:** đánh thức scheduler khi thêm pending hoặc dùng tác vụ retry có lịch riêng. Kiểm thử WTI trả nến `4h` ở lần retry trước khi TTL hết.

4. **M4. Một ngoại lệ từ nguồn đồng bộ khiến WTI bị bỏ qua ở mọi vòng sau.** [engine.py:11460] [REGRESSION] Mã ghi tài sản vào `_inflight_yahoo_assets` trước khi chờ `sync_tasks`. Nếu `gather` phát sinh lỗi, hàm thoát trước bước thu kết quả hoặc giải phóng cờ. Trong phép thử chèn một ngoại lệ fetch BTC ở vòng đầu, WTI đã trả dữ liệu. Hai vòng sau BTC hoạt động bình thường nhưng chỉ BTC được fetch, cờ WTI vẫn tồn tại và [engine.py:11450] tiếp tục bỏ qua WTI. **Cách sửa:** bảo đảm mỗi Yahoo task có chủ sở hữu từ lúc tạo đến lúc hoàn tất hoặc bị hủy, kể cả khi task khác lỗi. Kiểm thử một vòng lỗi rồi xác nhận WTI được poll lại.

5. **M5. Chọn sai tham số ở biên backfill 58 ngày.** [engine.py:6072] [R1] Điều kiện dùng `aligned_p1` thay cho `start_ts_utc` mà [R1] quy định. Với `4h` và mốc yêu cầu cách thời điểm quan sát **57 ngày 23 giờ**, đầu bucket sau khi căn cách **58 ngày 2 giờ**. TestServer nhận `range=60d` thay vì `period1/period2`. **Cách sửa:** quyết định nhánh bằng tuổi của `start_ts_utc` gốc, sau đó dùng đầu bucket đã căn cho giá trị `period1`. Thêm test ngay hai phía biên 58 ngày.

## Minor

Không có mục riêng.

## Deferred Backlog (Không chặn APPROVED)

Không có mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đọc đầy đủ `git diff 9002f32..c70ef39 -- engine.py test_engine.py`, TASK, REPORT và audit Round 1. `HEAD` là `c70ef39`. Hai file Python trong working tree khớp commit này.
- Chạy trên bản sao nguồn trong thư mục tạm, tắt bytecode và cache pytest. `python -B -m pytest -p no:cacheprovider -q --tb=line` đạt **242 passed in 95.26s**. `python -B -m pytest -p no:cacheprovider test_x5dca_simulation.py -q --tb=line` đạt **13 passed in 0.14s**. Số test pass khớp REPORT. Môi trường audit dùng Python 3.12.9, pytest 8.2.2 và aiohttp 3.13.3. Chưa xác minh trên bản pin aiohttp 3.9.5.
- Các phép thử bổ sung dùng TestServer cục bộ, SQLite tạm, event điều khiển thứ tự trả dữ liệu và đồng hồ giả cho scheduler. Không gọi Yahoo thật.
- `git diff --check 9002f32..c70ef39` và biến thể giới hạn hai file Python đều trả mã **0**. `git diff --check` trên working tree trước khi ghi audit trả mã **1** do khoảng trắng cuối dòng có sẵn ở [PROJECT_ARCHITECTURE.md:3] và [PROJECT_ARCHITECTURE.md:5], ngoài diff được giao.
