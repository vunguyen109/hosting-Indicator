VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

- Round 1, phạm vi `5c43106..0e8b69c`. Có 2 lỗi chọn khung ở [R3] và 1 thiếu sót trong test tích hợp [R5]. Cả hai bộ pytest đều đạt. Kết quả parity giữa poll và restart trong `REPORT.md` chỉ đúng với các fixture đã chạy.
- [R1], [R2] Cổng dùng chung kiểm tra đủ bốn trạng thái active, chặn trùng cùng chiều, cho phép ngược chiều trên khung khác khi còn slot và vốn. Công thức giữ vốn tính cả phí mở cho từng lệnh pending. SQLite kiểm tra lại `(asset, direction, status)` khi cache thiếu track. Nhánh từ chối trả `None`, giữ trạng thái `skipped` và dừng trước bước gửi advice.
- [R3], [R4] Các điểm sắp xếp được yêu cầu đều dùng `_tracker_tf_rank`, kể cả vòng duyệt retry và hàng đợi vốn. `TIMEFRAME_ORDER` và hai nhãn khung tương đối được bảo toàn. Nhánh `sim.open_position() -> None` ghi `EXPIRED` và lý do, xóa sự kiện rồi commit qua `_commit_or_rollback`. Timeout và invalidation vẫn tạo `ORDER_EXPIRED`. Diff giữ nguyên schema, dashboard, logic confluence và `x5dca_simulation.py`.

## Blocker (bắt buộc sửa)

- Không có.

## Major

1. [engine.py:10443] [REGRESSION] **Restart cho khung chưa có track giao dịch trên các nến mà poll chỉ dùng để khởi tạo buffer.** Khi SQLite chỉ có một track `4h` đã đóng, replay lấy cả nến đóng track đó (`inclusive` ở dòng 10404) rồi dùng chính nến này làm `peer_cutoff` cho `1h`. Poll lấy nến mới đầu tiên của `4h` *sau* checkpoint ở dòng 12102. Đã tái hiện với ETH, track `4h` đóng lúc 12:00 UTC, chưa có track `1h`, có SELL `1h` lúc 13:00 và SELL cả hai khung lúc 16:00. Cùng DB ban đầu và cùng OHLC, poll chỉ tạo `4h` lúc 16:00. Restart tạo `1h` lúc 13:00, khớp lệnh và chặn `4h` lúc 16:00. Ở commit gốc, cả hai đường chỉ tạo các lệnh SELL lúc 16:00. **Cách sửa:** giữ việc replay nến checkpoint cho chính stream có lịch sử, nhưng tính cutoff cho stream kia từ nến mới đầu tiên sau checkpoint, theo cùng quy tắc bootstrap của poll. Thêm test so sánh dòng SQLite giữa poll và restart với một track đã đóng.
2. [engine.py:12273] [R3] **Một lần ghi `4h` lỗi có thể nhường vĩnh viễn mốc đóng chung cho `1h`.** Với cùng SELL ở cả hai khung, nếu INSERT `4h` lỗi, Pass 3b chỉ dừng stream `4h` và vẫn ghi `1h`. Lần poll kế tiếp, cổng [R1] từ chối retry `4h` vì `1h` đã pending, sau đó dòng 12135 xóa advice đang chờ. Đã tái hiện bằng một lần SQLite từ chối INSERT `4h`. Sau khi cho ghi lại, DB chỉ có `1h` và hàng đợi retry trống. Replay ở dòng 10650 và flush ở dòng 11807 cũng tiếp tục sang entry kế tiếp sau lỗi. **Cách sửa:** hoãn entry cùng asset, cùng chiều, cùng timestamp có ưu tiên thấp hơn trong lúc kết quả ghi `4h` còn chờ retry. Áp dụng cùng quy tắc cho live, replay và flush. Test một lần ghi lỗi rồi thành công, xác nhận cuối cùng chỉ có dòng `4h`.
3. [test_engine.py:13602] [R5] **Assertion 0 HTTP POST của ca `REJECTED_*` bỏ qua bước dispatch.** Test gọi thẳng tracker, tự lấy hết lifecycle events, rồi đợi các task dù chưa gọi orchestrator để gửi sự kiện của nến này. Assertion danh sách rỗng kiểm tra đúng [R4], nhưng số POST ở dòng 13604 không kiểm tra được đường gửi live. **Cách sửa:** giữ assertion cấp tracker và chạy ca từ chối qua `_execute_pass3b_entry` trên fixture riêng với `TestServer`. Chờ dispatch hoàn tất, đọc lại trạng thái từ SQLite và đếm POST. Ca timeout trên cùng notifier làm đối chứng dương.

## Minor

- [test_engine.py:13417] [R5] Chú thích ghi “Same-timeframe” trong khi fixture tạo `ETH 4h` rồi thử `ETH 1h`. Đổi thành “cross-timeframe” để mô tả đúng ca pending.

## Deferred Backlog (Không chặn APPROVED)

- Không có mục bổ sung.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 5c43106..HEAD -- engine.py test_engine.py` — đã đọc toàn bộ và đối chiếu với TASK, REPORT, các điểm gọi và test. Các test cũ được cập nhật seed trực tiếp track legacy để vẫn kiểm tra được thứ tự Pass 3a/3b và giải phóng vốn Yahoo muộn.
- `python -m pytest -q` — **255 passed in 91.42s**. `python -m pytest test_x5dca_simulation.py -q` — **13 passed in 0.03s**. Đã tắt ghi bytecode và cache pytest.
- `git diff --check -- engine.py test_engine.py` và `git diff --check 5c43106..HEAD -- engine.py test_engine.py` — cả hai thoát mã 0.
- Kiểm tra độc lập bằng `python -B -` và SQLite tạm. Đã so sánh `_process_portfolio_close` với `_init_buffers` trên HEAD và commit gốc cho Major 1, rồi chạy hai lượt poll với lỗi ghi chỉ ở lượt đầu cho Major 2.
- Kiểm tra [R4] qua `_execute_pass3b_entry` và HTTP `TestServer`. SQLite lưu `expired` với `REJECTED_CONCURRENT_SAME_ASSET`, server nhận **0 POST**. Lệnh pullback hết hạn sau 5 nến trên cùng notifier tạo **1 POST**. Test trong suite cũng xác nhận `INVALIDATED` phát thông báo hết hạn.
