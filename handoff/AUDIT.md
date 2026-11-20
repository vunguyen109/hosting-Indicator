VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu TASK và REPORT vòng 11 với `git diff 09f0ab8..HEAD` tại `174286f`. Còn **1 Blocker, 2 Major và 1 Minor**. Batch có đủ dữ liệu ở cả hai khung đã xử lý theo thứ tự đóng nến. Tuy nhiên, khi một khung trả rỗng lúc khởi động, engine có thể chốt advice thiếu snapshot và tiếp tục kẹt khi dữ liệu trở lại. Trường hợp nến đích về muộn cũng trì hoãn các cập nhật tracker đã đủ dữ liệu, và lượt retry sau khởi động có thể gửi cảnh báo Discord cho nến lịch sử.

## Blocker (bắt buộc sửa)

- [engine.py:7942–7987, 8036–8056, 8100–8120, 8480–8503] **WP-3 — Khung trả rỗng lúc khởi động hoặc hot-reload làm mất đồng bộ ở mốc đóng chung.** `_trim_unpaired_shared_tail()` bỏ qua khung thiếu khi `max_ts_by_tf == 0`. Với BTC `1h` có nến đến `T+4h` và `4h` trả `[]`, cả `_init_buffers()` lẫn `reload_asset_buffers()` đều công bố advice và chốt checkpoint `1h` ở `T+4h` mà chưa có snapshot `4h`, đồng thời không xếp lịch retry. Khi `4h` trả lại lịch sử đầy đủ cùng nến `T+4h`, probe cho thấy vòng xử lý chọn một mốc `4h` cũ hơn cả nến sớm nhất trong buffer `1h` để chờ đồng đóng. Checkpoint `4h` vẫn chưa được thiết lập dù mốc đích đã có đủ hai nến. Hãy giữ mốc đồng đóng chưa đủ dữ liệu ở trạng thái chờ kể cả khi một khung trả rỗng, nạp lịch sử làm dữ liệu khởi tạo cho khung vừa hồi phục và chỉ công bố advice/chốt checkpoint tại mốc mới khi đủ nến cùng đóng. Bổ sung ca `4h` trả rỗng rồi phục hồi với lịch sử dài hơn cửa sổ `1h`, kiểm tra cả advice và checkpoint.

## Major

- [engine.py:8402–8435, 8477–8486, 8529–8538] **D1/D2 và WP-3 — Mốc đồng đóng ở cuối batch chặn cả những nến sớm hơn đã sẵn sàng.** Khi thiếu nến `4h` tại `T+4h`, nhánh kiểm tra mốc đích trả về trước vòng replay, dù ba nến `1h` từ `T+1h` đến `T+3h` đều hợp lệ. Với tracker SQLite, lệnh market tạo tại `T` vẫn ở `pending_entry` và giữ `last_evaluated_candle_ts = T`, dù đã có nến khớp lệnh tại `T+1h` và nến xuyên SL tại `T+2h`. Lệnh chỉ chuyển sang `closed_sl` sau khi nến `4h` tại `T+4h` xuất hiện. Hãy xử lý các mốc sẵn sàng theo thời gian, dừng tại mốc đồng đóng thiếu dữ liệu đầu tiên và giữ mốc đó để retry. Bổ sung kiểm thử kiểm tra checkpoint, fill và SL ngay ở lần poll đầu tiên khi nến đích còn thiếu.
- [engine.py:7983–7985, 8281–8294, 8517, 8602–8627 và test_engine.py:5265–5333] **D1/D2 và WP-DISCORD — Retry của batch lịch sử sau khởi động gửi lại cảnh báo.** Khi startup đã quan sát `T+4h` nhưng thiếu nến `4h`, helper xếp mốc lịch sử vào cùng hàng đợi với poll trực tiếp. Lượt retry chạy `_evaluate_rules_for_candle(..., dispatch_alerts=True)`. Với nến `1h` tại `T+4h` tạo `BB_BREAKOUT_DOWN`, spy ghi nhận một lần phát cảnh báo lịch sử sau khi nến `4h` đến. Test hiện tại chỉ kiểm tra spy ngay sau khi init hoặc reload trả về. Hãy giữ mốc giới hạn lịch sử theo từng khung qua các lượt retry, dựng lại RuleEngine và lịch sử tín hiệu với dispatch tắt cho các nến thuộc mốc đó, rồi cho phép cảnh báo từ nến mới. Kiểm thử cả lượt retry phục hồi và một nến mới sau đó.

## Minor

- [engine.py:576–588, 8082–8085, 8446–8451] **Replay ghi cảnh báo cho dữ liệu lịch sử đã biết.** Hot-reload và poll đẩy lại cả các nến có timestamp nhỏ hơn `buf.latest.ts`, khiến `CircularBuffer.push()` ghi một `WARNING` cho mỗi nến cũ trong batch. Probe tạo hàng chục cảnh báo cho một lượt retry bình thường. Hãy bỏ qua các nến đã cũ trước khi gọi `push()`, giữ dữ liệu đó cho backfill tracker nếu cần và vẫn cho phép thay thế nến có timestamp bằng nến cuối buffer.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD` và diff riêng commit vòng 11 xác nhận thay đổi ở `engine.py`, `test_engine.py` và `handoff/REPORT.md` trong vòng này. Các thay đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit được review. Các sửa đổi `handoff/AUDIT.md` trong diff commit đến từ các commit auditor trước.
- Chạy toàn bộ `test_engine.py` và `test_x5dca_simulation.py` qua `pytest.main()` với `-q -p no:cacheprovider`, trong thư mục tạm có SQLite và cấu hình riêng. Kết quả **146 passed in 44.62s** trên Python 3.12.9 và aiohttp 3.13.3. Ba ca hồi quy vòng 11 đều qua, gồm ca batch hoàn chỉnh ở hai thứ tự khung và ca lỗi đọc tệp cấu hình trả HTTP 500, giữ cấu hình cũ.
- Probe bổ sung với dữ liệu UTC giả lập xác nhận cả ba lỗi phía trên. Mốc đích `T+4h = 1700020800`. Ca khung rỗng xếp retry tại `1699156800`, sớm hơn nến đầu của buffer `1h` tại `1699794000`. Ca poll thiếu nến đích giữ lệnh ở `pending_entry` đến khi nến `4h` tới. Ca startup retry phát một `BB_BREAKOUT_DOWN` lịch sử.
- `git diff --check 09f0ab8..HEAD` đạt. Kiểm tra cú pháp bằng `compile()` trong bộ nhớ đạt cho cả 8 file Python được Git theo dõi. Xác minh HTTP dùng mock và máy chủ thử nghiệm cục bộ.
