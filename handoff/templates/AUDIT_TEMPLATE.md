VERDICT: APPROVED hoặc CHANGES_REQUESTED
MODE: DISCOVERY | CONVERGENCE
# AUDIT (Auditor)

## Tóm tắt
- Đánh giá tổng quan theo chế độ `MODE`, mức độ đáp ứng yêu cầu `[R*]` và Definition of Done.

## Blocker (bắt buộc sửa)
- [file:dòng] [BLOCKER] vấn đề (crash / cú pháp / fail test / mất dữ liệu / bảo mật / lộ secret) → cách sửa

## Major
- [file:dòng] [Mã TASK (vd: R1/DoD) hoặc REGRESSION] vấn đề → cách sửa

## Minor
- [file:dòng] vấn đề nhỏ không chặn APPROVED → gợi ý

## Deferred Backlog (Không chặn APPROVED)
- [file:dòng] edge-case suy biến bậc cao ngoài `TASK.md` ghi nhận cho phase sau (nếu có).

## Đã xác minh (lệnh đã chạy, kết quả)
- Lệnh test/lint/diff thực tế đã chạy và kết quả cụ thể.
