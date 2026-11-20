VERDICT: CHANGES_REQUESTED
# AUDIT (Auditor)

## Tóm tắt

Đã đối chiếu TASK và REPORT vòng 12 với diff tại commit `625ba0e`. Bộ test có 149 ca đều qua. Bốn kiểm tra độc lập tái hiện 1 Blocker và 3 Major về đồng bộ MTF, khôi phục lịch sử chỉ báo, cảnh báo live đầu tiên và thứ tự ghi track khi khởi động lại.

## Blocker (bắt buộc sửa)

- [engine.py:7864–7870, 7929, 7971–7985, 8065–8085] **WP-3 — Chốt advice tại mốc đồng đóng khi khung kia thiếu đúng nến đó.** Khi chưa có checkpoint, bộ lọc chấp nhận danh sách nến có lỗ hổng. `_trim_unpaired_shared_tail()` chỉ chặn nến đồng đóng nếu mốc đó lớn hơn nến mới nhất của khung kia. Trong ca BTC lúc `T+8h`, nguồn `1h` trả đến `T+4h`, còn nguồn `4h` có `T` và `T+8h` nhưng thiếu `T+4h`. Startup vẫn chốt advice và checkpoint `1h` tại `T+4h` bằng snapshot `4h` tại `T`. Khi nến `4h` đến bù, lượt replay chỉ đánh giá `4h` tại `T+4h`. Advice `1h` sai mốc không được tính lại. Hãy kiểm tra sự hiện diện của chính timestamp đồng đóng trong phần lịch sử dùng để quyết định, giữ mốc thiếu sớm nhất để retry và chỉ công bố advice sau khi đủ cả hai nến. Thêm ca hồi quy cho lần startup và lần nhận nến đến bù.

## Major

- [engine.py:8179–8199, 8210–8241, 8363–8377, 8483–8498] [test_engine.py:5428–5451] **WP-3 — Lượt retry của khung rỗng chỉ lấy 5 nến khi chưa có checkpoint.** Test vòng 12 trả toàn bộ 61 nến `4h` dù mock nhận tham số `limit`. Khi mock trả đúng số lượng yêu cầu và nguồn có 80 nến, lượt khôi phục chỉ xin 5 nến, khiến `ema_slow` và `atr` của `4h` đều `None`. Batch sau đó vẫn chốt checkpoint và advice `1h` với `mtf_agreement=None`. Hãy yêu cầu một cửa sổ lịch sử đủ tính chỉ báo khi buffer rỗng, đồng thời giữ dữ liệu cần cho backfill track nếu checkpoint của track cũ hơn cửa sổ này. Sửa mock để tôn trọng `limit` và kiểm tra cả giá trị chỉ báo lẫn kết quả MTF sau retry.
- [engine.py:781–792, 819–822, 872–888, 8040–8047, 8491–8497, 8565–8572] **D1/D2 và WP-DISCORD — Mất tín hiệu chuyển trạng thái trên nến live đầu tiên sau khởi động.** Startup và nhánh nạp lịch sử của khung vừa hồi phục tính snapshot nhưng bỏ qua việc khởi tạo trạng thái trước đó của `RuleEngine`. Với fixture có EMA giao cắt ở nến live đầu tiên, cùng cặp snapshot sinh `EMA_CROSS_UP`, `RSI_OVERBOUGHT`, `BB_BREAKOUT_UP` và `ATR_SPIKE` khi RuleEngine đã nhận snapshot lịch sử. Qua đường scheduler sau startup, spy Discord chỉ nhận `BB_BREAKOUT_UP`. Hãy dựng lại trạng thái RuleEngine và lịch sử tín hiệu cần cho cửa sổ conflict bằng nến lịch sử, tắt dispatch trong lúc dựng lại, rồi xử lý nến live đầu tiên. Thêm kiểm thử vừa xác nhận lịch sử không gửi Discord, vừa xác nhận tín hiệu chuyển trạng thái được phát trên chính nến live đầu tiên.
- [engine.py:2699–2716, 8034–8043, 8059–8080, 8109–8117, 8129–8149] **D1/D2 — Backfill vượt mốc advice cho phép tạo track trong lúc track trước vẫn còn mở tại thời điểm đó.** Startup và hot-reload backfill theo dữ liệu trước khi cắt phần đuôi đồng đóng, sau đó tạo track theo snapshot cũ hơn. Trong probe SQLite, track BTC `1h` tại `T` khớp ở `T+1h` và chạm SL tại `T+4h`. Khung `4h` đến muộn nên advice `1h` mới nhất thuộc `T+3h`, nhưng backfill đã đóng track cũ ở `T+4h` và giải phóng chỗ. Khi advice tại `T+3h` đủ điều kiện BUY, engine ghi thêm một track `pending_entry` tại `T+3h`. Hãy xử lý việc tạo track theo trạng thái tại mốc của advice. Có thể giữ backfill sớm cho track hiện có và từ chối tạo track hồi tố khi thời điểm tín hiệu nằm trong khoảng track cũ còn hoạt động. Thêm ca so sánh lịch sử SQLite ở đường poll tuần tự và đường restart có khung về muộn.

## Minor

Không có.

## Đã xác minh (lệnh đã chạy, kết quả)

- Chạy `git diff 09f0ab8..HEAD` và đối chiếu riêng diff vòng 12 `288f6c7..HEAD`. Diff vòng 12 gồm `engine.py`, `test_engine.py` và `handoff/REPORT.md`. Các thay đổi cục bộ có sẵn ở `PROJECT_ARCHITECTURE.md`, `handoff/TASK.md` và `scripts/run_loop.sh` nằm ngoài diff commit. Các bản AUDIT trước trong diff đến từ lịch sử review.
- `python -B -m pytest -q -p no:cacheprovider` trong thư mục tạm với SQLite riêng, không nạp cấu hình thực. Kết quả **149 passed in 43.52s** trên Python 3.12.9 và aiohttp 3.13.3. `requirements.txt` ghim aiohttp 3.9.5. Kết quả kiểm thử áp dụng cho phiên bản đã cài.
- Chạy bốn probe độc lập với nến UTC giả lập, spy notifier và SQLite thử nghiệm. Xác nhận khung hồi phục chỉ yêu cầu 5 nến, advice tại mốc đồng đóng dùng snapshot cũ, ba tín hiệu chuyển trạng thái bị hụt ở nến live đầu tiên và hai track có khoảng hoạt động chồng lấn.
- `git diff --check 09f0ab8..HEAD` đạt. `compile()` trong bộ nhớ đạt cho cả 8 file Python được Git theo dõi. HTTP được kiểm thử qua mock và máy chủ thử nghiệm cục bộ.
