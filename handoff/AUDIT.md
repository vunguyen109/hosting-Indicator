VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md` và `handoff/REPORT.md` vòng 4 với `git diff 09f0ab8..HEAD` tại `e241899`. Còn **2 Blocker và 3 Major**. Scheduler có thể ngừng cập nhật XAU sau cuối tuần. Tracker có thể bỏ nến chạm SL sau restart hoặc mất tín hiệu sau lỗi SQLite. Các lỗi về thứ tự intrabar làm sai kết quả thống kê và cần được sửa trước khi chốt so sánh Q1.

## Blocker (bắt buộc sửa)

- [engine.py:4091–4115,7540–7553,7700–7733] **WP-2/WP-3 — Một mốc đóng đồng thời không tồn tại giữ scheduler XAU vô thời hạn.** Lịch XAU vẫn tạo batch `1h` và `4h` vào 12:00 UTC thứ Bảy, trong khi fetcher loại nến phẳng cuối tuần và nguồn có thể không trả nến nào tại mốc đó. Khi mốc này vào `_pending_simultaneous_batches`, scheduler luôn lấy lại mốc cũ trước khi tính lịch mới. Tái hiện qua `_asset_scheduler_loop()` với đồng hồ giả. Đến thứ Hai, cả hai khung đều có nến mới nhưng scheduler vẫn chỉ retry mốc thứ Bảy. → Lập lịch theo phiên của tài sản và phân biệt nến đến muộn với mốc không có phiên giao dịch. Giới hạn thời gian và tần suất retry để batch thiếu lâu không chặn các phiên sau hoặc tiêu hết quota. Thêm test chạy xuyên từ cuối tuần sang phiên mở lại.
- [engine.py:2770–2805,7360–7387,7406–7407,7432–7440,7565–7599] **D1/D2 — Khởi động vẫn tiến checkpoint qua khoảng trống và bỏ vĩnh viễn nến chạm SL về trễ.** Với track BTC 1h đã mở và checkpoint tại `T+1h`, `_init_buffers()` nhận `T+1h` và `T+3h`. Backfill ghi `T+3h` vào SQLite và luồng cũng tiến đến mốc đó. Khi poll kế tiếp trả `T+2h` chạm SL, buffer bỏ nến vì timestamp lùi và tracker vẫn `open`. `reload_asset_buffers()` cũng tiến checkpoint trước khi kiểm tra kết quả backfill. → Dùng cùng kiểm tra tính liên tục cho startup, reload và poll trước khi nạp buffer hoặc ghi checkpoint. Fetch lại đoạn thiếu từ checkpoint của track và chỉ tiến khi đã xử lý trong thứ tự. Thêm regression cho nến SL đến sau startup và cho lỗi ghi khi hot-reload.

## Major

- [engine.py:7540–7553,7573–7623,7643] **WP-3 — Batch được đánh dấu sẵn sàng trước khi xác nhận cả hai buffer đã nạp nến đích.** Tái hiện với BTC tại `T`. Fetch trả đúng nến `T` cho cả hai khung, nhưng 1h còn thiếu `T−1h` nên bộ kiểm tra tính liên tục giữ nến `T` ngoài buffer. Batch chờ đã bị xóa và code vẫn gọi `decide()` cho 4h tại `T` với snapshot 1h tại `T−2h`. → Kiểm tra lại độ sẵn sàng sau khi lọc và nạp các đoạn liên tục. Giữ batch chưa đủ nến đích để retry và chỉ gọi `decide()` sau khi cả hai snapshot tại `T` đã sẵn sàng. Kiểm thử trường hợp hai response đều có `T` nhưng một khung thiếu nến ngay trước đó.
- [engine.py:2674–2675,2735–2751,7601–7623,7663–7672,7714–7733; test_engine.py:3541–3552] **D1/D2/D5 — Rollback checkpoint không khôi phục advice bị lỗi chèn khi đã có nến mới hơn.** Cho lần chèn advice BUY ở `T+1h` thất bại. Sau khi SQLite phục hồi, poll trả cả `T+1h` và `T+2h`. Engine chọn `T+2h` để quyết định và không thử ghi lại BUY. Nếu advice mới là WAIT, `maybe_create_track()` thoát trước khi cập nhật `_stream_create_status`, khiến trạng thái `error` cũ tiếp tục rollback checkpoint. Test hiện tại gọi thẳng `maybe_create_track()` hai lần với cùng một nến nên bỏ sót đường scheduler. → Giữ advice chưa ghi hoặc công việc theo đúng nến để thử lại trước khi đánh giá các nến sau. Trả kết quả cho từng lần tạo track, kể cả khi advice không đủ điều kiện. Thêm test poll kế tiếp chứa cả nến bị lỗi lẫn nến mới hơn.
- [engine.py:2889–2947,3004–3073; test_engine.py:621–637] **D3/D4/T3 — Thứ tự intrabar bỏ SL sau khi limit khớp và gán nhầm `ambiguous` khi TP đã chạm ở open.** BUY limit `100`, SL `95`, nến `open=102, high=104, low=94` vẫn giữ track `open` dù biên giá đi qua cả entry lẫn SL và không chạm TP. Với BUY đã mở tại `100`, SL `95` và một TP tại `110`, nến `open=110, high=112, low=94` được ghi `ambiguous` với hai cận `−1R` và `+2R` dù TP đã chạm ngay khi mở. → Xử lý TP và SL đã biết ở giá mở cửa trước khi dùng high/low. Với limit khớp trong nến, ghi nhận SL trên cùng phía với vùng entry và chỉ áp dụng hai cận nếu thứ tự giữa fill, TP và SL còn bất định. Thêm ca BUY/SELL đối xứng và sửa regression đang cố định hành vi bỏ qua SL trên nến fill.

## Minor

- Không ghi nhận.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã đọc `AGENTS.md`, `handoff/TASK.md`, `handoff/REPORT.md` và mẫu audit. Đã kiểm tra `git diff 09f0ab8..HEAD`, `git diff --stat 09f0ab8..HEAD`, `git diff --check 09f0ab8..HEAD` và `git status --porcelain --untracked-files=no`. Diff check trả mã 0. Các sửa đổi cục bộ ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` có sẵn trước audit.
- `python -B` biên dịch bốn tệp Python của engine, mô phỏng và kiểm thử trong bộ nhớ. Tập con pytest chỉ đọc cho **68 passed, 48 deselected** với SQLite trong bộ nhớ, tắt cache và bỏ khởi tạo `.env` và file log. Kết quả **116 passed** trong REPORT chưa được xác minh độc lập vì bộ đầy đủ tạo tệp fixture, SQLite hoặc log trên đĩa.
- Đã tái hiện các lỗi bằng nến giả, đồng hồ giả và SQLite trong bộ nhớ. Mock HTTP loopback xác minh Discord trả `204`, retry sau `429`, timeout và ca `400` không lộ token giả. GET `/api/config` trả trạng thái Discord dạng boolean. Không đọc `.env` hoặc gọi API production.
- Chạy lại fixture Q1 của REPORT trên SQLite trong bộ nhớ. Cả ba cấu hình đều có `closed_count=2`, `ambiguous_count=1` và các giá trị expectancy khớp bảng REPORT. Cần chạy lại phép so sánh và cập nhật REPORT sau khi sửa Gói 1–3.
