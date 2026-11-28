# TASK

## Mục tiêu & Phạm vi (1 Gói Độc lập — Khuyến nghị diff <= 800 LOC)
- Mô tả ngắn gọn 1 lát cắt tính năng hoàn chỉnh (Vertical Slice) và bài toán nghiệp vụ cần giải quyết.
- Không gộp nhiều gói tính năng lớn không liên quan vào cùng một `TASK.md`.

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Single Source of Truth**: Các luồng thực thi dùng chung nghiệp vụ/trạng thái (ví dụ: `init`, `reload`, `poll`) bắt buộc gọi chung 1 helper hoặc state machine thống nhất; cấm copy-paste logic xử lý riêng rẽ.
2. **Bảo toàn hợp đồng dữ liệu**: Giữ nguyên schema/UTC convention và backward compatibility cho dữ liệu cũ trừ khi yêu cầu nêu rõ migration.
3. *(Bổ sung thêm 1–3 bất biến đặc thù của task nếu có.)*

---

## Yêu cầu chi tiết (Đánh mã R1, R2, ... để Auditor trích dẫn)
- **`[R1]` Tên yêu cầu 1**: Mô tả chính xác input, output, trạng thái chuyển đổi và điều kiện lỗi.
- **`[R2]` Tên yêu cầu 2**: ...
- **`[R3]` Tên yêu cầu 3**: ...

---

## Ngoài phạm vi (Non-Goals)
- Không tự ý mở rộng sang module/UI/kênh thông báo không được liệt kê ở mục Yêu cầu chi tiết.
- Không xử lý hồi tố hoặc viết logic suy đoán cho các tổ hợp sự cố đa tầng nằm ngoài `Acceptance Matrix`.
- *(Liệt kê rõ các giới hạn/giả định biên được phép bỏ qua trong task này.)*

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] Tất cả yêu cầu `[R1]..[Rn]` được cài đặt sạch, không để lại `TODO` hay placeholder.
- [ ] Unit/Integration tests mới bao phủ đầy đủ từng `[R*]` và chạy pass 100%.
- [ ] Toàn bộ bộ kiểm thử hiện có pass 100%, không làm hỏng test hồi quy cũ.
- [ ] Định dạng & diff sạch (`git diff --check` thoát mã `0`), báo cáo trung thực trong `handoff/REPORT.md`.

---

## Ràng buộc an toàn
- **TUYỆT ĐỐI KHÔNG** sửa khung kiểm soát: `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`.
- **TUYỆT ĐỐI KHÔNG** đọc, in, log hoặc commit `.env` hay bất kỳ secret thật nào.
- Không chạy lệnh phá hủy (`rm -rf`, `git push --force`, `git push`).
- Không tự ý ghi `VERDICT: APPROVED`.

---

## Lệnh kiểm tra bắt buộc trước khi nộp `handoff/REPORT.md`
```bash
python -m pytest -q
git diff --check
git status --porcelain
```

---

## Chính sách Hội tụ (Convergence & Severity Policy)
- Áp dụng **Severity Rubric** và **Two-Phase Audit (`DISCOVERY` → `CONVERGENCE`)** được quy định trong `AGENTS.md`.
- Các edge-case suy biến nằm ngoài `[R1]..[Rn]` và `Acceptance Matrix` được ghi nhận vào mục **Deferred Backlog** của `AUDIT.md` để xử lý ở task sau, **KHÔNG gắn nhãn `Major` để chặn `APPROVED`**.
