# REPORT (Executor)

## Đã làm
Khắc phục trọn bộ 7 mục `Major` và 1 mục `Minor` từ `handoff/AUDIT.md` (Vòng 1):

- **Major 1 (`[engine.py:3474]` + peer paths `backfill_active_tracks` / `_process_portfolio_close`)**:
  - `SignalOutcomeTracker.backfill_active_tracks()` tích lũy toàn bộ sự kiện đã commit qua từng nến vào `self._last_lifecycle_events` thay vì xóa trắng.
  - Thêm `IndicatorOrchestrator._dispatch_live_tracker_events()` lọc từng sự kiện với điều kiện `int(ev["candle_ts"]) > self._startup_history_cutoff_ts.get((asset, tf), 0)` và áp dụng đồng bộ trên các nhánh live `backfill_active_tracks()` trong `_process_portfolio_close` (`not new_closed`, `older_bars`, và `unsynced_live` khi thiếu nến co-closing 4h).
  - Nhánh replay startup (`_replay_synced_and_backfill_portfolio`) tiếp tục gọi `_consume_tracker_lifecycle_events()` để dọn sạch im lặng, không phát cảnh báo lịch sử.
- **Major 2 (`[engine.py:11104]` `_pending_advice_inserts` recovery)**:
  - Tách helper SSOT `IndicatorOrchestrator._create_track_and_dispatch_advice()` dùng chung tại cả nhánh thử lại `_pending_advice_inserts` lẫn nhánh chính Pass 3b, gọi `dispatch_advice_alert` với timestamp khuyến nghị gốc và cùng điều kiện startup cutoff.
- **Major 3 (`[engine.py:5104]` `DiscordNotifier` 4-tuple dedup cho X5 alerts)**:
  - `DiscordNotifier._is_suppressed()`, `dispatch_signal()`, và `IndicatorOrchestrator._is_stream_or_key_busy()` với `X5DCA_ALERT_SIGNAL_TYPES` chỉ chống trùng theo đủ 4 thành phần `(asset, tf, event_type, candle_ts)`. Hai sự kiện `DCA_FILLED` ở hai nến khác nhau (8200 vs 11800) gửi cách nhau 1s đều được giao `delivered`, còn bản phát lại cùng `candle_ts` bị chặn `dedup_candle`.
- **Major 4 (`[engine.py:3860,3893]` `DCA_FILLED` cùng nến với TP1)**:
  - Lưu `pre_margin_balance` và `pre_total_dca_margin` trước `sim.step_candle()`; trích `NewAvg` trực tiếp từ log `DCA_FILLED:` và tính `dca_margin_balance = pre_margin_balance + (pos.ledger.total_dca_margin_added - pre_total_dca_margin)` để phản ánh đúng số dư tại thời điểm khớp DCA (18.75 USDT thay vì 11.25 USDT sau khi TP1 đóng 40%).
- **Major 5 (`[engine.py:7918,8480]` Không ghi đè KPI bộ lọc bằng snapshot toàn danh mục)**:
  - Tách `renderAccountWalletSummary()` (chỉ cập nhật Total Equity & Free Cash toàn tài khoản từ `/api/snapshot` và `/api/performance`) khỏi `renderFilteredPerfWalletKpis()` (cập nhật Net PnL, Avg ROI Margin, Liquidated Count, Pending Expired chỉ từ dữ liệu `/api/performance` theo bộ lọc đang chọn).
- **Major 6 (`[engine.py:8735]` Cột Avg Entry cho lệnh chưa khớp)**:
  - Cột **Avg Entry** chỉ đọc `avg_entry` / `actual_entry`; với `pending_entry` hoặc lệnh chưa từng khớp (`avg_entry == null`, `actual_entry == null`) hiển thị `--` kèm nhãn phụ riêng `Dự kiến: $...`.
- **Major 7 (`[engine.py:7699]` Marker `ADVICE_BUY`/`ADVICE_SELL` và lọc lifecycle khỏi mũi tên chart)**:
  - Loại trừ `DCA_FILLED`, `BREAKEVEN_SL_ACTIVATED`, `LIQUIDATED` khỏi `candleSeries.setMarkers()`, và ánh xạ tường minh `ADVICE_BUY` -> mũi tên xanh `arrowUp` `belowBar` (`'Khuyến nghị BUY'`), `ADVICE_SELL` -> mũi tên đỏ `arrowDown` `aboveBar` (`'Khuyến nghị SELL'`).
- **Minor (`[test_engine.py:10965]` & Regression tests Vòng 2)**:
  - Kiểm tra trực tiếp `embeds[0].fields` cho cả 3 HTTP payloads mà `TestServer` nhận qua HTTP (`DCA_FILLED` $84.0168 / $96.3347 / 18.7500 USDT, `BREAKEVEN_SL_ACTIVATED`, `LIQUIDATED`).
  - Thêm `test_round2_audit_fixes_regression` kiểm chứng cả 7 kịch bản Vòng 1.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ toàn bộ 5 điểm gọi `process_closed_candle()` / `backfill_active_tracks()` trong live `_process_portfolio_close` và startup replay `_replay_synced_and_backfill_portfolio`.
- Rà soát đồng bộ `_pending_advice_inserts` và Pass 3b dùng chung `_create_track_and_dispatch_advice()`.
- Rà soát đồng bộ khóa 4 thành phần giữa `DiscordNotifier` và `IndicatorOrchestrator._is_stream_or_key_busy()`.
- Kiểm thử JS dashboard trực tiếp qua `node` với mock DOM (`Node DOM check ALL PASSED!`).
- Đã pass Pre-Audit Gate (`python -m pytest -q`: `227 passed`; `python -m pytest test_x5dca_simulation.py -q`: `13 passed`; `git diff --check -- engine.py test_engine.py`: thoát mã `0`).

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_x5dca_ui_r2.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest test_engine.py -k TestX5DcaUiAndDiscordAlerts -q`: **6 passed** (1.53s).
- `node -` (JS syntax + mock DOM check trên HTML_DASHBOARD): **Node DOM check ALL PASSED!**.
- `python -m pytest -q`: **227 passed** (74.13s).
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed** (0.06s).
- `git diff --check -- engine.py test_engine.py`: thoát mã **0**.

## Chưa làm / hạn chế / chưa test
- Không chạy UI trên trình duyệt thực hay gọi API thật tới Discord/Binance/TwelveData (tuân thủ `Non-Goals`).

## Câu hỏi cho người giám sát
- Không có.
