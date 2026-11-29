# REPORT (Executor) — Task 4 Round 1 (Yahoo Finance Commodities)

## Đã làm
- **`[R1]` `YahooFinanceFetcher` & Cập nhật `CONFIG["assets"]` (`engine.py`)**:
  - Thêm `YahooFinanceFetcher` (`engine.py:5919-6120`) thuần `aiohttp` (không cần API key, giữ nguyên `requirements.txt`):
    - `INTERVAL_MAP = {"1h": "60m", "4h": "60m"}` (không chứa `15m`).
    - Lazy `asyncio.Lock` + throttle `min_gap` + `User-Agent`, tự động fallback `query1.finance.yahoo.com` → `query2.finance.yahoo.com` khi gặp HTTP `429`/lỗi/exception, log qua `redact()`.
    - `_parse_and_filter_1h_bars()` chuẩn UTC (`ts = close_ts_utc = open_ts_utc + 3600`), lọc bar `null`/NaN/`<= 0`, bar đóng lệch giờ (`open_ts % 3600 != 0`, vd `:30` early-close), bar chưa đóng (`close_ts > obs_ts`), và bar phẳng cuối tuần (`not _xau_interval_intersects_session` và `o == h == l == c` và `v == 0`).
    - `_resample_1h_to_4h()` tổng hợp bucket 4 giờ chuẩn UTC (`(open_ts // 14400) * 14400`), bỏ bucket chưa đóng (`bucket_close > obs_ts`), hỗ trợ `start_ts_utc` pagination + `range=60d`/`5d`.
  - Cập nhật `CONFIG["assets"]` (`engine.py:283-305`): bật `XAG` (`source: "yahoo"`, `symbol: "SI=F"`, gỡ `disabled_reason`), gỡ `OIL` (`USO`), thay bằng `WTI` (`source: "yahoo"`, `symbol: "CL=F"`) và `BRENT` (`source: "yahoo"`, `symbol: "BZ=F"`). Thêm `"yahoo_poll_offset_seconds": 20`.
- **`[R2]` Orchestrator Routing, Settle Delay & Lịch phiên (`engine.py`)**:
  - Tách `_CME_WEEKEND_CLOSED_ASSETS = frozenset({"XAU", "XAG", "WTI", "BRENT"})` và `_poll_offset_for_cfg(cfg)` (`engine.py:5901-5916`) làm Single Source of Truth.
  - Khởi tạo `self._yahoo = YahooFinanceFetcher(self._session)` trong `_init_session()`, định tuyến `src == "yahoo"` trong `_fetch()`, áp dụng settle delay `20s` trong `_effective_observed_ts()`, `_next_asset_schedule()`, `_asset_loop()`, và đặt `is_sparse_src` cho `("twelvedata", "yahoo")` trong `_fetch_from_checkpoint()`.
  - Áp dụng bỏ qua đóng cửa cuối tuần `Fri 22:00 UTC -> Sun 22:00 UTC` đồng bộ cho `_CME_WEEKEND_CLOSED_ASSETS` trong `_count_session_bars_between()`, `_expected_next_session_close_ts()`, `_next_asset_schedule()`, `_portfolio_scheduler_loop()`, `_asset_scheduler_loop()`, đồng thời giữ nguyên helper/nhánh `OIL` legacy cho dữ liệu SQLite cũ.
  - `POST /api/config` (`engine.py:9561-9569`) khi cập nhật TwelveData key chỉ reload các asset `twelvedata` đang `enabled=True` (vd `["XAU"]`).
- **`[R3]` Web Dashboard UI (`HTML_DASHBOARD` trong `engine.py`)**:
  - Cập nhật tab tài sản & filter Performance (`XAG`, `WTI`, `BRENT`), fallback danh sách asset, `ASSET_TABLE_NAMES`, `ASSET_LABELS` (giữ `'OIL'` fallback cho lịch sử SQLite), và nhãn TwelveData key `(Cho Vàng XAU)`.
- **`[R4]` Unit & Integration Tests (`test_engine.py`)**:
  - Cập nhật `test_4h_timeframe_integration`, `test_15m_key_still_present_in_schema`, `test_config_contains_eth_and_xag`, `test_html_dashboard_contains_eth_and_xag_and_no_undefined`, `test_wp2_scheduler_oil_phase_offset_xag_disabled_and_data_quality_migration`.
  - Thêm `TestYahooFinanceCommodities` kiểm chứng qua `aiohttp.test_utils.TestServer`: `INTERVAL_MAP` (không có `15m`), parse `1h` + resample `4h` UTC + lọc `null`/unclosed/`:30`/weekend-flat, fallback `host1 -> host2` khi HTTP 429, `asyncio.Lock` serialize, Orchestrator routing/settle/weekend-skip/reload, và `ConfluenceDecisionEngine.decide()` cho `XAG`, `WTI`, `BRENT`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã đồng bộ hóa `_poll_offset_for_cfg`, `_CME_WEEKEND_CLOSED_ASSETS`, và giữ nguyên nhánh `OIL` cũ cho lịch sử DB + các test NYSE legacy.

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_commodities_yahoo_r1.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **238 passed in 66.64s**.
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed in 0.03s**.
- `git diff --check -- engine.py test_engine.py`: thoát mã **0**.

## Chưa làm / hạn chế / chưa test
- Không gọi live API Yahoo Finance trong `pytest` (toàn bộ qua `TestServer` mock); trước đó đã probe thực tế `SI=F`, `CL=F`, `BZ=F` trả về 1.422 nến `60m` (60d).
- Chưa chạy Codex Auditor Round 1 vì Codex CLI đang hết quota cho tới 2:03 PM.

## Câu hỏi cho người giám sát
- Không có.
