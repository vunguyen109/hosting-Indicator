VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu TASK và REPORT vòng 26 với diff `09f0ab8..22dbd3b`. Ca hồi quy của vòng 26 xác nhận checkpoint dừng ở nến #2 khi nguồn chỉ trả đến nến đó, giữ track qua lượt poll rỗng và đóng SL đúng ở nến #3 khi dữ liệu phục hồi. Còn hai lỗi khiến cùng dữ liệu nến cho kết quả tracker khác nhau giữa xử lý đang chạy và khôi phục sau restart.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:8382–8408, 8490–8512, 9214–9252, 9321–9324, 9376–9385] **D1/D2 — Reload và poll trì hoãn đóng SL của track đang mở vì thiếu nến khung kia.** Tái hiện với BUY XAU `1h` đã khớp ở 100, SL 95. Nến `1h` đóng tại `1700020800` có low 94 và đã qua thời gian settle. Nguồn `4h` chưa trả nến cùng mốc. `reload_asset_buffers()` lấy `synced_staged` để backfill nên nến `1h` đã bị cắt. Lượt poll đồng đóng tiếp theo cũng bỏ qua đánh giá nến đó và SQLite giữ track `open` với checkpoint `1700017200`. Khởi động lại với cùng SQLite và dữ liệu nguồn ghi `closed_sl` ngay tại `1700020800` vì `_init_buffers()` backfill từ lịch sử liên tục của riêng `1h` trong `staged_to_push` dù nến đó đã bị cắt khỏi buffer dùng cho MTF. → Áp dụng cùng trình tự đánh giá SL/TP/expiry theo nến của từng khung cho track đã khớp trên cả ba luồng. Giữ điều kiện chờ hai khung cho advice, tạo track mới và checkpoint quyết định. Thêm ca hồi quy đối chiếu trạng thái SQLite sau reload, poll và restart khi `4h` đến muộn.

- [engine.py:2983–3016, 2901–2915, 9371–9382] **D4 — Tracker có thể dùng advice lúc đóng nến để hủy lệnh limit đã khớp ở giá mở cửa.** Khi gọi trực tiếp `process_closed_candle()` cho BUY limit ở 100, SL 95, với nến mở 99, low 94, đóng 94.5 và advice có trạng thái `invalidated` tính từ giá đóng, SQLite ghi `invalidated` với `actual_entry=NULL`. Backfill cùng nến sau restart ghi `closed_sl` với `actual_entry=99`. Nhánh hủy chạy trước điều kiện khớp theo OHLC, khiến lệnh đã khớp bị loại khỏi mẫu thống kê đóng lệnh. Ca này đã xác minh ở giao diện tracker khi truyền rõ advice `invalidated`. → Áp dụng khớp và xử lý SL/TP của nến trước khi dùng advice tại close để hủy phần lệnh vẫn chờ. Bổ sung hồi quy cho limit BUY/SELL khớp tại open và ca advice `invalidated` khi nến chưa chạm entry.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD`, `git show HEAD -- engine.py` và `git diff --check 09f0ab8..HEAD`. Kiểm tra whitespace đạt. Ba thay đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit.
- Chạy `pytest -q --capture=sys -p no:cacheprovider -p no:logging test_engine.py test_x5dca_simulation.py` qua `python -B` với SQLite trong RAM, và chặn các thao tác ghi đĩa, đọc `.env` dự án, kết nối ra ngoài. Kết quả **175 passed, 17 skipped in 21.42s**. Các ca bỏ qua cần I/O tệp. Lượt lọc hồi quy vòng 24–26 và hai ca fill/invalidation đạt **10 passed, 182 deselected in 0.51s**. Môi trường audit có `aiohttp 3.13.3`, trong khi `requirements.txt` ghim `3.9.5`. Kết quả `192 passed` trong REPORT chưa được xác minh trên cấu hình lưu đĩa.
- Chạy hai ca tái hiện độc lập với SQLite trong RAM và nguồn nến giả lập. Chạy lại fixture Q1 sáu nến và đối chiếu số liệu cả bốn hàng với REPORT. Biên dịch cú pháp trong bộ nhớ đạt cho cả tám tệp Python Git theo dõi.
