VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Round 2, HEAD `b7d890b636910cdd170c1cf149b5db75e455e124`. Cả 219 test toàn bộ và 13 test mô phỏng đều đạt. Còn **2 Blocker và 6 Major**. Rủi ro mất dữ liệu xuất hiện ngay khi chạy một test dashboard với đường dẫn DB mặc định. Hai đường xử lý live và replay cũng cho trạng thái lệnh và số dư khác nhau trên cùng dữ liệu.

Đối chiếu đủ 16 mục của Round 1. Số thứ tự trong bảng là số của báo cáo vòng trước.

| Mục Round 1 | Kết quả kiểm tra ở Round 2 |
|---|---|
| Blocker 1 · Migration | Đã sửa rollback. Test tại [test_engine.py:10178] gây lỗi sau `DROP TABLE`, kiểm tra bản ghi cũ và cờ migration, rồi chạy lại thành công. Blocker 1 bên dưới liên quan đến DB mà bộ test chọn. |
| Blocker 2 · Restart | Đã sửa ca ghi đè `84.9625` thành `100`. Test tại [test_engine.py:10229] kiểm tra cả lần thử lại. Constructor của dịch vụ và lỗi nạp từng dòng vẫn còn vấn đề, xem Blocker 2 và Major 4. |
| Blocker 3 · Giá mở bằng 0 | Đã sửa. Test tại [test_engine.py:10257] kiểm tra checkpoint RAM/SQL, tiền mặt và khớp lại cùng timestamp. Simulator cũng kiểm tra giá tại [x5dca_simulation.py:208] và [x5dca_simulation.py:480]. |
| Major 1 · Replay danh mục | Đã sửa cho các nến đồng bộ khác timestamp. Còn sai ở nến đồng thời và phần đuôi thiếu nến MTF, xem Major 1. |
| Major 2 · Giá mark | Hai API đã dùng mark của buffer. Khi tracker có mark mới hơn, hai API vẫn lấy giá cũ, xem Major 2. |
| Major 3 · Ví khi lọc | Truy vấn riêng BTC đã cộng cả ký quỹ XAU. Phần yêu cầu đọc cùng một ảnh chụp SQLite còn thiếu, xem Major 3. |
| Major 4 · Số lệnh đóng | Đã sửa. [engine.py:3968] và [engine.py:4102] chỉ đếm TP/SL/thanh lý đã khớp, đồng thời tách lệnh hết hạn và lệnh ambiguous. |
| Major 5 · PnL đã thực hiện | Đã sửa. [engine.py:4093] cộng PnL của mọi lệnh đã khớp trong tập thống kê. Test tại [test_engine.py:10403] kiểm tra vị thế vừa chốt TP1 có PnL dương và `closed_count=0`. |
| Major 6 · TP2/TP3 | Đã sửa ánh xạ. Với BUY tại 100, cả advice và payload trả lần lượt `101 / 101.5 / 102`, kiểm tra tại [test_engine.py:10417]. Còn sai lệch giữa giá công bố và giá kích hoạt ở Major 5. |
| Major 7 · Giá vốn sau DCA | Đã sửa. Khi DCA và TP3 cùng nến, [test_engine.py:10442] kiểm tra giá vốn sau DCA và TP1 lưu trên lệnh đã đóng. |
| Major 8 · Từ chối DCA | Đã sửa. [engine.py:3793] ghi lý do, định danh và timestamp vào log. [test_engine.py:10454] kiểm tra lý do thiếu vốn trên track. |
| Major 9 · Thiếu ATR | Đã sửa ca đã nêu. [engine.py:1521] kiểm tra proxy trước nhánh ATR bằng 0. [test_engine.py:10437] xác nhận BUY giá 80 bị vô hiệu hóa. |
| Major 10 · So sánh chiến lược | Đã phân biệt hai cấu hình ATR trong ca cũ, kiểm tra tại [test_engine.py:10469]. Nhánh mới tính sai số lệnh chờ hết hạn ở cuối fixture, xem Major 6. |
| Major 11 · Tên trường trong report | Đã sửa tên cấu hình, khóa metrics và danh sách khóa summary so với code. Còn một điểm cần ghi rõ về cách lưu cờ TP, xem Minor. |
| Major 12 · 13 test mô phỏng | Đã sửa. Diff giữ các test gốc và bổ sung 5 test. Lệnh chạy riêng trả `13 passed`. |
| Minor 1 · Fixture hysteresis | Đã sửa. [test_engine.py:10004] dùng `low=close=80.5`; các assertion về số lần DCA, trạng thái khóa và mở lại đều đạt. |

## Blocker (bắt buộc sửa)

1. [test_engine.py:10327] [test_engine.py:10386] [engine.py:8731] [engine.py:2419] [BLOCKER] **Chạy pytest có thể xóa lịch sử trong DB được cấu hình cho dịch vụ.** Hai test mới tạo `IndicatorOrchestrator()` trước khi thay tracker bằng DB tạm. Constructor đã mở `CONFIG["TRACKER_DB_PATH"]` và commit migration ở thời điểm đó. Để xác minh mà không gây mất dữ liệu thật, tôi trỏ kết nối mặc định vào SQLite RAM có một bản ghi legacy rồi gọi test có sẵn `test_dashboard_server_routes` tại [test_engine.py:48]. Sau test, số bản ghi chứng kiến giảm từ 1 còn 0 và cờ migration đã được ghi. Cô lập đường dẫn DB cho cả bộ test trước khi tạo orchestrator đầu tiên, hoặc cho constructor nhận tracker đã tạo trên DB tạm. Thêm kiểm tra DB bên ngoài fixture giữ nguyên bản ghi và cờ.
2. [engine.py:8735] [engine.py:8755] [engine.py:1456] [BLOCKER] **Khởi động dịch vụ vẫn ném exception khi SQLite tạm thời chỉ cho đọc.** Trên DB X5 hợp lệ có vị thế mở, bật `PRAGMA query_only=ON` cho các kết nối rồi gọi constructor thật của `IndicatorOrchestrator`. Tracker ghi nhận init lỗi, nhưng orchestrator lập tức chạy migration 15m bằng kết nối khác. Lệnh UPDATE ném `sqlite3.OperationalError: attempt to write a readonly database` ra khỏi constructor trước khi cơ chế retry của tracker có thể hoạt động. Đưa migration 15m vào chuỗi khởi tạo có kiểm soát lỗi và chạy lại khi DB ghi được. Kiểm tra đường khởi động qua orchestrator với một lần lỗi ghi và một lần phục hồi.

## Major

1. [engine.py:9344] [engine.py:9463] [engine.py:10463] [R3] [R6] [Invariant 3] **Thứ tự sử dụng slot và ví vẫn khác giữa live và replay.** Đã xác minh hai đường vào thực tế:
   - BTC 4h đang BUY và BTC 1h chờ BUY. Tại cùng một mốc đóng 1h/4h, nến chạm TP3 của vị thế 4h. `_process_asset_close()` xử lý 1h trước, từ chối lệnh trùng và kết thúc với tiền mặt `101.01603625`. `_replay_synced_and_backfill_portfolio()` chốt 4h trước, cho 1h mở và kết thúc với `85.97853625`.
   - Khi đã đủ 5 vị thế, XAU có nến đủ để khớp tại T nhưng thiếu nến 4h đồng bộ. BTC chốt TP3 tại T+1h. Xử lý theo thời gian cho XAU `expired`, ví `40.86603625`. Replay xử lý toàn bộ phần đồng bộ trước, rồi mới xử lý XAU tại T, cho XAU `open`, ví `25.82853625`.
   - Dùng cùng quy tắc sắp thứ tự các sự kiện làm thay đổi ví cho live và replay. Đưa cả nến đủ điều kiện cập nhật vị thế ở phần đuôi vào đúng timestamp, đồng thời giữ điều kiện MTF khi phát advice. Test đối chiếu hai đường gọi với cả hai fixture trên.
2. [engine.py:3920] [engine.py:8397] [engine.py:8369] [R5] **API ghi đè mark mới của tracker bằng giá cũ của buffer.** Với BUY BTC tại 100, buffer dừng ở 100 trong khi backfill đã xử lý một nến mới hơn đóng ở 90. `get_summary()` cho equity `92.4625`; cả `/api/snapshot` và `/api/performance` trả `99.9625`. Helper của dashboard bỏ timestamp khi trả marks nên tracker không thể so độ mới. Giữ timestamp đến bước chọn mark cuối cùng cho từng asset. Kiểm tra cả hai chiều, buffer mới hơn và tracker mới hơn.
3. [engine.py:3942] [engine.py:3975] [engine.py:3982] [R5] [Invariant 2] **Một lần đọc metrics có thể ghép tiền mặt trước khớp với ký quỹ sau khớp.** Ba SELECT dùng cùng kết nối nhưng không mở read transaction. Cho kết nối thứ hai commit một lần khớp giữa SELECT tiền mặt và SELECT vị thế mở. Kết quả trả `pending_count=1, free_cash=100, locked_margin=15, total_equity=115`. Truy vấn lại ngay sau đó cho `0, 84.9625, 15, 99.9625`. Mở read transaction trước SELECT đầu tiên và giữ đến khi đọc xong các thành phần, hoặc tính chúng trong cùng một câu SQL.
4. [engine.py:2748] [engine.py:2879] [engine.py:2388] [R3] [R4] **Lỗi phục hồi một vị thế bị coi là khởi tạo thành công.** Với một lệnh BTC BUY 1h đang mở, giữ đủ cột SQL và thay riêng `payload_json` bằng `{}`. Khi restart, `_init_ok=True`, RAM có 0 vị thế, ví còn `84.9625`. Tracker sau đó chấp nhận thêm BTC BUY 4h, làm SQL có hai vị thế cùng asset và chiều, ví còn `69.925`. Nếu thiếu thông tin cần thiết của bất kỳ track đang hoạt động nào, trả lỗi cho toàn lần nạp hoặc khôi phục đầy đủ từ các cột SQL trước khi cho phép ghi. Kiểm tra lại cổng chống mở trùng sau restart.
5. [engine.py:1188] [engine.py:1191] [x5dca_simulation.py:514] [x5dca_simulation.py:551] [R2] [R3] [Invariant 1] **Mức TP công bố và mức dùng để khớp vẫn được tính riêng, với độ chính xác khác nhau.** BUY tại `100.1234` công bố TP1 là `101.1246`. Nến tiếp theo có high và close đúng `101.1246`; tracker vẫn `open`, cả ba cờ TP đều `False`, bởi simulator dùng ngưỡng `101.124634`. Đặt phép tính giá kích hoạt trong module mô phỏng rồi dùng lại cho advice, tracker và cả hai nhánh gap/intrabar. Giữ đủ độ chính xác trong trường giá thực thi và chỉ làm tròn ở bước định dạng hiển thị, hoặc áp dụng cùng quy tắc lượng tử hóa khi khớp.
6. [engine.py:4851] [engine.py:4854] [engine.py:4998] [REGRESSION] **Bộ so sánh ATR đếm lệnh chờ hết hạn ngay khi hết dữ liệu.** Với BUY limit 90 và chỉ một nến tương lai quanh 100, cùng fixture cho `pending_expired_count=0` ở `f6369e5` và `1` ở `b7d890b`, dù ngưỡng là 5 nến. HEAD còn trả 1 khi fixture có 0 nến tương lai. Phân biệt kết thúc fixture trong lúc chờ với hết hạn thực tế, chỉ tăng bộ đếm khi đã quan sát đủ 5 nến chưa khớp. Kiểm tra ở 0, 1 và 5 nến.

## Minor

- [handoff/REPORT.md:36] [engine.py:2449] [engine.py:2807] [DoD] Báo cáo gộp `tp_hit_flags` với các trường SQL. Cờ này có trên `SignalTrack` và nằm trong `payload_json` khi lưu. Ghi rõ vị trí đó để người kiểm tra schema tra đúng.

## Deferred Backlog (Không chặn APPROVED)

Không có mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đọc `AGENTS.md`, `handoff/TASK.md`, `handoff/REPORT.md`, `handoff/history/AUDIT_x5dca_r1.md` và `handoff/templates/AUDIT_TEMPLATE.md`. HEAD đúng commit được giao. Cả bốn file code/test của working tree khớp HEAD.
- `git diff 05f6ef1e3918e43ebec0c4dad5442578cfc351e5..b7d890b636910cdd170c1cf149b5db75e455e124 -- x5dca_simulation.py test_x5dca_simulation.py engine.py test_engine.py` → exit 0, 3.031 dòng thêm, 1.536 dòng xóa.
- `git diff f6369e58bc433fe4babc4c94c54152f74f6a5c1e..b7d890b636910cdd170c1cf149b5db75e455e124 -- x5dca_simulation.py test_x5dca_simulation.py engine.py test_engine.py` → exit 0, 1.498 dòng thêm, 596 dòng xóa.
- `python -m pytest -q` → `219 passed in 67.26s`, exit 0. `python -m pytest test_x5dca_simulation.py -q` → `13 passed in 0.04s`, exit 0. Cả hai có 0 failed, 0 skipped. Đã tắt bytecode và cache pytest. Bản thân suite khôi phục file logger mặc định tại [test_engine.py:2244] và có mở DB cấu hình như mô tả ở Blocker 1. `logs/app.log` có thời điểm ghi trong lượt chạy. Không có bằng chứng lượt này làm mất lịch sử trong DB của workspace.
- `git diff --check` trên cả hai khoảng commit, kể cả khi giới hạn vào bốn file, đều trả 0. Lệnh `git diff --check` trên working tree trả 1 do khoảng trắng cuối dòng tại `PROJECT_ARCHITECTURE.md` dòng 3 và 5. Đây là thay đổi cục bộ đã có trước audit, ngoài commit Executor.
- Các ca đối chứng dùng `python -B -`, OHLC tổng hợp và SQLite RAM. Đã gọi trực tiếp hai đường live/replay, hai handler API và constructor dịch vụ. Ca Q1 chạy cùng dữ liệu qua mã thật ở hai commit. Các ca tiêm lỗi và kiểm tra mất dữ liệu đều dùng DB riêng trong RAM.
