VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md` và `handoff/REPORT.md` vòng 9 với `git diff 09f0ab8..HEAD` tại `81720e5`. Còn **1 Blocker, 3 Major và 1 Minor**. Ca hồi quy MTF vòng 9 đạt khi cả hai khung trả đủ dữ liệu. Khi nến 4h về muộn tại mốc đóng chung kế tiếp, hệ thống vẫn ghi nhận quyết định 1h dựa trên nến 4h cũ.

## Blocker (bắt buộc sửa)

- [engine.py:8187–8208, 8229–8260, 8381–8429; test_engine.py:4720–4781] **WP-3 — Mốc đóng chung trong lúc bắt kịp dữ liệu có thể được xử lý trước khi đủ nến.** Kiểm tra đủ nến chỉ áp dụng tại `target_close_ts`. Ở các mốc tiếp theo, Phase 2B gom những nến đã về mà chưa đối chiếu với lịch đóng của từng khung. Với fixture BTC, khi đủ nến tại `T+4h`, quyết định 1h là `BUY`, điểm `3`, `mtf_agreement=False`. Khi nến 4h về muộn, cùng nến 1h cho `BUY`, điểm `5`, `mtf_agreement=True` vì dùng snapshot 4h tại `T`. Checkpoint 1h đã tiến đến `T+4h`, nên quyết định đó bị bỏ qua khi nến 4h đến. Một poll 1h riêng bị trễ từ `T+1h` tới `T+4h+5s` cũng bỏ qua khung 4h tại mốc đóng chung. → Xác định các khung phải có nến ở từng mốc replay từ lịch đóng của tài sản. Nạp đủ dữ liệu liên tục cho các khung cùng đóng trước khi quyết định hoặc tiến checkpoint tại mốc đó. Bổ sung hồi quy cho nến 4h đến muộn và poll một khung chạy trễ qua mốc đóng chung.

## Major

- [engine.py:773–881, 8326–8336, 8381–8429] **WP-3 / WP-DISCORD — Replay lúc poll bỏ qua RuleEngine và làm mất tín hiệu trong cửa sổ xung đột.** Phase 2A gọi `RuleEngine.evaluate()` ở mốc chính, còn Phase 2B vẫn tính advice và tiến checkpoint mà bỏ qua bước này. Với cùng fixture có đủ cả hai khung, poll đúng lịch ghi `BB_BREAKOUT_DOWN` ở BTC 1h tại `T+3h` và trả `WAIT` tại `T+4h` vì phát hiện xung đột. Poll trễ qua các mốc đó không ghi tín hiệu và trả `BUY` tại `T+4h`. Trạng thái trước đó của RuleEngine khung 4h cũng dừng ở `T`, dù checkpoint đã tới `T+4h`. → Cập nhật RuleEngine và lịch sử tín hiệu theo thứ tự nến trước khi tính advice trong luồng replay. Điều khiển gửi Discord riêng để bảo đảm khởi động không phát lại cảnh báo lịch sử. Kiểm tra lịch sử tín hiệu và advice khi xử lý đúng lịch và khi bắt kịp cùng chuỗi nến.
- [engine.py:4238–4249, 8174–8181] **WP-2 — Poll Binance theo lịch có thể nhận nến chưa đóng.** `max(eff_obs, target_close_ts)` cho phép lấy mốc hẹn trong tương lai làm thời điểm quan sát nếu đồng hồ hệ thống lùi. Với cùng phản hồi HTTP mô phỏng và đồng hồ tại `T-1s`, gọi `BinanceFetcher.fetch_candles()` trực tiếp lọc nến đóng tại `T`. Qua `_process_asset_close()`, nến đó được nhận và checkpoint tiến tới `T`. → Dùng mốc quan sát thực tế cho cả fetcher và bộ lọc. Nếu mốc hẹn còn ở tương lai, hoãn xử lý rồi quan sát lại trước khi nhận nến. Thêm kiểm thử nhánh poll Binance chạy sớm.
- [engine.py:156–202, 7595–7615] **WP-DISCORD — API báo đã lưu webhook khi ghi cấu hình thất bại.** Nhánh mới bật notifier trong RAM rồi gọi `_update_dotenv()`, hàm ghi cảnh báo và nuốt lỗi I/O. Khi giả lập từ chối ghi với URL giả, `POST /api/config` vẫn trả HTTP 200 và thông báo đã lưu. Webhook chỉ có hiệu lực trong tiến trình hiện tại và cấu hình đã lưu vẫn là bản cũ khi khởi động lại. → Ghi cấu hình nguyên tử, trả lỗi đã redact cho API nếu thao tác lưu thất bại và chỉ áp dụng cấu hình mới sau khi lưu thành công. Thêm kiểm thử lỗi ghi và xác nhận cấu hình cũ vẫn có hiệu lực.

## Minor

- [handoff/REPORT.md:27; handoff/TASK.md:72–73; engine.py:4074–4079] **Q1 — Báo cáo gán cả ba hình học ATR cho TASK.** TASK quy định hình học baseline `1.5/2.0/3.0 ATR` và yêu cầu so sánh với các phương án thay thế. Hai hình học tight và wide là lựa chọn trong mã của Executor. → Sửa nguồn của hai cấu hình thay thế trong mô tả bảng.

## Đã xác minh (lệnh đã chạy, kết quả)

- Đã chạy `git diff 09f0ab8..HEAD`, `git diff --stat 09f0ab8..HEAD`, `git diff --check 09f0ab8..HEAD` và `git --no-optional-locks status --porcelain -uno`. Diff check trả mã 0. Các thay đổi working tree có trước audit nằm ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh`. Các thay đổi audit trong khoảng commit thuộc các commit auditor.
- Đã biên dịch bốn tệp Python cấp gốc trong bộ nhớ bằng `python -B`. Chạy pytest trên `test_engine.py` và `test_x5dca_simulation.py` với `-q --capture=sys -p no:cacheprovider -p no:logging -p no:faulthandler`, SQLite dùng bộ nhớ chia sẻ và chặn ghi tệp. Kết quả **127 passed, 12 deselected in 21.62s**, gồm đủ bốn ca hồi quy vòng 9. Mười hai ca bị loại là nhóm `TestWPSecurity` và hai ca cần tệp fixture. Môi trường dùng Python 3.12.9, pytest 8.2.2 và aiohttp 3.13.3. `requirements.txt` ghim aiohttp 3.9.5. Kết quả đủ 139 ca là số liệu trong REPORT.
- Bốn ca vòng 9 xác nhận đồng bộ khi hai khung trả đủ nến tại hai mốc, thời gian chờ 20 giây cho TwelveData, rollback khi cách ly track cũ thất bại và cỡ mẫu ghép cặp trong Q1. Đã tái hiện các mục Blocker và Major bằng fixture UTC, phản hồi mô phỏng và SQLite trong bộ nhớ.
- Đã rà soát xác thực, kiểm tra giá trị cấu hình, câu lệnh SQLite có tham số, đường dẫn render trạng thái Discord, kiểm tra URL webhook và redaction. Kiểm tra luồng lưu với webhook giả xác nhận response chỉ có trạng thái cấu hình. Các thử nghiệm HTTP dùng nguồn mô phỏng và không đọc `.env`.
