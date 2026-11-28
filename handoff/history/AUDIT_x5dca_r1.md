VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Round 1, commit `05f6ef1..f6369e5`. Cấu hình mặc định [R1] có đủ các tham số yêu cầu. Tracker dùng simulator để khớp lệnh, DCA, chốt TP, dừng hòa vốn và thanh lý. Cả 209 test hiện có đều đạt. Ba Blocker dưới đây đã được tái hiện độc lập. Các sai lệch về replay, định giá ví và dữ liệu trả về cũng khiến commit chưa đạt Definition of Done.

## Blocker (bắt buộc sửa)

1. [engine.py:2354] [BLOCKER] [R4] **Migration có thể xóa bảng cũ ngay cả khi migration thất bại.** Với chế độ transaction SQLite đang dùng, `DROP TABLE` chạy trước câu DML mở transaction. Trên DB có một track cũ, cho SQLite từ chối lần ghi `x5dca_free_cash` kế tiếp. Sau rollback, cả bảng `signal_tracks` lẫn cờ migration đều vắng mặt. Mở `BEGIN IMMEDIATE` trước khi đọc cờ, rồi kiểm tra cờ, thay bảng, tạo schema/index và ghi ví trong cùng transaction. Test lại bằng lỗi ghi giữa migration và xác nhận bản ghi cũ còn nguyên.
2. [engine.py:2627] [BLOCKER] [R4] **Restart lỗi có thể ghi đè số dư đã commit.** Sau khi mở một vị thế, SQLite có `84.9625`. Khi một câu UPDATE trong `_init_db()` lỗi, hàm chỉ ghi log. Constructor tiếp tục nạp track với số dư RAM khởi tạo là `100`. Một nến đi ngang sau đó ghi `100` trở lại SQLite dù vị thế vẫn khóa `15`. Chỉ cho tracker xử lý nến sau khi schema, số dư và danh sách vị thế đã nạp thành công. Khi khởi tạo lỗi, dừng hoặc thử lại toàn bộ trước khi cho phép ghi.
3. [engine.py:3575] [x5dca_simulation.py:209] [BLOCKER] [R3] **Nến có giá mở bằng 0 làm vỡ luồng khớp lệnh.** Fetcher nhận giá qua `float()` tại [engine.py:4850]. Với lệnh BUY đang chờ và nến có `open=0`, phép chia `notional / actual_entry` ném `ZeroDivisionError`. Sau lỗi, checkpoint RAM đã tăng từ `3600` lên `7200` trong khi SQLite vẫn ở `3600`. Kiểm tra giá khớp hữu hạn và dương trước khi đổi checkpoint hoặc ví. Xử lý nến lỗi nhất quán để có thể chạy lại.

## Major

1. [engine.py:3564] [engine.py:9035] [R3] [R6] [Invariant 3] **Replay theo asset dùng slot được giải phóng ở tương lai.** Với giới hạn mặc định 5, giữ 4 vị thế, cho BTC khớp vị thế thứ 5 rồi chạm TP3 sau thời điểm XAU cần khớp. Xử lý theo thời gian cho XAU `expired` và ví cuối `40.86603625`. Xử lý hết BTC trước XAU như vòng startup cho XAU `open` và ví `25.82853625`. Ghép các sự kiện ảnh hưởng ví theo timestamp trên toàn danh mục, giữ quy tắc MTF của từng asset và xác định thứ tự khi trùng timestamp. Đối chiếu live với cold replay trên cùng dữ liệu đa tài sản.
2. [engine.py:3909] [engine.py:7997] [engine.py:8045] [R5] **API bỏ qua giá mark đang có.** Mở BTC và XAU tại 100 rồi xử lý nến BTC đóng ở 90. Summary mặc định trả equity `99.925`, trong khi cùng tracker trả đúng `92.425` khi truyền giá mark. Cả snapshot lẫn performance đều gọi tracker mà không truyền giá. Đưa giá mới nhất từ buffer vào hai đường gọi hoặc lưu mark khi xử lý nến. Chỉ dùng `avg_entry` khi thiếu giá của asset đó và kiểm tra lại cache khi mark thay đổi.
3. [engine.py:3787] [engine.py:3907] [Invariant 2] [R5] **Bộ lọc thống kê làm thay đổi số dư danh mục hiển thị.** Với hai lệnh BTC và XAU, mỗi lệnh khóa 15, truy vấn BTC giữ toàn bộ `free_cash=69.925` nhưng chỉ cộng 15 ký quỹ. Với mark bằng entry, equity hiển thị là `84.925`, còn equity của ví là `99.925`. Tính phần ví từ tất cả vị thế mở trong cùng ảnh chụp SQLite. Áp dụng bộ lọc cho nhóm thống kê giao dịch.
4. [engine.py:3820] [engine.py:3967] [R5] **`closed_count` nhận thêm hai trạng thái ngoài danh sách R5.** Một bản ghi đã khớp mang trạng thái `expired` hoặc `ambiguous` đều cho `closed_count=1`. Nhánh kết thúc fixture tại [engine.py:4749] thực sự tạo `expired` đã khớp. Chỉ đếm TP, SL và thanh lý theo R5. Tách mẫu fixture và số liệu ambiguous cũ sang bộ đếm riêng.
5. [engine.py:3939] [R5] **Tổng `net_pnl_usdt` bỏ qua khoản đã thực hiện trên vị thế còn mở.** BUY tại 100 vừa chốt TP1 có `net_pnl_usdt=0.25644` trên track sau phí, trong khi metrics trả `0` và đã cộng phí của track đó. Cộng PnL sổ cái đã phát sinh trên mọi track đã khớp cho chỉ số tài khoản. Giữ mẫu số win rate và ROI của các giao dịch đã đóng riêng.
6. [engine.py:2035] [engine.py:1245] [R2] [Invariant 1] **Payload chính thức trả TP2 bằng TP3.** Với BUY tại 100, `tp_levels` là `[101, 101.5, 102]`, nhưng cả `tp2_price` và `tp3_price` đều bằng `102`. `make_advice()` cũng có hai cách gán TP2 khác nhau. Dùng một hàm tính tầng TP chung cho simulator, advice và tracker, sau đó ánh xạ từng trường API theo đúng chỉ số tầng. Thêm assertion cho cả ba giá xuất ra.
7. [engine.py:3422] [engine.py:3468] [R3] [R4] **Lịch sử đóng lệnh có thể lưu sai giá vốn và các TP thực tế.** BUY tại 100, sau đó nến `O=90, H=101, L=83, C=100` vừa DCA vừa chốt đủ ba tầng. Track đóng ghi `dca_count=1`, `avg_entry=100`, `TP1=101`, dù giá vốn dùng để khớp và kích hoạt SL là `96.33469337`. Giữ lại giá vốn và thang TP sau lần DCA cuối trước khi simulator đưa qty về 0. Dùng các giá trị đó khi lưu kết quả cuối nến, kể cả khi DCA và thanh lý cùng nến.
8. [engine.py:3656] [engine.py:3692] [R3] **Lý do từ chối DCA thiếu tiền bị mất.** Simulator đưa `DCA_REJECTED_INSUFFICIENT_FUNDS` vào danh sách log của đối tượng chỉ sống một nến. Tracker khóa hysteresis đúng nhưng không chuyển sự kiện sang logger hoặc lịch sử track. Khi thử với ví còn dưới chi phí DCA, `result_note` vẫn là lời ghi nhận khớp entry. Chuyển sự kiện từ chối ra log tracker kèm track và timestamp của nến.
9. [engine.py:1453] [R2] **Khuyến nghị chờ vẫn là `fresh` khi giá vượt ngưỡng thanh lý và thiếu ATR.** BUY chờ tại 100, proxy 80.5, giá thị trường 80 và `atr=0` trả `fresh`. Snapshot dùng 0 khi thiếu ATR. Đánh giá ngưỡng thanh lý trước điều kiện cần ATR. Chỉ bỏ qua phép tính độ trôi giá khi ATR không dùng được.
10. [engine.py:3599] [engine.py:3473] [REGRESSION] **Hàm so sánh chiến lược trả kết quả của cùng một thang TP cho các cấu hình khác nhau.** `compare_tp_sl_geometries()` vẫn nhận và công bố `sl_atr/tp1_atr/tp2_atr`, nhưng tracker mới xóa SL và thay TP ngay khi khớp. Với entry 100, ATR 1 và high 103, hai thang TP `1/2 ATR` và `10/20 ATR` cùng báo win rate 100%, expectancy `0.07 R`. Sửa công cụ so sánh để tham số từng phương án thực sự chi phối mô phỏng, hoặc từ chối rõ phương án cũ đã ngừng hỗ trợ. Giữ luồng giao dịch chính theo X5-DCA.
11. [handoff/REPORT.md:6] [handoff/REPORT.md:11] [handoff/REPORT.md:19] [DoD] **Danh sách cấu hình, trường lưu và khóa trả về trong báo cáo không khớp commit.** Ví dụ report ghi `X5DCA_DCA_MARGIN_PCT=0.15`, `dca_done`, `margin_locked` và `net_pnl_usd`. Code dùng `X5DCA_DCA_NOTIONAL_PCT=0.25`, `dca_count`, `locked_margin` và `net_pnl_usdt`. `get_summary()` cũng chỉ xuất một tập con. Sửa báo cáo theo tên, đơn vị và phạm vi trả về thực tế của từng hàm.
12. [handoff/TASK.md:90] [test_x5dca_simulation.py:17] [R6] [DoD] **Chỉ tiêu ghi rõ `13 passed`, còn suite mô phỏng thu thập và chạy 8 test.** File này giống hệt baseline, cả 8 test gốc đều đạt và Executor đã ghi đúng chênh lệch. Để đóng tiêu chí định lượng, bổ sung 5 ca có ý nghĩa cho simulator hoặc để người giao việc xác nhận sửa chỉ tiêu thành 8. Không có bằng chứng Executor xóa hay bỏ qua test.

## Minor

- [test_engine.py:10002] [R6] Nến kiểm tra hysteresis có `close=80.5` thấp hơn `low=83`. Dùng OHLC hợp lệ, chẳng hạn `low=80.5, close=80.5`, rồi kiểm tra lại DCA count và cờ reset để fixture đại diện cho dữ liệu thị trường.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đọc `AGENTS.md`, `handoff/TASK.md`, `handoff/REPORT.md` và `handoff/templates/AUDIT_TEMPLATE.md`. `git rev-parse HEAD` trả đúng `f6369e58bc433fe4babc4c94c54152f74f6a5c1e`.
- `git diff 05f6ef1e3918e43ebec0c4dad5442578cfc351e5..f6369e58bc433fe4babc4c94c54152f74f6a5c1e -- x5dca_simulation.py engine.py test_engine.py` chạy thành công. Ba file được audit có 1.649 dòng thêm và 1.056 dòng xóa.
- `python -m pytest -q` → `209 passed in 66.81s`, exit 0, không có test failed hoặc skipped. Suite bao gồm migration thành công, cold restart, backfill một stream và các test UTC/MTF/Discord/Security.
- `python -m pytest test_x5dca_simulation.py -q` → `8 passed in 0.10s`, exit 0. Đã tắt ghi bytecode và cache pytest khi chạy. `git diff --quiet 05f6ef1..f6369e5 -- test_x5dca_simulation.py` trả 0.
- `git diff --check 05f6ef1..f6369e5` trả 0, cả khi giới hạn vào ba file. `git diff --check` trên working tree trả 1 do khoảng trắng cuối dòng tại `PROJECT_ARCHITECTURE.md` dòng 3 và 5. Thay đổi cục bộ này có sẵn trước audit và nằm ngoài diff Executor.
- Chạy các ca độc lập bằng `python -B -` với SQLite trong RAM. Khi ép lỗi ghi ví **trong lúc khớp entry**, cả RAM và SQLite cùng giữ `pending_entry`, checkpoint `3600` và ví `100`. Khi ép lỗi **trong migration hoặc startup**, kết quả là hai Blocker nêu trên. Các ca định giá, replay, trả về TP, chốt lời sau DCA và thiếu tiền dùng đường gọi của tracker trên dữ liệu tổng hợp.
