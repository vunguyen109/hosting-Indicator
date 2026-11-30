# REPORT (Executor) — Task 4 Round 2 (Yahoo Finance Commodities)

## Đã làm
- **Blocker (`[engine.py:5980]` — Timestamp không hữu hạn gây `OverflowError`)**:
  - Sửa `YahooFinanceFetcher._parse_and_filter_1h_bars()` kiểm tra `raw_ts is None or isinstance(raw_ts, bool)`, ép `ts_f = float(raw_ts)`, yêu cầu `math.isfinite(ts_f)` và `ts_f.is_integer()`, và bắt `(TypeError, ValueError, OverflowError)` theo từng dòng để bỏ qua dòng lỗi (`1e309`) mà không làm hỏng phần còn lại hay dừng `_init_buffers()`/`run()`.
- **Major 1 (`[engine.py:10772, 11496]` `[R2]` — Đồng bộ cuối tuần CME cho `XAG`, `WTI`, `BRENT`)**:
  - Cập nhật `_expected_co_closing_tfs()` (`engine.py:10786`), `_process_portfolio_close()` nhánh hủy batch đóng cửa (`engine.py:11607`), và `_filter_contiguous_candles()` kiểm tra `suspect_tz` (`engine.py:9916`) từ `asset == "XAU"` sang `asset in _CME_WEEKEND_CLOSED_ASSETS`. Tại mốc `00:00 UTC` thứ Bảy, cả 4 mã (`XAU`, `XAG`, `WTI`, `BRENT`) trả `["4h"]`, không kẹt chờ nến `1h` đã đóng phiên.
- **Major 2 (`[engine.py:11404]` `[R2 / Bất biến 3]` — Không để Yahoo chậm chặn nguồn khỏe & chống ghi trùng)**:
  - Tách luồng fetch trong `_process_portfolio_close()` (`engine.py:11351-11517`): chạy fetch song song nhưng khi có nguồn không phải Yahoo (`BTC`, `ETH`, `XAU`), sau khi các nguồn chính xong và hết cửa sổ ân hạn ngắn (`_portfolio_yahoo_grace_seconds = 0.05`), các asset Yahoo chưa trả kết quả được chuyển sang background `_finalize_late_yahoo_fetch()` (`_background_yahoo_tasks` + `_inflight_yahoo_assets`), còn `BTC`/`ETH`/`XAU` đi thẳng qua staging/replay và tiến checkpoint ngay.
  - Bảo vệ pha Stage + Phase 2 replay bằng `self._get_portfolio_apply_lock()` và chuẩn hóa luồng apply `_prefetched` qua `_filter_contiguous_candles` để dữ liệu Yahoo về muộn không bao giờ ghi trùng hoặc xung đột. Giải phóng `_background_yahoo_tasks` sạch sẽ trong `run()` `finally:`.
- **Major 3 (`[engine.py:6062]` `[R1]` — Backfill `4h` giữa bucket làm lệch OHLCV)**:
  - Trong `YahooFinanceFetcher.fetch_candles()`, căn lùi `period1` về mốc mở của bucket `tf_sec` (`aligned_p1 = max(1, ((int(start_ts_utc) - 1) // tf_sec) * tf_sec)`) trước khi tổng hợp `1h -> 4h` rồi mới lọc `c.ts >= start_ts_utc` và `[:limit]`, đảm bảo OHLCV `4h` khớp tuyệt đối dù `start_ts_utc` nằm giữa bucket.
- **Major 4 (`[engine.py:5989, 6010]` `[R1]` — Volume `null`/thiếu/âm)**:
  - Sửa `_parse_and_filter_1h_bars()` yêu cầu `volume` hiện diện, không phải `bool`, `math.isfinite(v)` và `v >= 0.0`; loại bỏ dòng có volume `null`, thiếu hoặc âm thay vì ép về `0.0`, giữ nguyên `0.0` thực cho bộ lọc nến phẳng cuối tuần.
- **Major 5 (`[test_engine.py:12125]` `[R4]` — Test fallback Yahoo đủ cả `429` và `500` + hồi quy Blocker + Major 1..4)**:
  - Cập nhật `test_host_fallback_on_429_and_lock_serialization` chạy kiểm thử `TestServer` cho cả `429` và `500`, xác nhận thứ tự gọi `["h1", "h2", "h1", "h2"]`.
  - Bổ sung `test_blocker_non_finite_timestamp_and_major4_strict_volume_validation` (gồm cả startup `IndicatorOrchestrator.run()` với `1e309`), `test_major3_4h_backfill_mid_bucket_start_ts_matches_full_ohlcv`, `test_major1_cme_weekend_co_closing_tfs_and_saturday_0000_utc_sync` (cả startup/trim & poll), và `test_major2_slow_yahoo_fetch_never_blocks_btc_and_prevents_duplicate_late_writes`.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát toàn bộ vị trí `asset == "XAU"` trong `engine.py`: tất cả kiểm tra đóng cửa cuối tuần CME đều đã hợp nhất qua `_CME_WEEKEND_CLOSED_ASSETS`.
- Đã chạy đầy đủ Pre-Audit Gate sau lần sửa cuối.

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_commodities_yahoo_r2.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`: **242 passed in 84.60s**.
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed in 0.03s**.
- `git diff --check -- engine.py test_engine.py`: thoát mã **0**.

## Chưa làm / hạn chế / chưa test
- Không gọi mạng Yahoo Finance thật trong test tự động (`Non-Goals`); toàn bộ dùng `aiohttp.test_utils.TestServer`.

## Câu hỏi cho người giám sát
- Không có.
