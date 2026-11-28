# TASK

## Mục tiêu
Khắc phục triệt để các lỗi cốt lõi về dữ liệu thời gian thực, tính tất định đa khung thời gian (MTF), khôi phục trạng thái `SignalTracker` sau restart, mô hình khớp lệnh/thống kê hiệu năng, và chuyển đổi kênh cảnh báo từ Telegram sang Discord Webhook cho hệ thống **Multi-Asset Technical Indicator & Confluence Decision Engine** (`engine.py`, baseline commit `c8a284b`).

---

## Yêu cầu chi tiết

### Gói 1 (`WP-2`): Chuẩn hóa Timestamp UTC, Lọc Nến Đóng & Đồng bộ Lưới Giờ Giao Dịch
1. **Chuẩn hóa mô hình thời gian của `Candle` và `TwelveDataFetcher.fetch()` (`engine.py:424-489`)**:
   - Mọi request tới TwelveData (`/time_series`) bắt buộc truyền `"timezone": "UTC"` trong `params`.
   - Parse chuỗi `datetime` của TwelveData với `tzinfo=timezone.utc` tường minh (`datetime.fromisoformat(item["datetime"]).replace(tzinfo=timezone.utc).timestamp()`), tuyệt đối không phụ thuộc timezone của hệ điều hành.
   - Quy ước thống nhất `open_ts_utc` và `close_ts_utc = open_ts_utc + TF_SECONDS[timeframe]` (đồng bộ với mốc đóng nến của Binance).
2. **Loại bỏ nến chưa đóng & nến giả cuối tuần**:
   - Chỉ nhận các cây nến đã đóng thực sự: `close_ts_utc <= observed_at_utc` (`int(time.time())`). Nếu cây nến mới nhất có `close_ts_utc > observed_at_utc` (ví dụ `OIL/USO` poll lúc `16:00:21 UTC` trên cây nến NYSE `15:30..16:30 UTC`), phải loại bỏ khỏi danh sách trả về.
   - Với `XAU` và `OIL`: lọc bỏ các cây nến synthetic phẳng vào ngày nghỉ cuối tuần (khi thị trường Metals/NYSE đóng cửa) để không làm méo `ATR14` / `Bollinger Bands` trong `CircularBuffer` và không tính vào số nến `expiry`.
3. **Chặn trùng và lùi thời gian trong `CircularBuffer.push()` (`engine.py:293-305`)**:
   - Nếu `candle.ts < last_ts`: bỏ qua và ghi `logger.warning`.
   - Nếu `candle.ts == last_ts`: cập nhật thay thế (`self._buf[-1] = candle`) thay vì `append` tạo 2 phần tử trùng timestamp.
4. **Đồng bộ lịch poll `SchedulerLoop` (`engine.py:2599-2633`) & xử lý `XAG`**:
   - Tăng độ trễ chờ chốt nến TwelveData lên `20s` sau mốc đóng nến (tránh lấy giá chưa settle tick cuối ở `+5s..+13s`).
   - Hỗ trợ lịch đóng nến lệch phút `:30` cho `OIL` (`USO` — NYSE mở cửa `09:30..16:00 ET`), chỉ chạy `_process("OIL", tf)` khi có cây nến mới thực sự đóng (`close_ts_utc <= now_utc` và `close_ts_utc > last_processed_close_ts`).
   - Tắt hoặc đánh dấu `disabled_plan_limit` đối với `XAG` (XAG/USD bị giới hạn gói TwelveData Grow) để tránh tốn quota request lỗi mỗi giờ.
5. **Đánh dấu phân tách dữ liệu lịch sử bị lỗi TZ trong SQLite**:
   - Thêm cột `data_quality TEXT NOT NULL DEFAULT 'clean'` vào bảng `signal_tracks` (migration idempotent).
   - Đánh dấu `data_quality = 'suspect_tz'` cho các bản ghi `XAU` và `OIL` được tạo trước thời điểm triển khai bản vá Gói 1.

---

### Gói 2 (`D1, D2, D5 & WP-3`): Khôi phục Tracker sau Restart, Chống Tạo Track Trùng & MTF Tất Định
1. **Chống nhân đôi track trên cùng nến tín hiệu (`D5`)**:
   - Lưu `signal_candle_ts` (epoch đóng nến của nến sinh tín hiệu) và thiết lập ràng buộc duy nhất `UNIQUE(asset, timeframe, signal_candle_ts)` kèm `INSERT OR IGNORE` trong `SignalTracker.record_advice()`.
2. **Backfill đánh giá các nến đóng bị lỡ khi Reboot/Poll (`D1`, `D2`)**:
   - Theo dõi `last_evaluated_candle_ts` của từng track đang ở trạng thái `pending` hoặc `open`.
   - Khi khởi động (`_init_buffers()`) hoặc trong mỗi chu kỳ `_process()`, duyệt tuần tự mọi cây nến đã đóng trong buffer có `close_ts_utc > last_evaluated_candle_ts` để cập nhật fill/TP/SL/expiry cho các track đang mở.
   - Không đánh giá lại cây nến đã đánh giá trước lúc reboot, và không bắn lại thông báo `RuleEngine` trên các nến lịch sử lúc khởi động.
3. **MTF As-Of Tất Định (`WP-3`), Xử lý `mtf_agree = None` (`Q-A`) & Sửa `detect_conflict()`**:
   - Khi đánh giá khung `ref_tf` tại thời điểm quyết định `decision_ts_utc = ref_candle.close_ts_utc`, chỉ sử dụng snapshot của `other_tf` được tính từ các nến đã đóng thỏa mãn nghiêm ngặt `other_candle.close_ts_utc <= decision_ts_utc`.
   - Tại mốc hai khung `1h` và `4h` đóng cùng lúc (`12:00 UTC`), cập nhật xong buffer và indicator snapshot của cả 2 khung trước khi gọi `ConfluenceDecisionEngine.decide()`, đảm bảo kết quả bất biến theo thứ tự chạy (`1h_first == 4h_first`).
   - Trong `ConfluenceDecisionEngine.decide()` (`engine.py:1399-1404`): khi `mtf_agree is None` (khung kia `NEUTRAL` hoặc thiếu dữ liệu), áp dụng phạt `-1` vào `confidence_score` (không cho hưởng mức tự tin ngang `mtf_agree is True`).
   - Trong `ConfluenceDecisionEngine.detect_conflict()` (`engine.py:1508-1531`): lọc `relevant` theo đúng cửa sổ `CONFLICT_LOOKBACK_CANDLES = 2` cây nến gần nhất (`s.ts >= current_candle_ts - 2 * tf_sec`) và tách lịch sử `_recent_signals` theo từng `(asset, timeframe)`.

---

### Gói 3 (`D3, D4, T3`): Mô hình Khớp Lệnh (Fill Model), Kiểm tra Phía Entry, Thứ tự Intrabar & Thống kê Chuẩn
1. **Kiểm tra hợp lệ phía của `wait_pullback` (`Q-B` — `engine.py:1326-1356`)**:
   - Lệnh `BUY`: chỉ gán `entry_type = "wait_pullback"` tại `EMA20` khi `ema20 <= close` và `(close - ema20) / atr >= pullback_threshold`; nếu `ema20 > close`, chuyển sang `entry_type = "now"` tại `close` (hoặc kẹp `planned_entry = min(ema20, close)`).
   - Lệnh `SELL`: chỉ gán `entry_type = "wait_pullback"` tại `EMA20` khi `ema20 >= close` và `(ema20 - close) / atr >= pullback_threshold`; nếu `ema20 < close`, chuyển sang `entry_type = "now"` tại `close` (hoặc kẹp `planned_entry = max(ema20, close)`).
2. **Mô hình khớp lệnh `pending` → `open` (`D4` — `engine.py:1738-1755`)**:
   - `entry_type == "now"`: khớp ngay tại cây nến kế tiếp với `actual_entry = candle.open`.
   - `entry_type == "wait_pullback"` (Limit Order):
     - `BUY Limit`: khớp khi `candle.low <= planned_entry` với giá khớp `actual_entry = min(planned_entry, candle.open)`.
     - `SELL Limit`: khớp khi `candle.high >= planned_entry` với giá khớp `actual_entry = max(planned_entry, candle.open)`.
3. **Thứ tự đánh giá Intrabar, Gap qua SL & Đếm nến Expiry thực tế (`D3`, `V3` — `engine.py:1700-1823`)**:
   - Tính hạn `pending` (`5` nến) và `open` (`72` nến `1h` / `18` nến `4h`) theo **số cây nến giao dịch thực sự đóng** sau khi tạo/fill, thay vì đồng hồ tường.
   - Trên cây nến thứ 72 đạt ngưỡng expiry, **kiểm tra chạm SL / TP trước**, chỉ đóng `expired` theo `candle.close` nếu cây nến đó không chạm SL hay TP.
   - Khi chạm SL mà giá mở cửa nhảy gap vượt qua SL, tính giá thoát thực tế tại `min(stop_loss, candle.open)` (cho `BUY`) hoặc `max(stop_loss, candle.open)` (cho `SELL`) thay vì kẹp cứng `-1.0R`.
   - Khi 1 cây nến chạm đồng thời cả SL và TP (`same_bar_ambiguous = 1`), xử lý mặc định theo hướng bảo thủ (`conservative` / SL-first) và ghi nhận đầy đủ dữ liệu để tính cả cận `conservative` lẫn `optimistic`.
4. **Chuẩn hóa mẫu số và chỉ số trong `get_performance_summary()` (`T3` — `engine.py:1945-2045`)**:
   - Mặc định chỉ thống kê trên các bản ghi có `data_quality = 'clean'`.
   - Tách riêng `pending_expired_count` (`status = 'expired' AND actual_entry IS NULL` — lệnh chờ không khớp bị hủy) khỏi mẫu số `closed_count` (chỉ gồm các lệnh đã khớp `actual_entry IS NOT NULL` và đã đóng).
   - Xuất đầy đủ: `raw_win_rate`, `raw_expectancy_r`, `conservative_win_rate`, `conservative_expectancy_r` (SL-first cho nến ambiguous), `optimistic_win_rate`, `optimistic_expectancy_r` (TP-first cho nến ambiguous), `ambiguous_count`, `ambiguous_rate_pct`.

---

### Gói 4 (`WP-DISCORD` & `Q1`): Thay thế Telegram bằng Discord Webhook & Đánh giá Hình học TP/SL
1. **Thay thế Telegram bằng Discord Webhook (`WP-DISCORD`)**:
   - Thay `TelegramNotifier` bằng `DiscordNotifier` gửi HTTP POST JSON payload tới `DISCORD_WEBHOOK_URL` (xử lý mã `200/204`, retry khi gặp `429 Too Many Requests` theo `retry_after`, timeout 10s).
   - Redact `DISCORD_WEBHOOK_URL` trong mọi log, exception và response `/api/config` (`GET /api/config` chỉ trả trạng thái boolean `discord_configured: true/false`).
   - Giữ nguyên cơ chế chống spam (`alert_cooldown_minutes`, `dedup_window_seconds`) và bảng/bộ nhớ `alert_history`.
2. **Đánh giá so sánh hình học TP/SL (`Q1` — chỉ mở khóa sau khi Gói 1–3 hoàn tất)**:
   - Dùng bộ fixture nến đóng chuẩn UTC và mô hình khớp Gói 3 để so sánh công bằng giữa cấu hình hiện tại (`SL = 1.5·ATR`, `TP1 = 2.0·ATR`, `TP2 = 3.0·ATR`) và các phương án thay thế trên cùng mẫu số `closed_count`, cùng chính sách gap và nến ambiguous.

---

## Tiêu chí hoàn thành (Definition of Done)
- Toàn bộ yêu cầu của Gói 1, Gói 2, Gói 3 (và Gói 4 khi được chỉ định thực thi) được cài đặt sạch, không để lại `TODO` hay placeholder.
- Bổ sung đầy đủ Unit Tests trong `test_engine.py` cho từng hạng mục:
  - Parse UTC độc lập với `TZ` của OS và lọc bỏ 100% nến có `close_ts_utc > observed_at_utc`.
  - `CircularBuffer.push()` chống trùng/lùi timestamp.
  - Khởi động lại (`_init_buffers()`) idempotent không nhân đôi track (`UNIQUE(asset, timeframe, signal_candle_ts)`) và backfill đủ các nến bị lỡ cho track đang mở.
  - Ba ca MTF (`Before`, `Simultaneous`, `After / Already-Open Excluded`) đạt bất biến thứ tự (`1h_first == 4h_first`) và không rò rỉ dữ liệu tương lai.
  - Kiểm tra phía `wait_pullback`, khớp lệnh Limit/Market có gap `open`, ưu tiên SL/TP trước `expiry` trên nến thứ 72, tách `pending_expired_count` khỏi mẫu số `expectancy_r`, và xuất đủ `raw_*`, `conservative_*`, `optimistic_*`, `ambiguous_rate_pct`.
  - `DiscordNotifier` hoạt động chuẩn với mock HTTP (`204`, `429`, timeout) và không lộ webhook URL.
- Toàn bộ test suite (`python -m pytest -q`) pass 100%, không làm hỏng 89 tests regression hiện có.
- Báo cáo trung thực, đầy đủ bằng chứng (lệnh chạy, output test, file/dòng thay đổi) trong `handoff/REPORT.md`.

---

## Ràng buộc / Không được làm
- **TUYỆT ĐỐI KHÔNG** sửa các file khung kiểm soát: `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`.
- **TUYỆT ĐỐI KHÔNG** đọc, in, log hoặc commit nội dung `.env` hay bất kỳ secret thật nào (`TWELVEDATA_API_KEY`, `TELEGRAM_TOKEN`, `DISCORD_WEBHOOK_URL`, `ADMIN_TOKEN`, `SFTP_PASSWORD`).
- Không chạy lệnh phá hủy (`rm -rf`, xóa DB production, `git push --force`, `git push`).
- Không tự ý ghi `VERDICT: APPROVED` (quyền duyệt thuộc về Auditor trong `handoff/AUDIT.md`).
- Giữ nguyên kiến trúc Monolith bất đồng bộ gọn nhẹ trong `engine.py`, không thêm dependency ngoài `requirements.txt` nếu không thật sự cần thiết.

---

## Ghi chú về stack, lệnh chạy test/build
- **Ngôn ngữ & Runtime**: Python 3.11+, `asyncio`, `aiohttp`, `sqlite3` (WAL mode), `pytest`, `pytest-asyncio`.
- **File mã nguồn chính**:
  - `engine.py` (core engine, fetchers, indicators, confluence decision, signal tracker, notifier, web server).
  - `test_engine.py` (bộ kiểm thử unit & integration).
  - `x5dca_simulation.py` (module mô phỏng chiến lược DCA).
- **Lệnh kiểm tra bắt buộc trước khi nộp `handoff/REPORT.md`**:
  ```bash
  python -m pytest -q
  git status --porcelain
  git diff --stat
  ```

---

## Quy tắc Chốt Vòng & Phân loại Mức độ Lỗi (Convergence & Severity Rules)

### 1. Bảng phân loại bắt buộc cho Auditor (Severity Rubric)
- **Blocker**: Crash runtime, lỗi cú pháp/import, làm fail bộ test hiện có, mất dữ liệu SQLite, lộ secret/webhook thật, hoặc lỗ hổng bảo mật thực tế (SSRF/injection/auth bypass).
- **Major (chặn `APPROVED`)**: Chỉ áp dụng khi vi phạm **trực tiếp một yêu cầu được nêu tường minh** trong mục *Yêu cầu chi tiết* hoặc *Definition of Done* của `TASK.md`, hoặc gây regression trực tiếp từ diff của vòng vừa sửa.
- **Minor (KHÔNG chặn `APPROVED`)**: Mọi edge-case suy biến bậc cao không được nêu trong `TASK.md` — bao gồm: tổ hợp nhiều sự cố xảy ra đồng thời (ví dụ: outage >300 nến + nguồn cắt cụt đầu cửa sổ + DB chỉ còn track đã đóng + lỗi ghi đĩa), hot-reload cấu hình giữa lúc HTTP 429 đang chờ, tối ưu hóa cấu trúc code/docstring, hoặc khác biệt phụ giữa môi trường chạy thực tế với môi trường mock RAM. Các mục này ghi vào phần `Minor` làm backlog cho phase sau, **KHÔNG gắn nhãn `Major`**.

### 2. Quy tắc Đóng băng Phạm vi (Scope Freeze & Anti Ping-Pong)
- **Đóng băng phát hiện mới từ Round chốt**: Khi hệ thống đã đạt 0 Blocker và toàn bộ checklist *Definition of Done* đã có test pass 100%, Auditor chỉ được phép:
  1. Xác minh các mục `Major` của vòng ngay trước đã được sửa đúng chưa (`git diff HEAD~1..HEAD`).
  2. Kiểm tra regression trên bộ test suite (`pytest`) và `git diff --check`.
  3. **Cấm mở rộng điều tra/tự thiết kế kịch bản fuzz tổ hợp mới** nằm ngoài phạm vi *Definition of Done* để tiếp tục từ chối `APPROVED`.
- **Giới hạn Non-Goals (Ngoài phạm vi Task này)**:
  - Không yêu cầu hồi tố tạo track mới cho giai đoạn downtime kéo dài khi không còn track đang mở trong DB (chỉ yêu cầu backfill cho các track đang ở trạng thái `pending`/`open` theo đúng mục Gói 2.2).
  - Không yêu cầu đảm bảo tính tương đương bit-for-bit giữa `restart` / `reload` / `poll` khi nguồn dữ liệu bên thứ ba trả về cửa sổ lịch sử bị cắt ngang bất thường (chỉ yêu cầu không ghi đè sai checkpoint và không crash).
  - Không thêm tính năng hoặc cơ chế retry phân tán phức tạp hơn yêu cầu cơ bản của Gói 4 (`200/204`, `429` theo `retry_after`, timeout `10s`, redact URL, cooldown/dedup).

### 3. Quy tắc Dừng & Chuyển cấp (Hard Stop)
- Sau khi áp dụng quy tắc này, nếu Auditor không còn `Blocker` và không còn `Major` thuộc phạm vi `Definition of Done`, bắt buộc xuất `VERDICT: APPROVED`.
- Nếu còn tranh chấp ở các trường hợp biên ngoài đặc tả sau tối đa **2 vòng**, dừng vòng lặp tự động và ghi ngắn gọn phương án đánh đổi để Human CTO chốt cuối cùng.
