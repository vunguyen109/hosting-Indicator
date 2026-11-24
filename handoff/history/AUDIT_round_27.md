VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu TASK và REPORT vòng 27 với diff `09f0ab8..b6fe4d5`. Hai ca hồi quy vòng 27 đạt, gồm đóng SL cho track đã khớp khi nến khung kia đến muộn và ưu tiên khớp limit trước khi xét vô hiệu hóa advice tại giá đóng. Còn một lỗi D1/D2/D4 khiến cùng dữ liệu nến cho kết quả khác nhau giữa poll, reload và restart nếu track bắt đầu ở trạng thái chờ khớp.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:8406–8411, 8509–8525, 9423–9436] **D1/D2/D4 — Lệnh đang chờ chỉ được khớp theo nến của chính khung giao dịch khi restart.** `_init_buffers()` đưa toàn bộ nến liên tục của từng khung vào backfill. `reload_asset_buffers()` và `_process_asset_close()` chỉ cho track đã khớp dùng phần nến bị giữ lại để chờ đồng bộ MTF. Đã tái hiện qua cả ba luồng với hai lệnh BUY XAU `1h`, một lệnh market (`now`) và một BUY limit (`wait_pullback`), cùng entry dự kiến 100 và SL 95. Cả hai được tạo ở mốc `1700017200`. Nến `1h` đã settle ở mốc `1700020800` mở 99, thấp nhất 94, đóng 94.5, trong khi nến `4h` cùng mốc chưa đến. Poll và reload giữ SQLite ở `pending_entry` với `actual_entry=NULL` và checkpoint tracker `1700017200`. Restart đọc cùng trạng thái ban đầu từ SQLite, ghi `closed_sl` với `actual_entry=99` và checkpoint tracker `1700020800`. Checkpoint quyết định MTF vẫn là `1700017200` ở cả ba luồng. → Dùng chung quy tắc replay theo thứ tự nến của từng khung cho các track đã lưu, kể cả `PENDING_ENTRY`. Áp dụng khớp và SL/TP theo OHLC, thống nhất cách xử lý expiry và advice vô hiệu hóa cho lệnh chưa chạm entry, đồng thời giữ mốc đồng bộ cho advice MTF và tạo track mới. Bổ sung test đối chiếu SQLite cho cả market và limit qua poll, reload, restart và lượt poll khi nến `4h` đến sau.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD`, `git diff HEAD^..HEAD -- engine.py` và `git diff --check 09f0ab8..HEAD`. Kiểm tra whitespace đạt. Ba thay đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit.
- Chạy `pytest -q --capture=sys -p no:cacheprovider -p no:logging test_engine.py test_x5dca_simulation.py` qua `python -B` với SQLite trong RAM. Kết quả **176 passed, 17 skipped, 1 deselected in 20.97s**. Các ca bỏ qua cần ghi tệp. Một ca POST cấu hình hợp lệ được loại riêng sau khi chặn ghi tệp khiến request nhận lỗi trong lượt chạy kiểm tra. Lượt lọc vòng 26–27 đạt **3 passed, 191 deselected in 0.34s**. Môi trường audit dùng `aiohttp 3.13.3`, còn `requirements.txt` ghim `3.9.5`. Kết quả **194 passed** của REPORT chưa được xác minh với SQLite lưu đĩa.
- Tái hiện độc lập lỗi trên bằng nguồn nến giả lập và SQLite trong RAM. Kiểm tra biên dịch cú pháp trong bộ nhớ đạt cho cả 8 tệp Python được Git theo dõi.
