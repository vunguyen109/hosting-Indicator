VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md` và `handoff/REPORT.md` vòng 6 với `git diff 09f0ab8..HEAD` tại `b6b68ce`. Còn **2 Blocker và 3 Major**. Backfill có thể kẹt ở checkpoint hoặc bỏ nến chạm SL. Lịch OIL có thể chặn cả phiên kế tiếp và mô hình limit có thể bỏ một TP xác định được trong nến khớp.

## Blocker (bắt buộc sửa)

- [engine.py:4095–4122, 7697–7735; test_engine.py:3917–3927] **D1/D2 — Phân trang Binance bỏ nến đầu mỗi trang đầy.** Khi có `startTime`, fetcher yêu cầu 301 dòng cho trang 300 nến rồi lấy `candles[-limit:]`. Với 350 nến đã đóng sau checkpoint `T`, HTTP mock trả 301 dòng theo thứ tự API. Fetcher trả trang bắt đầu ở `T+2h`, nên bộ lọc chờ `T+1h` và checkpoint giữ nguyên ở `T`. Test vòng 6 mock trực tiếp `_fetch` và trả đúng 300 nến đầu, bỏ qua bước cắt trang gây lỗi. → Giữ nến đầu trang khi dùng `startTime`, tiến cursor từ mốc đóng cuối đã giữ và thêm regression qua `BinanceFetcher` với ít nhất hai trang đã đóng. [Hợp đồng REST của Binance](https://developers.binance.com/en/docs/products/spot/rest-api)
- [engine.py:7805–7813, 7840–7855, 7913–7927] **D1/D2/WP-3 — Dữ liệu bị loại khỏi bộ đệm trước khi tracker và MTF đọc.** Khi cung cấp đủ 350 nến liên tiếp cho một BUY đang mở, engine đẩy toàn bộ vào bộ đệm 300 phần tử rồi lấy `prior_bars` từ đó. Nến đầu chạm SL đã bị loại và SQLite ghi `expired` thay vì `closed_sl`. Trong batch 1h/4h có mốc đích `T` và 350 nến 1h sau đó, nến đích vượt qua kiểm tra hiện diện trước khi đẩy rồi bị loại. Snapshot 1h dùng để quyết định tại `T` vì vậy lấy dữ liệu tới `T+350h` qua fallback. → Replay các nến liên tiếp từ checkpoint theo thứ tự trước khi loại khỏi bộ đệm. Ở mốc đồng thời, cập nhật cả hai khung đến mốc đó rồi chạy `decide()`. Bỏ fallback sang snapshot có timestamp sau mốc quyết định. Thêm hồi quy kiểm tra SL trong nến đầu và timestamp snapshot khi batch dài hơn bộ đệm.

## Major

- [engine.py:7517–7552, 7576–7608, 7633–7649, 7697–7735; test_engine.py:3931–3980] **D1/D2 — Restart và hot-reload lấy tối đa 300 nến gần nhất, còn TwelveData bỏ qua cursor khi poll.** Một BTC 1h đang mở với checkpoint cách 350 nến khởi động lại với buffer rỗng dù nguồn có lịch sử đầy đủ. Với XAU/OIL, `_fetch_from_checkpoint()` có truyền cursor nhưng nhánh TwelveData tiếp tục yêu cầu 300 nến gần nhất, nên poll sau vẫn thiếu nến đầu cần replay nếu khoảng trống vượt cửa sổ đó. Test XAU vòng 6 thực hiện hai lần poll trên cùng orchestrator. → Dùng đường backfill theo checkpoint trong cả ba luồng, triển khai truy vấn TwelveData theo khoảng UTC và kiểm thử restart bằng tracker mới nạp lại cùng DB. [Truy vấn lịch sử Twelve Data](https://support.twelvedata.com/en/articles/5214728-getting-historical-data)
- [engine.py:4449–4466, 7459–7461, 7496–7511] **WP-2/D1/D2 — Lịch OIL coi ngày nghỉ NYSE giữa tuần là nến bị thiếu.** Với checkpoint 16:30 ET ngày 25/11/2026, bộ lọc đòi nến 10:30 ET ngày 26/11, khi NYSE đóng cửa dịp Thanksgiving. Feed giả tuân theo lịch phiên trả các nến hợp lệ ngày 27/11, nhưng cả hai lần lọc đều trả 0 nến mới. Phiên rút ngắn cũng sẽ để lại mốc đóng dự kiến mà feed không thể cung cấp. → Dùng chung lịch phiên có ngày nghỉ và giờ đóng sớm để xếp lịch poll và tìm nến kế tiếp. Thêm hồi quy qua ngày lễ, phiên rút ngắn và lần mở phiên tiếp theo. [Lịch giao dịch chính thức của NYSE](https://www.nyse.com/trade/hours-calendars?os=a)
- [engine.py:2893–2902, 2944–2962, 3103–3156] **D3/D4 — Limit khớp trong nến bỏ qua TP đã xảy ra sau fill.** BUY limit `100`, SL `95`, TP duy nhất `110`, với nến `open=102, high=112, low=99, close=111`, khớp tại `100`. Giá đóng cửa `111` xác nhận TP đã đạt sau khi khớp, nhưng tracker trả sớm vì không chạm SL và lưu `open` với `tp1_hit_at_ts=NULL`. → Xử lý TP khi giá đóng cửa xác nhận mức đó sau fill. Khi chỉ có high/low chạm TP và thứ tự còn bất định, áp dụng chính sách intrabar phù hợp. Thêm ca BUY và SELL có TP sau fill mà không chạm SL.

## Minor

- [handoff/REPORT.md:7–10, 16; engine.py:7653–7676; test_engine.py:3931–3980] Báo cáo nhắc tới `tracker.get_stream_checkpoint()` dù diff đọc trực tiếp `_active_tracks`. Báo cáo và tên test XAU còn ghi có xác minh restart, trong khi test chỉ gọi poll hai lần trên cùng đối tượng. → Cập nhật tên hàm và phạm vi kiểm chứng theo mã và test sau khi sửa.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đọc AGENTS, TASK, REPORT và mẫu audit. Đã chạy `git diff 09f0ab8..HEAD`, `git diff --stat 09f0ab8..HEAD`, `git diff --check 09f0ab8..HEAD` và `git status --porcelain -uno`. Diff check trả mã 0. Các thay đổi cục bộ ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` có sẵn trước audit.
- Dùng `python -B` biên dịch bốn tệp Python trong bộ nhớ. Chạy pytest với `-q --capture=sys -p no:cacheprovider -p no:logging`, SQLite trong bộ nhớ và chặn ghi tệp. Kết quả **113 passed, 12 deselected in 19.18s**, gồm bốn test vòng 6 và các test HTTP mock Discord cho `204`, `429`, timeout và redaction. Đã bỏ 12 test cần fixture, tệp cấu hình hoặc log trên đĩa. Môi trường có `aiohttp 3.13.3`, còn `requirements.txt` ghim `3.9.5`. Kết quả `125 passed` trong REPORT chưa được xác minh nguyên trạng.
- Tái hiện các Blocker và Major bằng nến giả, HTTP mock hoặc SQLite trong bộ nhớ. Kiểm tra `GET /api/config` trả trạng thái Discord dạng boolean. Không đọc `.env` hay gọi các endpoint production.
- Chạy lại fixture Q1 tại `test_engine.py:3318–3335`. Cả ba hình học có `closed_count=2`, `ambiguous_count=1` và expectancy raw, conservative, optimistic khớp REPORT. Mốc nghiệm thu Q1 phụ thuộc vào việc hoàn tất Gói 1–3.
