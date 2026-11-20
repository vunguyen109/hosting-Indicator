VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md` và `handoff/REPORT.md` vòng 10 với `git diff 09f0ab8..HEAD` tại `8d29b23`. Còn **1 Blocker và 2 Major**. Một batch bắt kịp có thể đổi quyết định từ `WAIT` sang `BUY`. Lúc khởi động hoặc nạp lại dữ liệu, mốc đồng đóng vẫn có thể được quyết định bằng snapshot cũ. API lưu cấu hình có thể ghi đè mất các khóa cũ khi đọc tệp thất bại.

## Blocker (bắt buộc sửa)

- [engine.py:8368–8385, 8431–8447, 8468–8483; test_engine.py:5034–5107] **WP-3 — Batch hai khung bỏ qua RuleEngine và advice của các nến mới trước mốc hẹn.** Khi lần poll đầu tiên chạy tại mốc đóng chung `T+4h`, Phase 2A chọn ngay `target_close_ts`. Các nến mới từ `T` đến `T+3h` được nạp vào buffer và chỉ đi qua backfill track đang hoạt động. Phase 2B bắt đầu sau `T+4h`. Với cùng fixture BTC UTC và cả hai khung đều trả đủ nến, poll từng mốc ghi `BB_BREAKOUT_DOWN` tại `T+3h` và trả `WAIT` do xung đột tại `T+4h`. Poll một batch với mốc hẹn `T+4h` bỏ tín hiệu đó, trả `BUY` và vẫn tiến checkpoint đến `T+4h`. Test vòng 10 đặt mốc hẹn tại `T` nên chỉ đi qua nhánh replay sau mốc hẹn. → Hợp nhất các nến chưa xử lý theo thời điểm đóng, bắt đầu từ mốc sớm nhất. Tại mỗi mốc, kiểm tra đủ các khung cùng đóng, cập nhật snapshot và lịch sử RuleEngine, rồi mới tính advice, cập nhật tracker và tiến checkpoint. Thêm hồi quy đặt mốc hẹn tại mốc đóng chung cuối batch và so sánh với poll từng mốc ở cả hai thứ tự khung.

## Major

- [engine.py:7946–7992, 8010–8051, 8287–8298, 8406–8408] **WP-3 — Khởi động và hot reload tiến checkpoint khi nến cùng đóng của khung kia chưa đến.** Cả hai hàm nạp dữ liệu theo từng khung rồi tính advice và ghi checkpoint từ `buf.latest`. Với BTC, khi `1h` đã có nến tại `T+4h` nhưng `4h` mới đến `T`, cả hai luồng đều tính advice 1h tại `T+4h` bằng snapshot 4h tại `T` và chốt checkpoint 1h tại `T+4h`. Khi nến 4h tại `T+4h` đến, batch sau chỉ tính lại advice 4h vì nến 1h đã nằm ở checkpoint. Advice hoặc track 1h đã tạo tại mốc đó có thể dùng dữ liệu MTF cũ. → Áp dụng kiểm tra đủ nến cùng đóng trước khi công bố advice, tạo track hoặc tiến checkpoint tại mốc giao nhau trong cả hai luồng. Đưa mốc thiếu dữ liệu vào hàng đợi retry và tiếp tục backfill các track đang hoạt động theo checkpoint riêng. Thêm hồi quy cho startup và reload với nến 4h về muộn, đồng thời xác nhận startup giữ chế độ im lặng cho cảnh báo lịch sử.
- [engine.py:156–178, 198–211, 7595–7625; test_engine.py:5154–5190] **WP-DISCORD — Lỗi đọc tệp cấu hình cũ có thể làm mất các khóa cần giữ.** `_update_dotenv()` bắt mọi ngoại lệ khi đọc tệp hiện có và thay nội dung bằng danh sách rỗng, sau đó ghi đè nguyên tử. Với tệp giả chứa `HOST`, `ADMIN_TOKEN` và webhook cũ, giả lập `PermissionError` chỉ ở bước đọc và cho bước thay tệp thành công. `POST /api/config` trả HTTP 200, áp dụng webhook mới và tệp chỉ còn `DISCORD_WEBHOOK_URL`. Việc này có thể làm mất cấu hình khi tiến trình khởi động lại. Test vòng 10 giả lập lỗi từ toàn bộ hàm nên bỏ qua nhánh nuốt lỗi đọc. → Mở tệp trực tiếp và chỉ xử lý `FileNotFoundError` như trường hợp tạo mới. Để lỗi đọc hoặc giải mã khác đi qua nhánh HTTP 500 hiện có trước khi tạo file tạm hay thay đổi RAM. Thêm hồi quy giả lập lỗi đọc trên tệp đã tồn tại và xác nhận tệp, `CONFIG` và notifier giữ giá trị cũ.

## Minor

Không ghi nhận.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD`, `git diff --stat 09f0ab8..HEAD`, `git diff --check 09f0ab8..HEAD` và `git diff --check HEAD^..HEAD`. Hai lệnh `--check` trả mã 0. Commit Executor vòng 10 chỉ đổi `engine.py`, `test_engine.py` và `handoff/REPORT.md`. Các file `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` đã có thay đổi cục bộ trước audit. Các thay đổi của `handoff/AUDIT.md` trong dải commit thuộc các commit Auditor.
- Chạy `python -B` để biên dịch trong bộ nhớ bốn tệp Python cấp gốc và gọi `pytest -q test_engine.py test_x5dca_simulation.py --capture=sys -p no:cacheprovider -p no:logging -p no:faulthandler` với fixture tệp mô phỏng trong bộ nhớ, SQLite dùng chung trong bộ nhớ và chặn ghi tệp thật. **143 passed in 29.05s**, gồm cả bốn ca hồi quy vòng 10. Môi trường dùng Python 3.12.9, pytest 8.2.2 và aiohttp 3.13.3. `requirements.txt` ghim aiohttp 3.9.5. Lần chạy này chưa xác minh thao tác thay tệp trên đĩa thật hoặc phiên bản aiohttp được ghim.
- Đã tái hiện cả ba mục trên bằng fixture UTC, phản hồi mô phỏng và HTTP loopback. Đã rà soát Bearer auth, kiểm tra đầu vào, lọc URL Discord, cấm chuyển hướng, redaction, render cấu hình trên dashboard và truy vấn SQLite có tham số. Ca kiểm thử dùng dữ liệu giả và không đọc `.env` của workspace.
