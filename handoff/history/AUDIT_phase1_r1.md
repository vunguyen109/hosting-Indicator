VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu toàn bộ 10 file trong `6992d1e..308f16d` với `handoff/TASK.md` và `handoff/REPORT.md`. Cả 267 test đều pass và diff sạch. Có **1 Blocker và 10 Major**. Trên luồng nến thật của orchestrator với dữ liệu offline, tín hiệu `1h` lấy được slot cuối trước `4h`, và slot của một paper track đã đóng vẫn có thể nằm ở `SHADOW_APPROVED`.

## Blocker (bắt buộc sửa)

- [engine.py:459] [BLOCKER] [R1] Với `EXECUTION_MODE=OFF` và `EXECUTION_STALE_SEC` là chuỗi rỗng, `import engine` thoát mã 1 do `int("")` gây `ValueError`. Lỗi xảy ra trước khi manager có thể xử lý cấu hình. Giữ giá trị thô trong `CONFIG` và dùng bộ phân tích số nguyên có mặc định 900 sẵn có trong `ExecutionConfig`. Thêm test import ở cấp tiến trình cho cấu hình này.

## Major

1. [engine.py:11681] [R3] **Sai bên nhận slot cuối.** Với bốn slot đã giữ ở cả paper và execution, cùng một lần gọi `_process_portfolio_close` nhận hai ứng viên hợp lệ `BTC 1h` và `ETH 4h`. Paper tracker xét BTC trước theo thứ tự asset ở [engine.py:12425], nên chỉ BTC được đưa vào batch execution. Kết quả là BTC được duyệt, ETH không có cả quyết định trong SQLite. Đưa các ứng viên cùng mốc đóng vào bước xét ưu tiên execution trước khi cổng slot của paper có thể loại ứng viên `4h`. Kiểm thử qua orchestrator với bốn slot đang giữ.

2. [engine.py:12555] [R6] **Intent được ghi sau sự kiện đóng của chính track.** Batch gom tín hiệu qua nhiều `ts_step`, trong khi hook vòng đời chạy ngay từng nến. Với `EXECUTION_STALE_SEC=14400`, một lượt xử lý ba nến BTC liên tiếp tạo track ở nến đầu, khớp ở nến thứ hai và đóng TP3 ở nến thứ ba. Khi hook đóng chạy, intent chưa tồn tại. Kết thúc lượt, SQLite ghi `SHADOW_APPROVED` cho track đã `closed_tp3`. Xét xong batch đồng mốc và ghi quyết định trước khi xử lý sự kiện ở mốc kế tiếp, đồng thời giữ thứ tự này giữa các lượt xử lý.

3. [engine.py:11661] [R6] **Restart có thể giữ slot vĩnh viễn.** Đã khôi phục một paper track đang mở có intent `SHADOW_APPROVED`, rồi chạy đường replay dùng lúc startup. Paper track đóng TP3, còn intent vẫn giữ slot. Nhánh replay xử lý đóng ở [engine.py:10590] và các nhánh backfill như [engine.py:12531] không chuyển kết quả đóng đến hook này. Khi tracker xác nhận đã đóng, đồng bộ theo `signal_key` với intent SHADOW đã tồn tại. Giữ cổng cutoff cho thao tác tạo intent mới.

4. [engine.py:11651] [R6] **Luồng live không cung cấp trạng thái vô hiệu thực tế.** Hook đọc `advice.validity` của advice mới từ `decide()`, vốn nhận mặc định `fresh` ở [engine.py:1141]. Phép tính `check_advice_validity` hiện chỉ cập nhật payload dashboard. Với một lệnh chờ BUY và giá đóng đã vượt ngưỡng thanh lý của tín hiệu đó, helper trả `invalidated`, còn hook nhận `fresh` và intent vẫn `SHADOW_PENDING`. Tính validity của tín hiệu đang chờ theo dữ liệu nến đóng và truyền kết quả vào manager. Bổ sung ca tích hợp không gán sẵn `validity` như [test_execution_phase1.py:590].

5. [execution/okx_specs.py:169] [R5] **Cache hết TTL vẫn duyệt được tín hiệu thiếu spec.** Sau khi nạp spec BTC và tiến đồng hồ 3.601 giây, phản hồi instruments thành công với `data=[]` cùng ticker BTC hợp lệ vẫn cho `SHADOW_APPROVED`. Cache cũ chỉ bị thay khi `parsed` có phần tử. Các nhánh lỗi ở [execution/okx_specs.py:154] cũng trả cache hết hạn. Thay cache bằng snapshot mới kể cả khi rỗng. Nếu refresh thất bại sau TTL, trả thiếu spec để manager ghi `REJECTED_MARKET_DATA_UNAVAILABLE`.

6. [execution/manager.py:111] [R5] **Tuổi tín hiệu tại lúc duyệt có thể vượt ngưỡng.** Đồng hồ chỉ được đọc trước hai lần chờ HTTP. Kiểm tra với tuổi tín hiệu 899 giây khi bắt đầu, 902 giây khi ticker trả về và ngưỡng 900 giây cho kết quả `SHADOW_APPROVED`. Giữ lần kiểm tra sớm để tránh HTTP thừa, rồi đọc lại đồng hồ và kiểm tra trước khi cấp slot. Dùng thời gian quyết định đó cho bản ghi.

7. [engine.py:9898] [R1] **Đường dẫn tracker ghi đè DB execution đã cấu hình.** Khi đặt `EXECUTION_DB_PATH=chosen.db` và truyền `tracker_db_path=tracker.db` vào orchestrator, store chọn `tracker.db` do thứ tự ưu tiên ở [execution/models.py:166]. Theo R1, DB tracker chỉ là mặc định khi chưa chỉ định DB execution. Ưu tiên cấu hình execution tường minh, sau đó lấy `db_path` thực tế của tracker, kể cả khi tracker được inject.

8. [execution/manager.py:235] [R2] **Loại entry ngoài miền hợp lệ được duyệt và lưu.** Gọi `on_signal_intent` với `entry_type="none"` và dữ liệu ETH/BTC hợp lệ đi vào nhánh mặc định dành cho `now`. Đã xác nhận SQLite lưu `entry_type="none"`, trạng thái `SHADOW_APPROVED` và cấp slot BTC. Kiểm tra giá trị ngay khi nhận request, trả lỗi đầu vào tường minh và chỉ ghi intent có loại `now` hoặc `wait_pullback`.

9. [execution/sizing.py:78] [R4] **Hàm sizing không trả mã từ chối cho giá NaN.** Gọi trực tiếp `build_order_plan` với spec BTC hợp lệ và `planned_entry=Decimal("NaN")` gây `decimal.InvalidOperation` vì phép so sánh với 0 chạy trước `is_finite()`. Manager đã lọc giá trên đường xử lý chính, nhưng hợp đồng trả lỗi của `build_order_plan` vẫn bị vi phạm. Kiểm tra tính hữu hạn của giá và các trường Decimal của spec trước phép so sánh hoặc phép tính, rồi trả `REJECTED_INVALID_SPEC`.

10. [execution/store.py:401] [R6] **Nến vô hiệu hóa vẫn tăng bộ đếm chờ.** Một intent đã chờ một nến được chuyển sang `CANCELLED_INVALIDATED` với `pending_bars_elapsed=2`. R6 quy định chỉ tăng ở nhánh còn hiệu lực. Giữ số nến hiện tại khi vô hiệu hóa, cập nhật trạng thái và `last_evaluated_candle_ts`, đồng thời ghi cùng số đếm vào quyết định.

## Minor

Không ghi nhận mục riêng.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 6992d1e..HEAD` bao gồm 10 file. Đã đọc cả package execution, các điểm nối engine, test và hai bản report. Diff không sửa schema paper, toán học simulator hay định dạng Discord.
- `python -B -m pytest -q -p no:cacheprovider --tb=line` trên bản sao tạm của mã nguồn và bộ test cho kết quả **267 passed in 109.85s** (258 cũ, 9 mới). Chạy từ thư mục tạm để test dùng DB, dashboard giả và dữ liệu riêng.
- Chạy thêm các ca độc lập bằng Python, SQLite tạm, đồng hồ điều khiển được và fetcher OKX offline. Các kết quả trong mục Blocker và Major là kết quả quan sát hoặc đối chiếu đường gọi như ghi ở từng mục. Đã kiểm tra qua `_process_portfolio_close` cho tranh slot và catch-up nhiều nến, qua `_replay_synced_and_backfill_portfolio` cho đóng track khi startup.
- Đã xác minh `UNIQUE(signal_key)`, kiểm tra lại khóa trong `BEGIN IMMEDIATE`, và ghi intent cùng quyết định trong một transaction. Test xác nhận replay trả bản ghi cũ, TESTNET/LIVE từ chối trước HTTP, và kill-switch vẫn cho hủy intent đang chờ.
- `git diff --check 6992d1e..HEAD` và `git diff --check` đều thoát mã 0.
