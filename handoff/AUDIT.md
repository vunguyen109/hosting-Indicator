VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

- Phase 3, vòng 2, HEAD `cfd924a`. Cả 60 test được chạy đều qua. Các phép thử độc lập dưới đây vẫn tái hiện được 9 lỗi Major. Nghiêm trọng nhất là gửi `DCA_2` sau khi đã ghi nhận TP1 khớp, và giữ nguyên TP hoặc stop thiếu khối lượng khi DCA khớp muộn.
- Đối chiếu từng Major vòng 1 (số M là số mục trong `AUDIT_phase3_r1.md`):

| Mục vòng 1 | Kết quả tại HEAD |
|---|---|
| M1 | Đã chuyển truy vấn TP1 xuống sau balance, hoãn khi thiếu TP1 hoặc nhận 51603. Khóa TP1 khi rollover và xử lý lỗi lấy vị thế ở lần kiểm cuối vẫn hở, xem Major 1 và 6. |
| M2 | Đã sửa tình huống timeout lệnh emergency. Test xác nhận retry sau 51603, market fill và cleanup chuyển sang CLOSED_EXCHANGE. |
| M3 | Đã phục hồi TP2 đúng 0.58 sau restart trong test BTC. Vị thế nhỏ chuyển từ ba xuống hai chân vẫn mất TP2, xem Major 4. |
| M4 | DCA timeout rồi not_found đã gửi lại được trên nến sau. Lệnh được nhận rồi hủy với zero fill vẫn kẹt, xem Major 7. |
| M5 | Merge trong giao dịch bảo toàn nến đến lúc chờ HTTP ở test vòng 2. FIFO vẫn xóa nến chưa xử lý, xem Major 5. |
| M6 | Đã kiểm tra bốn nhánh chuyển nến trong engine và bộ lọc FILLED cho entry now. Test hồi quy gọi manager trực tiếp, chưa chạy replay/live engine từ đầu tới cuối. |
| M7 | Fill lũy kế tăng thế hệ và giữ dca_count đúng khi fill có trước snapshot. Nếu fill đến trong lúc đồng bộ child thì bộ TP mới vẫn sai, xem Major 2. |
| M8 | Đã chặn đặt TP khi thiếu avgPx, kể cả đường refresh sau khi gửi DCA. Snapshot hợp lệ nhưng có trước fill là lỗi riêng ở Major 2. |
| M9 | Đã sửa. Với avgPx 44642.03, tick 0.1, TP1 BUY là 45088.5. |
| M10 | Đã lưu avgPx theo thế hệ và dùng để khóa BE. Test G0 XAG giữ 46.32 khi snapshot mới là 41.00. Việc dựng thế hệ từ snapshot cũ ảnh hưởng giá được lưu, xem Major 2. |
| M11 | Đã giữ slot khi pending và lookup mâu thuẫn. Đường đóng đọc lại vị thế, pending regular và pending algo trước khi chuyển trạng thái. |
| M12 | UNVERIFIED đã ưu tiên khi một child query lỗi dù child khác vừa cập nhật. Còn một đường bỏ qua lỗi refresh hoàn toàn, xem Major 6. |
| M13 | Đã từ chối trang đầy thiếu ID hoặc lặp nguyên trang. Cursor vẫn có thể đứng yên khi trang có ID mới, xem Major 8. |
| M14 | Algo order_failed được thay thế khi vị thế còn mở. Stop đang live nhưng thiếu khối lượng là trường hợp riêng, xem Major 3. |
| Minor | Đã sửa tại [handoff/REPORT.md:19]. Bốn mã 51006, 51277, 51279, 51280 khớp [execution/position_manager.py:31]. |

## Blocker (bắt buộc sửa)

- Không ghi nhận Blocker theo rubric.

## Major

1. [execution/position_manager.py:641] [R5] [R6] Khi hủy TP cũ để rollover, hàm trả về bản ghi vừa đồng bộ nhưng caller bỏ bản ghi này. Phép thử cho TP1_G0 khớp 0.10 ngay lúc hủy sau DCA_1, với nến hồi và nến chạm ngưỡng tiếp theo trong FIFO. Cuối cùng SQLite đã ghi TP1 khớp 0.10 nhưng `dca_locked=False`, chưa có BE_SL và DCA_2 đã gửi. Gate chỉ kiểm TP1 của G1. **Cách sửa:** xử lý ngay fill TP1 của mọi thế hệ từ kết quả cancel/verify, chốt BE theo giá thế hệ đó, lấy vị thế còn lại và bảo vệ trước khi xử lý nến tiếp theo.
2. [execution/position_manager.py:830] [R4] [R6] Step A thấy lượng DCA mới khớp, nhưng tính TP từ `positions_data` mà manager lấy trước Step A. Phép thử cho DCA khớp trong lần GET order sau snapshot. Sau hai vòng, vị thế thực là 2.18 ở avgPx 42889.633028, còn tổng TP G1 chỉ 1.68 và giá bình quân lưu cho G1 là 44642.5. Các chân live bị bỏ qua ở vòng sau. **Cách sửa:** khi phát hiện fill tăng, lấy lại pos/avgPx sau khi xác minh fill, trước khi lưu giá thế hệ và đặt TP. Nếu chưa xác nhận được vị thế mới, giữ việc rollover chờ xử lý.
3. [execution/position_manager.py:507] [R5] Stop có trạng thái live được coi là bảo vệ đủ, dù DCA đã gửi trước TP1 có thể khớp thêm sau khi đặt stop. Trong simulator, TP1 khớp một phần và tạo stop 1.58. Khi DCA đang chờ khớp tiếp, vị thế tăng lên 2.08 nhưng stop qua vòng sau vẫn chỉ 1.58. **Cách sửa:** khi vị thế tăng, đối chiếu lượng bảo vệ với pos hiện tại, điều chỉnh hoặc thay stop có xác minh tại giá BE đã khóa.
4. [execution/position_manager.py:690] [R4] Khôi phục chân thiếu chỉ xét các prefix của ladder dựng lại từ số hợp đồng còn lại. Đã tái hiện với entry BTC chỉ khớp 0.03 rồi hủy, mỗi chân TP là 0.01. TP2 timeout, TP1 khớp hết. Ladder cho 0.02 chỉ chứa TP1/TP3. Sau hai vòng, TP2 vẫn not_found, chỉ còn TP3 live 0.01 cho vị thế 0.02. **Cách sửa:** xác định chân cần bù từ kế hoạch của thế hệ ban đầu, trừ lượng đã khớp và lượng còn live, kể cả khi số chân của ladder tính trên vị thế còn lại thay đổi.
5. [execution/store.py:1168] [R2] [R6] Cả lúc nhận nến và lúc merge tại [execution/store.py:578] đều cắt FIFO còn 24 phần tử. Đã gửi 25 nến liên tiếp trước một poll, chỉ nến đầu chạm ngưỡng. DB còn 24 nến bắt đầu từ nến thứ hai, sau poll không có DCA. Watermark đã tiến nên replay nến đầu cũng bị lọc. **Cách sửa:** giữ mọi nến chưa tiêu thụ, chỉ xóa theo timestamp đã xử lý. Nếu cần giới hạn tải thì giới hạn số nến xử lý mỗi lượt.
6. [execution/position_manager.py:1254] [R5] [R7] Nếu gate cuối phát hiện TP1 khớp nhưng GET positions kế tiếp timeout, code đã xóa nến và khóa DCA, bỏ qua bảo vệ rồi thoát với all_verified vẫn đúng. Phép thử trả `reconciled=True` dù vị thế còn mở và cả BE_SL lẫn BE_SL_EMERGENCY đều chưa tồn tại. **Cách sửa:** trả UNVERIFIED nếu refresh lỗi hoặc không đọc được size, giữ yêu cầu bảo vệ để thử lại và chỉ xác nhận reconcile khi đã kiểm tra được vị thế và stop.
7. [execution/position_manager.py:1276] [R6] Nếu sàn nhận DCA_1 rồi hủy khi chưa khớp, dca_count vẫn bằng 0. Helper tại dòng 247 không cấp lần gửi mới cho trạng thái canceled của DCA. Dòng 1294 vẫn tiêu thụ nến. Đã mô phỏng DCA được nhận nhưng chưa khớp rồi bị hủy: sau hai nến đủ điều kiện, DCA_1 vẫn canceled, dca_count=0 và FIFO rỗng. **Cách sửa:** sau khi xác minh canceled với accFillSz=0, cho phép thử lại trên nến mới bằng client ID xác định cho lần gửi đó, sau toàn bộ gate. Giữ riêng trường hợp đã khớp một phần.
8. [execution/okx_private.py:474] [R1] [R7] `new_unique` kiểm tra nội dung trang nhưng không xác minh cursor cuối trang đã tiến. Với page_limit=2 và các trang ID [101,102], [103,102], [], client dùng lại after=102 rồi trả ok=True. Drift Guard có thể nhận snapshot thiếu. **Cách sửa:** theo dõi cursor đã dùng và trả INVALID_PAGINATION_CURSOR ngay khi cursor cuối trang đầy trùng cursor hiện tại hoặc quay về cursor trước.
9. [execution/okx_private.py:580] [R1] Batch cancel chỉ kiểm sCode nếu trường này có giá trị. Phép thử yêu cầu hủy hai algo, nhận data gồm đúng một object rỗng và client vẫn trả ok=True. Không có kết quả xác nhận cho ID nào. **Cách sửa:** yêu cầu kết quả có ID đối chiếu được và sCode thành công cho từng mục của chunk. Trả lỗi chưa xác minh nếu thiếu, trùng hoặc sai ID.

## Minor

- Không còn Minor vòng 1.

## Deferred Backlog (Không chặn APPROVED)

- Không có mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đối chiếu `git diff 623a8ca..HEAD` và `git diff fa5d4d0..HEAD` với TASK, REPORT, audit vòng 1 và mẫu. Phạm vi gồm engine, client, migration/store, sizing, manager, simulator và test Phase 3.
- Trong thư mục tạm, xuất riêng các tệp Python cần thiết từ HEAD, dùng môi trường tiến trình mới với danh sách biến cho phép, tắt bytecode, pytest cache và plugin tự nạp. Lệnh `python -B -m pytest -q -p no:cacheprovider test_execution_phase1.py test_execution_phase2.py test_execution_phase3.py test_x5dca_simulation.py` trả **60 passed trong 38.75 s, exit 0**.
- Các phép thử bổ sung chạy bằng Python qua stdin, FakeOKXDemoExchange và SQLite tạm. Với DCA cần khớp muộn, simulator giữ lệnh ở trạng thái live rồi chủ động phát fill hoặc cancel để kiểm tra các trạng thái sàn tương ứng. Các số liệu trong Major là kết quả quan sát từ client, DB và simulator. Không kết nối OKX thật.
- `git diff --check 623a8ca..HEAD`, `git diff --check fa5d4d0..HEAD` và `git diff --check` đều trả 0. Không chạy toàn bộ test_engine.py vì có fixture tạo và đọc tệp mang tên `.env`. Con số 305 trong REPORT chưa được xác nhận độc lập. Không đọc hoặc in `.env`.
