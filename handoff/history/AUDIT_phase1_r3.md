VERDICT: CHANGES_REQUESTED
MODE: CONVERGENCE
# AUDIT (Auditor)

## Tóm tắt

Đã xác minh 6 Major của vòng 2 trên HEAD `52efec5`. Năm mục thuộc [R6] đã được sửa. Major số 2 thuộc [R3] còn tái hiện trên đường xử lý Yahoo trả muộn. Toàn bộ 284 test trong repository đều pass.

## Blocker (bắt buộc sửa)

Không ghi nhận.

## Major

1. [engine.py:12269] [R3] **BTC `1h` vẫn lấy slot cuối trước WTI `4h` khi callback Yahoo trả hai nến liên tiếp.** Callback gỡ chờ cho WTI trước khi đưa các nến đã fetch vào orchestrator. Khi xử lý nến WTI cũ hơn, [engine.py:12748] gửi batch của nến đó. Hàm tại [engine.py:11717] duyệt mọi mốc đang chờ, nên chốt luôn BTC tại mốc đích trước khi vòng lặp đi đến nến WTI cùng mốc.

   **Bằng chứng.** Dùng lại ca [test_execution_phase1.py:1140], giữ nguyên bốn slot đang dùng, đồng hồ và hai tín hiệu tranh slot. Chỉ lùi checkpoint và phần lịch sử tương ứng của WTI một nến để callback trả hai nến đóng liên tiếp. SQLite ghi WTI lúc `1699985600` là `REJECTED_STALE_SIGNAL`. Tại cùng mốc `1700000000`, BTC là `SHADOW_APPROVED` và WTI là `SHADOW_REJECTED / REJECTED_MAX_SLOTS`. Nến cũ không chiếm slot.

   **Cách sửa.** Giữ trạng thái chờ cho mốc đích đến khi callback đã gom xong ứng viên WTI của mốc đó hoặc xác định không có ứng viên. Lúc đó mới xả batch cùng mốc qua thứ tự ưu tiên hiện có. Bổ sung trường hợp callback trả hai nến vào test vòng 2 và kiểm tra cả hai quyết định sau khi callback hoàn tất.

## Minor

Không ghi nhận.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đối chiếu `git diff e361ec5..HEAD` với sáu phát hiện trong `handoff/history/AUDIT_phase1_r2.md`. Đối chiếu `git diff 6992d1e..HEAD`, TASK và REPORT với DoD [R1]–[R7]. Kết luận trong REPORT rằng cả sáu Major đã đóng chưa đúng với kết quả SQLite của [R3].
- [R6] Các test tại [test_execution_phase1.py:1038] và [test_execution_phase1.py:1234] xác nhận intent không có paper track vẫn đóng và nhường slot cho tín hiệu sau, còn intent hoãn được ghi kịp trước nến đóng TP3.
- [R6] Các test tại [test_execution_phase1.py:1286], [test_execution_phase1.py:1333] và [test_execution_phase1.py:1381] xác nhận ngưỡng vô hiệu lấy theo entry của intent sau paper fill, backfill đủ năm nến giải phóng slot và replay không nhân đôi quyết định, giới hạn cấu hình hai nến được dùng khi request bỏ trống.
- `python -B -m pytest -q -p no:cacheprovider` đạt **284 passed in 102.84s**, gồm 258 test cũ và 26 test Phase 1. Bộ test bao phủ OFF và fail-closed, SQLite/idempotency, giới hạn slot, sizing sáu mã, stale/basis/TTL, vòng đời SHADOW và kill-switch.
- Chạy riêng biến thể xác minh Major số 2 trong bộ nhớ bằng `python -B -`, SQLite tạm và fetcher offline. Assertion yêu cầu WTI được duyệt thất bại. Ca gốc với callback trả một nến vẫn pass.
- `git diff --check e361ec5..HEAD`, `git diff --check 6992d1e..HEAD` và `git diff --check` đều sạch.
