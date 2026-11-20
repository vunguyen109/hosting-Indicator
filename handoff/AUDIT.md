VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu TASK và REPORT vòng 14 với diff `09f0ab8..22c3558`. Bộ kiểm thử hiện có qua đủ 157 ca. Còn 1 Major về hợp nhất lịch sử MTF và 3 Minor về kiểm thử lại cảnh báo, thứ tự khớp lệnh trong API tracker và tài liệu vận hành.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:7975–8003, 8606–8612, 8671–8718] [test_engine.py:5833–5882] **WP-3 — Lịch sử tải lại vẫn bỏ sót các nến nằm giữa những nến đã có.** `_merge_historical_into_buffer()` chỉ hợp nhất theo timestamp khi lượt tải có ít nhất một nến cũ hơn đáy buffer. Khi nến đầu của lượt tải trùng đáy buffer, hàm chuyển sang `_push_if_not_older()` và bỏ qua các nến điền vào khoảng trống. Probe qua `_init_buffers()` và `_process_asset_close()` dùng buffer 4h có 5 nến thưa, sau đó nguồn trả đủ 80 nến tại mốc đồng đóng. Buffer chỉ tăng lên 6 nến, `ema_slow`, `atr` và `mtf_agreement` đều là `None`, nhưng checkpoint vẫn tiến qua mốc đó. Hãy hợp nhất mọi nến lịch sử đã xác nhận vào cửa sổ buffer theo timestamp, kể cả nến giữa đáy và đỉnh hiện tại. Tính lại chỉ báo và khởi tạo lại trạng thái RuleEngine trước khi quyết định ở mốc đồng đóng. Bổ sung ca hồi quy có nến đầu trùng đáy buffer và dòng dữ liệu được lấp đủ bên trong cửa sổ.

## Minor

- [engine.py:781–816, 887–889, 8392–8433, 8683–8706] [test_engine.py:5984–6030] **WP-DISCORD — Tín hiệu giao lỗi có thể biến mất khi replay, còn ca hồi quy hiện tại không kích hoạt lỗi ghi SQLite.** Ca hiện tại thay `_save_track()` nhưng không tạo track đang hoạt động. Đo trực tiếp cho thấy cả hai lượt đều có `_stream_write_failed=False` và checkpoint tiến ngay từ lượt đầu. Trong probe có track đang hoạt động, lượt đầu gửi `BB_BREAKOUT_UP` thành công, giao `EMA_CROSS_UP` thất bại và giữ nguyên checkpoint do lỗi ghi. Khi SQLite phục hồi, `RuleEngine._prev` đã trỏ tới chính nến đang replay nên không phát lại sự kiện giao cắt. `EMA_CROSS_UP` chỉ có một lần thử, còn `BB_BREAKOUT_UP` được khử trùng đúng. Hãy giữ riêng sự kiện chưa giao theo khóa của nến để thử lại khi replay, hoặc khôi phục trạng thái RuleEngine về mốc trước nến. Bổ sung kiểm thử xác nhận lỗi ghi thực sự giữ checkpoint, tín hiệu đã giao chỉ gửi một lần và tín hiệu giao lỗi được thử lại.
- [engine.py:2904, 2915–2921, 2973–2995, 8693–8703] **D4 — API tracker có thể hủy lệnh market trước khi áp dụng giá mở cửa.** `process_closed_candle()` xét `latest_advice.validity` trước nhánh `entry_type == "now"`. Probe dùng cùng lệnh BUY đã lưu và cùng nến kế tiếp mở tại 102. Khi truyền advice `invalidated` tường minh, tracker ghi `invalidated` với `actual_entry=NULL`. Backfill sau restart ghi `open` với `actual_entry=102`. `decide()` hiện mặc định trả advice `fresh`, nên ca này được xác nhận ở giao diện tracker. Hãy áp dụng giá mở cửa của nến kế tiếp cho lệnh market trước khi xét advice hình thành lúc nến đó đóng và kiểm tra hai đường xử lý cho cùng dữ liệu.
- [README.md:4, 14, 31–36, 163, 177–183] **WP-DISCORD — Các ví dụ vận hành còn dùng Telegram và khung M15.** Mục lục trỏ đến tiêu đề đã đổi, sơ đồ và log mẫu vẫn mô tả cấu hình cũ. Hãy đồng bộ mục lục, sơ đồ, lệnh chạy và log mẫu với Discord Webhook, BTC/ETH/XAU/OIL và các khung `1h`/`4h`.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD`, `git diff HEAD^..HEAD -- engine.py` và `git diff --check 09f0ab8..HEAD` đã chạy. Kiểm tra whitespace đạt. Diff commit gồm mã nguồn, bộ test, README và các bản handoff theo vòng. Thay đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit.
- Chạy toàn bộ hai file test với `python -B` và `pytest -q -p no:cacheprovider` trong thư mục tạm, dùng SQLite, log, state và dotenv tạm. Kết quả **157 passed in 46.72s** với Python 3.12.9 và aiohttp 3.13.3. Phiên bản aiohttp 3.9.5 ghim trong `requirements.txt` chưa được xác minh.
- Chạy 4 probe độc lập với nến UTC giả lập, SQLite tạm và notifier giả lập để xác minh các phát hiện về MTF, khớp market và replay cảnh báo ở trên. `compile()` trong bộ nhớ đạt cho cả 8 file Python được Git theo dõi.
- Lượt test đầu chạy từ thư mục repo, nơi engine đọc `.env` khi import và bộ test ghi thêm vào `logs/app.log` qua cấu hình mặc định. Lượt xác minh cuối cô lập các đường dẫn này trong thư mục tạm. Đầu ra kiểm toán không chứa giá trị cấu hình bí mật.
