VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md`, `handoff/REPORT.md` vòng 19 và `git diff 09f0ab8..HEAD` tại `e6e6f52`. Ba ca hồi quy vòng 19 đều đạt. Trường `_advice_refresh_streams` đã được xóa. Còn 3 Major trong luồng retry Discord, đã tái hiện bằng HTTP giả lập.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:8455–8461, 8476–8489, 8496–8508, 8665–8685] **WP-DISCORD — Replay nến đặt lại số lượt retry và bỏ qua `retry_after` khi hết lượt.** Khi tracker ghi lỗi khiến checkpoint giữ nguyên, sáu POST nhận HTTP `429` với `retry_after=65` ở các giây 0, 65, 130, 195, 260 và 325. Sau phản hồi thứ sáu, `_defer_failed_signal()` xóa cả hạn chờ lẫn bộ đếm. Poll lại ở giây 330 tạo POST thứ bảy cho cùng nến, sớm hơn hạn 390 và vượt số lượt đã định. Hãy lưu trạng thái hết lượt theo khóa cảnh báo cho đến khi nến đó hết khả năng replay, kiểm tra trạng thái này tại cổng gửi chung, và thêm ca hồi quy với checkpoint bị giữ nguyên qua toàn bộ số lượt retry.

- [engine.py:8513–8543, 8596–8618, 8647–8649, 4030–4036] **WP-DISCORD — Vòng retry chặn cảnh báo đến hạn khác và lặp liên tục khi cùng luồng còn đang gửi.** `_notifier_retry_loop()` chờ toàn bộ nhóm POST hiện tại qua `await asyncio.gather(...)`. Trong ca kiểm chứng, ETH đến hạn sau 50 ms nhưng chỉ được gửi sau khi HTTP của BTC được nhả sau khoảng 200 ms. Với hai cảnh báo cùng asset và timeframe, probe khác ghi nhận 20 lần gọi lại notifier trong 60 lượt event loop khi POST trước đó còn treo. Kết quả `inflight` giữ nguyên hạn đã qua, nên cảnh báo được xếp lại ngay. Hãy quản lý các tác vụ gửi đang chạy để vòng lập lịch vẫn theo dõi hạn tiếp theo. Khi một luồng đang bận, đánh thức lịch retry lúc lượt gửi đó kết thúc hoặc đặt hạn thử lại mới. Thêm test cho hai cảnh báo khác luồng có hạn lệch nhau và hai cảnh báo cùng luồng.

- [engine.py:3968–4027, 4030–4043, 8455–8461, 8630–8638] **WP-DISCORD — Hạn 429 đang gắn với từng cảnh báo dù Discord có thể giới hạn cả webhook.** Mock trả `X-RateLimit-Scope: shared` và `retry_after=65` cho BTC ở giây 0. Cùng webhook vẫn nhận POST cho ETH ở giây 1 vì khóa mang asset, timeframe, loại tín hiệu và timestamp. Hãy giữ hạn gửi sớm nhất theo webhook hoặc phạm vi rate limit tương ứng, áp dụng ngay trước mỗi POST, và chuyển hạn vào hàng retry cho các cảnh báo bị hoãn. Thêm test cho hai tài sản dùng cùng URL, xác nhận số request trước và sau hạn. [Tài liệu Discord về rate limits](https://docs.discord.com/developers/topics/rate-limits#exceeding-a-rate-limit).

## Minor

- [engine.py:4562–4575, 4596, 9149–9154] `DiskWatchdog` vẫn mô tả và định kiểu dispatcher là Telegram, trong khi `run()` truyền `DiscordNotifier`. Hãy cập nhật docstring, kiểu tham số và tên trường `_tg` cho đúng kênh hiện tại.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff --check 09f0ab8..HEAD` thoát mã 0. Lịch sử Git ghi nhận các thay đổi của `handoff/AUDIT.md` trong phạm vi diff thuộc về các commit Auditor. Trước khi ghi audit, `git status --porcelain` ghi nhận ba thay đổi cục bộ có sẵn tại `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh`.
- Chạy `pytest -q` cho `test_engine.py` và `test_x5dca_simulation.py` bằng `python -B`, tắt cache, dùng SQLite trong RAM và bỏ các ca cần fixture ghi đĩa. Kết quả **156 passed, 14 deselected in 21.48s**. Chạy riêng `-k TestRound19AuditFixes` với cùng thiết lập được **3 passed, 159 deselected in 0.30s**. Kết quả 170 test của REPORT chưa được xác minh độc lập cho 14 ca cần ghi đĩa.
- Kiểm chứng các mục Major bằng HTTP giả lập với webhook mẫu và qua luồng poll hoặc scheduler thực tương ứng. Không đọc `.env` hoặc gọi webhook và API production.
- `compile()` trong bộ nhớ đạt cho cả 8 tệp Python được Git theo dõi. Môi trường thiếu Ruff và Flake8. Repo không có bước build riêng.
