VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu TASK, REPORT vòng 16 và `git diff 09f0ab8..HEAD` tại `545d127`. Bản vá hợp nhất được timestamp còn thiếu trong buffer có từ 60 nến trở lên, chặn tích lũy tín hiệu bị cooldown trong luồng console và cập nhật README theo kênh cảnh báo đang dùng. Toàn bộ 162 ca kiểm thử đạt. Ba phép thử độc lập tái hiện 3 Major.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:7995–8021, 8215–8223, 8672–8680] **WP-2/WP-3 — Snapshot giữ giá cũ khi nguồn sửa nến cùng timestamp.** Hàm hợp nhất ưu tiên nến đang có và chỉ so sánh tuple timestamp để phát hiện thay đổi. Trong probe BTC `1h`, nguồn trả lại cùng nến đã đóng với giá close sửa từ `100.0` thành `150.0`. Poll cập nhật buffer thành `150.0` qua nhánh gọi `_push_if_not_older()`, nhưng snapshot vẫn là `100.0`. Hot reload giữ cả buffer lẫn snapshot ở `100.0`. Nếu cùng lượt có thêm nến bù làm đổi tuple timestamp, hàm hợp nhất cũng giữ giá cũ trên timestamp trùng. Hãy quy định thứ tự ưu tiên rõ ràng cho dữ liệu nguồn mới, phát hiện thay đổi theo nội dung nến đã giữ lại và tính lại snapshot cùng trạng thái RuleEngine. Thêm test cho dữ liệu OHLCV thay đổi với bộ timestamp giữ nguyên, qua cả poll lẫn hot reload.
- [engine.py:7819–7828, 8023–8035, 8469–8483, 8673–8677] **WP-3 — Nến bù sửa được snapshot nhưng vẫn để tín hiệu xung đột cũ chi phối quyết định.** Khi chạy lại RuleEngine trên các nến cuối, mã giữ `_prev` từ cuối buffer và chỉ thêm tín hiệu vào `_recent_signals_by_stream`. Tín hiệu cũ không còn hợp lệ vẫn nằm trong cửa sổ `detect_conflict()`. Với fixture BTC `1h`, nến `T−4h` đến muộn và được hợp nhất trong lượt poll tại `T`. Hai đường chạy có snapshot giống hệt nhau, nhưng đường nạp bù giữ `BB_BREAKOUT_DOWN` ở `T−1h` và trả `WAIT`, còn đường có đủ lịch sử từ đầu trả `BUY`. Hãy đặt trạng thái trước nến đầu tiên cần tính lại, thay thế lịch sử tín hiệu trong vùng tính lại theo thứ tự thời gian và giữ replay im lặng với Discord. Thêm test đối chiếu cả lịch sử tín hiệu và quyết định, bên cạnh EMA/ATR.
- [engine.py:4027–4039, 4057–4067, 8418–8453, 8484–8492] **WP-DISCORD — Lượt gửi trùng đang chờ có thể khóa retry của lượt gửi thực sự thất bại.** Notifier gộp `inflight` với cooldown/dedup thành `suppressed`. Orchestrator đánh dấu khóa là đã xử lý ngay khi nhận kết quả này. Nếu lượt HTTP đang chạy sau đó thất bại, mục được thêm vào hàng chờ nhưng replay bỏ qua do khóa vẫn nằm trong `_delivered_signal_keys`. Probe dùng notifier thật với `send()` giả lập đang chờ rồi trả `False`. Sau hai lần gọi cùng khóa, kết quả cuối là `failed`, khóa vẫn được đánh dấu đã xử lý và replay cùng nến giữ số lượt gọi `send()` ở `1`. Hãy phân biệt `inflight` với quyết định chặn cuối cùng. Để lượt đang chạy quyết định trạng thái giao và khả năng retry, đồng thời ngăn tạo thêm lượt HTTP cho cùng khóa khi lượt đầu còn chạy. Thêm test cho cả trường hợp lượt đầu thành công và thất bại khi replay trùng xảy ra.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã chạy `git diff 09f0ab8..HEAD`, đối chiếu diff vòng 16, TASK và REPORT, rồi kiểm tra phạm vi qua lịch sử commit. Ba thay đổi cục bộ sẵn có ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit. `git diff --check 09f0ab8..HEAD` thoát mã 0.
- Chạy toàn bộ `test_engine.py` và `test_x5dca_simulation.py` bằng `python -B` và `pytest -q -p no:cacheprovider` trong thư mục tạm, với SQLite và log thử nghiệm. Lượt đầu có 1 lỗi do ca kiểm tra mã nguồn mở `engine.py` theo đường dẫn tương đối. Sau khi thêm bản sao mã nguồn vào thư mục chạy thử, kết quả là **162 passed in 48.75s**, mã thoát 0. Môi trường dùng Python 3.12.9, aiohttp 3.13.3 và pytest 8.2.2. Chưa xác minh với aiohttp 3.9.5 được ghim hoặc các API production.
- Chạy ba phép thử độc lập với nến UTC và Discord giả lập, xác nhận các kết quả ở mục Major. Kiểm tra cú pháp bằng `compile()` trong bộ nhớ đạt cho cả 8 file Python được Git theo dõi. Repo chạy Python trực tiếp và không có bước build riêng. Ruff không có trong môi trường.
