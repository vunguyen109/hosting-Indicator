VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md`, `handoff/REPORT.md` vòng 20 và `git diff 09f0ab8..HEAD` tại `792f3d5`. Bốn test vòng 20 đều đạt. Còn 2 Major về cách `DiscordNotifier` áp dụng hạn chờ `429` khi phản hồi đến lệch thứ tự hoặc webhook được đổi trong lúc gửi. Cả hai đã được tái hiện bằng HTTP giả lập.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:3985–4014, 4036–4041] **WP-DISCORD — Phản hồi thành công đến muộn xóa hạn chờ của webhook đang bị giới hạn.** BTC và ETH cùng gửi tới một webhook. ETH nhận `429 shared` tại `t=1000` với `retry_after=65`, đặt hạn chờ đến `t=1065`. Tại `t=1001`, phản hồi `204` của request BTC đã gửi trước đó xóa hạn này, khiến cảnh báo XAU tạo POST thứ ba ngay tại `t=1001`. Giữ hạn `429` theo webhook đến khi hết hạn và chỉ dọn mục đã hết hạn khi xử lý `200/204`. Thêm test cho hai POST đồng thời, xác nhận lượt thứ ba được hoãn dù `204` đến sau `429`.

- [engine.py:3963–3971, 4004–4041, 7715–7719] **WP-DISCORD — Phản hồi của webhook cũ làm sai hạn chờ của webhook mới khi cấu hình nóng.** `send()` gửi tới URL A nhưng tra và cập nhật hạn theo `self._webhook_url` sau khi nhận phản hồi. Probe đổi sang URL B trong lúc POST tới A đang chờ, sau đó cho A trả `429`. B bị chặn 65 giây, còn A có thể gửi lại ngay khi chuyển cấu hình về A. Chụp URL đích cho từng POST và dùng URL đó để xử lý cả phản hồi thành công lẫn `429`. Thêm test đổi webhook trong lúc request cũ đang chạy và kiểm tra hạn chờ của cả hai URL.

## Minor

- [engine.py:4626–4638] `DiskWatchdog.run()` đặt `_alerted=True` cả khi notifier trả `False`. Probe giữ ổ đĩa ở mức 98% qua hai lần kiểm tra. Lần đầu bị hạn chờ `429` của cảnh báo thị trường chặn, lần sau hạn đã hết nhưng watchdog bỏ qua, nên không có POST cảnh báo đĩa. Chỉ đánh dấu đã gửi sau khi notifier xác nhận thành công. Giữ log mức `CRITICAL` và cho phép lần kiểm tra sau thử gửi lại.
- [engine.py:38, 4606–4609] `DiskWatchdog.__init__` dùng `Union` mà chưa import. `typing.get_type_hints(DiskWatchdog.__init__)` báo `NameError`. Dùng annotation `DiscordNotifier | TelegramDispatcher | None` theo Python 3.11+ hoặc import `Union`.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD` và `git diff --check 09f0ab8..HEAD` thoát mã 0. Lịch sử Git ghi nhận các thay đổi `handoff/AUDIT.md` trước vòng 20 thuộc các commit Auditor. Trước audit, cây làm việc có sẵn thay đổi ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh`.
- Chạy `pytest` cho `test_engine.py` và `test_x5dca_simulation.py` qua `python -B`, tắt cache, chặn ghi đĩa và dùng SQLite trong RAM. Kết quả **160 passed, 3 skipped, 11 deselected in 22.06s**. Chạy riêng `-k TestRound20AuditFixes` trong cùng chế độ được **4 passed, 170 deselected in 0.35s**. Kết quả 174 test trong REPORT còn 14 ca cần ghi tệp chưa được kiểm chứng.
- Xác minh hai mục Major và hành vi của watchdog bằng đồng hồ, HTTP và dung lượng đĩa giả lập. Dùng URL mẫu và chặn đọc `.env`.
- Biên dịch cú pháp bằng `compile()` trong bộ nhớ đạt cho cả 8 tệp Python được Git theo dõi. Môi trường thiếu Ruff và Flake8. Repo không có bước build riêng.
