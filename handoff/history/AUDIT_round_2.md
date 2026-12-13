VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu toàn bộ 14 file trong `git diff 9aedd94..HEAD` tại `1bd6a9e` với `handoff/TASK.md` và `handoff/REPORT.md`. Cả 317 test đều đạt. Các ca XAU, XAG, WTI và BTC đã kiểm tra định dạng thập phân phẳng. Luồng TESTNET giả lập cũng gửi được lệnh limit khi giá đóng nến khớp sàn và điểm chờ cách khoảng 3%. Còn bốn mục Major ở trần pullback và thông tin trạng thái vận hành.

## Blocker (bắt buộc sửa)

Không phát hiện Blocker.

## Major

1. [execution/models.py:211] [R3] Trần pullback cấu hình bằng `0` bị đổi thành `0.15`. Đã kiểm tra riêng cả `cfg["execution_max_pullback_pct"]` và biến môi trường `EXECUTION_MAX_PULLBACK_PCT`. Với giá đóng nến và giá giữa sàn đều là `100`, điểm chờ `97` vẫn nhận `SHADOW_PENDING` ở cả hai cách cấu hình. Theo điều kiện `pullback_pct > max_pullback_pct` của R3, chênh lệch 3% phải bị từ chối khi trần là 0%. Giữ nguyên giá trị 0 được cấu hình và bổ sung test cho cả điểm chờ đúng giá giữa sàn và điểm chờ lệch giá.

2. [execution/store.py:751] [R2] Khi hai quyết định xảy ra trong cùng một giây, `last_error` ưu tiên ID **tạo intent** lớn hơn. Trong phép thử SQLite, BTC ở trạng thái `ORDER_UNKNOWN` từ trước. ETH bị từ chối preflight, sau đó BTC nhận lỗi OKX `51603` khi đối soát trong cùng giây. Snapshot vẫn báo lỗi ETH dù quyết định mới nhất là `ORDER_NOT_FOUND_ON_EXCHANGE` của BTC. Khi `updated_at_ts` bằng nhau, dùng ID của bản ghi quyết định đưa intent vào trạng thái lỗi hiện tại để xác định thứ tự. Giữ bộ lọc ba trạng thái mà R2 quy định và thêm test cho trình tự này.

3. [execution/manager.py:597] [R2] Khi đối soát một lệnh `ORDER_UNKNOWN` và OKX trả `51603`, manager lưu `REJECTED_EXCHANGE / ORDER_NOT_FOUND_ON_EXCHANGE` rồi trả về. Trong phép thử, SQLite ghi nhận lý do cuối cùng nhưng logger của manager ghi **0 dòng** cho quyết định này. Người theo dõi console hoặc `app.log` chỉ thấy cảnh báo lúc gửi lệnh. Ghi ERROR khi chuyển sang trạng thái từ chối, kèm `signal_key`, `cl_ord_id`, mã sàn và thông điệp qua `_safe_error_msg()`. Bổ sung kiểm tra log cho nhánh đối soát này.

4. [engine.py:9196] [R2] Dashboard hiển thị `LIVE (Active)` và `INVALID (Active)` vì dùng cờ `enabled` để gán nhãn cho mọi chế độ ngoài TESTNET. Manager chỉ dùng cờ đó để phân biệt OFF và từ chối toàn bộ intent ở LIVE/INVALID tại [execution/manager.py:839]. Đã chạy chính hàm render và xác nhận cả hai nhãn. Hiển thị rõ “Chặn đặt lệnh” cho LIVE/INVALID, giữ nguyên cơ chế fail-closed và thêm kiểm tra nội dung nhãn.

## Minor

- [test_execution_hotfix.py:544] [R4] Ca flush WTI dùng cùng giá `83.30` cho `entry_price` và `candle.close`. Các assertion về số lệnh và khối lượng vẫn đạt nếu luồng này làm mất `reference_price`. Đặt hai giá khác nhau và kiểm tra `basis_ref_price` trong quyết định đã lưu, hoặc kiểm tra giá tham chiếu trong batch ngay sau khi flush.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận thêm.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 9aedd94..HEAD` bao phủ 14 file. `git diff --check 9aedd94..HEAD` và `git diff --check` đều trả mã 0.
- `python -m pytest -q -p no:cacheprovider --tb=short` đạt **317 passed in 214.18s**, 0 failed, 0 skipped. Đã chạy trên bản sao tạm của mã Python được Git theo dõi, tắt bytecode và cache, sử dụng dữ liệu thử riêng.
- Đã chạy kiểm tra Python độc lập với ticker giả lập và SQLite tạm. Cùng một tín hiệu lệch 3% được duyệt khi cấu hình trần 0%, còn trần 1% trả đúng `REJECTED_PULLBACK_OUT_OF_RANGE`. Đã đối chiếu trực tiếp trạng thái intent, `last_error` và log cho trường hợp OKX `51603` ở mục 2–3.
- Đã chạy `renderExecutionSummary()` bằng Node với đối tượng DOM giả lập để kiểm tra nhãn LIVE, INVALID, OFF và TESTNET. Các phép thử sử dụng dữ liệu giả lập, không gửi lệnh tới OKX.
