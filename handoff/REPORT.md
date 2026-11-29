# REPORT (Executor)

## Đã làm
Khắc phục trọn bộ 2 mục `Major` và 1 mục `Minor` từ `handoff/AUDIT.md` (Vòng 2):

- **Major 1 (`[engine.py:11175,11185,11342]` Mất cảnh báo đã commit khi nến sau trong cùng lượt backfill ghi lỗi SQLite)**:
  - Trên cả 3 nhánh gọi `backfill_active_tracks()` trong luồng live `_process_portfolio_close()` (`not new_closed`, `older_bars`, và `unsynced_live`), luôn gọi `self._dispatch_live_tracker_events()` ngay sau `backfill_active_tracks(...)` trước khi kiểm tra `last_backfill_ok` để halt/continue. Vì `backfill_active_tracks()` chỉ gom những sự kiện của các nến đã commit SQLite thành công vào `_last_lifecycle_events`, cảnh báo của nến thành công đầu không bị mất khi nến sau gặp lỗi ghi DB, và cơ chế dừng + thử lại nến lỗi ở poll sau vẫn giữ nguyên.
- **Major 2 (`[engine.py:8474]` Phản hồi `/api/performance` đến muộn ghi đè KPI bộ lọc đang chọn)**:
  - Thêm biến đếm đơn điệu `perfFetchSeq`; đặt `const reqSeq = ++perfFetchSeq;` trước `await fetch(...)`, reset `cachedPerfJsonStr = ''` trong `setPerfFilter()`, và kiểm tra `if (reqSeq !== perfFetchSeq) return;` cả trước và sau `await res.json()`. Nhờ đó mọi phản hồi cũ đến muộn từ `/api/performance` không bao giờ ghi đè `cachedPerfJsonStr` hay giao diện bộ lọc mới nhất.
- **Minor (`[engine.py:7972]` Nhãn tin cậy & mô tả X5-DCA trong Signals Feed)**:
  - Bổ sung nhánh hiển thị riêng cho `DCA_FILLED`, `BREAKEVEN_SL_ACTIVATED`, `LIQUIDATED` và `ADVICE_BUY`/`ADVICE_SELL` (đọc đúng mức độ tin cậy `Cao` / `Trung bình` từ message hoặc nhãn riêng thay vì mặc định `"ĐỘ TIN CẬY: VỪA"`).
- **Regression Test (`[test_engine.py]` `test_round3_audit_fixes_regression`)**:
  - Kiểm tra kịch bản `XAU/1h` gồm nến `t_dca` commit `DCA_FILLED` + nến `t_fail` giả lập fail `_save_track` trong cùng lô backfill rồi recover ở poll sau: `DCA_FILLED` tại `t_dca` được dispatch đúng `1` lần ngay từ poll đầu và không trùng ở poll 2.
  - Chạy JS thực tế trong `node` kiểm chứng `setPerfFilter('asset', 'BTC')` → `setPerfFilter('asset', 'ETH')` với phản hồi ETH về trước và BTC về sau không làm `kpiLiquidatedCount` bị ghi đè.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Rà soát đồng bộ cả 3 đường gọi `backfill_active_tracks()` trong `_process_portfolio_close()` (`not new_closed`, `older_bars`, `unsynced_live`) đều gọi `_dispatch_live_tracker_events()` ngay sau backfill; nhánh startup replay (`_replay_synced_and_backfill_portfolio`) giữ nguyên `_consume_tracker_lifecycle_events()` không phát cảnh báo lịch sử.
- Đã pass Pre-Audit Gate (`python -m pytest -q`: `228 passed`; `python -m pytest test_x5dca_simulation.py -q`: `13 passed`; `git diff --check -- engine.py test_engine.py`: thoát mã `0`).

## File đã thay đổi
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`
- `handoff/history/REPORT_x5dca_ui_r3.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest test_engine.py -k test_round3_audit_fixes_regression -q`: **1 passed** (3.14s, bao gồm test `node -` thực tế).
- `python -m pytest -q`: **228 passed** (69.18s).
- `python -m pytest test_x5dca_simulation.py -q`: **13 passed** (0.06s).
- `git diff --check -- engine.py test_engine.py`: thoát mã **0**.

## Chưa làm / hạn chế / chưa test
- Không chạy UI trên trình duyệt thực hay gọi API thật tới Discord/Binance/TwelveData (tuân thủ `Non-Goals`).

## Câu hỏi cho người giám sát
- Không có.
