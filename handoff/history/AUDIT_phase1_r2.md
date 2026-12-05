VERDICT: CHANGES_REQUESTED
MODE: DISCOVERY
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu toàn bộ 13 file trong `6992d1e..edc1149` với `handoff/TASK.md` và `handoff/REPORT.md`. Cả 278 test đều pass và diff sạch. Còn **6 Major** thuộc [R3] và [R6]. Trên luồng xử lý nến của orchestrator, thứ tự dữ liệu đến vẫn có thể quyết định bên nhận slot cuối. Một số intent đã duyệt cũng có thể giữ slot sau khi paper track kết thúc hoặc sau khi đủ số nến chờ.

## Blocker (bắt buộc sửa)

Không ghi nhận.

## Major

1. [engine.py:11819] [R6] **Intent `now` được cấp slot dù không có paper track để phát sự kiện đóng.** Chạy tiếp ca tranh slot cuối ở [test_execution_phase1.py:914]. Paper chọn BTC `1h`, execution chọn ETH `4h`, và tracker không có `ETH_4h`. Sau sáu nến ETH tiếp theo, intent vẫn là `SHADOW_APPROVED`. Hook đóng ở [engine.py:11750] cần đúng paper track để dựng `signal_key`, còn bộ đếm hết hạn chỉ áp dụng cho `SHADOW_PENDING`. Cần bảo đảm ứng viên thắng ưu tiên `4h` có nguồn sự kiện đóng theo đúng khóa trước khi cấp slot. Bổ sung kiểm tra tín hiệu ETH kế tiếp lấy lại được slot sau khi vòng đời tín hiệu trước kết thúc.

2. [engine.py:12656] [R3] **Nguồn Yahoo trả về muộn làm `1h` thắng `4h` cùng mốc đóng.** Với bốn slot đã giữ, một lần gọi `_process_portfolio_close` nhận BTC `1h` và WTI `4h` cùng đến hạn. Cho fetch WTI hoàn tất sau khoảng chờ Yahoo nhưng khi cả hai tín hiệu vẫn còn hạn. Batch đầu duyệt BTC. Callback ở [engine.py:12188] xử lý WTI trong batch riêng và ghi `REJECTED_MAX_SLOTS`. Cần gom ứng viên execution theo mốc đóng qua cả callback trả muộn. Chỉ chốt slot cuối cho `1h` khi các luồng `4h` đến hạn ở mốc đó đã được giải quyết hoặc hết hạn. Giữ việc xử lý nến paper độc lập với thời điểm chốt slot execution.

3. [engine.py:12534] [R6] **Khi xử lý lại tín hiệu hoãn, intent vẫn có thể được ghi sau sự kiện đóng TP3.** Nhánh này xả `_deferred_capital_entries_by_ts` trước khi mở batch execution. Tín hiệu vì thế đi qua `create_task` ở [engine.py:11684]. Với một tín hiệu BTC `now` đã hoãn, hai nến bắt kịp và `EXECUTION_STALE_SEC=14400`, paper khớp ở nến đầu rồi đóng TP3 ở nến sau. Sau khi chờ toàn bộ task, SQLite chứa paper `closed_tp3` và intent `SHADOW_APPROVED`. Cần thu và chờ ghi batch của **từng mốc hoãn** trước khi xử lý nến muộn hơn, kể cả khi xả hàng đợi từ callback. Kiểm thử đến khi slot được giải phóng.

4. [engine.py:11720] [R6] **Lệnh chờ bị đánh giá theo ngưỡng thanh lý của paper sau khi khớp.** `pre_track` là tham chiếu đến đối tượng mà `process_closed_candle` vừa cập nhật ở [engine.py:3981]. Với BTC BUY `wait_pullback` ở 44642.3, ngưỡng thanh lý của tín hiệu là 35937.0515. Nến kế tiếp mở và đóng ở 33928.148. Paper khớp ở giá mở và đổi ngưỡng thành 27312.1591. Hook đọc ngưỡng mới nên intent vẫn `SHADOW_PENDING`, dù giá đóng đã vô hiệu hóa tín hiệu ban đầu. Lưu hoặc dựng lại ngưỡng của chính intent theo `signal_key` trong manager, rồi đánh giá nến đóng bằng ngưỡng đó. Test cần đi qua cả bước paper khớp trước hook.

5. [engine.py:11784] [R6] **Năm nến đã đóng có thể không tăng bộ đếm chờ lần nào.** Trong luồng replay/backfill, paper chủ động dừng trước nến chưa đồng bộ với khung khác nếu giá chưa chạm entry. Hook lấy checkpoint của paper làm giới hạn và bỏ qua cả nến đó. Đưa năm nến BTC `1h` đã đóng, liên tiếp, đều nằm trên entry BUY vào nhánh này cho kết quả `SHADOW_PENDING`, `pending_bars_elapsed=0`; slot vẫn bị giữ. Cho manager đánh giá các nến đóng của stream theo `last_evaluated_candle_ts` của intent. Kiểm tra nến thứ năm ghi `CANCELLED_EXPIRED` và việc đồng bộ lại cùng các nến không tạo thêm quyết định.

6. [execution/models.py:284] [R6] **Manager bỏ qua giới hạn chờ đã cấu hình khi request dùng mặc định.** Đặt `TRACK_PENDING_EXPIRY_CANDLES["1h"]=2`, rồi gọi `ExecutionManager.on_signal_intent` với `wait_pullback` và không truyền `pending_bar_limit`. Cấu hình manager đọc được 2, nhưng request tự điền 5 và store lưu 5 tại [execution/store.py:334]. Sau hai nến, intent vẫn `SHADOW_PENDING`. Phân biệt giá trị bỏ trống với giá trị chỉ định. Để manager lấy mặc định theo timeframe từ `config.pending_expiry_candles` trước khi ghi, dùng chung cho cả hook engine và lời gọi trực tiếp.

## Minor

Không ghi nhận mục riêng.

## Deferred Backlog (Không chặn APPROVED)

Không ghi nhận mục riêng.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 6992d1e..HEAD` bao gồm engine, package execution, test và hồ sơ handoff. Diff không sửa schema `signal_tracks` / `tracker_meta`, công thức của `X5DCASimulator` hay format cảnh báo Discord.
- `python -B -m pytest -q -p no:cacheprovider --tb=line` trên bản sao tạm của mã nguồn và bộ test, với `EXECUTION_MODE=OFF` làm mặc định, cho kết quả **278 passed in 116.62s** (258 test cũ và 20 test Phase 1). Test SHADOW dùng dữ liệu OKX offline.
- Các ca bổ sung ở sáu mục Major dùng mã nguồn hiện tại, SQLite tạm, đồng hồ điều khiển được và fetcher offline. Đã kiểm tra trạng thái sau khi hàng đợi bất đồng bộ xử lý xong cho cả hai ca tranh slot và ca đóng TP3.
- Đã đối chiếu ràng buộc `UNIQUE(signal_key)`, thao tác kiểm tra slot và ghi quyết định trong cùng `BEGIN IMMEDIATE`, sizing Decimal cho sáu mã, kiểm tra lại stale sau HTTP và hủy pending khi bật kill-switch. Các test import với `EXECUTION_STALE_SEC=""`, từ chối TESTNET/LIVE, refresh cache hết TTL và sizing với NaN đều pass.
- Biên dịch trong bộ nhớ tám file Python thuộc diff thành công. `git diff --check 6992d1e..HEAD` và `git diff --check` đều thoát mã 0.
