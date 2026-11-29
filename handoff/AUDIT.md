VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

- Vòng 1, phạm vi `90d94c0..49b3691` trên `engine.py` và `test_engine.py`. Snapshot có các trường X5-DCA, dashboard có bảng TP ba tầng và bộ test có kiểm tra webhook loopback trả HTTP 429. Cả 226 test đều pass.
- Còn 7 mục Major. Bốn mục ảnh hưởng đến việc gửi hoặc nội dung cảnh báo Discord. Ba mục làm dashboard hiển thị sai dữ liệu. Chưa đạt tiêu chí hoàn tất [R1] và [R2].

## Blocker (bắt buộc sửa)

- Không phát hiện.

## Major

1. [engine.py:3511] [R2] Mất cảnh báo thanh lý khi nến 1h live đã về nhưng nến 4h cùng thời điểm đóng chưa về. Nhánh live ở [engine.py:11283] gọi `backfill_active_tracks()` cho nến này. Tracker commit thanh lý rồi xóa sự kiện trước khi orchestrator nhận được. Với BUY tại 100 và nến 1h mở ở 79 sau mốc startup, SQLite ghi `liquidated`, danh sách tín hiệu rỗng và số tác vụ gửi bằng 0. Khi 4h về, vị thế đã đóng nên không phát sinh lần chuyển trạng thái thứ hai. **Cách sửa** là trả các sự kiện đã commit theo từng nến cho bên gọi. Nhánh live đưa sự kiện sau mốc startup vào hàng đợi đúng một lần, còn replay lịch sử tiếp tục giữ im lặng.
2. [engine.py:11104] [R2] Mất cảnh báo vào lệnh khi lần ghi SQLite đầu tiên thất bại. Lần poll sau tạo thành công track từ `_pending_advice_inserts` nhưng bỏ qua giá trị trả về. Nhánh gửi ở [engine.py:11264] không còn thấy một track vừa tạo vì track đã tồn tại. Chạy lại kịch bản BUY có sẵn ở [test_engine.py:3775] với bộ đếm cho `dispatch_advice_alert` cho kết quả track đã khớp, số lần gọi bằng 0. **Cách sửa** là dùng chung bước phát cảnh báo sau khi tạo track thành công ở cả nhánh chính và nhánh thử lại, với timestamp của khuyến nghị gốc và cùng điều kiện startup.
3. [engine.py:5101] [R2] Hai DCA của hai nến khác nhau bị gộp khi engine xử lý bù nhiều nến trong một lần poll. Sau khi xét khóa bốn thành phần, notifier lại xét thời điểm gửi theo khóa thiếu `candle_ts`. Với BTC/1h và cooldown mặc định, hai `DCA_FILLED` tại nến 8200 và 11800 gửi cách nhau một giây cho kết quả `delivered` rồi `suppressed`. Orchestrator đánh dấu sự kiện thứ hai đã xử lý. **Cách sửa** là chống trùng sự kiện X5 theo đủ bốn thành phần. Nếu cần giãn nhịp gửi hai sự kiện riêng biệt, giữ sự kiện sau trong hàng đợi đến hạn. Kiểm thử cả hai nến khác nhau và bản phát lại của cùng nến.
4. [engine.py:3915] [R2] Cảnh báo `DCA_FILLED` lấy số dư ký quỹ cuối nến. Với BUY tại 100, nến O/H/L/C = 95/97.5/83.5/97.4 khớp DCA rồi chốt TP1. Ký quỹ ngay sau DCA là 18.75 USDT, nhưng cảnh báo DCA báo 11.25 USDT, số dư sau khi TP1 giải phóng 40%. **Cách sửa** là lấy giá khớp, giá vốn và số dư ngay tại lần khớp DCA từ simulator, giữ dữ liệu đó đến khi SQLite commit thành công rồi mới phát sự kiện. Bổ sung kiểm tra giá trị cho nến trên.
5. [engine.py:7909] [R1] Snapshot toàn danh mục ghi đè KPI của bộ lọc hiệu năng. Với bộ lọc BTC, JavaScript hiển thị số lệnh thanh lý là 0 theo `/api/performance`. Ở lần cập nhật `/api/snapshot` kế tiếp, thẻ đổi thành 1 của toàn danh mục trong khi bộ lọc vẫn là BTC. Net PnL, Avg ROI và Pending Expired cũng dùng cùng đường ghi đè. **Cách sửa** là để dữ liệu hiệu năng đã lọc cập nhật các KPI phụ thuộc bộ lọc. Snapshot có thể tiếp tục cập nhật các chỉ số ví dùng chung như Free Cash.
6. [engine.py:8718] [R1] Cột Avg Entry hiển thị giá dự kiến như giá vốn đã khớp. Với track `pending_entry`, `planned_entry=100`, `actual_entry=null` và `avg_entry=null`, bảng hiển thị `$100.00`. Đây cũng là giá người dùng thấy nếu lệnh chờ hết hạn mà chưa từng khớp. **Cách sửa** là hiển thị dấu gạch khi chưa có giá vốn. Nếu cần hiển thị giá dự kiến, gắn nhãn riêng cho giá đó.
7. [engine.py:10798] [REGRESSION] Khuyến nghị BUY mới được thêm vào feed dùng để vẽ marker. Hàm ở [engine.py:7698] chỉ nhận biết chiều tăng qua chuỗi `UP` hoặc `OVERSOLD`, nên `ADVICE_BUY` hiện thành mũi tên đỏ `arrowDown` với nhãn “Tín hiệu Giảm”. Các sự kiện vòng đời cũng rơi vào nhánh giảm. **Cách sửa** là ánh xạ tường minh BUY/SELL cho marker hướng giá và dùng ký hiệu riêng hoặc bỏ qua sự kiện vòng đời khi vẽ marker.

## Minor

- [test_engine.py:10954] [R3] Test loopback kiểm tra phần `content` của ba cảnh báo vòng đời. Nếu đường gửi làm rơi `embeds`, các assertion này vẫn pass. Nên kiểm tra trực tiếp `embeds[0].fields` trong JSON mà server nhận được, gồm cả số dư, giá khớp và giá SL tương ứng.

## Deferred Backlog (Không chặn APPROVED)

- Không có mục bổ sung.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đọc `AGENTS.md`, `handoff/TASK.md`, `handoff/REPORT.md` và `handoff/templates/AUDIT_TEMPLATE.md`. Chạy `git diff 90d94c0..HEAD -- engine.py test_engine.py` và đối chiếu với các hàm gọi thực tế.
- `python -B -m pytest -q --tb=line` trên bản sao bốn file Python trong thư mục tạm, tắt cache pytest. Kết quả **226 passed in 91.69s**, gồm các test simulator và 5 test UI/Discord mới. Không gọi API thật.
- Kiểm tra bổ sung bằng Python với SQLite tạm, notifier giả và nến cố định. Đã tái hiện mất cảnh báo khi thiếu nến 4h, mất cảnh báo khi retry tạo track, chặn nhầm sự kiện khác nến và số dư DCA sai khi cùng nến chạm TP1.
- Chạy JavaScript thực tế của dashboard bằng `node -` với DOM và phản hồi HTTP giả. Xác nhận bộ lọc BTC bị ghi đè, lệnh chờ hiển thị giá vốn và marker BUY trỏ xuống. Chưa kiểm tra giao diện bằng trình duyệt thật.
- `git diff --check 90d94c0..HEAD -- engine.py test_engine.py` trả mã 0. Riêng `git diff --check` trên toàn working tree trả mã 1 do khoảng trắng cuối dòng ở [PROJECT_ARCHITECTURE.md:3] và [PROJECT_ARCHITECTURE.md:5]. File này đã có thay đổi cục bộ trước audit, ngoài phạm vi diff được giao.
