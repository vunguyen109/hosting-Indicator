# TASK — Yahoo Finance Commodities (`XAG`, `WTI`, `BRENT`)

## Mục tiêu & Phạm vi
- Bật lại theo dõi **Bạc (`XAG`)** và thay thế hoàn toàn mã tạm **`OIL` (`USO`)** bằng 2 mã dầu thô chuẩn **`WTI`** và **`BRENT`** sử dụng **Yahoo Finance Chart API v8** miễn phí (`SI=F`, `CL=F`, `BZ=F`), không cần API key và không cài thêm thư viện ngoài `aiohttp==3.9.5`.
- Giữ nguyên **TwelveData** cho **`XAU/USD`** và **Binance** cho **`BTC`**, **`ETH`**, đồng thời bảo toàn nguyên vẹn schema và dữ liệu lịch sử `OIL` đã ghi trong SQLite để đối chiếu.

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Minimal Dependency Footprint**: Chỉ sử dụng `aiohttp` và thư viện chuẩn Python; tuyệt đối không thêm `yfinance`, `pandas`, `numpy` hay sửa `requirements.txt`.
2. **Unified Candle Boundaries (`UTC`)**: Mọi nến từ `YahooFinanceFetcher` (`1h` và `4h`) phải tuân thủ chuẩn UTC (`close_ts_utc = open_ts_utc + TF_SECONDS[interval]`, `ts == close_ts_utc`), loại bỏ bar `null`/NaN, bar chưa đóng (`close_ts > observed_at_utc`), bar đóng lệch giờ (`open_ts % 3600 != 0`), và bar phẳng cuối tuần (`o == h == l == c` với `v == 0`).
3. **Single Source of Truth & Concurrency Safety**: `YahooFinanceFetcher` dùng `asyncio.Lock` + throttle không chặn event loop, xoay fallback host (`query1.finance.yahoo.com` → `query2.finance.yahoo.com`), không để lỗi Yahoo làm ảnh hưởng lịch chạy hoặc dữ liệu của `BTC`, `ETH`, `XAU`.
4. **Backward Compatibility của SQLite & Config**: Không sửa schema SQLite, không xóa dữ liệu `OIL` cũ; giữ tương thích nhãn hiển thị `OIL` trong UI lịch sử và giữ helper lịch NYSE `OIL` cho track cũ nếu cần.

---

## Yêu cầu chi tiết
- **`[R1]` Thêm `YahooFinanceFetcher` & Cập nhật `CONFIG["assets"]` (`engine.py`)**:
  - Thêm `YahooFinanceFetcher` (`aiohttp`, không cần API key, `INTERVAL_MAP = {"1h": "60m", "4h": "60m"}` — không hỗ trợ `15m`):
    - Gọi Chart v8 `query1` trước, fallback sang `query2` khi gặp HTTP `429`, `5xx` hoặc lỗi kết nối; ghi log lỗi qua `redact()`.
    - Fetch nến `60m` (dùng `period1`/`period2` khi `start_ts_utc` trong vòng 58 ngày gần `observed_at_utc`, hoặc `range=60d` khi backfill/`4h`/`limit > 80`, còn lại `range=5d`).
    - Lọc `null`/non-finite/`<= 0`, lọc bar lệch giờ (`open_ts % 3600 != 0`), bar chưa đóng (`open_ts + 3600 > observed_at_utc`), và bar phẳng cuối tuần (`not _xau_interval_intersects_session` và `o == h == l == c` và `v == 0.0`).
    - Resample `1h -> 4h` chuẩn UTC (`bucket_open = (open_ts // 14400) * 14400`, chỉ phát hành bucket đã đóng `bucket_close <= observed_at_utc`, `O=first, H=max, L=min, C=last, V=sum`).
  - Trong `CONFIG["assets"]`:
    - Bật `"XAG"`: `"source": "yahoo"`, `"symbol": "SI=F"`, `"timeframes": ["1h", "4h"]`, `"enabled": True` (gỡ `"disabled_reason"`).
    - Gỡ `"OIL"` (`USO`) khỏi `CONFIG["assets"]`, thay bằng `"WTI"` (`"source": "yahoo"`, `"symbol": "CL=F"`, `"enabled": True`) và `"BRENT"` (`"source": "yahoo"`, `"symbol": "BZ=F"`, `"enabled": True`).
    - Thêm `"yahoo_poll_offset_seconds": 20` trong `CONFIG`.

- **`[R2]` Orchestrator Routing, Settle Delay & Lịch Phiên Hàng hóa (`engine.py`)**:
  - Khởi tạo `self._yahoo = YahooFinanceFetcher(self._session)` trong `_init_session()` và định tuyến `src == "yahoo"` trong `_fetch()`.
  - Áp dụng settle offset `yahoo_poll_offset_seconds` (20s) trong `_effective_observed_ts()`, `_next_asset_schedule()`, `_asset_loop()`, và coi `"yahoo"` là sparse source như `"twelvedata"` trong `_fetch_from_checkpoint()`.
  - Áp dụng lịch đóng cửa cuối tuần CME/Metals (`Fri 22:00 UTC -> Sun 22:00 UTC` via `_is_xau_weekend_closed_close_ts`) thống nhất cho nhóm `_CME_WEEKEND_CLOSED_ASSETS = frozenset({"XAU", "XAG", "WTI", "BRENT"})` trong `_expected_next_session_close_ts()`, `_count_session_bars_between()`, `_next_asset_schedule()`, và `_portfolio_scheduler_loop()`.
  - Endpoint `POST /api/config` khi cập nhật TwelveData key chỉ reload các asset `twelvedata` đang `enabled=True` (vd `XAU`).

- **`[R3]` Cập nhật Web Dashboard UI (`HTML_DASHBOARD` trong `engine.py`)**:
  - Cập nhật tab chọn tài sản và thanh filter Performance: thay `OIL (USO)` bằng `WTI` (`🛢️ Dầu WTI (WTI)`) và `BRENT` (`🛢️ Dầu Brent (BRENT)`), giữ `XAG` (`⚪ Bạc (XAG)`).
  - Cập nhật fallback list `['BTC', 'ETH', 'XAU', 'XAG', 'WTI', 'BRENT']`, bảng chỉ báo `ASSET_TABLE_NAMES`, và `ASSET_LABELS` (vẫn giữ khóa `'OIL'` fallback để hiển thị track cũ trong lịch sử).
  - Cập nhật nhãn form TwelveData API Key thành `(Cho Vàng XAU)`.

- **`[R4]` Unit & Integration Tests (`test_engine.py`)**:
  - Cập nhật các test cấu hình/UI đang assert `XAG` tắt hoặc `OIL` trong `CONFIG["assets"]`.
  - Bổ sung `TestYahooFinanceCommodities` kiểm chứng qua `aiohttp.test_utils.TestServer`: parse nến `1h`, resample `4h` UTC, lọc bar `null`/chưa đóng/`:30`/cuối tuần phẳng, fallback `query1 -> query2` khi HTTP `429`/`500`, `asyncio.Lock` serialize + throttle, định tuyến + settle + lịch cuối tuần của `IndicatorOrchestrator` cho `XAG`, `WTI`, `BRENT`, và chạy `ConfluenceDecisionEngine.decide()` cho cả 3 mã.

---

## Ngoài phạm vi (Non-Goals)
- Không thay đổi công thức `X5-DCA`, `SignalOutcomeTracker`, `DiscordNotifier`, hay schema SQLite.
- Không gọi mạng Yahoo Finance thật trong test tự động (toàn bộ dùng `TestServer` mock).
- Không chuyển `XAU` sang Yahoo Finance trong task này (giữ `TwelveData` cho `XAU`).

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] `[R1]..[R4]` hoàn tất sạch, không để lại `TODO` hay placeholder.
- [ ] Toàn bộ test suite (`python -m pytest -q`, `python -m pytest test_x5dca_simulation.py -q`) pass 100% và `git diff --check` thoát mã `0`.
- [ ] Báo cáo trung thực bằng chứng chạy test trong `handoff/REPORT.md`.

---

## Ràng buộc an toàn
- **TUYỆT ĐỐI KHÔNG** sửa `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`, `PROJECT_ARCHITECTURE.md`.
- **TUYỆT ĐỐI KHÔNG** đọc, in, log hoặc commit `.env` hay secret thật. Không chạy lệnh phá hủy hoặc `git push`.

---

## Chính sách Hội tụ (Convergence & Severity Policy)
- Áp dụng **Severity Rubric** và **Two-Phase Audit (`DISCOVERY` → `CONVERGENCE`)** trong `AGENTS.md`.
- Mọi edge-case tổ hợp nằm ngoài `[R1]..[R4]` và `Acceptance Matrix` đưa vào **Deferred Backlog**, không gắn nhãn `Major`.
