VERDICT: CHANGES_REQUESTED
MODE: CONVERGENCE
# AUDIT (Auditor)

## Tóm tắt

Round 3, HEAD `ec4b6fc294c50d9b926fcbf57a5226ca07699981`. Đã đóng 2/2 Blocker, 4/6 Major và 1/1 Minor của Round 2. Còn hai Major thuộc [R3], [R4], [R6]. Cả 220 test toàn bộ và 13 test mô phỏng đều đạt. Hai ca đối chứng dưới đây cho thấy trạng thái lệnh và tiền mặt vẫn sai khác.

| Mục Round 2 | Kết quả đối chiếu |
|---|---|
| Blocker 1 · DB của bộ test | Đã đóng. [test_engine.py:16] chuyển cả DB và state sang thư mục tạm trước khi tạo orchestrator. [engine.py:8816] cho phép truyền tracker hoặc đường dẫn DB riêng. |
| Blocker 2 · SQLite chỉ đọc | Đã đóng. [engine.py:2698] chạy migration trong transaction khởi tạo. [engine.py:8823] kiểm tra trạng thái trước khi chạy migration tiếp. Test tại [test_engine.py:10486] đi qua constructor thật, khôi phục quyền ghi rồi xử lý nến tiếp với số dư 84.9625. |
| Major 1 · Thứ tự live/replay | Đã sửa hai fixture cũ. Cùng mốc 1h/4h của BTC cho số dư 85.97853625 ở cả hai đường. Nến đuôi XAU tại T được xử lý trước khi BTC đóng tại T+1h, cho số dư 40.86603625. Vẫn khác thứ tự khi hai tài sản cùng đóng nến, xem Major 1. |
| Major 2 · Giá mark | Đã đóng. Hai handler truyền cả giá và timestamp tại [engine.py:8441] và [engine.py:8531]. Tracker so độ mới tại [engine.py:3969]. Các test bao phủ cả buffer mới hơn và tracker mới hơn. |
| Major 3 · Snapshot SQLite | Đã đóng. [engine.py:3995] mở read transaction trước SELECT đầu tiên và giữ đến khi đọc xong cả tập lệnh đã lọc, tiền mặt và vị thế mở toàn ví. |
| Major 4 · Phục hồi track | Đã sửa ca mất hẳn track đang mở và đã chặn JSON sai cú pháp. Payload rỗng vẫn làm mất cờ TP của vị thế đã chốt một phần, xem Major 2. |
| Major 5 · Giá kích hoạt TP | Đã đóng. [x5dca_simulation.py:151] cung cấp phép tính giá dùng chung cho advice, tracker và các nhánh khớp. Test BUY tại 100.1234 chạm đúng TP1 công bố 101.1246 đã đạt. |
| Major 6 · Hết dữ liệu khi chờ | Đã đóng. [engine.py:4921] phân biệt hết fixture với đủ số nến chờ. Bộ đếm hết hạn lần lượt bằng 0, 0, 1 với 0, 1, 5 nến chưa khớp. |
| Minor 1 · Vị trí lưu cờ TP | Đã đóng. [handoff/REPORT.md:28] ghi đúng nơi lưu là `payload_json`, khớp với [engine.py:2313]. |

## Blocker (bắt buộc sửa)

Không còn Blocker.

## Major

1. [engine.py:9472] [engine.py:10605] [engine.py:10841] [R3] [R6] [Invariant 3] **Live và replay vẫn phân bổ slot khác nhau khi hai tài sản cùng đóng nến.** Replay xử lý các vị thế mở trên toàn danh mục trước các lệnh chờ. Live chỉ thực hiện thứ tự đó bên trong từng asset, trong khi mỗi asset có scheduler riêng. Đối chứng trên hai DB tạm giống nhau, ví đang dùng đủ 5 slot, BTC chờ BUY và ETH đang BUY. Ở cùng timestamp 10800, nến BTC đủ điều kiện khớp, nến ETH chạm TP3. Khi BTC nhận nến trước ETH, hai lần gọi live cho BTC `expired`, ETH `closed_tp3`, tiền mặt **40.86603625**. Replay cùng nến cho BTC `open`, ETH `closed_tp3`, tiền mặt **25.82853625**. Gom các sự kiện cùng mốc đóng có ảnh hưởng đến ví vào cùng bộ xử lý thứ tự cho live và replay. Thêm test hoán đổi thứ tự nhận hai nến và so sánh cả trạng thái lẫn số dư.

2. [engine.py:2846] [engine.py:2910] [engine.py:3501] [R3] [R4] **Restart với payload rỗng cho phép chốt TP1 lần thứ hai.** Dùng đúng dạng hỏng `payload_json = '{}'` của Major 4 Round 2 trên BTC BUY đã chốt TP1. SQL còn trạng thái `partial_tp1` và qty 0.45. Restart trả `_init_ok=True` nhưng nạp cờ thành `[False, False, False]`. Nến tiếp theo có O/H/L/C bằng 101/101.1/100.6/101, chỉ chạm lại TP1. Với payload nguyên vẹn, qty vẫn là **0.45**, tiền mặt **91.25644**. Với payload rỗng, qty giảm còn **0.15**, tiền mặt tăng lên **97.55038**. Khi thiếu cờ, khôi phục các tầng đã khớp từ trạng thái SQL nếu đủ bằng chứng, hoặc giữ `_init_ok=False` khi không thể khôi phục nhất quán. Test cần kiểm tra cả qty và số dư sau nến chạm lại TP1.

## Minor

Không còn Minor.

## Deferred Backlog (Không chặn APPROVED)

Không có mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đọc `AGENTS.md`, `handoff/TASK.md`, `handoff/REPORT.md`, `handoff/history/AUDIT_x5dca_r2.md` và mẫu audit. HEAD khớp commit được giao. Cả bốn file nguồn và test khớp HEAD.
- `git diff b7d890b636910cdd170c1cf149b5db75e455e124..ec4b6fc294c50d9b926fcbf57a5226ca07699981 -- x5dca_simulation.py test_x5dca_simulation.py engine.py test_engine.py` và cùng lệnh từ base `05f6ef1e3918e43ebec0c4dad5442578cfc351e5` đến HEAD đều trả 0. Đối chiếu diff tổng và các test [test_engine.py:9923] đến [test_engine.py:10486] với R1–R6, gồm migration một lần, rollback, vòng đời và kế toán. Hai sai khác trên còn chặn Definition of Done.
- Chạy pytest trên bản sao bốn file trong thư mục tạm để logger, DB và fixture dashboard không ghi vào workspace. Đã tắt bytecode và cache pytest. `python -m pytest -q` cho **220 passed in 89.90s**. `python -m pytest test_x5dca_simulation.py -q` cho **13 passed in 0.06s**. Cả hai trả 0, không fail, không skip.
- `git diff --check` trên cả hai khoảng commit với bốn file được giao đều trả 0. Trên working tree, lệnh báo khoảng trắng cuối dòng tại [PROJECT_ARCHITECTURE.md:3] và [PROJECT_ARCHITECTURE.md:5]. Thay đổi cục bộ này đã có trước audit và nằm ngoài diff được giao.
- Các ca đối chứng dùng Python, OHLC cố định, SQLite tạm và các đường vào thật `_process_asset_close()`, `_replay_synced_and_backfill_portfolio()` và `SignalOutcomeTracker` qua restart.
