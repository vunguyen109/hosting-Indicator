VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md`, `handoff/REPORT.md` vòng 23 và `git diff 09f0ab8..HEAD` tại `fb0d705`. Ba ca hồi quy vòng 23 đều đạt. Phép thử độc lập xác nhận 2 Major và 2 Minor.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:8357–8394, 9082–9092, 9224–9234] **D1/D2 — Poll bỏ vĩnh viễn nến chạm SL sau lỗi ghi SQLite lúc khởi động.** Probe khôi phục BUY BTC `1h` tại `T`, khớp ở `T+1h`, rồi làm lần ghi nến `T+2h` (low 94, SL 95) thất bại một lần. `_init_buffers()` giữ checkpoint SQLite ở `T+1h` nhưng buffer đã chứa đến `T+3h`. Poll kế tiếp nhận `T+1h`, `T+3h` và `T+4h` từ nguồn. `_process_asset_close()` lấy đuôi buffer làm neo khi thiếu checkpoint của luồng, rồi backfill từ danh sách vừa tải dù bản nến `T+2h` vẫn nằm trong buffer. SQLite tiến đến `T+4h` với trạng thái `open`; khi nguồn trả lại `T+2h`, tracker bỏ qua vì checkpoint đã vượt qua nó. Hãy hợp nhất nến đã xác nhận trong buffer với phản hồi mới theo timestamp, kiểm tra tính liên tục từ checkpoint đã lưu của track và chỉ tiến sau khi lưu thành công. Thêm test restart, lỗi ghi một lần và poll kế tiếp thiếu đúng nến chạm SL.

- [handoff/REPORT.md:19–31] [engine.py:1857–1881] [test_engine.py:3320–3335] **Q1 — Hàng đối chứng live ghi sai kết quả trên fixture đã dùng cho ba hình học so sánh.** Fixture có hai lệnh BUY market với entry lần lượt là 100 và 101. Với cấu hình live, `decide()` trả TP1 102.01 và SL 98 cho lệnh thứ hai. Nến fill chỉ đạt high 102, nên lệnh chưa chốt TP1 trước khi gap xuống 94. Chạy lại cùng sáu nến qua tracker với TP/SL do `decide()` trả về cho kết quả raw **−2.33R**, conservative **−1.40R** và optimistic **−0.93R**. REPORT ghi lần lượt **−1.27R**, **−0.87R** và **−0.40R**. Ba hàng baseline, tight và wide khớp khi chạy lại. Hãy sửa hàng live và ghi rõ hai entry. Dùng một ca kiểm thử hoặc lệnh có thể chạy lại để xuất cả bốn hàng trên cùng fixture, gồm chỉ số paired nếu tiếp tục công bố.

## Minor

- [engine.py:4146–4159, 4176–4223] **WP-DISCORD — Cooldown và dedup bắt đầu từ lúc thử gửi.** Với cooldown 60 giây, cảnh báo đầu nhận `429` tại giây 1000 và gửi thành công tại giây 1045. Cảnh báo tiếp theo trên cùng stream vẫn gửi tại giây 1061, chỉ 16 giây sau lần gửi thành công. `alert_history` cũng ghi 1000 cho lần gửi đó. Hãy lấy thời điểm xác nhận thành công để cập nhật hai bộ đếm và timestamp của bản ghi giao thành công. Thêm test có retry kéo dài.

- [engine.py:3977–3981, 4010–4026, 4143] **WP-DISCORD — Đánh thức khi đổi URL có thể nuốt yêu cầu hủy tác vụ gửi.** Khi A đang ngủ do `429`, probe đổi sang B rồi gọi `cancel()` cho tác vụ gửi trong cùng lượt event loop. Tác vụ vẫn POST sang B và trả `True`. Hãy phân biệt tín hiệu đổi URL với việc hủy tác vụ cha, chẳng hạn chờ một `Event` riêng, rồi kiểm tra ca đổi URL đồng thời với hủy lúc shutdown.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD` và `git diff --check 09f0ab8..HEAD` thành công. Đã đối chiếu riêng commit vòng 23. Các thay đổi cục bộ sẵn có ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit được giao.
- Chạy `pytest -q` cho `test_engine.py` và `test_x5dca_simulation.py` qua `python -B` với SQLite trong RAM, tắt cache, chặn ghi tệp và chặn đọc `.env` của dự án. Kết quả **168 passed, 15 skipped, 1 deselected in 21.96s**. Các ca bị bỏ qua hoặc loại khỏi lượt chạy cần thao tác tệp. Kết quả **184 passed** của REPORT chưa được xác minh đầy đủ.
- Chạy riêng `TestRound19AuditFixes`, `TestRound23AuditFixes` và ca Q1 trên cùng thiết lập. Kết quả **7 passed, 177 deselected in 0.18s**. Đã chạy bốn phép thử độc lập cho các phát hiện trên với HTTP giả lập hoặc SQLite trong RAM.
- Biên dịch cú pháp trong bộ nhớ thành công cho cả 8 tệp Python Git theo dõi. Môi trường thiếu Ruff và Flake8, dùng `aiohttp 3.13.3` trong khi `requirements.txt` ghim `3.9.5`.
