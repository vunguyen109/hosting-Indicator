# REPORT (Executor)

## Đã làm
- **[R1] Bổ sung cấu hình & helpers X5-DCA trong `engine.py` và `x5dca_simulation.py`**:
  - Thêm `RESET_TP_LADDER_ON_DCA: bool = False` vào `SimConfig` trong `x5dca_simulation.py` (mặc định `False` để giữ nguyên hành vi 8/8 unit test gốc trong `test_x5dca_simulation.py`), bật `True` trong `build_x5dca_sim_config()` tại `engine.py` để khi khớp DCA trong engine tracker, `ladder_base_qty = pos.qty` và tier TP cuối đóng 100% vị thế còn lại. Bổ sung guard an toàn trong `close_partial_tp()` và `step_candle()` (`pos.qty <= 0`, `not pos.is_open`, `margin_balance > 0`).
  - Khai báo đầy đủ cấu hình X5-DCA trong `CONFIG` (`ENABLE_X5_DCA = True`, `ENABLE_TP1_BREAKEVEN_SL = True`, `X5DCA_INITIAL_EQUITY = 100.0`, `X5DCA_LEVERAGE = 5.0`, `X5DCA_INITIAL_MARGIN_PCT = 0.15`, `X5DCA_DCA_MARGIN_PCT = 0.15`, `X5DCA_DCA_TRIGGER_LOSS_PCT = 0.80`, `X5DCA_LIQ_PROXY_LOSS_PCT = 0.975`, `X5DCA_MAX_ACTIVE_POSITIONS = 5`, `X5DCA_MAX_OPEN_POSITIONS_PER_SYMBOL = 1`, `X5DCA_FUNDING_RATE = 0.0`, v.v.), cùng `build_x5dca_sim_config()` và `calc_x5dca_reference_levels()`.
- **[R2] Loại bỏ cơ chế SL cũ (`1.5 × ATR`) & cập nhật `TradeAdvice` / `ConfluenceDecisionEngine`**:
  - `ConfluenceDecisionEngine.decide()` đặt `stop_loss = None`, `sl_margin_loss_pct = 0.0`, `sl_rule = "TP1_BREAKEVEN_AFTER_TP1"` và tính các mốc tham chiếu `dca_trigger_price`, `liquidation_proxy_price` qua `calc_x5dca_reference_levels()`.
  - `TradeAdvice` (và `to_dict()`), `evaluate_quality()`, `build_advice_payload()`, `make_advice()`, `check_advice_validity()`, `handle_snapshot()` đều được cập nhật để không còn yêu cầu `stop_loss != None` cho kèo `MUA`/`BÁN`; `check_advice_validity()` dùng `liquidation_proxy_price` làm ngưỡng vô hiệu hóa giá chính (chỉ fallback sang `stop_loss` khi `liquidation_proxy_price is None`).
- **[R3] Tích hợp sổ cái, vòng đời vị thế X5-DCA & migration DB trong `SignalOutcomeTracker`**:
  - Bổ sung `TrackStatus.LIQUIDATED` và đầy đủ trường sổ cái X5-DCA trên `SignalTrack` (`initial_margin`, `dca_margin`, `dca_done`, `dca_price`, `dca_time`, `avg_entry`, `qty`, `ladder_base_qty`, `sl_active`, `sl_price`, `free_cash_snapshot`, `margin_locked_snapshot`, `position_equity_snapshot`, `margin_used_pct_of_equity`, `funding_paid`, `liq_proxy_price`, `dca_trigger_price`, `stop_loss: Optional[float] = None`).
  - `_init_db()` thực hiện one-time idempotent migration (cờ `x5dca_v2_migration_done` trong `tracker_meta`) để chuẩn hóa schema `signal_tracks` (cho phép `stop_loss` nullable và bổ sung đầy đủ cột X5-DCA) và khởi tạo `x5dca_free_cash`.
  - Bỏ expiry `72` nến (`1h`) / `18` nến (`4h`) đối với lệnh đã khớp (`ACTIVE` / `TP1_HIT` / `TP2_HIT`); chỉ giữ expiry `5` nến cho lệnh chờ chưa khớp (`PENDING_ENTRY`).
  - Tích hợp mô phỏng X5-DCA vào `process_closed_candle()` thông qua `_build_track_tp_levels()`, `_track_to_x5_position()`, `_apply_x5_position_to_track()`, tính toán cấp vốn `free_cash`, giới hạn `MAX_ACTIVE_POSITIONS = 5`, khớp Entry -> TP1/TP2/TP3 -> DCA (-80% margin) -> Breakeven SL (sau TP1) -> Liquidation Proxy (-97.5% margin).
- **[R4] Đồng bộ Persistence & `_load_active_tracks`**:
  - `_save_track_status()`, `_save_track()`, `_finish_track()` giữ nguyên signature gốc để tương thích 100% với test hooks monkeypatch, sử dụng `self._pending_persist_free_cash` để ghi atomically `tracker_meta('x5dca_free_cash')` cùng transaction DB khi `process_closed_candle()` hoàn tất.
  - `_load_active_tracks()` kiểm tra `has_x5_cols` (`"avg_entry" in r_keys and r["avg_entry"] is not None`) để không bị giá trị mặc định `0` của `ALTER TABLE ADD COLUMN` che khuất state trong `payload_json`.
- **[R5] Đồng bộ Metrics (`get_metrics`, `get_performance_summary`, `get_summary`)**:
  - Cập nhật `get_metrics()`, `get_performance_summary()`, `get_summary()` trả về đầy đủ số liệu ví & sổ cái X5-DCA (`liquidated`, `dca_triggered_count`, `free_cash`, `margin_locked`, `total_equity`, `unrealized_pnl`, `realized_pnl`, `net_pnl_usd`, `roi_pct`, `funding_paid_total`, `active_positions_count`, `max_active_positions`).
- **[R6] Kiểm thử tích hợp & cập nhật suite kiểm thử**:
  - Cập nhật các unit test cũ vốn phụ thuộc vào `1.5 × ATR` SL / `72`-bar open expiry trong `test_engine.py`, giữ nguyên toàn bộ các bài test UTC/MTF/Discord/Security/Restart (chèn `x5dca_v2_migration_done` vào các DB fixture giả lập raw-SQLite).
  - Bổ sung `TestX5DCAEngineIntegration` (`test_r6_1` đến `test_r6_7`) kiểm chứng đầy đủ các kịch bản X5-DCA trong engine.

## Kiểm tra đồng bộ & hồi quy (Peer-Path Check)
- **Đọc/ghi trạng thái track**: Rà soát đồng bộ giữa `_init_db()`, `_load_active_tracks()`, `_save_track()`, `_save_track_status()`, `_finish_track()`, `process_closed_candle()`, `_close_remaining_at_price()`, `get_metrics()`, `get_performance_summary()`, `get_summary()`.
- **Kiểm tra SL/Validity trên toàn luồng tư vấn**: Rà soát đồng bộ giữa `ConfluenceDecisionEngine.decide()`, `evaluate_quality()`, `build_advice_payload()`, `make_advice()`, `check_advice_validity()`, `handle_snapshot()`.
- Xác nhận đã pass Pre-Audit Gate (`python -m pytest -q`, `python -m pytest test_x5dca_simulation.py -q`, `git diff --check -- x5dca_simulation.py engine.py test_engine.py`) với 0 lỗi trước khi nộp báo cáo.

## File đã thay đổi
- `x5dca_simulation.py`
- `engine.py`
- `test_engine.py`
- `handoff/REPORT.md`

## Cách kiểm tra / lệnh đã chạy và kết quả
- `python -m pytest -q`:
  - Kết quả: `209 passed in 74.32s (0:01:14)` (exit code `0`, 0 failed, 0 skipped).
- `python -m pytest test_x5dca_simulation.py -q`:
  - Kết quả: `8 passed in 0.03s` (exit code `0`, 0 failed, 0 skipped).
- `git diff --check -- x5dca_simulation.py engine.py test_engine.py`:
  - Kết quả: exit code `0` (chỉ có warning line ending LF/CRLF trên `x5dca_simulation.py`, không có whitespace error).

## Chưa làm / hạn chế / chưa test
- Không chỉnh sửa `render_dashboard_html` / giao diện HTML/JS Dashboard và Discord templates (thuộc phạm vi `Non-Goals`, đã tách sang `handoff/TASK_NEXT_X5DCA_UI.md`).
- Lưu ý minh bạch số lượng test: `handoff/TASK.md` ghi chú tham chiếu `13 passed` cho `test_x5dca_simulation.py`, tuy nhiên file `test_x5dca_simulation.py` thực tế hiện có **8** test case (`8 passed` = 100% pass).

## Câu hỏi cho người giám sát
- Không có.
