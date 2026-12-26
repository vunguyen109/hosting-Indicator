# REPORT (Executor)

## Đã làm (Khắc phục 1 Major + 2 Minor từ Round 3 `eddc1a1`)
- **Major 1 (`execution/manager.py`, `[R2, R3]`)**: Trong `get_live_dashboard_snapshot()`, bổ sung kiểm tra đồng nhất cả `pos_side` (hedge & net mode) và hướng lệnh đóng ngược chiều vị thế (`expected_close_side = "sell"` cho `BUY`/`LONG`, `"buy"` cho `SELL`/`SHORT`) cho cả `TP*` và `BE_SL`. Cụ thể:
  - Khi `ENTRY` ở `long`/`short`, yêu cầu `ord_ps == e_ps`; nếu không, nếu vị thế ở `long`/`short` thì yêu cầu `ord_ps == p_ps`; ở `net_mode` yêu cầu `ord_ps in ("", "net")`.
  - Yêu cầu `expected_close_side` khác rỗng và `ord_side == expected_close_side`.
  - Khi sai phía, lệnh không được gắn làm `TP*` hay xác nhận `BE_SL` (`be_sl_active=False`, `be_sl_verified=False`, `be_sl_price=None`, giữ nguyên `be_sl_planned_price` nếu có).
- **Minor 1 (`test_execution_phase5_dashboard.py`, `[R3, R4]`)**: Bổ sung `remove() {}` cho mock DOM element trong Node harness, lưu danh sách `global.__createdElements`, và kiểm tra bắt buộc phần tử `advice-stale-banner` được tạo thực tế, chứa `'&lt;b&gt;probe&lt;/b&gt;'` và không chứa `'<b>probe</b>'`.
- **Minor 2 (`test_execution_phase5_dashboard.py`, `[R3, R4]`)**: Đảo thứ tự kiểm tra non-USDT xuống sau kịch bản `503`/`200`, đồng thời kiểm tra rõ cả hàng `ETH-USDT-SWAP` lẫn đường `<polyline` trên `#equitySvg` đang hiện diện ngay trước `503` và cả hai đều biến mất ngay sau `503`.
- **Bổ sung kiểm thử cho Major 1 (`test_execution_phase5_dashboard.py`)**:
  - `test_r2_reconcile_cache_throttle_frozen_bal_non_usdt_types_fees_fill_rate_and_matching`: trên vị thế `ETH` `BUY` ở `net_mode`, đổi riêng `side` của lệnh conditional `BE_SL` sang `"buy"`, chạy lại reconcile và xác nhận `be_sl_active=False`, `be_sl_verified=False`, `be_sl_price=None`, `be_sl_planned_price="1561.81"`.
  - `test_r2_major7_strict_matching_hedge_mode_and_wal_sidecars`: trên vị thế `ETH` `BUY` ở hedge mode, kiểm tra `BE_SL` với `side="buy"` trước (xác nhận chưa xác minh và giữ giá dự kiến `"1500"`), sau đó đổi sang `side="sell"` (xác nhận `be_sl_verified=True`, `be_sl_price="1510"`).

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Áp dụng cùng 1 điều kiện lọc `pos_side` + hướng lệnh đóng ngược chiều (`expected_close_side`) cho cả hai nhánh lệnh giảm vị thế `TP*` và `BE_SL` trong `get_live_dashboard_snapshot()`, không đụng tới logic đặt/hủy lệnh thực thi.
- Pre-Audit Gate: `python -m pytest -q` đạt `337 passed in 134.91s`, `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` thoát mã `0`.

## File đã thay đổi
- `execution/manager.py`
- `test_execution_phase5_dashboard.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q test_execution_phase5_dashboard.py` → `5 passed in 5.39s`.
- `python -m pytest -q` → `337 passed in 134.91s (0:02:14)` (exit code `0`, `0 failed`, `0 skipped`).
- `git diff --check -- . ':!PROJECT_ARCHITECTURE.md'` → exit code `0` (chỉ có cảnh báo LF/CRLF của Git trên Windows).

## Chưa làm / hạn chế / chưa test
- Giữ nguyên mục Deferred Backlog (tối ưu truy vấn SQL có giới hạn khi lịch sử lớn).
- Không sửa `.env`, `PROJECT_ARCHITECTURE.md`, `x5dca_simulation.py`, `AGENTS.md`, `GEMINI.md`, `scripts/`, schema/migration DB; chưa chạy `git push`.

## Câu hỏi cho người giám sát
- Không có.
