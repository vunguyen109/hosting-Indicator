VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu `handoff/TASK.md` và REPORT vòng 30 với diff `09f0ab8..5623588`. Hai test hồi quy mới đều đạt với SQLite trong RAM. Còn hai lỗi Major làm mất track khi dữ liệu nguồn về thiếu lúc khởi động và được bổ sung ở lần poll sau.

## Blocker (bắt buộc sửa)

0 mục.

## Major

- [engine.py:8363–8380, 8447–8449, 8566–8582, 8634–8644] **WP-3/D1/D2 — Startup replay bỏ qua mốc đóng chung nếu dữ liệu khung kia bắt đầu sau mốc đó.** `_trim_unpaired_shared_tail()` bỏ qua mốc thiếu nằm trước timestamp đầu tiên của khung kia. Khi khung kia có ít nhất một nến, `_replay_synced_and_backfill_asset()` vẫn chạy advice và tiến checkpoint qua mốc thiếu. Đã tái hiện từ fixture XAU vòng 30 với `ConfluenceDecisionEngine.decide()` thật. Lần khởi động chỉ nhận nến `4h` lúc 08:00 UTC, thiếu nến đóng chung lúc 04:00. Checkpoint `1h` tiến tới 08:00. Poll sau đó nhận đủ lịch sử nhưng SQLite vẫn thiếu hai track `1h` được tạo lúc 04:00 và 05:00 trong lần chạy có dữ liệu đầy đủ. → Tại mọi mốc đóng chung có quyết định cần replay, yêu cầu đúng nến của cả hai khung, kể cả khi mốc đó nằm trước đầu cửa sổ vừa tải của khung kia. Tải bổ sung từ mốc thiếu và giữ checkpoint trước mốc đó cho đến khi đồng bộ. Thêm hồi quy với phản hồi `4h` có dữ liệu nhưng bắt đầu muộn.
- [engine.py:8176–8190, 8726–8746, 9437–9457, 9548–9565] **D1/D2 — Poll phục hồi sau startup có buffer rỗng bỏ qua các quyết định sau checkpoint SQLite.** `_filter_contiguous_candles()` dùng checkpoint của track đã đóng để xác định đúng các nến cần replay, nhưng `_effective_stream_checkpoint()` vẫn trả 0 nếu buffer rỗng và không có track hoạt động. Nhánh bootstrap trong `_process_asset_close()` đẩy các nến trước mốc poll vào buffer mà bỏ qua RuleEngine, advice và tracker. Đã tái hiện với fixture BTC `1h` có track đã đóng tại T. Nguồn lúc startup chỉ trả `T+11` đến `T+310`, nên buffer rỗng. Khi poll tại `T+310` nhận đầy đủ lịch sử, checkpoint tiến tới `T+310` nhưng track BUY tại `T+5` bị mất. Cùng fixture có đủ dữ liệu ngay lúc startup lưu track đó và đóng SL tại `T+6`. → Truyền checkpoint SQLite đã khôi phục xuyên suốt bước lọc và replay. Dùng các nến đến checkpoint để khởi tạo chỉ báo và xử lý tuần tự các nến sau checkpoint. Chỉ bootstrap đến mốc poll khi stream thực sự chưa có checkpoint. Thêm hồi quy cho lần poll phục hồi sau startup có buffer rỗng.

## Minor

0 mục.

## Đã xác minh (lệnh đã chạy, kết quả)

- `git diff 09f0ab8..HEAD`, `git diff HEAD^..HEAD -- engine.py`, `git diff --check 09f0ab8..HEAD` và `git status --porcelain`. Kiểm tra whitespace đạt. Ba sửa đổi cục bộ có sẵn tại `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài dải commit.
- Pytest qua `python -B` với SQLite trong RAM, tắt cache và logger ghi tệp, chặn đọc `.env` dự án. Lượt rộng đạt **184 passed, 15 skipped, 1 deselected in 22.45s**. Các ca bỏ qua hoặc loại khỏi lượt chạy cần ghi tệp. Lượt lọc `test_engine.py -k TestRound30AuditFixes` đạt **2 passed, 190 deselected in 0.72s**. Môi trường dùng Python 3.12.9 và `aiohttp 3.13.3`. REPORT ghi **200 passed** cho lượt đầy đủ. Audit chưa xác minh lượt đó với SQLite trên đĩa hoặc `aiohttp 3.9.5` theo `requirements.txt`.
- Tái hiện cả hai lỗi bằng biến thể fixture vòng 30 chạy trong bộ nhớ và đối chiếu trực tiếp các dòng trong `signal_tracks`. Biên dịch cú pháp trong bộ nhớ đạt cho cả 8 tệp Python do Git theo dõi.
