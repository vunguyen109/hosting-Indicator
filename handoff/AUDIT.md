VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md` và REPORT vòng 29 với diff `09f0ab8..f1ef33a`. Hai test mới của vòng 29 đạt trong SQLite RAM. Còn hai lỗi Major làm kết quả tracker sau restart khác với kết quả khi dữ liệu đến đầy đủ hoặc khi tiến trình giữ được checkpoint.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:8372–8397, 8418, 8525–8555, 8582–8616] **D1/D2/D4 và WP-3 — Khi toàn bộ khung `4h` trả rỗng lúc khởi động, replay bỏ qua quyết định MTF và vẫn tiến checkpoint `1h`.** `_trim_unpaired_shared_tail()` chỉ cắt từ mốc đóng chung cuối cùng khi khung kia rỗng. Các mốc đóng chung còn thiếu trước đó vẫn lọt vào `synced_staged`. `_replay_synced_and_backfill_asset()` bỏ qua advice do `has_empty_peer`, nhưng vẫn đánh giá OHLC của track và lưu checkpoint qua các mốc này. Với XAU có nến `1h` đến 09:00 UTC và điều kiện hủy lệnh tại 04:00 giả lập như test vòng 29, khi `4h` có sẵn, BUY limit tại 100 chuyển `invalidated` lúc 04:00. Khi `4h` trả rỗng, cùng lệnh khớp 99 và chuyển `closed_sl` lúc 05:00. Với `ConfluenceDecisionEngine.decide()` thật và lịch sử `1h` đến 08:00, dữ liệu `4h` có sẵn tạo track BUY lúc 04:00 và đóng `closed_tp3` lúc 05:00. Lần khởi động với `4h=[]` lưu checkpoint 07:00 và vẫn thiếu track 04:00 sau khi poll nhận lại đầy đủ `4h`. → Dùng cùng quy tắc đồng bộ theo từng mốc của poll cho startup và reload. Giữ checkpoint quyết định trước mốc đóng chung chưa đủ dữ liệu, đồng thời đánh giá OHLC riêng cho những trạng thái có thể xử lý độc lập. Dừng lệnh limit chưa chạm entry khi gặp mốc còn chờ advice, rồi replay từ mốc chưa xử lý sớm nhất khi khung kia phục hồi. Bổ sung test với `4h=[]` và ít nhất hai mốc đóng chung trong lịch sử `1h`.
- [engine.py:2885–2906, 8463–8473, 8633–8639, 8768–8834] **D1/D2 — Khởi động nguội bỏ sót đầu khoảng gián đoạn dài khi stream chỉ còn track đã đóng.** `_init_buffers()` tải nến dựa trên `_oldest_checkpoint()`, hàm này chỉ xem RAM, buffer và track đang hoạt động. Khi chỉ còn track đã đóng, `_fetch_from_checkpoint()` lấy 300 nến gần nhất. `get_stream_last_ts()` đọc được mốc SQLite ở bước replay, sau khi lịch sử cần thiết đã bị cắt. Tái hiện với BTC `1h` có mốc đã lưu tại T, gián đoạn 310 nến và một advice BUY giả lập tại T+5. Poll giữ checkpoint trong RAM phân trang và lưu track T+5. Khởi động nguội chỉ gọi nguồn một lần với `limit=300`, bỏ track T+5 và vẫn tiến checkpoint đến T+310. → Khôi phục checkpoint quyết định của từng stream trước khi fetch, dùng nó để phân trang từ mốc chưa xử lý và lấy đủ lịch sử khởi tạo chỉ báo. Kiểm tra tính liên tục trước khi cập nhật checkpoint. Bổ sung test restart với track đã đóng và nguồn giới hạn 300 nến mỗi trang.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD`, `git diff HEAD^..HEAD -- engine.py test_engine.py`, `git diff --check 09f0ab8..HEAD` và `git status --porcelain`. Kiểm tra whitespace đạt. Ba sửa đổi cục bộ có sẵn tại `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài dải commit.
- Chạy pytest qua `python -B` với SQLite trong RAM, tắt cache và logger ghi tệp, chặn đọc `.env` của dự án. Lượt rộng đạt **180 passed, 17 skipped, 1 deselected in 21.95s**. Các ca bỏ qua cần ghi tệp. Ca loại khỏi lượt chạy là `test_major7_8_9_and_minor1_ssrf_concurrency_conflict_mtf_neutral_and_modal`, có nhánh POST hợp lệ cần lưu cấu hình. Lượt lọc `TestRound24AuditFixes` đến `TestRound29AuditFixes` đạt **14 passed, 184 deselected in 0.59s**. Môi trường dùng Python 3.12.9 và `aiohttp 3.13.3`, trong khi `requirements.txt` ghim `aiohttp 3.9.5`. Kết quả 198 test đạt trong REPORT vẫn chưa được xác minh với SQLite trên đĩa.
- Chạy ba ca tái hiện độc lập bằng nguồn OHLC giả lập, SQLite RAM và truy vấn trực tiếp `signal_tracks`. Một ca dùng `ConfluenceDecisionEngine.decide()` thật. Biên dịch cú pháp trong bộ nhớ đạt cho cả 8 tệp Python do Git theo dõi.
