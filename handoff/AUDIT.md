VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md` và `handoff/REPORT.md` vòng 5 với `git diff 09f0ab8..HEAD` tại `da14cb9`. Còn **1 Blocker và 4 Major** về khôi phục sau khi lỡ poll, thứ tự xử lý nến và timestamp OIL. Fixture Q1 tái tạo đúng số liệu trong REPORT. Cần chạy lại phép so sánh sau khi hoàn tất Gói 1–3.

## Blocker (bắt buộc sửa)

- [engine.py:7469–7499, 7637–7651, 7681–7684] **D1/D2 — Luồng Binance có thể ngừng cập nhật vô thời hạn sau khi lỡ nhiều lần poll.** Khi BTC 1h không có track đang hoạt động, `_compute_fetch_limit()` luôn trả 5. Sau khi lỡ 6 nến kể từ checkpoint `T`, nguồn có đủ dữ liệu nhưng trả 5 nến mới nhất, từ `T+2h` tới `T+6h`. Bộ lọc chờ `T+1h`, còn lần poll kế tiếp vẫn lấy 5 nến và bắt đầu xa checkpoint hơn. Đã tái hiện qua hai lần gọi `_process_asset_close()` với checkpoint giữ nguyên ở `T`. → Tính phạm vi fetch từ checkpoint của luồng và checkpoint của track đang hoạt động. Phân trang từ nến thiếu đầu tiên khi khoảng trống vượt giới hạn một request. Thêm test nguồn đã phục hồi đầy đủ sau ít nhất 6 nến và sau khoảng trống vượt 300 nến.

## Major

- [engine.py:7463–7502, 7517–7519, 7579–7582, 7719–7720, 7830–7843] **D1/D2 — Track XAU/OIL có thể bỏ vĩnh viễn nến chạm SL trả về muộn.** Kiểm tra tính liên tục chỉ áp dụng cho Binance. Đã tái hiện với BUY XAU 1h đang mở giữa tuần. Sau checkpoint `T`, poll đầu trả `T+2h` và tracker tiến lên mốc đó. Poll sau trả lại `T+1h` chạm SL, nhưng buffer từ chối nến cũ và track vẫn `open` sau `T+3h`. Cùng bộ lọc được dùng lúc khởi động và hot-reload. → Xác định nến kế tiếp theo phiên giao dịch XAU/OIL để phân biệt khoảng đóng cửa với nến thiếu trong phiên. Giữ checkpoint trước nến bị thiếu và backfill theo thứ tự khi dữ liệu về. Thêm regression cho poll và restart qua một nến SL trả muộn.
- [engine.py:7757–7772, 7788–7799, 7827–7853] **WP-3/D1/D4 — Batch đồng thời dùng kết quả của nến tương lai để tạo track ở mốc cũ.** Khi batch tại `T` đến muộn và fetch trả `T` cùng `T+1h` cho 1h, engine tính advice tại `T` nhưng cập nhật tracker qua `T+1h` trước khi thử chèn advice. Đã tái hiện với một BUY còn mở tại `T` và chạm SL ở `T+1h`. SQLite ghi track cũ đóng ở `T+1h` rồi chấp nhận một BUY mới mang timestamp `T`, dù lúc đó track cũ còn mở. Checkpoint của luồng cũng đã tiến tới `T+1h`. → Xử lý các mốc đóng theo thứ tự. Tại `T`, cập nhật snapshot của cả hai khung, đánh giá tracker đến `T` và ghi advice của `T` trước khi xử lý `T+1h`. Thêm ca batch trả về cả nến đích và nến mới hơn, đồng thời kiểm tra không tạo track chồng thời gian.
- [engine.py:2891–2900, 2942–2957, 3032–3046] **D3/D4/T3 — Limit khớp trong nến có thể chốt lời ở giá mở cửa trước khi có vị thế.** Với BUY limit `100`, SL `95`, TP `110` và nến `open=112, high=112, low=94, close=96`, engine khớp tại `100`, đổi cờ `filled_at_open_this_bar` khi thấy SL rồi chốt tại `112`, ghi `closed_tp3` và `+2.4R`. Giá `112` đã xuất hiện trước fill và không có lần quay lại TP nào được xác nhận sau fill. Ca SELL đối xứng cũng ghi `+2.4R`. → Tách cờ khớp ở open khỏi việc đếm nến sau fill. Chỉ áp dụng TP tại open cho vị thế đã có tại open. Với fill trong nến, chỉ ghi nhận TP sau fill khi OHLC xác định được thứ tự, hoặc ghi hai cận nếu thứ tự còn bất định. Thêm regression BUY/SELL với open đã vượt TP và SL bị xuyên sau fill.
- [engine.py:4242–4247, 4417–4433, 4452–4455; test_engine.py:3189–3228] **WP-2 — Nến cuối phiên USO có timestamp khác quy ước trong TASK.** TASK yêu cầu `close_ts_utc = open_ts_utc + TF_SECONDS[timeframe]`. Code kẹp mốc đóng vào 16:00 ET, nên nến 1h mở 15:30 ET được nhận lúc 16:00:20 ET dù theo công thức sẽ đóng lúc 16:30 ET. Test hiện tại xác nhận mốc bị kẹp. → Đồng nhất cách gán timestamp, lọc nến và lập lịch theo quy ước đã thống nhất. Nếu cần hỗ trợ nến cuối phiên có độ dài ngắn hơn, làm rõ ngoại lệ trong TASK và kiểm thử riêng nến đủ kỳ cùng nến cuối phiên.

## Minor

- Không ghi nhận.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đọc `AGENTS.md`, `handoff/TASK.md`, `handoff/REPORT.md` và mẫu audit. Đã kiểm tra `git diff 09f0ab8..HEAD`, `git diff --stat 09f0ab8..HEAD`, `git diff --check 09f0ab8..HEAD` và `git status --porcelain -uno`. Diff check trả mã 0. Thay đổi cục bộ ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` có sẵn trước audit.
- `python -B` biên dịch bốn tệp Python trong bộ nhớ. Chạy pytest với `-q -p no:cacheprovider`, SQLite trong bộ nhớ và vô hiệu khởi tạo `.env` cùng file log. Kết quả **106 passed, 15 deselected in 19.22s**, gồm cả năm test vòng 5. Bỏ qua 15 test cần ghi trực tiếp fixture, log hoặc tệp cấu hình. Kết quả **121 passed** trong REPORT chưa được xác minh trọn bộ.
- Tái hiện các lỗi bằng nến giả và SQLite trong bộ nhớ. Nhóm test đã chạy xác minh Discord với HTTP mock loopback cho `204`, `429`, timeout và lỗi `400`, cùng redaction của token giả. Đã kiểm tra mã GET `/api/config` chỉ đưa trạng thái cấu hình Discord dạng boolean. Không truy cập `.env` hoặc gọi API production.
- Chạy lại fixture Q1 tại `test_engine.py:3306`. Cả ba hình học có `closed_count=2` và `ambiguous_count=1`. Expectancy raw, conservative và optimistic khớp REPORT cho cả ba cấu hình.
