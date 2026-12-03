# REPORT (Executor) — Chặn Xung Đột Đa Khung & Pre-Check Danh Mục (`REJECTED_CONCURRENT_SAME_ASSET`) — Round 2

## Đã làm (Khắc phục toàn bộ 3 Major + 1 Minor từ Audit Round 1 `0b50219`)
- **Major 1 (`[engine.py:10360-10465]` `[REGRESSION]` — `tail_only` `peer_cutoff` parity trong `_replay_synced_and_backfill_portfolio`)**:
  - Giữ `replay_bars` bao gồm nến checkpoint `replay_after` (`inclusive=True`) cho chính stream đã có track đóng trong DB.
  - Tính riêng `peer_start_ts` theo cùng quy tắc bootstrap của poll: khi `inclusive=True`, chỉ lấy `int(after_bars[0].ts)` với `after_bars = [c for c in replay_bars if int(c.ts) > replay_after]`; với các stream non-tail khác lấy `int(replay_bars[0].ts)`. Nhờ vậy `peer_cutoff = min(non_tail_starts)` không bao giờ kéo khung chưa có track quay ngược vào nến trước checkpoint (ví dụ 12:00 / 13:00 UTC) gây lệch giữa restart và poll.
- **Major 2 (`[engine.py:11758-11819, 10360, 10644, 12174]` `[R3]` — Higher-TF pending-insert guard khi ghi `4h` lỗi)**:
  - Thêm cặp helper Single Source of Truth trên `IndicatorOrchestrator`:
    - `_is_blocked_by_higher_tf_pending_insert(asset, tf, direction, candle_ts)`: trả `True` nếu `_pending_advice_inserts` đang giữ một advice khung ưu tiên cao hơn (`_tracker_tf_rank(p_tf) < _tracker_tf_rank(tf)`) cùng `asset`, cùng `direction` và `p_ts <= candle_ts`.
    - `_flush_pending_advice_inserts_for_asset(asset, enabled_tfs, halt_set, db_halt_set, dispatch_live)`: duyệt toàn bộ `_pending_advice_inserts` của `asset` theo thứ tự `_tracker_tf_rank` (`4h` trước `1h`), giữ `1h` ở trạng thái halted/parked nếu `4h` vẫn đang chờ hoặc tiếp tục lỗi, và dọn sạch khỏi hàng đợi khi `4h` tạo thành công (`1h` lúc này bị `[R1]` skip sạch với `_stream_create_status != "error"`).
  - Gắn đồng bộ trên **cả 3 luồng**: live (`_process_portfolio_close` + `_execute_pass3b_entry`), replay (`_replay_synced_and_backfill_portfolio`), và deferred flush (`_flush_deferred_capital_entries` gọi `_execute_pass3b_entry`).
- **Major 3 (`[test_engine.py]` `[R5]` — Test `REJECTED_*` đi qua luồng Orchestrator live `_execute_pass3b_entry` + `TestServer`)**:
  - Giữ nguyên kiểm tra cấp tracker (`consume_lifecycle_events() == []`), đồng thời chạy riêng fixture Orchestrator qua `_execute_pass3b_entry()` với `TestServer` thật, kiểm tra SQLite lưu `expired` + `REJECTED_CONCURRENT_SAME_ASSET`, `0` HTTP POST, cùng hai ca đối chứng dương timeout 5 nến (`XAU 1h`) và `INVALIDATED` (`SOL 1h`) cho ra đủ `2` HTTP POST `ORDER_EXPIRED`.
- **Minor (`[test_engine.py:13417]` `[R5]`)**:
  - Sửa comment `"Same-timeframe pending blocks too"` thành `"Cross-timeframe pending blocks too"`.
- **Bổ sung test hồi quy Round 2 (`[test_engine.py]`)**:
  - `test_r3_round2_major1_closed_4h_track_poll_restart_parity`: tái hiện đúng DB 1 track `4h` đóng lúc `12:00 UTC` + `0` track `1h`, đối chứng SQLite giữa `poll` và `restart` trùng khớp tuyệt đối (chỉ tạo `4h SELL` lúc `16:00 UTC`, không phát sinh `1h` lúc `13:00 UTC`).
  - `test_r3_round2_major2_4h_insert_db_error_defers_1h_and_recovers_4h_on_retry`: kiểm chứng lỗi ghi SQLite 1 lần của `4h` trên cả 3 nhánh live poll (kể cả poll kế tiếp chỉ có `1h` due), replay và `_flush_deferred_capital_entries` đều hoãn `1h` và phục hồi duy nhất `4h` khi DB ghi lại được.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- Cả 3 luồng Pass 3b (`_process_portfolio_close`, `_replay_synced_and_backfill_portfolio`, `_flush_deferred_capital_entries`) dùng chung `_is_blocked_by_higher_tf_pending_insert` và `_flush_pending_advice_inserts_for_asset` — không còn đoạn retry `_pending_advice_inserts` trùng lặp bên trong vòng lặp per-TF.
- Đã pass Pre-Audit Gate (`py_compile`, `pytest -q`, `test_x5dca_simulation.py`, `git diff --check`) với 0 lỗi trước khi nộp.

## File đã thay đổi
- `engine.py`: Đồng bộ `peer_start_ts` cho `tail_only`, thêm `_is_blocked_by_higher_tf_pending_insert`, `_flush_pending_advice_inserts_for_asset` và áp dụng đồng bộ trên live/replay/deferred flush.
- `test_engine.py`: Cập nhật `test_r4_*` qua `_execute_pass3b_entry` + `TestServer`, sửa comment Minor ở `test_r1`, và thêm `test_r3_round2_major1_*`, `test_r3_round2_major2_*`.

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m py_compile engine.py test_engine.py` -> thoát mã `0`.
- `python -m pytest -q` -> **257 passed in 84.66s (0:01:24)** (244 test từ `test_engine.py` + 13 test từ `test_x5dca_simulation.py`).
- `python -m pytest test_x5dca_simulation.py -q` -> **13 passed in 0.03s**.
- `git diff --check -- engine.py test_engine.py` -> thoát mã `0`.

## Chưa làm / hạn chế / chưa test
- Không có.

## Câu hỏi cho người giám sát
- Không có.
