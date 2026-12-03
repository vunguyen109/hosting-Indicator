# REPORT (Executor) — Chặn Xung Đột Đa Khung & Pre-Check Danh Mục (`REJECTED_CONCURRENT_SAME_ASSET`) — Round 3

## Đã làm (Khắc phục mục Major còn lại từ Audit Round 2 `fe4c90e`)
- **Major 1 (`[engine.py:11867-11912, 12373-12382]` `[R3]` — Deferred flush nhiều mốc thời gian)**:
  - Cập nhật `_flush_deferred_capital_entries(max_ts)`:
    1. Trước khi pop & chạy các entry ở mốc `d_ts`, tự động retry mọi `_pending_advice_inserts` có `p_ts <= d_ts` theo đúng thứ tự `(int(p_ts), cfg_order, asset, _tracker_tf_rank(tf))` (ưu tiên `4h` trước `1h`), dùng `_is_blocked_by_higher_tf_pending_insert` làm chốt chặn; nếu lỗi ghi DB vẫn còn (`not ok`), trả về ngay lập tức và giữ nguyên `d_ts` cùng toàn bộ các mốc sau trong `_deferred_capital_entries_by_ts`.
    2. Sau khi pop `entries` tại `d_ts` và sắp xếp `ordered_entries` (`_tracker_tf_rank` `4h -> 1h`), nếu `_execute_pass3b_entry()` trả `False`:
       - Kiểm tra entry đó vừa được park vào `_pending_advice_inserts[(a, tf)]` ở đúng mốc `d_ts` hay chưa (`parked_in_pending`).
       - Lưu lại toàn bộ phần còn lại của `d_ts` (`ordered_entries[idx + 1:]` nếu đã park vào `_pending_advice_inserts`, ngược lại `ordered_entries[idx:]`) về `_deferred_capital_entries_by_ts[d_ts]` và `return` ngay, không cho mốc `d_ts + 1` (như `17:00` ngược chiều hay `20:00`) vượt mặt hoặc cướp slot.
  - Cập nhật `_process_portfolio_close()` Pass 3b (`engine.py:12373`): khi `_deferred_capital_entries_by_ts` vẫn còn mốc bị kẹt `<= ts_step`, chuyển tiếp các entry live của `ts_step` vào `_deferred_capital_entries_by_ts[ts_step]` thay vì chạy vượt.
- **Bổ sung & nâng cấp kiểm thử (`[test_engine.py:13922-14105]`)**:
  - Cập nhật Part (c) trong `test_r3_round2_major2_4h_insert_db_error_defers_1h_and_recovers_4h_on_retry` gọi trực tiếp `orch_def._flush_deferred_capital_entries()` để xác minh chính `_flush_deferred_capital_entries()` giải phóng sạch cả `_pending_advice_inserts` lẫn `_deferred_capital_entries_by_ts`.
  - Bổ sung `test_r3_round3_multi_timestamp_deferred_flush_preserves_4h_1600_and_blocks_slot_steal` tái hiện đầy đủ **2 kịch bản** qua `_process_portfolio_close` + `WTI` Yahoo inflight + trigger SQLite `BEFORE INSERT` chặn đúng 1 lần trên `ETH 4h @ 16:00 UTC`:
    - **Kịch bản A (`16:00` + `20:00` parity)**: đối chứng với lượt không lỗi cho ra kết quả SQLite & `free_cash` khớp 100% (`('4h', 16:00, 20:00, 'SELL', 'open')`), hàng đợi `_pending_advice_inserts` và `_deferred_capital_entries_by_ts` rỗng.
    - **Kịch bản B (`4` slot đang mở + `17:00` `1h BUY` cướp slot)**: xác nhận `1h BUY` ở `17:00` bị giữ lại không thể cướp slot #5, sau khi bỏ trigger và poll lại, SQLite chỉ có duy nhất `('4h', 16:00, 20:00, 'SELL', 'open')` trùng khớp lượt đối chứng.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Đã rà soát đồng bộ cả 3 đường xử lý hàng đợi (`_process_portfolio_close`, `_replay_synced_and_backfill_portfolio`, `_flush_deferred_capital_entries`): cả 3 đều bảo toàn thứ tự thời gian + `_tracker_tf_rank` (`4h` trước `1h`) và không bỏ sót mốc lỗi.
- Đã pass Pre-Audit Gate (`python -m py_compile`, `python -m pytest -q`, `test_x5dca_simulation.py`, `git diff --check`) với 0 lỗi trước khi nộp.

## File đã thay đổi
- `engine.py`: Cập nhật `_flush_deferred_capital_entries()` retry `_pending_advice_inserts` `p_ts <= d_ts`, giữ lại `remaining` ở `d_ts` và `return` khi thất bại; thêm guard `has_stalled_deferred` trong Pass 3b của `_process_portfolio_close()`.
- `test_engine.py`: Cập nhật Part (c) của `test_r3_round2_major2_*` và bổ sung `test_r3_round3_multi_timestamp_deferred_flush_preserves_4h_1600_and_blocks_slot_steal`.

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m py_compile engine.py test_engine.py` -> thoát mã `0`.
- `python -m pytest -q` -> **258 passed in 77.94s (0:01:17)** (`245` test từ `test_engine.py` + `13` test từ `test_x5dca_simulation.py`).
- `python -m pytest test_x5dca_simulation.py -q` -> **13 passed in 0.03s**.
- `git diff --check -- engine.py test_engine.py` -> thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Không có.

## Câu hỏi cho người giám sát
- Không có.
