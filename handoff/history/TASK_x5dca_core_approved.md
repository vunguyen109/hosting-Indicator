# TASK

## Mục tiêu & Phạm vi (Task 1 — Core Engine & SQLite Tracker: Áp dụng hoàn toàn `x5dca_simulation.py`, Loại bỏ SL `1.5 × ATR`)
- Tích hợp hoàn chỉnh mô hình **X5 Leverage + DCA (`-80%` margin) + TP1 Breakeven SL + Liquidation Proxy (`-97.5%` margin) + Kế toán Ví/Ledger** từ [x5dca_simulation.py](file:///d:/project/hosting-Indicator/x5dca_simulation.py) vào luồng thực thi chính trong [engine.py](file:///d:/project/hosting-Indicator/engine.py) (`ConfluenceDecisionEngine`, `TradeAdvice`, `SignalOutcomeTracker`).
- **Loại bỏ hoàn toàn cơ chế Stop Loss cố định `1.5 × ATR` trước TP1** và **loại bỏ expiry 72 nến (`1h`) / 18 nến (`4h`)** cho vị thế đã khớp (vị thế mở chỉ đóng khi `CLOSED_TP` tại TP3, `CLOSED_SL` tại Breakeven SL sau TP1, hoặc `LIQUIDATED`).
- Giữ phạm vi tại tầng Core Engine, SQLite Persistence & Unit Tests (phần Dashboard UI & Discord Alert được tách sang [TASK_NEXT_X5DCA_UI.md](file:///d:/project/hosting-Indicator/handoff/TASK_NEXT_X5DCA_UI.md)).

---

## Bất biến Kiến trúc (Invariants — Bắt buộc tuân thủ)
1. **Single Source of Truth với `x5dca_simulation.py`**: Dùng chung công thức tính DCA trigger, Liquidation proxy, TP tiers (`avg_entry`), Breakeven SL (`pre_tp_avg`), phí Maker/Taker, slippage và hạch toán ledger với [x5dca_simulation.py](file:///d:/project/hosting-Indicator/x5dca_simulation.py) (import/gọi hàm dùng chung, không nhân bản 2 công thức độc lập lệch nhau). Không làm hỏng hành vi mặc định (`ENABLE_X5_DCA=False`) của `SimConfig` trong module mô phỏng để giữ nguyên 13 unit tests trong [test_x5dca_simulation.py](file:///d:/project/hosting-Indicator/test_x5dca_simulation.py).
2. **Bảo toàn Kế toán Ví Mô phỏng**: Tại mọi thời điểm, `free_cash >= 0`, `margin_balance >= 0`, không tính trùng tiền hoàn ký quỹ khi thanh lý, và `free_cash + sum(open.margin_balance + unrealized_pnl) == total_equity` (khi `funding_rate = 0.0`).
3. **Bảo toàn Nền tảng UTC / MTF / D5 / Restart**: Giữ nguyên toàn bộ chuẩn UTC, lọc phiên giao dịch XAU/OIL, chặn đồng bộ MTF, replay `_replay_synced_and_backfill_asset()`, chống trùng `UNIQUE(asset, timeframe, signal_candle_ts)` (`D5`), và transaction rollback khi SQLite ghi lỗi.
4. **Migration Reset Idempotent 1 Lần**: Xóa dữ liệu bảng `signal_tracks` cũ (cơ chế SL `1.5 × ATR`) đúng 1 lần qua cờ `x5dca_v2_migration_done` trong `tracker_meta`; các lần khởi động lại sau không được xóa dữ liệu X5-DCA mới.

---

## Yêu cầu chi tiết

- **`[R1]` Cấu hình `CONFIG` & Bật mặc định X5-DCA + TP1 Breakeven SL (`engine.py`)**:
  - Bổ sung vào `CONFIG` đầy đủ tham số tương ứng `SimConfig`:
    - `ENABLE_X5_DCA = True`, `ENABLE_TP1_BREAKEVEN_SL = True` (bật mặc định cho engine chính),
    - `X5DCA_INITIAL_EQUITY = 100.0`, `X5DCA_LEVERAGE = 5.0`, `X5DCA_INITIAL_MARGIN_PCT = 0.15` (margin `15.0 USDT`, notional `75.0 USDT`), `X5DCA_MAX_ACTIVE_POSITIONS = 5`,
    - `X5DCA_DCA_MARGIN_LOSS_TRIGGER = 0.80`, `X5DCA_DCA_NOTIONAL_PCT = 0.25`, `X5DCA_DCA_SLIPPAGE = 0.0002`,
    - `X5DCA_TAKER_FEE = 0.0005`, `X5DCA_MAKER_FEE = 0.0002`, `X5DCA_SL_SLIPPAGE = 0.0005`, `X5DCA_LIQ_SLIPPAGE = 0.0005`, `X5DCA_LIQ_BUFFER = 0.975`,
    - `X5DCA_TP_TIERS = (0.010, 0.015, 0.020)`, `X5DCA_TP_PCTS = (0.40, 0.35, 0.25)`.

- **`[R2]` Loại bỏ SL `1.5 × ATR` khỏi `ConfluenceDecisionEngine`, `TradeAdvice` & `check_advice_validity()`**:
  - Khi phát tín hiệu `BUY` / `SELL` trong `ConfluenceDecisionEngine.decide()`, **không tính và không gán SL `1.5 × ATR` ban đầu**: đặt `stop_loss = None`, `sl_margin_loss_pct = 0.0`.
  - Tính sẵn các trường tham chiếu X5-DCA trên `TradeAdvice` (và xuất trong `to_dict()`):
    - `tp_levels` theo `TP_TIERS` (`+1.0% / +1.5% / +2.0%` từ `ref_price`, tương ứng `+5% / +7.5% / +10%` margin tại x5, tỷ trọng `40% / 35% / 25%`),
    - `dca_trigger_price` (mức kích hoạt DCA đầu tiên tại `-80%` margin, tức `ref_price * 0.84` cho BUY / `ref_price * 1.16` cho SELL ở x5),
    - `liquidation_proxy_price` (mức thanh lý tham chiếu `-97.5%` margin, tức `ref_price * 0.805` cho BUY / `ref_price * 1.195` cho SELL ở x5),
    - `sl_rule` (mô tả rõ kích hoạt Breakeven SL tại `avg_entry` sau khi chốt `TP1`).
  - Cập nhật `check_advice_validity()` và `SignalOutcomeTracker.should_create_track()`:
    - Không yêu cầu `advice.stop_loss` phải khác `None` mới tạo được track (`should_create_track` chỉ cần `action in ("BUY", "SELL")`, đủ độ tự tin, `entry` hợp lệ và `TP1`).
    - Với lệnh chờ chưa khớp (`PENDING_ENTRY`), nếu giá thị trường vượt qua `liquidation_proxy_price` (thay cho ngưỡng `stop_loss` cũ), đánh dấu `validity["status"] = "invalidated"`.

- **`[R3]` Áp dụng toàn bộ vòng đời & cơ chế khớp của `x5dca_simulation.py` vào `SignalOutcomeTracker`**:
  - **Mở vị thế (`PENDING_ENTRY` → `OPEN`)**:
    - Giữ nguyên mô hình chờ khớp đầu vào (`now` khớp tại `candle.open`, `wait_pullback` khớp limit tại `min(planned_entry, candle.open)` cho BUY / `max(planned_entry, candle.open)` cho SELL; hết hạn chờ `TRACK_PENDING_EXPIRY_CANDLES = 5` nến đóng nếu chưa chạm entry).
    - Tại thời điểm khớp (`filled`): kiểm tra slot `active_open_count < X5DCA_MAX_ACTIVE_POSITIONS` (`5`), kiểm tra không mở trùng `(asset, direction)` đang mở, kiểm tra `free_cash >= margin + entry_fee` (`margin = initial_equity * initial_margin_pct = 15.0`). Nếu không đủ slot/vốn hoặc trùng `(asset, direction)`, đóng trạng thái từ chối rõ ràng (`EXPIRED` hoặc `CANCELLED_SLOT_OR_FUNDS` — không trừ tiền ví, không tính vào lệnh đã khớp `closed_count`).
    - Khi khớp thành công: trừ `free_cash -= (margin + entry_fee)`, khởi tạo `qty = notional / actual_entry`, `avg_entry = actual_entry`, `current_notional = notional`, `initial_notional = notional`, `margin_balance = margin`, `fees_paid = entry_fee`, `sl_active = False`, `sl_price = None`, `dca_count = 0`, `dca_trigger_reset = True`.
    - Trên **chính nến vào lệnh** (`entry_filled_at_ts == candle.ts`): áp dụng quy tắc entry-bar suppression (không xử lý DCA / Liquidation / TP trong cùng nến vừa khớp).
  - **Xử lý nến đóng tiếp theo cho vị thế `OPEN` (`step_candle`)**:
    - **Bỏ hoàn toàn expiry 72 nến (`1h`) / 18 nến (`4h`)**: vị thế đã khớp **không tự đóng vì hết hạn thời gian**.
    - **Bước 1 — Gap tại Open**: kiểm tra `liq_gap` (so với `calc_liquidation_proxy`) → `sl_gap` (chỉ khi `sl_active` và `sl_price is not None`) → `tp_gap` (tính theo `avg_entry * (1 ± delta)`) → `dca_gap` (chỉ khi `ENABLE_X5_DCA` và `not sl_active`).
    - **Bước 2 — Intrabar bất lợi** (`Open → Low` với BUY / `Open → High` với SELL): kiểm tra `DCA` (nếu `ENABLE_X5_DCA and not sl_active`: `dca_notional = initial_notional * 0.25`, `dca_margin = dca_notional / leverage`, `dca_fee = dca_notional * TAKER_FEE`, slippage `±0.02%`, tối đa **1 lần DCA mỗi nến** + hysteresis `dca_trigger_reset`; nếu không đủ `free_cash`, ghi log từ chối & khóa hysteresis) → kiểm tra `Breakeven SL` (nếu `sl_active`) → kiểm tra `Liquidation` (nếu rớt tới `calc_liquidation_proxy`).
    - **Bước 3 — Intrabar thuận lợi**: kiểm tra `TP1` (`40%`), `TP2` (`35%`), `TP3` (`25%`) theo `avg_entry` hiện tại (tính phí `MAKER_FEE = 0.02%`, hoàn `released_margin + pnl - fee` về `free_cash`). Khi chốt **`TP1`** và `ENABLE_TP1_BREAKEVEN_SL=True`, đặt **`sl_active = True`, `sl_price = pre_tp_avg`**, khóa vĩnh viễn DCA của vị thế. Khi `qty <= 1e-12` (hết TP3), đóng **`CLOSED_TP`**.
    - **Bước 4 — Nhịp hồi quy sau TP1**: nếu `sl_active` và `candle.close < sl_price` (BUY) hoặc `candle.close > sl_price` (SELL), đóng **`CLOSED_SL`** tại `sl_price` (kèm `SL_SLIPPAGE = 0.05%` + `TAKER_FEE = 0.05%`).
    - **Bước 5 — Cập nhật Hysteresis cuối nến**: tính `loss_ratio` tại `candle.close`; nếu `loss_ratio < DCA_MARGIN_LOSS_TRIGGER` (`0.80`), mở lại `dca_trigger_reset = True`.
    - **Funding Rate**: mặc định `0.0` (không trừ/cộng funding ở Task 1).

- **`[R4]` Migration Reset SQLite & Bền vững Trạng thái qua Restart**:
  - Chạy migration 1 lần có cờ `tracker_meta(key='x5dca_v2_migration_done')`: xóa toàn bộ bản ghi cũ của `signal_tracks` (cơ chế SL cũ), đặt `free_cash = X5DCA_INITIAL_EQUITY` (`100.0`) trong `tracker_meta(key='x5dca_free_cash')`, và đảm bảo schema cho phép `stop_loss` NULL.
  - Bổ sung (idempotent `ALTER TABLE`) các cột kế toán & trạng thái X5-DCA trên `signal_tracks`: `avg_entry`, `qty`, `initial_notional`, `current_notional`, `margin_balance`, `total_dca_margin_added`, `dca_count`, `last_dca_candle_ts`, `dca_trigger_reset`, `sl_active`, `sl_price`, `gross_realized_pnl`, `fees_paid`, `forfeited_margin`, `margin_refund`, `insurance_deficit`, `net_pnl_usdt`, `roi_margin_pct`, `funding_net`.
  - Mọi cập nhật ví (`free_cash` trong `tracker_meta`) và vị thế (`signal_tracks`) phải nằm trong **cùng 1 SQLite transaction** để lỗi ghi DB rollback đồng bộ cả RAM (`_active_tracks`, `free_cash`) lẫn SQLite.
  - Khi khởi động lại (`SignalOutcomeTracker.__init__`), khôi phục chính xác `free_cash` và toàn bộ trường ledger/DCA/Breakeven SL của các vị thế đang mở từ SQLite.

- **`[R5]` Thống kê Hiệu năng (`get_metrics()` / `get_performance_summary()`) theo X5-DCA**:
  - Bổ sung trạng thái `LIQUIDATED` vào `TrackStatus` (và giữ `CLOSED_TP3` / `CLOSED_TP` tương thích).
  - Xuất đầy đủ chỉ số kế toán thực tế: `free_cash`, `locked_margin`, `total_equity` (theo giá mark mới nhất nếu có, mặc định `avg_entry`), `net_pnl_usdt`, `total_fees_paid`, `avg_roi_margin_pct`, `win_rate`, `closed_count` (chỉ tính lệnh đã khớp `actual_entry IS NOT NULL` và đã đóng: `CLOSED_TP`/`CLOSED_TP3`/`CLOSED_SL`/`LIQUIDATED`), `pending_expired_count` (tách riêng lệnh chờ chưa khớp hết hạn/từ chối), `dca_triggered_trades`, `total_dca_count`, `tp1_breakeven_sl_count`, `liquidated_count`.
  - Bảo đảm cấu trúc trả về của `/api/snapshot` không ném `KeyError` với các khóa summary hiện hữu trước khi Task 2 cập nhật HTML Dashboard.

- **`[R6]` Cập nhật & Bổ sung Unit Tests (`test_engine.py` & `test_x5dca_simulation.py`)**:
  - Toàn bộ 13 tests trong `test_x5dca_simulation.py` tiếp tục pass 100%.
  - Cập nhật các unit test cũ trong `test_engine.py` vốn phụ thuộc vào SL cố định `1.5 × ATR`, expiry 72 nến của lệnh mở, hoặc bảng R-multiple cũ sang đúng hành vi X5-DCA + Breakeven SL mới; **giữ nguyên toàn bộ test hồi quy UTC/MTF/Discord/Security/Restart**.
  - Thêm bộ unit tests chuyên biệt cho `[R1]..[R5]`:
    1. Advice không có SL `1.5 × ATR`, có đủ `dca_trigger_price`, `liquidation_proxy_price`, TP 3 tầng và vô hiệu hóa lệnh chờ khi giá vượt quá `liquidation_proxy_price`.
    2. Mở lệnh kiểm tra `MAX_ACTIVE_POSITIONS=5`, cấm mở trùng `(asset, direction)`, kiểm tra `free_cash` và entry-bar suppression.
    3. DCA trigger `-80%` margin, slippage `+0.02%`, tối đa 1 lần/nến, hysteresis reset, từ chối khi thiếu `free_cash`.
    4. TP1 kích hoạt `sl_active=True` tại `pre_tp_avg` (kể cả sau khi đã DCA làm đổi `avg_entry`), khóa DCA vĩnh viễn, hồi quy cuối nến chạm Breakeven SL đóng `CLOSED_SL`.
    5. Liquidation có hoàn dư `margin_refund` và trường hợp gap âm ký quỹ ghi `insurance_deficit`.
    6. Vị thế `OPEN` không bị đóng sau 72 nến (`1h`) / 18 nến (`4h`).
    7. Migration reset chạy đúng 1 lần, lưu `free_cash` + trạng thái DCA qua cold restart và backfill không lệch tiền.

---

## Ngoài phạm vi (Non-Goals)
- **Không** sửa HTML/JS Dashboard (`render_dashboard_html`) và template Discord Alert trong Task 1 (thuộc [TASK_NEXT_X5DCA_UI.md](file:///d:/project/hosting-Indicator/handoff/TASK_NEXT_X5DCA_UI.md)).
- **Không** tích hợp Binance Funding Rate API (`funding_rate = 0.0`).
- **Không** thêm endpoint giao dịch thật hoặc đặt lệnh ra sàn.
- **Không** thay đổi thuật toán chỉ báo kỹ thuật (`EMA`, `RSI`, `BB`, `ATR`) hoặc quy tắc `RuleEngine` / `DiscordNotifier` đã duyệt ở Round 31.
- **Không** giữ hay hỗ trợ dual-mode chuyển qua lại cơ chế SL `1.5 × ATR` cũ sau khi áp dụng Task 1.

---

## Tiêu chí hoàn thành (Acceptance Matrix / Definition of Done)
- [ ] `[R1]..[R6]` được cài đặt đầy đủ, dùng chung công thức/logic với [x5dca_simulation.py](file:///d:/project/hosting-Indicator/x5dca_simulation.py), không để lại `TODO` hay placeholder.
- [ ] `python -m pytest test_x5dca_simulation.py -q` pass 100% (`13 passed`).
- [ ] Toàn bộ `python -m pytest -q` pass 100% (0 failed, 0 skipped), `git diff --check` thoát mã `0`.
- [ ] Kiểm tra thủ công/test xác nhận SQLite migration reset hoạt động idempotent 1 lần và không còn track `1.5 × ATR` trong luồng mới.
- [ ] Báo cáo trung thực, đầy đủ bằng chứng lệnh chạy trong `handoff/REPORT.md`.

---

## Ràng buộc an toàn
- **TUYỆT ĐỐI KHÔNG** sửa các file khung kiểm soát: `handoff/AUDIT.md`, `AGENTS.md`, `GEMINI.md`, `scripts/`.
- **TUYỆT ĐỐI KHÔNG** đọc, in, log hoặc commit file `.env` hay bất kỳ secret thật nào.
- Không chạy lệnh phá hủy (`rm -rf`, `drop database`, `git push --force`, `git push`).
- Không tự ý ghi `VERDICT: APPROVED` (quyền duyệt thuộc về Auditor trong `handoff/AUDIT.md`).

---

## Lệnh kiểm tra bắt buộc trước khi nộp `handoff/REPORT.md`
```bash
python -m pytest -q
git diff --check
git status --porcelain
```

---

## Chính sách Hội tụ (Convergence & Severity Policy)
- Tuân thủ nghiêm ngặt **Severity Rubric** và **Two-Phase Audit (`DISCOVERY` ở Round 1–2 → `CONVERGENCE` với Scope Freeze từ Round 3+)** trong `AGENTS.md`.
- Mọi mục `Major` bắt buộc trích dẫn đúng mã `[R1]`–`[R6]` / `DoD` bị vi phạm hoặc `[REGRESSION]` từ diff vòng vừa sửa; các tổ hợp biên suy biến nằm ngoài `[R1]`–`[R6]` và `Non-Goals` ghi vào `Deferred Backlog`, không chặn `APPROVED`.
