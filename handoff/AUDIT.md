VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu 11 file trong diff `c911ec3..b828802` với TASK và REPORT. Cả 292 test đều pass. Transaction đặt lệnh ghi intent và order trước HTTP như báo cáo. Tuy nhiên, client có thể chuyển tiếp credential Demo sang origin khác, và một số nhánh giải phóng slot hoặc cho phép mở lệnh khi kết quả từ sàn còn chưa xác định.

## Blocker (bắt buộc sửa)

- [execution/okx_private.py:210] [BLOCKER] Request đã ký dùng mặc định `allow_redirects=True` của aiohttp. Khi endpoint trả redirect sang origin khác, aiohttp bỏ `Authorization` nhưng giữ các header riêng `OK-ACCESS-KEY`, `OK-ACCESS-PASSPHRASE` và `OK-ACCESS-SIGN`. Đích redirect sẽ nhận credential Demo. Tắt redirect trên mọi private request, yêu cầu HTTPS cho transport thật và xử lý 3xx như kết quả chưa xác định. Phát hiện dựa trên mã client và aiohttp đã cài, không có bằng chứng credential thật đã bị lộ.

## Major

1. [execution/manager.py:264] [R4/R6] Khi `get_order` timeout, kết quả `False` chỉ khiến bộ đếm không tăng. Nếu hai API danh sách thành công, startup vẫn trả `True` và mở cổng nhận tín hiệu mới. Đã tái hiện với một limit đang mở. Nhánh cancel ở dòng 250 cũng bỏ qua lỗi tra cứu sau hủy. Phân biệt ba kết quả “đã đổi”, “đã xác minh, giữ nguyên” và “chưa xác minh”. Chỉ mở cổng startup khi mọi intent bắt buộc đã được xác minh. Dùng kết quả này cho cả trường `reconciled` của chu kỳ định kỳ.

2. [execution/manager.py:1013] [R4] OKX trả HTTP 400 với mã `50004` khi API timeout và kết quả đặt lệnh còn chưa rõ. Nhánh hiện tại chuyển thành `REJECTED_EXCHANGE` và nhả slot, dù sàn có thể đã nhận lệnh. Xử lý `50004` ở cả `code` và `sCode` thành `ORDER_UNKNOWN`, giữ slot và đối soát bằng ID đã lưu. [Bảng mã lỗi OKX V5](https://www.okx.com/docs-v5/en/#error-code)

3. [execution/okx_private.py:249] [R2/R4/R6] Client chấp nhận mọi JSON object để phân loại phản hồi. Với HTTP 200 và `{}`, lệnh đặt bị ghi `REJECTED_EXCHANGE` dù thiếu mã từ chối. Với positions trả `{"code":"0","data":null}`, client dựng danh sách rỗng thành công và startup trả `True`. Cùng nhánh đó có thể đóng intent `FILLED` khi không thấy pending order. Cả hai dạng phản hồi đã được kiểm tra offline. Xác thực envelope và dữ liệu bắt buộc của từng endpoint trước khi suy ra thành công, từ chối hoặc danh mục rỗng. Giữ slot và retry khi dữ liệu không hợp lệ.

4. [execution/manager.py:57] [R4/R5/R6] Giá trị `accFillSz` thiếu hoặc sai định dạng bị thay bằng 0. Với order query trả `state=canceled` và thiếu `accFillSz`, luồng hủy đã ghi `CANCELLED_INVALIDATED` và nhả slot. Hai luồng market và reconcile dùng chung bộ đọc này. Yêu cầu số hữu hạn, không âm trước khi kết luận khối lượng khớp. Khi chưa xác minh được, giữ slot và tra cứu lại.

5. [execution/store.py:819] [R5/R6] Khi đổi TESTNET sang SHADOW dùng cùng DB, `close_shadow_intent` chọn cả trạng thái lệnh sàn vì dùng tập `SLOT_HOLDING_STATUSES` đã mở rộng. Đã tái hiện hook đóng paper chuyển một `OPEN_ORDER` thành `SHADOW_CLOSED` trong khi lệnh Demo vẫn `live`. Sau đó vòng reconcile không còn chọn intent để quản lý. Giới hạn câu UPDATE và SELECT của hook vào `SHADOW_PENDING` và `SHADOW_APPROVED`, đồng thời lọc trạng thái theo chế độ khi đánh giá nến để SHADOW không sửa lệnh Demo.

6. [execution/manager.py:309] [R6] Bộ phát hiện drift nhận mọi order giữ slot làm căn cứ giải thích vị thế cùng chiều. Một limit BTC chưa khớp (`accFillSz=0`) và một vị thế BTC ngoại lai cùng chiều đã cho kết quả `halted_assets=[]`. So khớp vị thế với phần đã khớp thực tế, đúng instrument, chiều và chế độ margin. Giữ riêng việc so khớp pending order bằng ID. Thêm test yêu cầu BTC bị khóa đến khi vị thế ngoại lai biến mất.

7. [execution/okx_private.py:353] [R6] Client chỉ lấy trang đầu của `orders-pending` toàn tài khoản SWAP. OKX giới hạn 100 order mỗi trang. Một pending order thuộc asset được cấu hình ở trang sau sẽ bị bỏ qua khi kiểm tra drift hoặc xác nhận đóng slot. Đọc tiếp bằng cursor `after` và chỉ dùng danh sách để kết luận khi mọi trang đều thành công. [Tham số phân trang Order List của OKX](https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-order-list)

8. [execution/models.py:97] [R3] Hàm băm `entry:` thay cho `ENTRY:` theo công thức trong TASK. Với khóa `BTC:1h:1700003600:BUY`, mã thực tế là `indb4b44d821145f59d555e309178c77`, mã yêu cầu là `indf1518046fd0842de421278829b626`. Băm nguyên văn `f"{role}:{signal_key}"` và kiểm thử bằng giá trị kỳ vọng cố định. Tiếp tục dùng ID đã lưu để đối soát lệnh cũ.

## Minor

Không ghi nhận mục riêng.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff c911ec3..HEAD`, `git diff --stat c911ec3..HEAD` và `git rev-parse --short HEAD`. Đã đối chiếu mã, test, báo cáo và mẫu audit tại HEAD `b828802`.
- `python -B -m pytest -q -p no:cacheprovider` trên bản sao tạm các file Python từ HEAD, thư mục chạy tách khỏi `.env` của workspace. Kết quả **292 passed in 116.76s**.
- Kiểm tra bổ sung bằng Python, SQLite tạm và `FakeOKXDemoExchange` cho timeout startup, hook đóng paper dùng chung DB, thiếu khối lượng khớp, vị thế ngoại lai cùng chiều và phản hồi JSON thiếu trường. Đã đối chiếu ID với digest SHA-256 độc lập. Không gọi private API thật.
- `git diff --check c911ec3..HEAD` và `git diff --check` đều thoát mã 0.
