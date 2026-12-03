VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

- Round 2 tại `9f8fb67`. Major 1, Major 3 và Minor của Round 1 đã đóng. Major 2 còn mở ở nhánh giải phóng hàng đợi vốn nhiều mốc. Cả hai bộ pytest đều đạt, nhưng kết quả SQLite của nhánh này vẫn vi phạm [R3].
- **Major 1 đã đóng.** [engine.py:10424] [test_engine.py:13685] Replay giữ nến checkpoint cho stream có lịch sử và dùng nến đầu tiên sau checkpoint để chọn điểm bắt đầu cho stream kia. Với một track `4h` đóng lúc 12:00 UTC và chưa có track `1h`, poll và restart đều giữ dòng cũ, chỉ thêm `4h SELL` lúc 16:00. Tín hiệu `1h SELL` lúc 13:00 không tạo dòng.
- **Major 2 đã sửa cho một mốc đóng.** [test_engine.py:13782] Khi SQLite từ chối INSERT `4h` lúc 16:00, cả live, replay và deferred flush đều giữ hai advice chờ và ghi 0 dòng. Sau khi DB cho ghi lại, lần replay tiếp theo hoặc lần poll chỉ có `1h` đều ghi đúng một dòng `4h SELL` lúc 16:00. Phần còn lỗi được mô tả ở mục Major.
- **Major 3 và Minor đã đóng.** [test_engine.py:13635] [test_engine.py:13677] Test giữ assertion `consume_lifecycle_events() == []` ở cấp tracker. Trên DB riêng, ca live đi qua `_execute_pass3b_entry`, chờ dispatch hoàn tất, đọc lại `expired` với `REJECTED_CONCURRENT_SAME_ASSET` và đếm 0 POST. Cùng notifier và HTTP `TestServer` nhận đúng hai POST hết hạn, một cho XAU sau 5 nến và một cho SOL khi `INVALIDATED`. Chú thích ở [test_engine.py:13417] đã ghi đúng «Cross-timeframe».
- [R1], [R2], [R4] Cổng tạo track kiểm tra trùng cùng chiều ở bốn trạng thái active, slot và vốn sau giữ chỗ có tính phí. SQLite kiểm tra lại xung đột khi cache thiếu track. Giá trị `TIMEFRAME_ORDER`, nhãn tương đối của Confluence, schema SQLite và `x5dca_simulation.py` được giữ nguyên.

## Blocker (bắt buộc sửa)

- Không có.

## Major

1. [engine.py:11883] [R3] **Deferred flush bỏ qua kết quả thất bại ở mốc trước và có thể làm mất hẳn lệnh `4h` của mốc đó.** `_flush_deferred_capital_entries()` lấy các entry ra khỏi hàng đợi ở [engine.py:11878], gọi `_execute_pass3b_entry()` rồi tiếp tục qua timestamp kế tiếp ngay cả khi hàm trả `False`. Guard ở [engine.py:11851] giữ được `1h` cùng chiều, nhưng vẫn cho entry `4h` mới đi qua trong lúc INSERT `4h` cũ đang chờ.
   - **Tái hiện với một lần ghi lỗi.** Dùng `_process_portfolio_close` chạy bù nến ETH từ 16:00 đến 20:00 UTC. Một vị thế WTI mở đang chờ dữ liệu Yahoo khiến các entry ETH đi vào hàng đợi vốn. ETH có SELL cả hai khung ở 16:00 và 20:00. Khi giải phóng hàng đợi, trigger SQLite chỉ từ chối INSERT `ETH 4h` tại 16:00. Lượt đối chứng tạo `4h SELL` lúc 16:00 và khớp lúc 20:00. Lượt có lỗi ghi được `4h SELL` lúc 20:00 trước khi retry lệnh 16:00. Sau khi bỏ trigger và chạy poll tiếp, DB chỉ có dòng 20:00 ở `pending_entry`, hàng đợi retry đã rỗng.
   - Với bốn slot đã dùng, cùng lỗi này còn cho phép `1h BUY` lúc 17:00 chiếm slot cuối. Sau retry, dòng ETH duy nhất là `1h BUY`. Lệnh `ETH 4h SELL` lúc 16:00 mất. Test ở [test_engine.py:13912] chỉ xếp một timestamp rồi gọi trực tiếp helper retry, nên vẫn đạt.
   - **Cách sửa gợi ý.** Khi Pass 3b thất bại, giữ các entry sau phụ thuộc vào slot/vốn trong hàng đợi cùng timestamp gốc. Retry advice ở mốc lỗi theo thứ tự `4h`, `1h` trước khi tiếp tục các nến sau. Thêm test giải phóng hàng đợi nhiều mốc qua poll, so sánh thời điểm tạo, thời điểm khớp và trạng thái SQLite với lượt đối chứng.

## Minor

- Không còn mục Minor mở.

## Deferred Backlog (Không chặn APPROVED)

- Không có mục bổ sung.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đọc `AGENTS.md`, TASK, AUDIT Round 1, REPORT và template. Đã đối chiếu cả `git diff 0b50219..HEAD -- engine.py test_engine.py` và `git diff 5c43106..HEAD -- engine.py test_engine.py` với các điểm gọi live, replay và deferred flush.
- `python -m pytest -q` — **257 passed in 87.87s**. `python -m pytest test_x5dca_simulation.py -q` — **13 passed in 0.02s**. `python -m pytest test_engine.py::TestPortfolioConflictAndSlotPrecheck -q` — **6 passed in 3.18s**. Đã tắt ghi bytecode và cache pytest.
- `git diff --check -- engine.py test_engine.py` và `git diff --check 5c43106..HEAD -- engine.py test_engine.py` đều thoát mã 0.
- Đã chạy đối chứng riêng bằng `python -B -` với DB tạm và trigger SQLite, gồm retry một mốc trên ba đường xử lý và flush nhiều mốc do poll đưa vào hàng đợi. Các lần kiểm tra đọc trực tiếp dòng SQLite và trạng thái hàng đợi sau retry.
