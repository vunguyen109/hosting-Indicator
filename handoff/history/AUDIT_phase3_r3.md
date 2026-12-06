VERDICT: CHANGES_REQUESTED
MODE: CONVERGENCE
# AUDIT (Auditor)

## Tóm tắt

Phase 3, Round 3, `eeaccaa..0f4ee2b`. Đã xác minh 9 Major vòng 2. M2–M9 đạt trong các tình huống đã báo. M1 mới sửa một trong hai đường rollover. Phần sửa M4 còn gây một ngoại lệ khi cấu hình thiếu tier.

| Major vòng 2 | Đối chiếu với Definition of Done |
|---|---|
| M1 · R5/R6 | Đường rollover sau Step A đã khóa DCA và đặt BE. Đường sau khi gửi DCA trong FIFO còn thiếu bước này, xem Major bên dưới. |
| M2 · R4/R6 | Khi Step A ghi nhận fill tăng, manager lấy lại pos/avgPx trước khi tăng thế hệ. Test xác nhận tổng TP G1 bằng vị thế sau fill. |
| M3 · R5 | Khi DCA khớp muộn làm stop thiếu lượng, manager hủy và xác minh stop cũ rồi đặt stop mới đủ vị thế. |
| M4 · R4 | TP2 mất khi vị thế giảm từ 0.03 xuống 0.02 được đặt bù đúng 0.01. Xem Blocker về bước tính giá mới. |
| M5 · R2/R6 | Cả ghi và merge đều giữ nến chưa xử lý. Test 25 nến xác nhận nến đầu vẫn kích hoạt DCA. |
| M6 · R5/R7 | Timeout đọc vị thế sau gate TP1 trả reconciled=False. Vòng sau đặt được BE_SL. |
| M7 · R6 | DCA bị hủy với zero fill được cấp ID mới trên nến đủ điều kiện. Test xác nhận retry khớp và dca_count=1. |
| M8 · R1/R7 | Client từ chối cursor cuối trang lặp dù trang có ID mới, trả INVALID_PAGINATION_CURSOR. |
| M9 · R1 | Batch cancel kiểm số dòng, sCode thành công và ghép từng ID với một yêu cầu chưa ghép. Phản hồi thiếu dòng hoặc thiếu sCode bị từ chối. |

## Blocker (bắt buộc sửa)

- [execution/position_manager.py:709] [BLOCKER] [REGRESSION] Với cấu hình hai giá trị X5DCA_TP_TIERS, hàm quản lý TP truy cập tier thứ ba trước bước kiểm tra độ dài trong sizing. Cùng lời gọi cho vị thế mở trả (False, False) ở eeaccaa nhưng ném IndexError ở HEAD. **Cách sửa** — gọi build_tp_ladder_for_position và xử lý ladder rỗng trước khi lập bảng giá ba tier. Kiểm tra lại đường reconcile với cấu hình này.

## Major

- [execution/position_manager.py:1547] [R5] [R6] **M1 còn mở.** Khi DCA_1 vừa gửi từ FIFO khớp ngay, caller dựng G1 và chỉ nhận tp_ver. TP1_G0 khớp trong lúc hủy được ghi vào DB nhưng không đi qua bước khóa DCA và bảo vệ BE trong cùng vòng. Phép thử BTC qua reconcile_and_process_cancellations ghi nhận tp_generation=1, TP1_G0.filled_sz=0.10, dca_locked=False, cả BE_SL và BE_SL_EMERGENCY đều chưa tồn tại, reconciled=True. Gate lịch sử đã chặn DCA tiếp theo nhưng vị thế vẫn thiếu bảo vệ. **Cách sửa** — dùng chung bước xử lý TP1 sau hủy ở cả hai nơi gọi rollover. Ghi khóa và giá BE theo G0, đọc lại vị thế và xác minh bảo vệ trước khi tiếp tục FIFO hoặc trả reconciled=True.

## Minor

Không có.

## Deferred Backlog (Không chặn APPROVED)

Không có.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đối chiếu diff eeaccaa..HEAD với audit vòng 2, REPORT và ma trận R1–R7. R3 không đổi trong diff vòng này.
- Chạy từ bản xuất các tệp Python của HEAD vào thư mục tạm, với môi trường con giới hạn, tắt bytecode, cache và plugin pytest tự nạp. `python -B -m pytest -q -p no:cacheprovider test_execution_phase1.py test_execution_phase2.py test_execution_phase3.py test_x5dca_simulation.py` đạt **62 passed in 50.58s**, exit 0.
- Chạy phép thử M1 cùng simulator và SQLite tạm qua một nến kích hoạt DCA. Đối chiếu riêng lời gọi quản lý TP với hai tier trên cả hai revision. Kết quả thực tế ghi tại hai phát hiện trên.
- `git diff --check` và `git diff --check eeaccaa..HEAD` đều exit 0. Con số 307 test toàn bộ là kết quả của Executor trong REPORT. Vòng audit này chạy độc lập bốn tệp test được chỉ định.
