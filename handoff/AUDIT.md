VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

- Phase 3, vòng 1, phạm vi `623a8ca..076cf12`. Đã đối chiếu diff, hai file mới, TASK và REPORT. Cả 44 test execution đều qua. Các phép thử bổ sung trên cùng simulator tái hiện DCA sau khi TP1 khớp, mất nến DCA, mất lệnh bảo vệ và nhả slot khi TP1 còn sống.
- Đã xác nhận các đường chính gồm cấu hình và transport Demo, migration v2 lên v3 giữ dữ liệu mẫu, ghi child order trước HTTP, fallback TP 3 → 2 → 1 cho sáu asset, tính lượng DCA bằng Decimal, TP reduceOnly, payload BE_SL và fallback 51277, trần DCA, kill-switch, hủy TP cũ trước rollover và phép tính exposure ròng. Các lỗi dưới đây chặn Definition of Done.

## Blocker (bắt buộc sửa)

- Chưa ghi nhận Blocker theo rubric.

## Major

1. [execution/position_manager.py:1022] [R6] Kiểm tra TP1 chạy trước HTTP lấy số dư tại dòng 1049. Trong phép thử, TP1 khớp khi đang chờ `get_balance`, sau đó `DCA_1` vẫn được gửi và khớp. Nếu thiếu bản ghi TP1, nhánh này còn bỏ qua truy vấn. Nếu OKX trả 51603, hàm sync trả `verified=True` dù chưa xác minh được TP1 đang mở và chưa khớp. **Sửa:** lấy số dư trước, xác minh TP1 của đúng thế hệ ở bước cuối trước commit/gửi DCA. Hoãn DCA nếu thiếu TP1 hoặc chưa xác nhận trạng thái, khóa ngay khi thấy fill. Nếu phát hiện fill ở lần kiểm cuối, chuyển sang bảo vệ BE ngay trong vòng đó.
2. [execution/position_manager.py:385] [R5] [R7] Cờ `be_sl_emergency=True` được lưu trước khi gửi lệnh market. Khi request timeout trước khi tới sàn, lần sau xác định lệnh `not_found` nhưng dòng 821 vẫn thoát sớm. Sau ba vòng reconcile, simulator còn vị thế BTC 1.01 hợp đồng, lệnh khẩn cấp `not_found`, cờ vẫn bật. **Sửa:** theo dõi trạng thái lệnh và vị thế còn lại, tra theo client ID khi kết quả chưa rõ, cho phép gửi lại sau khi xác nhận lệnh vắng mặt. Chỉ kết thúc bảo vệ khi đã xác nhận đóng.
3. [execution/position_manager.py:505] [R4] [R7] Khi TP2 timeout rồi TP1 khớp một phần, TP2 có bản ghi SQLite nên bị loại khỏi `missing_legs` dù sàn trả `not_found`. Đã tái hiện TP2 vẫn thiếu sau reconcile. Dòng 509 còn tính toàn bộ `sz` của chân partial vào lượng đang được bảo phủ, kể cả phần đã khớp. **Sửa:** phân biệt chân tồn tại trên sàn với bản ghi giữ client ID, tính lượng mở bằng `sz - accFillSz`, rồi đặt bù trên lượng vị thế chưa được bảo phủ. Kiểm thử cả sau khi mở lại DB.
4. [execution/position_manager.py:1094] [R6] [R7] Nếu DCA timeout trước khi tới sàn, query chuyển bản ghi sang `not_found`. Vì `dca_count` vẫn bằng 0, mọi nến sau dùng cùng vai trò `DCA_1`, upsert trả `created=False` và bỏ qua lệnh. Sau ba nến đủ điều kiện, simulator vẫn báo `DCA_1=not_found`. **Sửa:** cho phép chuyển nguyên tử lệnh đã xác nhận vắng mặt về `submitting` sau các gate của nến mới. Lưu nến gửi cùng lần commit và đối soát client ID trước khi thử lại.
5. [execution/store.py:1045] [R2] [R6] Một trường `pending_dca_candle` chỉ giữ nến cuối khi nhiều nến đến trước poll. Ngoài ra reconcile ghi đè toàn bộ JSON từ snapshot cũ tại [execution/position_manager.py:818]. Phép thử gọi `on_closed_candle` trong khi reconcile chờ query TP1 cho kết quả `last_evaluated_candle_ts=1700018000`, mất nến pending, không tạo DCA. Gửi lại cùng timestamp cũng bị bộ lọc nến trùng loại. **Sửa:** lưu các nến chưa xử lý theo khóa intent/timestamp, xử lý theo thứ tự và chỉ đánh dấu đúng nến đã xử lý. Các cập nhật trạng thái khác phải bảo toàn nến vừa nhận.
6. [engine.py:10614] [R6] Ở nhánh nến đuôi chưa đồng bộ, nếu paper track đã kết thúc nhưng vị thế TESTNET còn mở, engine chỉ chuyển nến khi `get_pending_intent` tìm thấy intent. Bộ lọc tại [execution/manager.py:1297] loại `FILLED`, nên nến chạm ngưỡng DCA không tới store. **Sửa:** kiểm tra riêng các trạng thái TESTNET cần nhận OHLC, bao gồm FILLED, và giữ nguyên bộ lọc dùng để tính invalidation của entry pending.
7. [execution/position_manager.py:711] [R4] [R6] Chỉ một phần DCA khớp cũng đủ tăng thế hệ và đặt TP theo vị thế lúc đó. Khi phần còn lại khớp, chỉ số DCA không tăng thêm và các TP đang live được bỏ qua tại dòng 536. Khối lượng và giá TP vì thế giữ nguyên theo lần khớp đầu. **Sửa:** theo dõi lượng DCA khớp lũy kế, bảo đảm bộ TP cuối cùng được tính lại theo toàn bộ vị thế và giá bình quân sau lần khớp cuối. Giữ đúng trần một DCA cho cùng lần gửi.
8. [execution/position_manager.py:684] [R4] Nếu snapshot vị thế thiếu `avgPx`, code lấy giá cũ hoặc `planned_entry` để đặt TP. Ngay sau DCA, dòng 1160 cũng khởi tạo giá mới bằng giá trước DCA. Khi OKX trả lại giá đúng, chân TP live không được định giá lại. **Sửa:** chỉ đặt bộ TP mới khi snapshot đúng instrument/side có cả `pos` và `avgPx` hợp lệ, rồi thử lại ở vòng sau nếu thiếu dữ liệu.
9. [execution/sizing.py:267] [R3] [R4] TP bị làm tròn hai lần. Với BUY, tick 0.1, `avgPx=44642.03`, TP1 +1% hiện ra 45088.4. Nhân giá bình quân thực với 1.01 rồi làm tròn theo tick cho 45088.5. **Sửa:** nhân trực tiếp `avg_dec` với hệ số từng tier và chỉ làm tròn giá kết quả.
10. [execution/position_manager.py:733] [R5] Khi thấy TP1 đã khớp, BE ưu tiên giá vị thế tại lúc reconcile. Nếu TP1 của G0 khớp trước DCA đang trên đường gửi, snapshot sau cả hai fill mang bình quân sau DCA. Khóa vĩnh viễn giá này đặt sai điểm hòa vốn của TP1. **Sửa:** lưu giá bình quân đã dùng để lập từng thế hệ TP và chốt BE từ thế hệ có TP1 khớp đầu tiên.
11. [execution/position_manager.py:762] [R7] Cleanup loại client ID khỏi tập pending ngay khi query riêng báo `not_found`, dù snapshot pending vẫn liệt kê nó và kết quả cancel chưa xác nhận. Đã tái hiện với TP1 còn trong pending, cancel timeout và lookup trả 51603. DB chuyển `CLOSED_EXCHANGE` trong khi simulator vẫn giữ TP1 `live`. Drift Guard phát hiện sau khi slot đã nhả. Nhánh algo dùng cùng quy tắc. **Sửa:** khi hai nguồn mâu thuẫn, giữ `cleanup_pending` và đọc lại pending regular/algo cùng vị thế trước khi đóng. Nếu DCA khớp trong lúc hủy, phải quản lý tiếp vị thế vừa mở.
12. [execution/position_manager.py:949] [R7] Khi một child query chưa xác minh nhưng một child khác vừa cập nhật, kết quả trả `UPDATED` và che mất `all_verified=False`. Manager chỉ chặn startup khi nhận `UNVERIFIED`, nên có thể bật nhận entry dù chưa biết trạng thái đầy đủ. **Sửa:** trả hai thông tin độc lập hoặc ưu tiên `UNVERIFIED` trên mọi nhánh còn lệnh chưa rõ, kể cả khi đã ghi DB.
13. [execution/okx_private.py:469] [R1] [R7] Một trang algo đầy nhưng thiếu toàn bộ `algoId`, hoặc server trả lặp nguyên trang theo cursor, kết thúc vòng lặp rồi trả `ok=True` với danh sách có thể chưa đủ. Drift Guard dùng kết quả đó như snapshot hoàn chỉnh. **Sửa:** trả lỗi chưa xác minh khi trang đầy thiếu cursor hợp lệ hoặc cursor không tiến. Kiểm thử trang lặp và trang thiếu ID, bên cạnh trường hợp phân trang thành công.

14. [execution/position_manager.py:825] [R5] Sau khi đặt BE_SL lần đầu, cờ `be_sl_active` luôn chặn nhánh bảo vệ. Nếu algo chuyển `order_failed` lúc kích hoạt, sync cập nhật trạng thái lệnh nhưng cờ vẫn bật. Vị thế còn mở sau TP1 sẽ không còn stop và cũng không được đóng khẩn cấp khi đã xuyên BE. **Sửa:** đối soát cờ với trạng thái algo và lượng vị thế còn lại mỗi vòng. Nếu algo đã kết thúc và vẫn còn vị thế, kiểm tra breach để đóng khẩn cấp hoặc thiết lập lại bảo vệ.

## Minor

- [handoff/REPORT.md:15] [R5] Danh sách mã trigger trong báo cáo khác hằng số thực thi. Code xử lý đúng bốn mã 51006, 51277, 51279, 51280. Cập nhật danh sách trong REPORT cho khớp.

## Deferred Backlog (Không chặn APPROVED)

- Không có mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 623a8ca..HEAD`, đọc các hunk theo file và hai file mới, đối chiếu với TASK, REPORT và template. `git diff --check 623a8ca..HEAD` và `git diff --check` đều trả 0.
- Chạy pytest qua Python `-B`, tắt cache, từ thư mục tạm riêng, kể cả tiến trình con import engine. Lần chạy Phase 1–3 có **44 passed** trong 24.93 s. Wrapper lần đầu gặp lỗi dọn thư mục làm việc trên Windows sau khi pytest kết thúc. Chạy lại với wrapper đã sửa, cùng ba file execution và `test_x5dca_simulation.py`, kết quả **57 passed trong 24.16 s, exit 0**.
- Các phép thử độc lập dùng `FakeOKXDemoExchange`, SQLite tạm và mã Python qua stdin. Đã quan sát trực tiếp các kết quả ở mục Major 1–5 và 11. Các mục còn lại dựa trên đường đi của mã và phép tính Decimal.
- Chưa xác nhận độc lập con số 302 của REPORT. Bộ `test_engine.py` có test ghi `dashboard.html` ngay cạnh mã nguồn và các fixture đọc file tên `.env`. Phạm vi chạy trên tránh các thao tác đó. Không đọc/in `.env` và không gọi OKX thật.
