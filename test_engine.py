import asyncio
import atexit
import os
import tempfile
import unittest
from engine import (
    Candle, CircularBuffer, IndicatorEngine, RuleEngine,
    Signal, TelegramDispatcher, DashboardServer, IndicatorOrchestrator,
    TwelveDataFetcher, CONFIG, _parse_port, _load_dotenv, _update_dotenv,
    ConfluenceDecisionEngine, TradeAdvice, TrendState, RsiZone, BbPosition, Action, Confidence,
    AdviceValidityStatus, check_advice_validity,
    TrackStatus, SignalTrack, SignalOutcomeTracker
)

# Isolate test suite from workspace production DB / state / log paths (Blocker 1)
_TEST_SANDBOX_DIR = tempfile.TemporaryDirectory(prefix="indicator_test_sandbox_")
atexit.register(_TEST_SANDBOX_DIR.cleanup)
CONFIG["TRACKER_DB_PATH"] = os.path.join(_TEST_SANDBOX_DIR.name, "test_signal_tracker.db")
CONFIG["state_file"] = os.path.join(_TEST_SANDBOX_DIR.name, "test_state.json")
os.environ["EXECUTION_MODE"] = "OFF"
os.environ.pop("EXECUTION_DB_PATH", None)
CONFIG["EXECUTION_MODE"] = "OFF"
CONFIG.pop("EXECUTION_DB_PATH", None)


def _seed_legacy_pending_track(
    tracker: SignalOutcomeTracker,
    asset: str,
    timeframe: str,
    advice: TradeAdvice,
    candle_ts: int,
) -> SignalTrack:
    """Seed a pre-existing PENDING_ENTRY row directly in SQLite + _active_tracks for defense-in-depth / Pass 3a-3b tests."""
    import datetime as _dt
    import uuid as _uuid
    from engine import TF_SECONDS, calc_x5dca_reference_levels

    planned = float(advice.entry_price or advice.entry_zone)
    dca_trig, liq_proxy = calc_x5dca_reference_levels(planned, advice.action, tracker._sim_cfg)
    if advice.tp_levels:
        tp_levels = [
            {
                "label": item.get("label", "TP"),
                "price": float(item.get("price", 0.0)),
                "close_pct": float(item.get("close_pct", 0.4)),
                "margin_profit_pct": float(item.get("margin_profit_pct", 5.0)),
            }
            for item in advice.tp_levels[:3]
        ]
    else:
        tp_levels = tracker._build_track_tp_levels(planned, advice.action)
    tf_sec = TF_SECONDS.get(timeframe, 3600)
    pending_candles = tracker.config.get("TRACK_PENDING_EXPIRY_CANDLES", {}).get(timeframe, 5)
    tr = SignalTrack(
        track_id=_uuid.uuid4().hex,
        created_at_ts=int(candle_ts),
        created_at_str=_dt.datetime.fromtimestamp(candle_ts, _dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        asset=asset,
        timeframe=timeframe,
        direction=advice.action,
        confidence=advice.confidence,
        confidence_score=int(advice.confidence_score),
        status=TrackStatus.PENDING_ENTRY.value,
        entry_type=advice.entry_type or "now",
        planned_entry=round(planned, 4),
        actual_entry=None,
        entry_filled_at_ts=None,
        stop_loss=None,
        tp_levels=tp_levels,
        initial_advice_validity="fresh",
        advice_reasoning=list(advice.reasoning) if advice.reasoning else [],
        expiry_at_ts=int(candle_ts + pending_candles * tf_sec),
        result_note="Seeded legacy pending track.",
        signal_candle_ts=int(candle_ts),
        last_evaluated_candle_ts=int(candle_ts),
        pending_bars_elapsed=0,
        open_bars_elapsed=0,
        data_quality="clean",
        dca_trigger_price=dca_trig,
        liquidation_proxy_price=liq_proxy,
    )
    tracker._ensure_initialized()
    tracker._save_track(tr)
    tracker._active_tracks[f"{asset}_{timeframe}"] = tr
    return tr


class TestEngine(unittest.TestCase):
    def test_circular_buffer(self):
        buf = CircularBuffer(10, "BTC", "15m")
        for i in range(15):
            buf.push(Candle(ts=1000 + i, open=100.0, high=105.0, low=95.0, close=100.0 + i, volume=10.0))
        self.assertEqual(len(buf), 10)
        self.assertEqual(buf.latest.close, 114.0)

    def test_indicator_engine(self):
        buf = CircularBuffer(50, "BTC", "15m")
        for i in range(40):
            buf.push(Candle(ts=1000 + i, open=100.0, high=105.0, low=95.0, close=100.0 + (i % 5), volume=10.0))
        res = IndicatorEngine.compute_all(buf)
        self.assertIn("rsi", res)
        self.assertIn("ema_fast", res)
        self.assertIn("ema_slow", res)
        self.assertIn("bb_upper", res)
        self.assertIn("atr", res)

    def test_telegram_offline_mode(self):
        tg = TelegramDispatcher("YOUR_BOT_TOKEN", "YOUR_CHAT_ID")
        self.assertFalse(tg.is_enabled)
        # Dispatching signal in offline mode must not throw
        sig = Signal(asset="BTC", timeframe="15m", signal_type="TEST", message="Test", price=50000.0)
        asyncio.run(tg.dispatch_signal(sig))

    def test_signal_to_dict(self):
        sig = Signal(asset="BTC", timeframe="15m", signal_type="RSI_OVERSOLD", message="Buy", price=60000.0)
        d = sig.to_dict()
        self.assertEqual(d["asset"], "BTC")
        self.assertEqual(d["signal_type"], "RSI_OVERSOLD")
        self.assertIn("time_str", d)

    def test_dashboard_server_routes(self):
        orch = IndicatorOrchestrator()
        server = DashboardServer(orch, "127.0.0.1", 8080)
        self.assertIsNotNone(server._app)
        # Check routes exist: /, /health, /api/snapshot, /api/candles, /api/health, /api/config
        routes = [r.resource.canonical for r in server._app.router.routes()]
        self.assertIn("/", routes)
        self.assertIn("/health", routes)
        self.assertIn("/api/health", routes)
        self.assertIn("/api/snapshot", routes)
        self.assertIn("/api/candles", routes)
        self.assertIn("/api/config", routes)

    def test_candles_endpoint_and_buffer_slice(self):
        orch = IndicatorOrchestrator()
        buf = CircularBuffer(50, "BTC", "15m")
        for i in range(20):
            buf.push(Candle(ts=1700000000 + i * 900, open=60000.0, high=60500.0, low=59500.0, close=60200.0 + i))
        orch._bufs["BTC"] = {"15m": buf}
        
        server = DashboardServer(orch, "127.0.0.1", 8080)
        
        # Mock request with query parameters
        class MockRequest:
            def __init__(self, query):
                self.query = query

        req = MockRequest({"asset": "BTC", "tf": "15m", "limit": "10"})
        resp = asyncio.run(server.handle_candles(req))
        self.assertEqual(resp.status, 200)
        import json
        data = json.loads(resp.text)
        self.assertEqual(len(data), 10)
        self.assertIn("time", data[0])
        self.assertIn("open", data[0])
        self.assertIn("close", data[0])
        self.assertEqual(data[-1]["close"], 60219.0)

    def test_parse_port_safety(self):
        # Empty string should fallback to default
        os.environ["SERVER_PORT"] = ""
        os.environ["PORT"] = ""
        self.assertEqual(_parse_port(8080), 8080)

        # Leading colon format should be parsed correctly
        os.environ["SERVER_PORT"] = ":3000"
        self.assertEqual(_parse_port(8080), 3000)

        # Standard number string
        os.environ["SERVER_PORT"] = "9000"
        self.assertEqual(_parse_port(8080), 9000)

        # Invalid string should fallback
        os.environ["SERVER_PORT"] = "invalid_port"
        self.assertEqual(_parse_port(8080), 8080)

        # Cleanup
        os.environ.pop("SERVER_PORT", None)
        os.environ.pop("PORT", None)

    def test_twelvedata_zero_env_bypass_and_update(self):
        fetcher = TwelveDataFetcher(None, "")
        self.assertFalse(fetcher.is_configured)
        candles = asyncio.run(fetcher.fetch_candles("XAU/USD", "15min"))
        self.assertEqual(candles, [])

        # Test hot update via UI
        fetcher.update_key("real_api_key_12345")
        self.assertTrue(fetcher.is_configured)
        self.assertEqual(fetcher._api_key, "real_api_key_12345")

    def test_update_dotenv_file(self):
        with tempfile.NamedTemporaryFile("w+", delete=False, encoding="utf-8") as tmp:
            tmp.write("HOST=0.0.0.0\nPORT=8080\nADMIN_TOKEN=keep_me_safe\n")
            tmp_path = tmp.name

        orig_dotenv_path = CONFIG.get("DOTENV_PATH")
        CONFIG["DOTENV_PATH"] = tmp_path
        try:
            _update_dotenv(
                {
                    "TWELVE_API_KEY": "my_new_key",
                    "TG_CHAT_ID": "-100123456",
                    "PORT": "9090",
                    "ADMIN_TOKEN": "attempted_overwrite",
                }
            )
            with open(tmp_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("TWELVE_API_KEY=my_new_key", content)
            self.assertIn("TG_CHAT_ID=-100123456", content)
            # Non-whitelisted keys (PORT, HOST, ADMIN_TOKEN) must remain untouched
            self.assertIn("PORT=8080", content)
            self.assertNotIn("PORT=9090", content)
            self.assertIn("HOST=0.0.0.0", content)
            self.assertIn("ADMIN_TOKEN=keep_me_safe", content)
            self.assertNotIn("attempted_overwrite", content)
        finally:
            CONFIG["DOTENV_PATH"] = orig_dotenv_path
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def test_confluence_decision_matrix_table_driven(self):
        engine = ConfluenceDecisionEngine(CONFIG)

        # 1. Trend mạnh xuống + RSI cân bằng + BB giữa/chạm biên dưới -> SELL
        snap_sell = {
            "close": 59800.0,
            "ema_fast": 60000.0,
            "ema_slow": 60500.0,  # diff = -500, with ATR=500 -> diff_in_atr = -1.0 (< -0.5) => STRONG_DOWN
            "rsi": 50.0,          # NEUTRAL
            "bb_upper": 61000.0,
            "bb_mid": 60250.0,
            "bb_lower": 59500.0,  # width=1500, edge=225, lower+edge=59725 => 59800 is MIDDLE
            "atr": 500.0,
        }
        adv1 = engine.decide("BTC", "15m", snap_sell, [])
        self.assertEqual(adv1.action, "SELL")
        self.assertIsNone(adv1.stop_loss)
        self.assertIsNotNone(adv1.dca_trigger_price)
        self.assertIsNotNone(adv1.liquidation_proxy_price)
        self.assertIsNotNone(adv1.take_profit_1)
        self.assertIsNotNone(adv1.take_profit_2)

        # 2. Trend mạnh xuống + BB vừa thủng đáy + RSI chưa quá bán sâu -> WAIT (quá đà)
        snap_break_lower = {
            "close": 59400.0,     # < bb_lower 59500 => BREAK_LOWER
            "ema_fast": 60000.0,
            "ema_slow": 60500.0,  # STRONG_DOWN
            "rsi": 35.0,          # LEAN_OVERSOLD (not EXTREME_OVERSOLD < 25)
            "bb_upper": 61000.0,
            "bb_mid": 60250.0,
            "bb_lower": 59500.0,
            "atr": 500.0,
        }
        adv2 = engine.decide("BTC", "15m", snap_break_lower, [])
        self.assertEqual(adv2.action, "WAIT")

        # 3. Sideway (trend neutral + BB giữa dải) -> WAIT
        snap_sideway = {
            "close": 60000.0,
            "ema_fast": 60010.0,
            "ema_slow": 60000.0,  # diff = +10, ATR=500 -> diff_in_atr = 0.02 => NEUTRAL
            "rsi": 50.0,          # NEUTRAL
            "bb_upper": 61000.0,
            "bb_mid": 60000.0,
            "bb_lower": 59000.0,  # width=2000 => MIDDLE
            "atr": 500.0,
        }
        adv3 = engine.decide("BTC", "15m", snap_sideway, [])
        self.assertEqual(adv3.action, "WAIT")

        # 4. Trend mạnh lên + RSI vừa phải + BB giữa/cận biên trên -> BUY
        snap_buy = {
            "close": 60600.0,
            "ema_fast": 60500.0,
            "ema_slow": 60000.0,  # diff = +500, ATR=500 -> diff_in_atr = +1.0 (> 0.5) => STRONG_UP
            "rsi": 55.0,          # NEUTRAL
            "bb_upper": 61000.0,
            "bb_mid": 60250.0,
            "bb_lower": 59500.0,  # width=1500, edge=225, upper-edge=60775 => MIDDLE
            "atr": 500.0,
        }
        adv4 = engine.decide("BTC", "15m", snap_buy, [])
        self.assertEqual(adv4.action, "BUY")
        self.assertIsNone(adv4.stop_loss)
        self.assertIsNotNone(adv4.dca_trigger_price)
        self.assertIsNotNone(adv4.liquidation_proxy_price)
        self.assertIsNotNone(adv4.take_profit_1)
        self.assertIsNotNone(adv4.take_profit_2)

        # 5. Có tín hiệu mâu thuẫn trong recent_signals -> luôn WAIT bất kể score
        conflicting_signals = [
            {"asset": "BTC", "timeframe": "15m", "signal_type": "EMA_CROSS_DOWN", "ts": 1700000000}
        ]
        adv5 = engine.decide("BTC", "15m", snap_buy, conflicting_signals)
        self.assertEqual(adv5.action, "WAIT")
        self.assertTrue(adv5.conflict_detected)

        # 6. MTF không đồng thuận -> giữ action nhưng hạ confidence
        other_tf_bearish = {
            "ema_fast": 59000.0,
            "ema_slow": 60000.0,
            "atr": 500.0,
        }
        adv6 = engine.decide("BTC", "15m", snap_buy, [], other_tf_snapshot=other_tf_bearish)
        self.assertEqual(adv6.action, "BUY")
        self.assertFalse(adv6.mtf_agreement)
        self.assertIn(adv6.confidence, ("Thấp", "Trung bình"))

    def test_confluence_no_telegram_reference_or_side_effects(self):
        engine = ConfluenceDecisionEngine(CONFIG)
        # Verify decide() is a pure synchronous function without network or dispatcher call
        snap = {
            "close": 60000.0, "ema_fast": 60500.0, "ema_slow": 60000.0,
            "rsi": 50.0, "bb_upper": 61000.0, "bb_mid": 60250.0, "bb_lower": 59500.0, "atr": 500.0
        }
        # Run decide() and verify it returns a TradeAdvice instance without throwing
        advice = engine.decide("BTC", "15m", snap, [])
        self.assertIsInstance(advice, TradeAdvice)
        self.assertFalse(hasattr(engine, "_tg"))
        self.assertFalse(hasattr(engine, "telegram"))

    def test_snapshot_api_returns_advice(self):
        orch = IndicatorOrchestrator()
        # Mock buffer and indicators for BTC 15m
        snap = {
            "close": 60000.0, "ema_fast": 60500.0, "ema_slow": 60000.0,
            "rsi": 50.0, "bb_upper": 61000.0, "bb_mid": 60250.0, "bb_lower": 59500.0, "atr": 500.0
        }
        orch._latest_indicators["BTC"] = {"15m": snap}
        orch._compute_advice_for_asset("BTC", "15m", snap)

        server = DashboardServer(orch, "127.0.0.1", 8080)
        
        class MockRequest:
            pass

        resp = asyncio.run(server.handle_snapshot(MockRequest()))
        self.assertEqual(resp.status, 200)
        import json
        payload = json.loads(resp.text)
        self.assertIn("advice", payload)
        self.assertIn("BTC", payload["advice"])
        self.assertIn("15m", payload["advice"]["BTC"])
        btc_advice = payload["advice"]["BTC"]["15m"]
        self.assertIn("action", btc_advice)
        self.assertIn("confidence", btc_advice)
        self.assertIn("disclaimer", btc_advice)

    def test_mtf_label_dynamic_not_hardcoded(self):
        """Lỗi 1: Khi đang ở khung 1h, label phải nói '15 phút (ngắn hạn hơn)', KHÔNG được nói 'khung lớn'."""
        engine = ConfluenceDecisionEngine(CONFIG)
        label = engine._get_relative_tf_label("1h", "15m")
        self.assertIn("ngắn hạn hơn", label)
        self.assertNotIn("lớn", label.lower())

    def test_counter_move_detected_on_vshape_bounce(self):
        """Lỗi 2 - Regression test: Tái hiện đúng case XAU 1h đã quan sát.
        Giá giảm sâu rồi bật mạnh ngược trend EMA giảm PHẢI được gắn cờ conflict, dẫn tới action=WAIT."""
        class FakeCandle:
            def __init__(self, close):
                self.close = close

        candles = [
            FakeCandle(close=4148.69),  # đáy
            FakeCandle(close=4163.00),
            FakeCandle(close=4188.83),  # bật mạnh ~3.7x ATR
        ]
        snapshot = {
            "close": 4188.83, "ema_fast": 4158.11, "ema_slow": 4162.64,
            "rsi": 40.4, "bb_upper": 4164.63, "bb_lower": 4151.95,
            "atr": 10.81,
        }
        engine = ConfluenceDecisionEngine(CONFIG)
        advice = engine.decide(
            asset="XAU", timeframe="1h", snapshot=snapshot,
            recent_signals=[], recent_candles=candles
        )

        self.assertTrue(advice.counter_move_detected)
        self.assertEqual(
            advice.action, "WAIT",
            "Phải chuyển thành WAIT khi phát hiện counter-move mạnh, không được giữ nguyên SELL như lỗi cũ"
        )
        self.assertTrue(any("biến động giá tăng mạnh bất thường" in r for r in advice.reasoning))

    def test_no_false_positive_counter_move_in_normal_trend(self):
        """Đảm bảo patch mới KHÔNG gây false positive khi trend đang diễn biến bình thường, không có biến động bất thường."""
        class FakeCandle:
            def __init__(self, close):
                self.close = close

        candles = [
            FakeCandle(close=4160.0), 
            FakeCandle(close=4158.0), 
            FakeCandle(close=4156.0),  # giảm đều, đúng với trend giảm
        ]
        snapshot = {
            "close": 4156.0, "ema_fast": 4158.0, "ema_slow": 4164.0,
            "rsi": 45.0, "bb_upper": 4170.0, "bb_lower": 4150.0,
            "atr": 10.0,
        }
        engine = ConfluenceDecisionEngine(CONFIG)
        advice = engine.decide(
            asset="XAU", timeframe="1h", snapshot=snapshot,
            recent_signals=[], recent_candles=candles
        )

        self.assertFalse(advice.counter_move_detected)
        self.assertEqual(advice.action, "SELL")

    def test_margin_to_price_conversion_correct(self):
        """Kiểm tra công thức cốt lõi: với leverage=5, margin_profit=10% PHẢI quy đổi đúng ra price_move=2.0%."""
        entry = 4159.30
        atr = 11.17
        engine = ConfluenceDecisionEngine(CONFIG)
        advice = engine.decide(
            asset="XAU", timeframe="1h",
            snapshot={"close": entry, "ema_fast": 4158.11, 
                      "ema_slow": 4162.64, "rsi": 38.3,
                      "bb_upper": 4164.63, "bb_lower": 4151.95, "atr": atr},
            recent_signals=[], recent_candles=[])

        self.assertTrue(advice.swing_mode)
        self.assertGreater(len(advice.tp_levels), 0)
        tp3 = advice.tp_levels[-1]
        self.assertEqual(tp3["margin_profit_pct"], 10.0)
        self.assertAlmostEqual(tp3["price_move_pct"], 2.0, places=2)
        # Với lệnh SELL: giá TP3 = entry - 2% = 4159.30 * 0.98 = 4076.114
        self.assertAlmostEqual(tp3["price"], 4076.114, places=2)

    def test_sl_margin_loss_calculated_with_leverage(self):
        """X5-DCA [R2]: Không đặt SL cố định 1.5x ATR ban đầu; cung cấp DCA trigger (-80% margin) và Liquidation proxy (-97.5% margin)."""
        entry = 4159.30
        atr = 11.17
        engine = ConfluenceDecisionEngine(CONFIG)
        advice = engine.decide(
            asset="XAU", timeframe="1h",
            snapshot={"close": entry, "ema_fast": 4158.11,
                      "ema_slow": 4162.64, "rsi": 38.3,
                      "bb_upper": 4164.63, "bb_lower": 4151.95, "atr": atr},
            recent_signals=[], recent_candles=[])

        self.assertIsNone(advice.stop_loss)
        self.assertEqual(advice.sl_margin_loss_pct, 0.0)
        self.assertAlmostEqual(advice.dca_trigger_price, round(entry * 1.16, 4), places=2)
        self.assertAlmostEqual(advice.liquidation_proxy_price, round(entry * 1.195, 4), places=2)
        self.assertIn("Breakeven SL", advice.sl_rule)

    def test_ui_always_shows_both_units(self):
        """Đảm bảo mỗi tp_level LUÔN có cả 2 field price_move_pct VÀ margin_profit_pct, không được thiếu field nào."""
        entry = 4159.30
        atr = 11.17
        engine = ConfluenceDecisionEngine(CONFIG)
        advice = engine.decide(
            asset="XAU", timeframe="1h",
            snapshot={"close": entry, "ema_fast": 4158.11, 
                      "ema_slow": 4162.64, "rsi": 38.3,
                      "bb_upper": 4164.63, "bb_lower": 4151.95, "atr": atr},
            recent_signals=[], recent_candles=[])

        self.assertGreater(len(advice.tp_levels), 0)
        for level in advice.tp_levels:
            self.assertIn("price_move_pct", level)
            self.assertIn("margin_profit_pct", level)
            self.assertIn("close_pct", level)
            self.assertIn("holding_estimate", level)
            self.assertIn("price", level)
            self.assertIn("label", level)

    def test_4h_timeframe_integration(self):
        """Kiểm tra tích hợp khung nến 4h cho cả 3 tài sản và logic tính swing holding period."""
        # 1. Kiểm tra cấu hình assets có chứa 4h
        for asset in ("BTC", "XAU", "XAG", "WTI", "BRENT"):
            self.assertIn("4h", CONFIG["assets"][asset]["timeframes"])

        # 2. Kiểm tra Confluence Engine nhận diện 4h là swing_mode
        engine = ConfluenceDecisionEngine(CONFIG)
        entry = 65000.0
        atr = 500.0
        adv_4h = engine.decide(
            asset="BTC", timeframe="4h",
            snapshot={"close": entry, "ema_fast": 65500.0, "ema_slow": 64000.0,
                      "rsi": 62.0, "bb_upper": 66000.0, "bb_mid": 65000.0, "bb_lower": 64000.0, "atr": atr},
            recent_signals=[], recent_candles=[]
        )
        self.assertTrue(adv_4h.swing_mode)
        self.assertGreater(len(adv_4h.tp_levels), 0)

        # 3. Kiểm tra ước lượng holding period cho 4h
        # Với khoảng cách 2 * (0.46 * atr) = 460 -> 2 nến 4h = 8h
        hold = engine.estimate_holding_period(price_distance=460.0, atr=atr, timeframe="4h")
        self.assertEqual(hold["candles"], 2)
        self.assertEqual(hold["hours"], 8.0)
        self.assertEqual(hold["time_label"], "8h")

    def test_advice_invalidated_when_price_crosses_sl(self):
        """Regression test: tái hiện ĐÚNG case XAU 1h đã quan sát — 
        SELL advice với SL=4132.74, giá hiện tại=4139.86 (đã vượt SL) 
        PHẢI trả về status=invalidated."""
        advice = TradeAdvice(
            action="SELL", entry_price=4112.6056, 
            stop_loss=4132.7379, confidence="Trung bình", 
            confidence_score=3, entry_type="now", entry_zone=None,
            take_profit_1=4071.4795, take_profit_2=4050.9165,
            tp2_rule="", reasoning=[], conflict_detected=False,
            mtf_agreement=None,
        )
        validity = check_advice_validity(
            advice, current_price=4139.86, atr=11.17, cfg=CONFIG
        )
        self.assertEqual(validity["status"], "invalidated")
        self.assertIn("vượt qua mức Cắt Lỗ", validity["reason"])
        self.assertGreater(validity["price_drift_atr"], 2.0)

    def test_advice_stale_but_not_invalidated(self):
        """Giá trôi > 1x ATR nhưng chưa chạm SL => status=stale, 
        không phải invalidated."""
        advice = TradeAdvice(
            action="BUY", entry_price=100.0, 
            stop_loss=95.0, confidence="Trung bình",
            confidence_score=3, entry_type="now", entry_zone=None,
            take_profit_1=105.0, take_profit_2=110.0,
            tp2_rule="", reasoning=[], conflict_detected=False,
            mtf_agreement=None,
        )
        validity = check_advice_validity(
            advice, current_price=105.5, atr=4.0, cfg=CONFIG
        )
        self.assertEqual(validity["status"], "stale")
        self.assertIn("đáng kể", validity["reason"])
        self.assertEqual(validity["price_drift_atr"], 1.38)

    def test_advice_fresh_when_price_barely_moved(self):
        """Giá gần như không đổi => status=fresh, không cảnh báo thừa."""
        advice = TradeAdvice(
            action="SELL", entry_price=100.0, 
            stop_loss=105.0, confidence="Trung bình",
            confidence_score=3, entry_type="now", entry_zone=None,
            take_profit_1=95.0, take_profit_2=90.0,
            tp2_rule="", reasoning=[], conflict_detected=False,
            mtf_agreement=None,
        )
        validity = check_advice_validity(
            advice, current_price=100.3, atr=4.0, cfg=CONFIG
        )
        self.assertEqual(validity["status"], "fresh")
        self.assertIsNone(validity["reason"])

    def test_wait_action_never_flagged_invalid(self):
        """Advice với action=WAIT không có Entry/SL thực nên luôn 
        PHẢI trả về fresh, không bao giờ invalidated/stale."""
        advice = TradeAdvice(
            action="WAIT", entry_price=None, 
            stop_loss=None, confidence="Thấp",
            confidence_score=0, entry_type="none", entry_zone=None,
            take_profit_1=None, take_profit_2=None,
            tp2_rule="", reasoning=[], conflict_detected=False,
            mtf_agreement=None,
        )
        validity = check_advice_validity(
            advice, current_price=100.0, atr=4.0, cfg=CONFIG
        )
        self.assertEqual(validity["status"], "fresh")
        self.assertIsNone(validity["reason"])

    def test_handle_snapshot_validity_field(self):
        """Kiểm tra endpoint /api/snapshot gắn field validity vào advice."""
        orch = IndicatorOrchestrator()
        server = DashboardServer(orch, "127.0.0.1", 8080)

        buf = CircularBuffer(50, "XAU", "1h")
        buf.push(Candle(ts=1700000000, open=4110.0, high=4145.0, low=4100.0, close=4139.86))
        orch._bufs["XAU"] = {"1h": buf}
        orch._latest_indicators["XAU"] = {"1h": {"close": 4139.86, "atr": 11.17}}

        adv = TradeAdvice(
            action="SELL", entry_price=4112.6056, stop_loss=4132.7379,
            confidence="Trung bình", confidence_score=3, entry_type="now", entry_zone=None,
            take_profit_1=4071.4795, take_profit_2=4050.9165, tp2_rule="",
            reasoning=[], conflict_detected=False, mtf_agreement=None
        )
        orch._latest_advice["XAU"] = {"1h": adv}

        class MockRequest:
            pass

        resp = asyncio.run(server.handle_snapshot(MockRequest()))
        self.assertEqual(resp.status, 200)
        import json
        payload = json.loads(resp.text)
        self.assertIn("advice", payload)
        self.assertIn("XAU", payload["advice"])
        self.assertIn("1h", payload["advice"]["XAU"])
        adv_json = payload["advice"]["XAU"]["1h"]
        self.assertIn("validity", adv_json)
        self.assertEqual(adv_json["validity"]["status"], "invalidated")
        self.assertIn("vượt qua mức Cắt Lỗ", adv_json["validity"]["reason"])

    def test_entry_zone_updated_when_price_reaches_new_ema(self):
        """Tái hiện đúng case XAU: entry_zone cũ=4129.55, EMA20 mới=4135.19, 
        giá hiện tại=4135.19 (đã chạm EMA20 mới) => status=zone_updated."""
        advice = TradeAdvice(
            action="SELL", entry_type="wait_pullback", 
            entry_zone=4129.5504, entry_price=None,
            stop_loss=4151.1098, confidence="Trung bình",
            confidence_score=3, take_profit_1=4090.0,
            take_profit_2=4070.0, tp2_rule="", reasoning=[],
            conflict_detected=False, mtf_agreement=None,
        )
        validity = check_advice_validity(
            advice, current_price=4135.19, current_ema_fast=4135.19, 
            atr=14.37, cfg=CONFIG
        )
        
        self.assertEqual(validity["status"], "zone_updated")
        self.assertAlmostEqual(validity["updated_entry_zone"], 4135.19, places=2)
        self.assertIn("thay đổi theo chỉ báo mới nhất", validity["reason"])

    def test_entry_zone_drifted_but_price_not_there_yet(self):
        """EMA20 đã đổi nhiều nhưng giá hiện tại vẫn chưa chạm vùng mới 
        => status=zone_drifted (chỉ cảnh báo, chưa nâng cấp thành 'vào ngay')."""
        advice = TradeAdvice(
            action="SELL", entry_type="wait_pullback", entry_zone=4129.55,
            entry_price=None, stop_loss=4200.0, confidence="Trung bình",
            confidence_score=3, take_profit_1=4090.0, take_profit_2=4070.0,
            tp2_rule="", reasoning=[], conflict_detected=False, mtf_agreement=None,
        )
        validity = check_advice_validity(
            advice, current_price=4150.0, current_ema_fast=4140.0, 
            atr=14.37, cfg=CONFIG
        )
        self.assertEqual(validity["status"], "zone_drifted")
        self.assertIn("dịch chuyển", validity["reason"])

    def test_entry_now_type_unaffected_by_zone_check(self):
        """entry_type='now' (không phải wait_pullback) không được áp dụng 
        logic zone-drift mới này."""
        advice = TradeAdvice(
            action="SELL", entry_type="now", entry_price=100.0, 
            entry_zone=None, stop_loss=105.0, confidence="Trung bình",
            confidence_score=3, take_profit_1=95.0, take_profit_2=90.0,
            tp2_rule="", reasoning=[], conflict_detected=False, mtf_agreement=None,
        )
        validity = check_advice_validity(
            advice, current_price=100.5, current_ema_fast=102.0, 
            atr=4.0, cfg=CONFIG
        )
        self.assertEqual(validity["status"], "fresh")

    def test_tracker_creates_only_for_valid_buy_sell_advice(self):
        """WAIT, confidence thấp, invalidated advice không được tạo track."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            # 1. Action WAIT
            wait_adv = TradeAdvice(action="WAIT", confidence="Cao", confidence_score=4, entry_price=100.0, stop_loss=95.0, take_profit_1=105.0)
            self.assertFalse(tracker.should_create_track(wait_adv, "BTC", "1h"))

            # 2. Confidence Thấp
            low_conf = TradeAdvice(action="BUY", confidence="Thấp", confidence_score=1, entry_price=100.0, stop_loss=95.0, take_profit_1=105.0)
            self.assertFalse(tracker.should_create_track(low_conf, "BTC", "1h"))

            # 3. Validity Invalidated
            inv_adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_price=100.0, stop_loss=95.0, take_profit_1=105.0, validity={"status": "invalidated"})
            self.assertFalse(tracker.should_create_track(inv_adv, "BTC", "1h"))

            # 4. Valid BUY advice
            valid_adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_price=100.0, stop_loss=95.0, take_profit_1=105.0)
            self.assertTrue(tracker.should_create_track(valid_adv, "BTC", "1h"))

    def test_pending_pullback_entry_fills_only_when_candle_crosses_zone(self):
        """wait_pullback chỉ fill khi low <= entry <= high."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            adv = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4,
                entry_type="wait_pullback", entry_price=100.0, stop_loss=95.0, take_profit_1=105.0
            )
            track = tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            self.assertIsNotNone(track)
            self.assertEqual(track.status, TrackStatus.PENDING_ENTRY.value)

            # Candle 1: range [101, 105] không chứa entry 100
            c1 = Candle(ts=2000, open=102.0, high=105.0, low=101.0, close=104.0, volume=10.0)
            res1 = tracker.process_closed_candle("BTC", "1h", c1)
            self.assertEqual(res1.status, TrackStatus.PENDING_ENTRY.value)

            # Candle 2: range [99, 103] đi qua entry 100 -> Fill!
            c2 = Candle(ts=3000, open=101.0, high=103.0, low=99.0, close=102.0, volume=10.0)
            res2 = tracker.process_closed_candle("BTC", "1h", c2)
            self.assertEqual(res2.status, TrackStatus.OPEN.value)
            self.assertEqual(res2.actual_entry, 100.0)

    def test_entry_does_not_evaluate_tp_or_sl_on_same_candle(self):
        """Intrabar limit fill (wait_pullback filled after open, SL not breached) does NOT credit TP on the same bar."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            adv = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4,
                entry_type="wait_pullback", entry_zone=100.0, stop_loss=90.0, take_profit_1=110.0
            )
            track = tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)

            # Bar opens at 102 (> 100), dips to 95 (fills limit 100, does NOT hit SL=90) and rallies to 120 -> stay OPEN
            c1 = Candle(ts=2000, open=102.0, high=120.0, low=95.0, close=105.0, volume=10.0)
            res = tracker.process_closed_candle("BTC", "1h", c1)
            self.assertEqual(res.status, TrackStatus.OPEN.value)
            self.assertEqual(res.entry_filled_at_ts, 2000)

    def test_sell_tp1_then_stop_loss_calculates_weighted_r(self):
        """X5-DCA SELL đạt TP1 (+1.0% giá = 99.0, 40%) kích hoạt Breakeven SL tại 100.0, sau đó SL phần 60% còn lại."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            adv = TradeAdvice(
                action="SELL", confidence="Cao", confidence_score=4,
                entry_type="now", entry_price=100.0, stop_loss=None,
                tp_levels=[
                    {"label": "TP1", "price": 99.0, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": 98.5, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": 98.0, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ]
            )
            tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)

            # Nến 1: Fill Entry tại 100.0 (entry-bar suppression)
            c1 = Candle(ts=2000, open=100.0, high=101.0, low=99.5, close=100.0, volume=1.0)
            tracker.process_closed_candle("BTC", "1h", c1)

            # Nến 2: Chạm TP1 = 99.0 (high=99.8 < BE, low=98.8 <= 99.0, close=99.2)
            # Đóng 40% (0.3 qty): pnl = 0.3 * (100 - 99) = +0.30, kích hoạt sl_active=True @ 100.0
            c2 = Candle(ts=3000, open=99.6, high=99.8, low=98.8, close=99.2, volume=1.0)
            res2 = tracker.process_closed_candle("BTC", "1h", c2)
            self.assertEqual(res2.status, TrackStatus.PARTIAL_TP1.value)
            self.assertTrue(res2.sl_active)
            self.assertAlmostEqual(res2.sl_price, 100.0, places=4)
            self.assertGreater(res2.gross_realized_pnl, 0.29)

            # Nến 3: Chạm Breakeven SL (high=100.5 >= 100.0) -> CLOSED_SL phần 60% còn lại
            c3 = Candle(ts=4000, open=99.5, high=100.5, low=99.4, close=100.2, volume=1.0)
            res3 = tracker.process_closed_candle("BTC", "1h", c3)
            self.assertEqual(res3.status, TrackStatus.CLOSED_SL.value)
            self.assertGreater(res3.net_pnl_usdt, 0.0)

    def test_ambiguous_candle_excluded_from_win_loss_metrics(self):
        """X5-DCA: Xử lý nến theo thứ tự tất định Open->Bất lợi->TP->Pullback (không sinh AMBIGUOUS), và loại pending_expired khỏi win/loss."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            # Case BUY: chạm TP1 (101) rồi close pullback dưới 100.0 -> tất định CLOSED_SL tại Breakeven SL
            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            c1 = Candle(ts=2000, open=100.0, high=101.0, low=99.0, close=100.0, volume=1.0)
            tracker.process_closed_candle("BTC", "1h", c1)

            c2 = Candle(ts=3000, open=100.0, high=101.2, low=94.0, close=99.0, volume=1.0)
            res_buy = tracker.process_closed_candle("BTC", "1h", c2)
            self.assertEqual(res_buy.status, TrackStatus.CLOSED_SL.value)

            # Case pending limit không khớp và hết hạn -> pending_expired_count=1, không tính closed_count
            adv_pend = TradeAdvice(action="SELL", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=120.0, take_profit_1=118.8)
            tracker.maybe_create_track("XAU", "1h", adv_pend, candle_ts=1000)
            for idx in range(1, 6):
                tracker.process_closed_candle("XAU", "1h", Candle(ts=1000 + idx * 3600, open=100.0, high=101.0, low=99.0, close=100.0, volume=1.0))

            m = tracker.get_metrics("ALL", "ALL", "ALL")
            self.assertEqual(m["ambiguous_count"], 0)
            self.assertEqual(m["closed_count"], 1)
            self.assertEqual(m["pending_expired_count"], 1)

    def test_invalidated_advice_before_entry_is_not_counted_as_loss(self):
        """Advice invalidated trước Entry không được coi là lệnh thua."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_price=100.0, stop_loss=95.0, take_profit_1=105.0)
            tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)

            # Nến chưa chạm entry nhưng latest_advice bị invalidated
            inv_advice = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_price=100.0, stop_loss=95.0, take_profit_1=105.0, validity={"status": "invalidated"})
            c1 = Candle(ts=2000, open=102.0, high=104.0, low=101.0, close=103.0, volume=1.0)
            res = tracker.process_closed_candle("BTC", "1h", c1, latest_advice=inv_advice)

            self.assertEqual(res.status, TrackStatus.INVALIDATED.value)
            self.assertEqual(res.realized_r, 0.0)

            m = tracker.get_metrics("ALL", "ALL", "ALL")
            self.assertEqual(m["invalidated_count"], 1)
            self.assertEqual(m["loss_count"], 0)

    def test_pending_track_expires_after_configured_candles(self):
        """Pending entry quá hạn phải thành EXPIRED."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            cfg = dict(CONFIG)
            cfg["TRACK_PENDING_EXPIRY_CANDLES"] = {"1h": 2}
            tracker = SignalOutcomeTracker(db_path=db_path, config=cfg)

            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_price=100.0, stop_loss=95.0, take_profit_1=105.0)
            track = tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            self.assertEqual(track.expiry_at_ts, 1000 + 2 * 3600)

            # Nến 1: ts=2000 (chưa quá 1000 + 7200 = 8200)
            c1 = Candle(ts=2000, open=105.0, high=106.0, low=104.0, close=105.0, volume=1.0)
            tracker.process_closed_candle("BTC", "1h", c1)
            self.assertEqual(track.status, TrackStatus.PENDING_ENTRY.value)

            # Nến 2: ts=8500 (vượt quá 8200)
            c2 = Candle(ts=8500, open=105.0, high=106.0, low=104.0, close=105.0, volume=1.0)
            res = tracker.process_closed_candle("BTC", "1h", c2)
            self.assertEqual(res.status, TrackStatus.EXPIRED.value)

    def test_metrics_profit_factor_and_expectancy(self):
        """Kiểm tra công thức Profit Factor, Expectancy và Total R."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            # Giả lập 2 track thắng (+2R, +1R) và 1 track thua (-1R)
            t1 = SignalTrack(track_id="t1", created_at_ts=100, created_at_str="", asset="BTC", timeframe="1h", direction="BUY", confidence="Cao", confidence_score=4, status=TrackStatus.CLOSED_TP3.value, entry_type="now", planned_entry=100.0, actual_entry=100.0, entry_filled_at_ts=100, stop_loss=95.0, tp_levels=[], initial_advice_validity="fresh", advice_reasoning=[], realized_r=2.0)
            t2 = SignalTrack(track_id="t2", created_at_ts=200, created_at_str="", asset="BTC", timeframe="1h", direction="BUY", confidence="Cao", confidence_score=4, status=TrackStatus.CLOSED_TP3.value, entry_type="now", planned_entry=100.0, actual_entry=100.0, entry_filled_at_ts=200, stop_loss=95.0, tp_levels=[], initial_advice_validity="fresh", advice_reasoning=[], realized_r=1.0)
            t3 = SignalTrack(track_id="t3", created_at_ts=300, created_at_str="", asset="BTC", timeframe="1h", direction="BUY", confidence="Cao", confidence_score=4, status=TrackStatus.CLOSED_SL.value, entry_type="now", planned_entry=100.0, actual_entry=100.0, entry_filled_at_ts=300, stop_loss=95.0, tp_levels=[], initial_advice_validity="fresh", advice_reasoning=[], realized_r=-1.0)

            tracker._save_track(t1)
            tracker._save_track(t2)
            tracker._save_track(t3)

            m = tracker.get_metrics("ALL", "ALL", "ALL")
            self.assertEqual(m["win_count"], 2)
            self.assertEqual(m["loss_count"], 1)
            self.assertEqual(m["closed_count"], 3)
            self.assertAlmostEqual(m["total_r"], 2.0, places=2)
            # Profit Factor = (2.0 + 1.0) / 1.0 = 3.0
            self.assertEqual(m["profit_factor"], 3.0)
            # Expectancy = 2.0 / 3 = 0.67R
            self.assertAlmostEqual(m["expectancy_r"], 0.67, places=2)

    def test_metrics_does_not_claim_profit_with_under_30_samples(self):
        """Sample < 30 phải trả sample_size_warning."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            t1 = SignalTrack(track_id="t1", created_at_ts=100, created_at_str="", asset="BTC", timeframe="1h", direction="BUY", confidence="Cao", confidence_score=4, status=TrackStatus.CLOSED_TP3.value, entry_type="now", planned_entry=100.0, actual_entry=100.0, entry_filled_at_ts=100, stop_loss=95.0, tp_levels=[], initial_advice_validity="fresh", advice_reasoning=[], realized_r=2.0)
            tracker._save_track(t1)

            m = tracker.get_metrics("ALL", "ALL", "ALL")
            self.assertIsNotNone(m["sample_size_warning"])
            self.assertIn("tối thiểu 30", m["sample_size_warning"])

    def test_tracker_database_is_bounded(self):
        """Khi vượt TRACKER_MAX_HISTORY_RECORDS, phải trim terminal records cũ."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test.db")
            cfg = dict(CONFIG)
            cfg["TRACKER_MAX_HISTORY_RECORDS"] = 5
            tracker = SignalOutcomeTracker(db_path=db_path, config=cfg)

            # Insert 7 terminal tracks
            for i in range(7):
                t = SignalTrack(
                    track_id=f"t_{i}", created_at_ts=1000 + i, created_at_str="", asset="BTC", timeframe="1h",
                    direction="BUY", confidence="Cao", confidence_score=4, status=TrackStatus.CLOSED_SL.value,
                    entry_type="now", planned_entry=100.0, actual_entry=100.0, entry_filled_at_ts=1000 + i,
                    stop_loss=95.0, tp_levels=[], initial_advice_validity="fresh", advice_reasoning=[],
                    realized_r=-1.0
                )
                tracker._save_track(t)

            tracker._trim_database_if_needed()

            with tracker._get_connection() as conn:
                cnt = conn.execute("SELECT COUNT(*) as c FROM signal_tracks").fetchone()["c"]
                self.assertLessEqual(cnt, 5)


class TestRsiZoneConsistency(unittest.TestCase):
    def test_rsi_label_consistency_across_widgets(self):
        """Đảm bảo cùng 1 giá trị RSI cho cùng 1 nhãn ở cả Gauge và Advice Card."""
        from engine import build_market_mood_gauge, classify_rsi_zone, RSI_ZONE_LABEL_MAP
        rsi_value = 63.6
        gauge_label = build_market_mood_gauge(rsi=rsi_value)["rsi_label"]
        advice_reasoning_zone = classify_rsi_zone(rsi_value)
        self.assertEqual(RSI_ZONE_LABEL_MAP[advice_reasoning_zone], gauge_label)

    def test_rsi_boundary_60_is_lean_overbought(self):
        from engine import classify_rsi_zone
        self.assertEqual(classify_rsi_zone(60.0), "LEAN_OVERBOUGHT")
        self.assertEqual(classify_rsi_zone(59.9), "NEUTRAL")

    def test_gauge_uses_same_classify_function_as_confluence_engine(self):
        # Regression chống tái phát: đảm bảo Gauge không tự định nghĩa ngưỡng riêng
        import inspect
        from engine import build_market_mood_gauge
        gauge_source = inspect.getsource(build_market_mood_gauge)
        self.assertIn("classify_rsi_zone", gauge_source,
            "Gauge phải gọi classify_rsi_zone() dùng chung, không tự if/elif ngưỡng riêng")



# ============================================================================
# UNIT TESTS REGRESSION CHO PROMPT 4: LOẠI BỎ 15M, ẨN ACTION, ROWCOUNT & DỌN ORPHAN CODE
# ============================================================================

class TestPrompt4DeprecationAndActionHiding(unittest.TestCase):
    """
    Test suite regression cho Prompt 4: Loại bỏ 15m, ẩn Action khi confidence Thấp,
    kiểm tra rowcount migration chính xác và loại bỏ orphan code 15m.
    """

    def test_15m_stub_structure(self):
        """1. Stub 15m phải đúng schema: status=deprecated, available=False, candles=[], advice=None."""
        from engine import build_timeframe_payload
        payload = build_timeframe_payload("BTC", "15m")
        self.assertEqual(payload["status"], "deprecated")
        self.assertFalse(payload["available"])
        self.assertEqual(payload["timeframe"], "15m")
        self.assertEqual(payload["candles"], [])
        self.assertIsNone(payload["advice"])
        self.assertEqual(payload["replacement_timeframes"], ["1h", "4h"])
        self.assertGreater(len(payload["reason"]), 0)

    def test_15m_key_still_present_in_schema(self):
        """2. Key '15m' vẫn phải tồn tại trong snapshot schema của mọi asset dưới dạng stub."""
        from engine import build_snapshot
        snapshot = build_snapshot()
        self.assertIn("timeframes", snapshot)
        for asset in ("BTC", "XAU", "XAG", "WTI", "BRENT"):
            self.assertIn(asset, snapshot["timeframes"], f"Thiếu asset {asset} trong timeframes")
            self.assertIn("15m", snapshot["timeframes"][asset], f"Thiếu key 15m cho {asset}")
            self.assertEqual(snapshot["timeframes"][asset]["15m"]["status"], "deprecated")

    def test_confidence_low_hides_action(self):
        """3. Khi confidence LOW/Thấp: display_action=HIDDEN, giấu Entry/SL/TP nhưng giữ reasoning."""
        from engine import make_advice, build_advice_payload
        adv = make_advice(
            action="BUY",
            confidence="LOW",
            entry=50000.0,
            sl=49000.0,
            tp1=51000.0,
            tp2=52000.0,
            reasoning=["Tín hiệu RSI phân kỳ yếu"]
        )
        payload = build_advice_payload(adv)
        self.assertEqual(payload["display_action"], "HIDDEN")
        self.assertIsNone(payload["entry_price"])
        self.assertIsNone(payload["tp1_price"])
        self.assertIsNone(payload["tp2_price"])
        self.assertIsNone(payload["sl_price"])
        self.assertGreater(len(payload["reasoning"]), 0)
        self.assertEqual(payload["display_label"], "Tín hiệu yếu – chưa đủ điều kiện khuyến nghị")

    def test_confidence_medium_shows_action(self):
        """4. Khi confidence MEDIUM/Trung bình: display_action giữ nguyên, hiển thị đầy đủ Entry/SL/TP."""
        from engine import make_advice, build_advice_payload
        adv = make_advice(
            action="BUY",
            confidence="MEDIUM",
            entry=50000.0,
            sl=49000.0,
            tp1=51000.0,
            tp2=52000.0,
            reasoning=["Xu hướng tăng rõ ràng"]
        )
        payload = build_advice_payload(adv)
        self.assertEqual(payload["display_action"], "BUY")
        self.assertEqual(payload["entry_price"], 50000.0)
        self.assertEqual(payload["sl_price"], 49000.0)
        self.assertEqual(payload["tp1_price"], 51000.0)
        self.assertEqual(payload["tp2_price"], 52000.0)

    def test_wait_action_never_hidden_regardless_confidence(self):
        """5. Action WAIT không bao giờ bị ẩn thành HIDDEN bất kể confidence là LOW hay HIGH."""
        from engine import make_advice, build_advice_payload
        for conf in ("LOW", "Thấp", "MEDIUM", "Trung bình", "HIGH", "Cao"):
            adv = make_advice(action="WAIT", confidence=conf)
            payload = build_advice_payload(adv)
            self.assertEqual(payload["display_action"], "WAIT", f"WAIT bị đổi thành {payload['display_action']} ở confidence {conf}")

    def test_fetcher_interval_map_has_no_15m(self):
        """6. INTERVAL_MAP của BinanceFetcher và TwelveDataFetcher tuyệt đối không chứa key 15m."""
        from engine import BinanceFetcher, TwelveDataFetcher
        self.assertNotIn("15m", BinanceFetcher.INTERVAL_MAP)
        self.assertNotIn("15m", TwelveDataFetcher.INTERVAL_MAP)
        self.assertNotIn("15min", TwelveDataFetcher.INTERVAL_MAP)

    def test_orchestrator_loop_skips_15m(self):
        """7. Orchestrator.run_cycle() chỉ xử lý 1h và 4h, bỏ qua hoàn toàn 15m."""
        from engine import Orchestrator
        from unittest.mock import patch
        orch = Orchestrator()
        processed_timeframes = []

        def mock_process(self_orch, asset, tf):
            processed_timeframes.append(tf)

        with patch.object(Orchestrator, "_process_timeframe", mock_process):
            orch.run_cycle()

        self.assertGreater(len(processed_timeframes), 0)
        self.assertNotIn("15m", processed_timeframes)
        self.assertTrue(set(processed_timeframes).issubset({"1h", "4h"}))

    def test_migration_closes_stale_15m_tracks(self):
        """8. migrate_deprecated_timeframe_trades đóng tất cả track 15m chưa đóng thành 'expired' với result_note chuẩn."""
        import sqlite3
        from unittest.mock import MagicMock
        from engine import migrate_deprecated_timeframe_trades, IndicatorOrchestrator

        # Case 1: Gọi trực tiếp hàm standalone với conn
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_file = os.path.join(tmp_dir, "test_mig_standalone.db")
            conn = sqlite3.connect(db_file)
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY,
                    asset TEXT,
                    timeframe TEXT,
                    status TEXT,
                    result_note TEXT
                )
            """)
            cursor.execute("INSERT INTO signal_tracks VALUES ('t1', 'BTC', '15m', 'open', NULL)")
            cursor.execute("INSERT INTO signal_tracks VALUES ('t2', 'BTC', '15m', 'pending_entry', NULL)")
            cursor.execute("INSERT INTO signal_tracks VALUES ('t3', 'BTC', '1h', 'open', NULL)")
            cursor.execute("INSERT INTO signal_tracks VALUES ('t4', 'BTC', '15m', 'tp_hit', 'closed_tp')")
            conn.commit()

            closed_cnt = migrate_deprecated_timeframe_trades(conn)
            self.assertEqual(closed_cnt, 2, "Hàm standalone phải đóng chính xác 2 track 15m chưa chốt")

            cursor.execute("SELECT track_id, status, result_note FROM signal_tracks ORDER BY track_id")
            rows = {r[0]: (r[1], r[2]) for r in cursor.fetchall()}
            conn.close()

            self.assertEqual(rows["t1"], ("expired", "timeframe_deprecated_migration"))
            self.assertEqual(rows["t2"], ("expired", "timeframe_deprecated_migration"))
            self.assertEqual(rows["t3"], ("open", None))
            self.assertEqual(rows["t4"], ("tp_hit", "closed_tp"))

        # Case 2: Gọi qua wrapper orch.migrate_deprecated_timeframe_trades(db_conn=conn)
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_file = os.path.join(tmp_dir, "test_mig_orch_conn.db")
            conn = sqlite3.connect(db_file)
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY,
                    asset TEXT,
                    timeframe TEXT,
                    status TEXT,
                    result_note TEXT
                )
            """)
            cursor.execute("INSERT INTO signal_tracks VALUES ('o1', 'BTC', '15m', 'open', NULL)")
            cursor.execute("INSERT INTO signal_tracks VALUES ('o2', 'BTC', '15m', 'partial_tp1', NULL)")
            cursor.execute("INSERT INTO signal_tracks VALUES ('o3', 'BTC', '4h', 'open', NULL)")
            conn.commit()

            orch = IndicatorOrchestrator()
            closed_cnt = orch.migrate_deprecated_timeframe_trades(db_conn=conn)
            self.assertEqual(closed_cnt, 2, "Wrapper orch(db_conn) phải đóng chính xác 2 track")

            cursor.execute("SELECT track_id, status, result_note FROM signal_tracks ORDER BY track_id")
            rows = {r[0]: (r[1], r[2]) for r in cursor.fetchall()}
            conn.close()

            self.assertEqual(rows["o1"], ("expired", "timeframe_deprecated_migration"))
            self.assertEqual(rows["o2"], ("expired", "timeframe_deprecated_migration"))
            self.assertEqual(rows["o3"], ("open", None))

        # Case 3: Nhánh fallback qua self.outcome_tracker.db_path khi không truyền db_conn
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_file = os.path.join(tmp_dir, "test_mig_fallback.db")
            conn = sqlite3.connect(db_file)
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY,
                    asset TEXT,
                    timeframe TEXT,
                    status TEXT,
                    result_note TEXT
                )
            """)
            cursor.execute("INSERT INTO signal_tracks VALUES ('fb1', 'BTC', '15m', 'pending_entry', NULL)")
            conn.commit()
            conn.close()

            orch = IndicatorOrchestrator()
            orch.outcome_tracker = MagicMock(db_path=db_file)
            closed_cnt = orch.migrate_deprecated_timeframe_trades()
            self.assertEqual(closed_cnt, 1, "Fallback qua outcome_tracker.db_path phải đóng đúng 1 track")

            verify_conn = sqlite3.connect(db_file)
            v_cur = verify_conn.cursor()
            v_cur.execute("SELECT status, result_note FROM signal_tracks WHERE track_id='fb1'")
            row = v_cur.fetchone()
            verify_conn.close()
            self.assertEqual(row, ("expired", "timeframe_deprecated_migration"))

    def test_btc_1h_case_regression_still_matches_verified_numbers(self):
        """9. Replay case BTC 1h đã verify: tính toán ra đúng chính xác các giá trị Entry, TP1, TP2, TP3, SL."""
        from engine import replay_case_btc_1h, build_advice_payload
        adv = replay_case_btc_1h()
        payload = build_advice_payload(adv)

        self.assertEqual(payload["action"], "SELL")
        self.assertAlmostEqual(payload["entry_price"], 81698.1219, places=2)
        self.assertAlmostEqual(payload["tp1_price"], 80881.1407, places=2)
        self.assertAlmostEqual(payload["tp2_price"], 80472.6501, places=2)
        self.assertAlmostEqual(payload["tp3_price"], 80064.1594, places=2)
        self.assertAlmostEqual(payload["sl_price"], 82594.2353, places=2)

    def test_performance_filters_case_insensitivity_and_defaults(self):
        """10. Đảm bảo query với timeframe='ALL', 'all', hoặc không truyền param đều không bị lọc nhầm."""
        import json
        from engine import SignalOutcomeTracker, SignalTrack, TrackStatus, DashboardServer, IndicatorOrchestrator

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "tracker_test.db")
            tracker = SignalOutcomeTracker(db_path=db_path)

            t1 = SignalTrack(
                track_id="track_1", created_at_ts=1000, created_at_str="2026-10-16 01:00:00 UTC",
                asset="BTC", timeframe="1h", direction="SELL", confidence="Trung bình", confidence_score=3,
                status=TrackStatus.OPEN.value, entry_type="now", planned_entry=80000.0, actual_entry=80000.0,
                entry_filled_at_ts=1000, stop_loss=81000.0, tp_levels=[], initial_advice_validity="fresh",
                advice_reasoning=["Test reasoning"], realized_r=0.0
            )
            t2 = SignalTrack(
                track_id="track_2", created_at_ts=2000, created_at_str="2026-10-16 02:00:00 UTC",
                asset="XAU", timeframe="4h", direction="BUY", confidence="Cao", confidence_score=4,
                status=TrackStatus.PENDING_ENTRY.value, entry_type="wait_pullback", planned_entry=4150.0, actual_entry=None,
                entry_filled_at_ts=None, stop_loss=4130.0, tp_levels=[], initial_advice_validity="fresh",
                advice_reasoning=["Test reasoning"], realized_r=0.0
            )
            tracker._save_track(t1)
            tracker._save_track(t2)

            # 1. Kiểm tra trực tiếp tracker.get_metrics
            self.assertEqual(tracker.get_metrics(timeframe="ALL")["total_tracks"], 2)
            self.assertEqual(tracker.get_metrics(timeframe="all")["total_tracks"], 2)
            self.assertEqual(tracker.get_metrics(timeframe="1h")["total_tracks"], 1)
            self.assertEqual(tracker.get_metrics(timeframe="4h")["total_tracks"], 1)

            # 2. Kiểm tra trực tiếp tracker.get_recent_tracks
            self.assertEqual(len(tracker.get_recent_tracks(timeframe="ALL")), 2)
            self.assertEqual(len(tracker.get_recent_tracks(timeframe="all")), 2)
            self.assertEqual(len(tracker.get_recent_tracks(timeframe="1h")), 1)

            # 3. Kiểm tra thông qua endpoint /api/performance của DashboardServer
            orch = IndicatorOrchestrator()
            orch.outcome_tracker = tracker
            server = DashboardServer(orch, "127.0.0.1", 8080)

            class MockRequest:
                def __init__(self, query):
                    self.query = query

            req1 = MockRequest({"asset": "ALL", "tf": "ALL", "confidence": "ALL"})
            res1 = asyncio.run(server.handle_performance(req1))
            data1 = json.loads(res1.text)
            self.assertEqual(len(data1["recent_tracks"]), 2)
            self.assertEqual(data1["metrics"]["total_tracks"], 2)

            req2 = MockRequest({})
            res2 = asyncio.run(server.handle_performance(req2))
            data2 = json.loads(res2.text)
            self.assertEqual(len(data2["recent_tracks"]), 2)
            self.assertEqual(data2["metrics"]["total_tracks"], 2)

    def test_orchestrator_migration_exact_count_and_status(self):
        """11. Kiểm tra migrate_deprecated_timeframe_trades đóng chính xác 1 track 15m thành 'expired'."""
        import sqlite3
        from engine import IndicatorOrchestrator
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test_mig_exact.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY,
                    asset TEXT,
                    timeframe TEXT,
                    status TEXT,
                    result_note TEXT
                )
            """)
            conn.execute("INSERT INTO signal_tracks VALUES ('tr_15m', 'BTC', '15m', 'pending_entry', NULL)")
            conn.execute("INSERT INTO signal_tracks VALUES ('tr_1h', 'BTC', '1h', 'pending_entry', NULL)")
            conn.commit()

            orch = IndicatorOrchestrator()
            closed_cnt = orch.migrate_deprecated_timeframe_trades(db_conn=conn)
            self.assertEqual(closed_cnt, 1, "closed_cnt phải đúng bằng 1 track được cập nhật")

            cursor = conn.cursor()
            cursor.execute("SELECT track_id, status, result_note FROM signal_tracks WHERE track_id='tr_15m'")
            row = cursor.fetchone()
            self.assertEqual(row[1], "expired")
            self.assertEqual(row[2], "timeframe_deprecated_migration")
            conn.close()

    def test_html_dashboard_no_15m_alias_ternary(self):
        """12. Xác nhận HTML_DASHBOARD không còn bất kỳ ternary alias 15m -> 15min nào."""
        from engine import HTML_DASHBOARD
        self.assertNotIn("'15min' :", HTML_DASHBOARD)
        self.assertNotIn('"15min" :', HTML_DASHBOARD)

    def test_handle_candles_15m_request_returns_empty_no_alias_lookup(self):
        """13. Gọi /api/candles?asset=BTC&tf=15m trả về [] do buffer 15m không còn tồn tại."""
        import json
        orch = IndicatorOrchestrator()
        server = DashboardServer(orch, "127.0.0.1", 8080)
        class MockRequest:
            def __init__(self, query):
                self.query = query
        req = MockRequest({"asset": "BTC", "tf": "15m"})
        resp = asyncio.run(server.handle_candles(req))
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(resp.text), [])


class TestOutcomeTrackerCandidateCheckLog(unittest.TestCase):
    """Prompt 1 / Check 1.6 — regression cho log chẩn đoán candidate_check.
    Không kiểm tra logic should_create_track() (đã có coverage riêng nếu tồn tại),
    chỉ xác nhận log được phát đúng, đúng field, và không làm đổi hành vi gốc."""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.tmp_db = os.path.join(self.tmp_dir, "test_tracker_candidate.db")
        self.tracker = SignalOutcomeTracker(db_path=self.tmp_db)

    def test_candidate_check_log_true_and_track_persisted(self):
        """is_candidate=True → log đúng field, track ghi vào DB."""
        advice = TradeAdvice(
            action="BUY",
            confidence="Cao",
            confidence_score=5,
            entry_type="now",
            entry_price=4150.0,
            stop_loss=4100.0,
            take_profit_1=4190.0,
            take_profit_2=4210.0,
            tp_levels=[
                {"label": "TP1", "price": 4190.0, "close_pct": 0.4, "margin_profit_pct": 5.0},
            ],
            reasoning=["unit test candidate_check true"],
        )
        with self.assertLogs("indicator", level="INFO") as cm:
            track = self.tracker.maybe_create_track(
                asset="XAU_TEST",
                timeframe="1h",
                advice=advice,
                candle_ts=1700000000,
            )

        self.assertIsNotNone(track, "Advice hợp lệ phải tạo được track")

        joined = "\n".join(cm.output)
        self.assertIn("[OUTCOME_TRACKER_DEBUG] candidate_check", joined)
        self.assertIn("asset=XAU_TEST", joined)
        self.assertIn("tf=1h", joined)
        self.assertIn("action=BUY", joined)
        self.assertIn("confidence=Cao", joined)
        self.assertIn("is_candidate=True", joined)

        import sqlite3
        conn = sqlite3.connect(self.tracker.db_path)
        rows = conn.execute(
            "SELECT * FROM signal_tracks WHERE asset='XAU_TEST'"
        ).fetchall()
        conn.close()
        self.assertEqual(len(rows), 1, "Track phải được ghi vào DB khi is_candidate=True")

    def test_candidate_check_log_false_low_confidence_no_track(self):
        """is_candidate=False (confidence=Thấp) → log đúng field, không ghi DB."""
        advice = TradeAdvice(
            action="BUY",
            confidence="Thấp",    # LOW → should_create_track() reject
            confidence_score=1,
            entry_type="now",
            entry_price=4150.0,
            stop_loss=4100.0,
            take_profit_1=4190.0,
        )
        with self.assertLogs("indicator", level="INFO") as cm:
            track = self.tracker.maybe_create_track(
                asset="XAU_TEST2",
                timeframe="1h",
                advice=advice,
                candle_ts=1700000000,
            )

        self.assertIsNone(track, "Confidence Thấp không được tạo track")

        joined = "\n".join(cm.output)
        self.assertIn("[OUTCOME_TRACKER_DEBUG] candidate_check", joined)
        self.assertIn("confidence=Thấp", joined)
        self.assertIn("is_candidate=False", joined)

        import sqlite3
        conn = sqlite3.connect(self.tracker.db_path)
        rows = conn.execute(
            "SELECT * FROM signal_tracks WHERE asset='XAU_TEST2'"
        ).fetchall()
        conn.close()
        self.assertEqual(len(rows), 0, "Không được ghi track khi is_candidate=False")


class TestRsiZoneSSOTAcrossAllIndicatorSources(unittest.TestCase):
    """Prompt 3 (mở rộng) — đảm bảo rsi_zone nhất quán ở cả 3 điểm ghi
    _latest_indicators: init (_init_buffers), hot-reload (reload_asset_buffers),
    nến đóng (_process). Tái hiện đúng lớp bug quan sát: RSI=63.6 từng bị
    phân loại khác nhau do nhiều bộ ngưỡng JS độc lập (70/30 vs 60/40)."""

    def _make_buf(self, n=40):
        buf = CircularBuffer(50, "BTC", "1h")
        for i in range(n):
            buf.push(Candle(
                ts=1000 + i * 3600,
                open=100.0 + i * 0.3,
                high=105.0 + i * 0.3,
                low=95.0 + i * 0.3,
                close=100.0 + i * 0.5,
                volume=10.0,
            ))
        return buf

    def test_helper_adds_rsi_zone_matching_classify_rsi_zone(self):
        from engine import classify_rsi_zone, _compute_indicators_with_zone
        buf = self._make_buf()
        ind = _compute_indicators_with_zone(buf)
        self.assertIn("rsi", ind)
        self.assertIn("rsi_zone", ind)
        expected_zone = classify_rsi_zone(ind["rsi"], cfg=CONFIG)
        self.assertEqual(ind["rsi_zone"], expected_zone)

    def test_rsi_field_and_all_other_fields_unchanged(self):
        """Constraint #6: chỉ thêm field rsi_zone, không đổi field nào khác."""
        from engine import _compute_indicators_with_zone
        buf_plain = self._make_buf()
        buf_wrapped = self._make_buf()
        ind_plain = IndicatorEngine.compute_all(buf_plain)
        ind_wrapped = _compute_indicators_with_zone(buf_wrapped)

        for key, value in ind_plain.items():
            self.assertIn(key, ind_wrapped)
            self.assertEqual(ind_wrapped[key], value, f"Field '{key}' bị thay đổi")

        self.assertNotIn("rsi_zone", ind_plain)
        self.assertIn("rsi_zone", ind_wrapped)

    def test_zone_boundaries_59_9_60_0_69_9(self):
        from engine import classify_rsi_zone
        self.assertEqual(classify_rsi_zone(59.9, cfg=CONFIG), "NEUTRAL")
        self.assertEqual(classify_rsi_zone(60.0, cfg=CONFIG), "LEAN_OVERBOUGHT")
        self.assertEqual(classify_rsi_zone(69.9, cfg=CONFIG), "LEAN_OVERBOUGHT")

    def test_no_duplicate_direct_compute_all_calls_outside_helper(self):
        """Chặn tái phát lệch pha: chỉ được có đúng 1 lời gọi
        IndicatorEngine.compute_all(buf) trong toàn bộ engine.py —
        bên trong _compute_indicators_with_zone(). Nếu có call site khác
        bỏ qua helper, rsi_zone sẽ lại lệch pha như bug gốc."""
        with open("engine.py", encoding="utf-8") as f:
            src = f.read()
        direct_calls = src.count("IndicatorEngine.compute_all(buf)")
        self.assertEqual(
            direct_calls, 1,
            "Phát hiện có call site tính indicators KHÔNG qua "
            "_compute_indicators_with_zone() — nguy cơ rsi_zone lệch pha."
        )

class TestHandleIndexSSOT(unittest.TestCase):
    """
    Kiểm thử bảo đảm handle_index() dùng HTML_DASHBOARD làm SSOT duy nhất,
    không đọc file dashboard.html và không bao giờ bị override bởi file trên đĩa.
    """

    def test_handle_index_contains_all_ssot_signatures(self):
        """Chiều 1: response của handle_index phải chứa đủ cả 3 chữ ký của Prompt 3 & Prompt 4."""
        from engine import HTML_DASHBOARD
        server = DashboardServer(orchestrator=None, host="127.0.0.1", port=8080)
        resp = asyncio.run(server.handle_index(None))
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.content_type, "text/html")
        self.assertEqual(resp.charset, "utf-8")
        self.assertEqual(resp.text, HTML_DASHBOARD)

        # Chữ ký Prompt 3
        self.assertIn("RSI_GAUGE_LABELS", resp.text)
        self.assertIn("RSI_TABLE_LABELS", resp.text)
        # Chữ ký Prompt 4
        self.assertIn("display_action === 'HIDDEN'", resp.text)
        self.assertIn('id="btnTf15m" style="display:none;"', resp.text)

    def test_handle_index_ignores_dummy_dashboard_html_on_disk(self):
        """Chiều 2: Nếu có file dashboard.html giả lập rác trên đĩa, handle_index vẫn trả về HTML_DASHBOARD nguyên bản."""
        from engine import HTML_DASHBOARD
        dummy_path = os.path.join(os.path.dirname(__file__), "dashboard.html")
        dummy_content = "<html><body>DUMMY_CORRUPTED_DASHBOARD_CONTENT</body></html>"
        server = DashboardServer(orchestrator=None, host="127.0.0.1", port=8080)

        # Đảm bảo dọn dẹp bằng try/finally
        try:
            with open(dummy_path, "w", encoding="utf-8") as f:
                f.write(dummy_content)

            resp = asyncio.run(server.handle_index(None))
            # Response phải khớp 100% với HTML_DASHBOARD, không bị nội dung rác override
            self.assertEqual(resp.text, HTML_DASHBOARD)
            self.assertNotIn("DUMMY_CORRUPTED_DASHBOARD_CONTENT", resp.text)
            self.assertIn("RSI_GAUGE_LABELS", resp.text)
            self.assertIn("RSI_TABLE_LABELS", resp.text)
            self.assertIn("display_action === 'HIDDEN'", resp.text)
        finally:
            if os.path.exists(dummy_path):
                os.remove(dummy_path)

        # Sau khi dọn dẹp, xác nhận lại file dummy không còn sót lại
        self.assertFalse(os.path.exists(dummy_path))

    def test_html_dashboard_render_advice_card_has_no_undefined_target_tf(self):
        """Xác nhận không còn bất kỳ biến undefined targetTf nào trong HTML_DASHBOARD."""
        from engine import HTML_DASHBOARD
        self.assertNotIn("targetTf", HTML_DASHBOARD, "Biến ma targetTf không được xuất hiện trong HTML_DASHBOARD")


class TestPrompt5Diagnostics(unittest.TestCase):

    def test_regime_diagnostic_log_emits_correct_values(self):
        from engine import ConfluenceDecisionEngine, CONFIG, logger
        engine = ConfluenceDecisionEngine(CONFIG)
        snapshot = {
            "ts": 1_700_000_000,
            "close": 100.0,
            "atr": 2.0,
            "ema_fast": 100.3,   # ema_diff_atr = 0.3/2.0 = 0.150 -> sát ngưỡng WEAK_ATR_MULT
            "ema_slow": 100.0,
            "rsi": 55.0,
            "bb_upper": 102.0,
            "bb_mid": 100.0,
            "bb_lower": 98.0,
        }
        with self.assertLogs(logger, level="INFO") as cm:
            advice = engine.decide("BTC", "1h", snapshot, recent_signals=[], recent_candles=None)

        self.assertTrue(any("[REGIME_DIAGNOSTIC]" in msg for msg in cm.output))
        self.assertTrue(any("ema_diff_atr=0.150" in msg for msg in cm.output))
        self.assertTrue(any("asset=BTC tf=1h" in msg for msg in cm.output))
        self.assertTrue(any("is_sideway=True" in msg for msg in cm.output))
        self.assertEqual(advice.action, "WAIT")  # regression chốt hành vi hiện tại, chưa đổi logic

    def test_entry_diagnostic_log_emits_on_wait_pullback(self):
        from engine import ConfluenceDecisionEngine, CONFIG, logger
        engine = ConfluenceDecisionEngine(CONFIG)
        snapshot = {
            "ts": 1_700_000_000,
            "close": 112.0,
            "atr": 5.0,
            "ema_fast": 110.0,   # distance_atr = |112-110|/5 = 0.400 > threshold 0.3
            "ema_slow": 100.0,
            "rsi": 65.0,
            "bb_upper": 120.0,
            "bb_mid": 105.0,
            "bb_lower": 90.0,
        }
        with self.assertLogs(logger, level="INFO") as cm:
            advice = engine.decide("OIL", "1h", snapshot, recent_signals=[], recent_candles=None)

        self.assertTrue(any("[ENTRY_DIAGNOSTIC]" in msg for msg in cm.output))
        self.assertTrue(any("entry_type=wait_pullback" in msg for msg in cm.output))
        self.assertTrue(any("distance_atr=0.400" in msg for msg in cm.output))
        self.assertEqual(advice.action, "BUY")
        self.assertEqual(advice.entry_type, "wait_pullback")


class TestTwelveDataFetcherLock(unittest.IsolatedAsyncioTestCase):
    async def test_twelvedata_fetcher_serializes_concurrent_requests(self):
        import time

        active_concurrent = 0
        max_concurrent_seen = 0
        call_timestamps = []

        class MockResponse:
            def __init__(self):
                self.status = 200

            async def __aenter__(self):
                nonlocal active_concurrent, max_concurrent_seen
                active_concurrent += 1
                if active_concurrent > max_concurrent_seen:
                    max_concurrent_seen = active_concurrent
                call_timestamps.append(time.monotonic())
                await asyncio.sleep(0.01)  # Giả lập I/O delay nhỏ
                return self

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                nonlocal active_concurrent
                active_concurrent -= 1

            async def json(self, content_type=None):
                return {
                    "status": "ok",
                    "values": [
                        {
                            "datetime": "2026-10-25 14:00:00",
                            "open": "100.0",
                            "high": "105.0",
                            "low": "95.0",
                            "close": "102.0",
                            "volume": "1000",
                        }
                    ]
                }

        class MockSession:
            def get(self, url, params=None, timeout=None):
                return MockResponse()

        mock_session = MockSession()
        fetcher = TwelveDataFetcher(mock_session, api_key="test_key_valid", min_gap=0.05)

        t1 = fetcher.fetch_candles("XAU/USD", "1h", limit=10)
        t2 = fetcher.fetch_candles("USO", "1h", limit=10)
        t3 = fetcher.fetch_candles("XAG/USD", "1h", limit=10)

        results = await asyncio.gather(t1, t2, t3)

        self.assertEqual(len(results), 3)
        for candles in results:
            self.assertEqual(len(candles), 1)
            self.assertEqual(candles[0].close, 102.0)

        # 1. Bất biến Mutual Exclusion: Không bao giờ có 2 request chạy đồng thời
        self.assertEqual(max_concurrent_seen, 1)

        # 2. Bất biến timing: Các request liên tiếp cách nhau >= min_gap (50ms)
        self.assertEqual(len(call_timestamps), 3)
        gap_1_2 = call_timestamps[1] - call_timestamps[0]
        gap_2_3 = call_timestamps[2] - call_timestamps[1]

        self.assertGreaterEqual(gap_1_2, 0.045, f"gap_1_2 was {gap_1_2:.4f}s, expected >= 0.045s")
        self.assertGreaterEqual(gap_2_3, 0.045, f"gap_2_3 was {gap_2_3:.4f}s, expected >= 0.045s")

    async def test_twelvedata_fetcher_exception_releases_lock_and_throttles_next_call(self):
        import time
        import aiohttp

        call_times = []

        class ErrorSession:
            def get(self, url, params=None, timeout=None):
                call_times.append(time.monotonic())
                raise aiohttp.ClientError("Simulated network timeout")

        fetcher = TwelveDataFetcher(ErrorSession(), api_key="test_key_valid", min_gap=0.05)

        # 1. Request 1 gặp Exception trong nhánh try/except
        res1 = await fetcher.fetch_candles("XAU/USD", "1h", limit=10)
        self.assertEqual(res1, [])

        # 2. Bất biến Release Lock: Lock không bao giờ bị kẹt lại sau lỗi
        self.assertFalse(fetcher.lock.locked())

        # 3. Request 2 tiếp nối: Phải chờ đủ min_gap (50ms) vì request 1 đã cập nhật _last_call trong except
        res2 = await fetcher.fetch_candles("USO", "1h", limit=10)
        self.assertEqual(res2, [])
        self.assertFalse(fetcher.lock.locked())

        self.assertEqual(len(call_times), 2)
        gap = call_times[1] - call_times[0]
        self.assertGreaterEqual(gap, 0.045, f"Gap sau lỗi phải >= 0.045s, thực tế là {gap:.4f}s")


class TestNewAssetsSupport(unittest.TestCase):
    def test_config_contains_eth_and_xag(self):
        self.assertIn("ETH", CONFIG["assets"])
        self.assertIn("XAG", CONFIG["assets"])
        self.assertIn("WTI", CONFIG["assets"])
        self.assertIn("BRENT", CONFIG["assets"])
        self.assertNotIn("OIL", CONFIG["assets"])

        eth = CONFIG["assets"]["ETH"]
        self.assertEqual(eth["source"], "binance")
        self.assertEqual(eth["symbol"], "ETHUSDT")
        self.assertEqual(eth["timeframes"], ["1h", "4h"])

        xag = CONFIG["assets"]["XAG"]
        self.assertEqual(xag["source"], "yahoo")
        self.assertEqual(xag["symbol"], "SI=F")
        self.assertEqual(xag["timeframes"], ["1h", "4h"])
        self.assertTrue(xag["enabled"])
        self.assertNotIn("disabled_reason", xag)

        wti = CONFIG["assets"]["WTI"]
        self.assertEqual(wti["source"], "yahoo")
        self.assertEqual(wti["symbol"], "CL=F")
        self.assertEqual(wti["timeframes"], ["1h", "4h"])
        self.assertTrue(wti["enabled"])

        brent = CONFIG["assets"]["BRENT"]
        self.assertEqual(brent["source"], "yahoo")
        self.assertEqual(brent["symbol"], "BZ=F")
        self.assertEqual(brent["timeframes"], ["1h", "4h"])
        self.assertTrue(brent["enabled"])

    def test_decide_eth_pipeline(self):
        engine = ConfluenceDecisionEngine(CONFIG)
        eth_snapshot = {
            "ts": 1792940000,
            "asset": "ETH",
            "timeframe": "1h",
            "close": 3100.0,
            "ema_fast": 3150.0,
            "ema_slow": 3050.0,
            "rsi": 58.0,
            "atr": 45.0,
            "bb_upper": 3250.0,
            "bb_mid": 3100.0,
            "bb_lower": 2950.0,
        }
        advice = engine.decide("ETH", "1h", eth_snapshot, recent_signals=[], recent_candles=None)
        self.assertIn(advice.action, ["BUY", "SELL", "WAIT"])
        self.assertIsInstance(advice.confidence_score, int)
        self.assertIsInstance(advice.reasoning, list)
        if advice.action in ["BUY", "SELL"]:
            self.assertIsNone(advice.stop_loss)
            self.assertIsNotNone(advice.dca_trigger_price)
            self.assertIsNotNone(advice.liquidation_proxy_price)
            self.assertIsNotNone(advice.take_profit_1)

    def test_decide_xag_silver_pipeline(self):
        engine = ConfluenceDecisionEngine(CONFIG)
        xag_snapshot = {
            "ts": 1792940000,
            "asset": "XAG",
            "timeframe": "1h",
            "close": 33.50,
            "ema_fast": 33.80,
            "ema_slow": 33.10,
            "rsi": 62.0,
            "atr": 0.45,
            "bb_upper": 34.50,
            "bb_mid": 33.40,
            "bb_lower": 32.30,
        }
        advice = engine.decide("XAG", "1h", xag_snapshot, recent_signals=[], recent_candles=None)
        self.assertIn(advice.action, ["BUY", "SELL", "WAIT"])
        self.assertIsInstance(advice.confidence_score, int)
        self.assertIsInstance(advice.reasoning, list)
        if advice.action in ["BUY", "SELL"]:
            self.assertIsNone(advice.stop_loss)
            self.assertIsNotNone(advice.dca_trigger_price)
            self.assertIsNotNone(advice.liquidation_proxy_price)
            self.assertIsNotNone(advice.take_profit_1)

    def test_regression_existing_assets_btc_xau_oil(self):
        engine = ConfluenceDecisionEngine(CONFIG)
        btc_snapshot = {
            "ts": 1792940000,
            "asset": "BTC",
            "timeframe": "1h",
            "close": 80000.0,
            "ema_fast": 80500.0,
            "ema_slow": 79500.0,
            "rsi": 50.0,
            "atr": 300.0,
            "bb_upper": 81000.0,
            "bb_mid": 80000.0,
            "bb_lower": 79000.0,
        }
        advice = engine.decide("BTC", "1h", btc_snapshot, recent_signals=[], recent_candles=None)
        self.assertIn(advice.action, ["BUY", "SELL", "WAIT"])

    def test_html_dashboard_contains_eth_and_xag_and_no_undefined(self):
        from engine import HTML_DASHBOARD
        self.assertIn('id="btnAssetETH"', HTML_DASHBOARD)
        self.assertIn('id="btnAssetXAG"', HTML_DASHBOARD)
        self.assertIn('id="btnAssetWTI"', HTML_DASHBOARD)
        self.assertIn('id="btnAssetBRENT"', HTML_DASHBOARD)
        self.assertIn('data-val="ETH"', HTML_DASHBOARD)
        self.assertIn('data-val="XAG"', HTML_DASHBOARD)
        self.assertIn('data-val="WTI"', HTML_DASHBOARD)
        self.assertIn('data-val="BRENT"', HTML_DASHBOARD)
        self.assertNotIn("targetTf", HTML_DASHBOARD)


class TestWPSecurity(unittest.TestCase):
    """WP-S Security Test Suite: S-1..S-6 & S-A..S-F."""

    def setUp(self):
        self._orig_admin_token = os.environ.get("ADMIN_TOKEN")
        self._orig_dotenv_path = CONFIG.get("DOTENV_PATH")
        self._orig_td_key = CONFIG.get("twelvedata_api_key")
        self._orig_tg_tok = CONFIG.get("telegram_bot_token")
        self._orig_tg_chat = CONFIG.get("telegram_chat_id")
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._tmp_env = os.path.join(self._tmp_dir.name, ".env")
        with open(self._tmp_env, "w", encoding="utf-8") as f:
            f.write(
                "# Test .env\n"
                "HOST=0.0.0.0\n"
                "PORT=8080\n"
                "ADMIN_TOKEN=original_admin_token_in_file\n"
                "SFTP_HOST=sftp.example.com\n"
                "SFTP_PASSWORD=sftp_secret_keep\n"
                "TWELVE_API_KEY=initial_td_key\n"
                "TG_BOT_TOKEN=initial_tg_token\n"
                "TG_CHAT_ID=initial_tg_chat\n"
            )
        CONFIG["DOTENV_PATH"] = self._tmp_env

    def tearDown(self):
        if self._orig_admin_token is None:
            os.environ.pop("ADMIN_TOKEN", None)
        else:
            os.environ["ADMIN_TOKEN"] = self._orig_admin_token
        CONFIG["DOTENV_PATH"] = self._orig_dotenv_path
        CONFIG["twelvedata_api_key"] = self._orig_td_key
        CONFIG["telegram_bot_token"] = self._orig_tg_tok
        CONFIG["telegram_chat_id"] = self._orig_tg_chat
        self._tmp_dir.cleanup()

    def _make_dummy_orch(self, session=None):
        from types import SimpleNamespace
        async def _noop_reload(assets):
            return None
        return SimpleNamespace(
            _twelve=TwelveDataFetcher(session, "initial_td_key"),
            _tg=TelegramDispatcher("initial_tg_token", "initial_tg_chat"),
            _start_time=1700000000.0,
            _latest_advice={},
            _latest_indicators={},
            _bufs={},
            _recent_signals=[],
            outcome_tracker=None,
            reload_asset_buffers=_noop_reload,
        )

    def test_s1_empty_admin_token_returns_403_loopback_and_logs_startup_warning(self):
        import aiohttp
        from aiohttp.test_utils import TestClient, TestServer
        from engine import logger
        import io
        import logging

        os.environ["ADMIN_TOKEN"] = ""
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        logger.addHandler(h)
        try:
            orch = self._make_dummy_orch()
            srv = DashboardServer(orch, "127.0.0.1", 0)
            self.assertIn("ADMIN_TOKEN is empty", buf.getvalue())
            self.assertIn("DISABLED", buf.getvalue())

            async def _run():
                async with TestClient(TestServer(srv._app)) as client:
                    resp = await client.post(
                        "/api/config",
                        json={"twelvedata_api_key": "should_fail"},
                        headers={"Authorization": "Bearer any_token"},
                    )
                    self.assertEqual(resp.status, 403)
                    data = await resp.json()
                    self.assertEqual(data.get("code"), "config_disabled")
                await orch._tg.close()

            asyncio.run(_run())
        finally:
            logger.removeHandler(h)

    def test_s1_auth_401_415_413_400_200_compare_digest_and_no_cors(self):
        import hmac
        from unittest.mock import patch
        from aiohttp.test_utils import TestClient, TestServer

        os.environ["ADMIN_TOKEN"] = "ValidAdminSecretToken_2026"
        orch = self._make_dummy_orch()
        srv = DashboardServer(orch, "127.0.0.1", 0)

        async def _run():
            async with TestClient(TestServer(srv._app)) as client:
                # 1. Missing token -> 401
                r_no_tok = await client.post("/api/config", json={"twelvedata_api_key": "k1"})
                self.assertEqual(r_no_tok.status, 401)

                # 2. Wrong token -> 401 + verify hmac.compare_digest is called
                with patch("engine.hmac.compare_digest", wraps=hmac.compare_digest) as spy_cmp:
                    r_bad_tok = await client.post(
                        "/api/config",
                        json={"twelvedata_api_key": "k1"},
                        headers={"Authorization": "Bearer WrongToken123"},
                    )
                    self.assertEqual(r_bad_tok.status, 401)
                    self.assertTrue(spy_cmp.called)

                # 3. Reset failures & test Content-Type: text/plain -> 415
                srv._auth_failures.clear()
                r_text = await client.post(
                    "/api/config",
                    data='{"twelvedata_api_key": "k1"}',
                    headers={
                        "Authorization": "Bearer ValidAdminSecretToken_2026",
                        "Content-Type": "text/plain",
                    },
                )
                self.assertEqual(r_text.status, 415)
                for h_name in r_text.headers:
                    self.assertNotIn("access-control", h_name.lower())

                # 4. Body > 4KB (4096 bytes) -> 413
                huge_body = '{"twelvedata_api_key": "' + ("A" * 4200) + '"}'
                r_big = await client.post(
                    "/api/config",
                    data=huge_body,
                    headers={
                        "Authorization": "Bearer ValidAdminSecretToken_2026",
                        "Content-Type": "application/json",
                    },
                )
                self.assertEqual(r_big.status, 413)

                # 5. Unknown / non-whitelisted key in JSON -> 400 (S-B)
                for forbidden_payload in [
                    {"ADMIN_TOKEN": "hack"},
                    {"PORT": "9999"},
                    {"SFTP_PASSWORD": "hack"},
                    {"unknown_field": "val"},
                ]:
                    r_unk = await client.post(
                        "/api/config",
                        json=forbidden_payload,
                        headers={"Authorization": "Bearer ValidAdminSecretToken_2026"},
                    )
                    self.assertEqual(r_unk.status, 400)

                # 6. Valid token + valid JSON -> 200, updates whitelisted keys only, no secret echoed
                r_ok = await client.post(
                    "/api/config",
                    json={
                        "twelvedata_api_key": "updated_td_key_xyz",
                        "telegram_bot_token": "888777666:AAH_updated_tg_secret_token_12345",
                        "telegram_chat_id": "-100555666777",
                    },
                    headers={"Authorization": "Bearer ValidAdminSecretToken_2026"},
                )
                self.assertEqual(r_ok.status, 200)
                for h_name in r_ok.headers:
                    self.assertNotIn("access-control", h_name.lower())
                ok_json = await r_ok.json()
                ok_raw = await r_ok.text()
                self.assertEqual(ok_json["status"], "ok")
                self.assertTrue(ok_json["twelvedata_configured"])
                self.assertTrue(ok_json["telegram_enabled"])
                self.assertNotIn("updated_td_key_xyz", ok_raw)
                self.assertNotIn("888777666", ok_raw)
                self.assertNotIn("ValidAdminSecretToken_2026", ok_raw)

                # 7. Verify GET /api/config returns 200 with boolean flags only (WP-DISCORD) and never exposes secrets
                r_get_cfg = await client.get("/api/config")
                self.assertEqual(r_get_cfg.status, 200)
                get_cfg_json = await r_get_cfg.json()
                get_cfg_raw = await r_get_cfg.text()
                self.assertIn("discord_configured", get_cfg_json)
                self.assertIsInstance(get_cfg_json["discord_configured"], bool)
                self.assertNotIn("updated_td_key_xyz", get_cfg_raw)
                self.assertNotIn("888777666", get_cfg_raw)
                self.assertNotIn("ValidAdminSecretToken_2026", get_cfg_raw)

                r_snap = await client.get("/api/snapshot")
                self.assertEqual(r_snap.status, 200)
                snap_text = await r_snap.text()
                self.assertNotIn("ValidAdminSecretToken_2026", snap_text)
                self.assertNotIn("ADMIN_TOKEN", snap_text)

                # 8. Verify .env file preserved ADMIN_TOKEN, SFTP_*, HOST, PORT
                with open(self._tmp_env, "r", encoding="utf-8") as f:
                    env_content = f.read()
                self.assertIn("ADMIN_TOKEN=original_admin_token_in_file", env_content)
                self.assertIn("SFTP_HOST=sftp.example.com", env_content)
                self.assertIn("SFTP_PASSWORD=sftp_secret_keep", env_content)
                self.assertIn("HOST=0.0.0.0", env_content)
                self.assertIn("PORT=8080", env_content)
                self.assertIn("TWELVE_API_KEY=updated_td_key_xyz", env_content)
                self.assertIn("TG_BOT_TOKEN=888777666:AAH_updated_tg_secret_token_12345", env_content)
                self.assertIn("TG_CHAT_ID=-100555666777", env_content)

            await orch._tg.close()

        asyncio.run(_run())

    def test_c2d_empty_telegram_fields_preserve_existing_dotenv(self):
        from aiohttp.test_utils import TestClient, TestServer

        os.environ["ADMIN_TOKEN"] = "ValidAdminSecretToken_C2D"
        orch = self._make_dummy_orch()
        srv = DashboardServer(orch, "127.0.0.1", 0)

        async def _run():
            async with TestClient(TestServer(srv._app)) as client:
                r = await client.post(
                    "/api/config",
                    json={
                        "twelvedata_api_key": "only_twelve_updated_999",
                        "telegram_bot_token": "",
                        "telegram_chat_id": "   ",
                    },
                    headers={"Authorization": "Bearer ValidAdminSecretToken_C2D"},
                )
                self.assertEqual(r.status, 200)
                with open(self._tmp_env, "r", encoding="utf-8") as f:
                    env_content = f.read()
                self.assertIn("TWELVE_API_KEY=only_twelve_updated_999", env_content)
                self.assertIn("TG_BOT_TOKEN=initial_tg_token", env_content)
                self.assertIn("TG_CHAT_ID=initial_tg_chat", env_content)
                self.assertIn("ADMIN_TOKEN=original_admin_token_in_file", env_content)
            await orch._tg.close()

        asyncio.run(_run())

    def test_s1_rate_limit_5_failed_attempts_per_min_returns_429(self):
        from aiohttp.test_utils import TestClient, TestServer

        os.environ["ADMIN_TOKEN"] = "RateLimitTestAdminToken"
        orch = self._make_dummy_orch()
        srv = DashboardServer(orch, "127.0.0.1", 0)

        async def _run():
            async with TestClient(TestServer(srv._app)) as client:
                for i in range(5):
                    r = await client.post(
                        "/api/config",
                        json={"twelvedata_api_key": "k"},
                        headers={"Authorization": f"Bearer wrong_{i}"},
                    )
                    self.assertEqual(r.status, 401)

                # 6th attempt within 1 minute must return 429
                r_6th = await client.post(
                    "/api/config",
                    json={"twelvedata_api_key": "k"},
                    headers={"Authorization": "Bearer wrong_6"},
                )
                self.assertEqual(r_6th.status, 429)

            await orch._tg.close()

        asyncio.run(_run())

    def test_s3_redact_with_10_patterns(self):
        from engine import redact

        os.environ["ADMIN_TOKEN"] = "MyRuntimeAdminSecret_999"
        samples = [
            (
                "https://api.twelvedata.com/time_series?symbol=XAU/USD&apikey=td_secret_1234567890&interval=1h",
                "td_secret_1234567890",
            ),
            (
                "Error calling api_key=my_api_key_value_abc123 in query",
                "my_api_key_value_abc123",
            ),
            (
                "POST https://api.telegram.org/bot123456789:AAH_TelegramBotSecretToken_XyZ987654/sendMessage failed",
                "AAH_TelegramBotSecretToken_XyZ987654",
            ),
            (
                "Leaked standalone token 987654321:AAF_StandaloneTelegramSecret_1234567890",
                "AAF_StandaloneTelegramSecret_1234567890",
            ),
            (
                "Webhook error at https://discord.com/api/webhooks/123456789012345678/DiscordWebhookSecretToken_AbCdEf123",
                "DiscordWebhookSecretToken_AbCdEf123",
            ),
            (
                "Webhook error at https://ptb.discordapp.com/api/webhooks/999888777666/PtbDiscordSecret_999888",
                "PtbDiscordSecret_999888",
            ),
            (
                "Header Authorization: Bearer EyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.SecretPayload",
                "EyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.SecretPayload",
            ),
            (
                "Token Bearer raw_bearer_secret_token_777 rejected",
                "raw_bearer_secret_token_777",
            ),
            (
                'Payload {"chat_id": "-1001928374655", "text": "hi"}',
                "-1001928374655",
            ),
            (
                "Config error involving MyRuntimeAdminSecret_999 in runtime",
                "MyRuntimeAdminSecret_999",
            ),
        ]
        for raw_input, secret_sub in samples:
            cleaned = redact(raw_input)
            self.assertNotIn(secret_sub, cleaned, f"Secret '{secret_sub}' leaked in '{cleaned}'")
            self.assertIn("****", cleaned)

    def test_se_real_aiohttp_errors_and_log_filter_redaction(self):
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import RedactingLogFilter, logger, redact
        import io
        import logging

        TG_SEC = "777888999:AAH_RealAiohttpTelegramSecretToken_999"
        TD_SEC = "real_aiohttp_twelvedata_secret_key_888"
        CHAT_SEC = "-1009998887776"

        log_buf = io.StringIO()
        file_path = os.path.join(self._tmp_dir.name, "test_security.log")
        stream_h = logging.StreamHandler(log_buf)
        stream_h.addFilter(RedactingLogFilter())
        file_h = logging.FileHandler(file_path, encoding="utf-8")
        file_h.addFilter(RedactingLogFilter())
        logger.addHandler(stream_h)
        logger.addHandler(file_h)

        async def _run():
            # Build a real local aiohttp server returning 401, 403, 500 with full URL echoed
            async def handle_tg_err(request: web.Request) -> web.Response:
                status_code = int(request.query.get("code", "401"))
                return web.Response(
                    status=status_code,
                    text=f"Telegram error {status_code} at {request.url}",
                )

            async def handle_td_err(request: web.Request) -> web.Response:
                status_code = int(request.query.get("code", "403"))
                return web.Response(
                    status=status_code,
                    text=f'{{"status":"error","code":{status_code},"message":"Denied for {request.url}"}}',
                    content_type="application/json",
                )

            app = web.Application()
            app.router.add_post("/bot{token}/sendMessage", handle_tg_err)
            app.router.add_get("/time_series", handle_td_err)

            server = TestServer(app)
            await server.start_server()
            base_url = f"http://127.0.0.1:{server.port}"

            try:
                async with aiohttp.ClientSession() as session:
                    # 1. Real aiohttp 401/403/500 via TelegramDispatcher.send & TwelveDataFetcher.fetch_candles
                    tg = TelegramDispatcher(TG_SEC, CHAT_SEC)
                    tg._session = session
                    for code in (401, 403, 500):
                        tg._API_URL = f"{base_url}/bot{{token}}/sendMessage?code={code}"
                        ok = await tg.send("hello", retries=1)
                        self.assertFalse(ok)

                    td = TwelveDataFetcher(session, TD_SEC, min_gap=0.0)
                    td._BASE = base_url
                    for code in (401, 403, 500):
                        candles = await td.fetch_candles("XAU/USD", "1h", limit=2)
                        self.assertEqual(candles, [])

                    # 2. Real aiohttp ClientResponseError via raise_for_status()
                    real_cre_str = None
                    try:
                        async with session.get(
                            f"{base_url}/time_series",
                            params={"symbol": "XAU/USD", "apikey": TD_SEC, "code": "401"},
                        ) as resp:
                            resp.raise_for_status()
                    except aiohttp.ClientResponseError as cre:
                        raw_unredacted = str(cre)
                        self.assertIn(TD_SEC, raw_unredacted)
                        real_cre_str = redact(cre)
                        logger.error(f"Real ClientResponseError caught: {cre}")

                    self.assertIsNotNone(real_cre_str)
                    self.assertNotIn(TD_SEC, real_cre_str)
                    print(f"\n[S-E RAW REDACTED ClientResponseError]: {real_cre_str}")

                    # 3. Real connection refused on closed local port
                    # Find an unused port by binding to 0 and closing immediately
                    import socket
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_sock:
                        s_sock.bind(("127.0.0.1", 0))
                        closed_port = s_sock.getsockname()[1]

                    tg_conn = TelegramDispatcher(TG_SEC, CHAT_SEC)
                    tg_conn._session = session
                    tg_conn._API_URL = f"http://127.0.0.1:{closed_port}/bot{{token}}/sendMessage"
                    await tg_conn.send("hello", retries=1)

                    td_conn = TwelveDataFetcher(session, TD_SEC, min_gap=0.0)
                    td_conn._BASE = f"http://127.0.0.1:{closed_port}"
                    await td_conn.fetch_candles("XAU/USD", "1h", limit=2)
            finally:
                await server.close()

        try:
            asyncio.run(_run())
            stream_h.flush()
            file_h.flush()
            mem_logs = log_buf.getvalue()
            with open(file_path, "r", encoding="utf-8") as f:
                disk_logs = f.read()

            for combined in (mem_logs, disk_logs):
                self.assertNotIn(TG_SEC, combined)
                self.assertNotIn(TD_SEC, combined)
                self.assertNotIn(CHAT_SEC, combined)
                self.assertIn("****", combined)
        finally:
            logger.removeHandler(stream_h)
            logger.removeHandler(file_h)
            file_h.close()

    def test_c6c_invalid_values_return_400_and_preserve_dotenv_and_env(self):
        import hashlib
        from aiohttp.test_utils import TestClient, TestServer

        admin_tok = "ValidLongAdminSecretToken_C6C_1234567890"
        os.environ["ADMIN_TOKEN"] = admin_tok
        CONFIG["twelvedata_api_key"] = "initial_td_key"
        CONFIG["telegram_bot_token"] = "initial_tg_token"
        CONFIG["telegram_chat_id"] = "initial_tg_chat"

        orch = self._make_dummy_orch()
        srv = DashboardServer(orch, "127.0.0.1", 0)

        with open(self._tmp_env, "rb") as f:
            sha_before = hashlib.sha256(f.read()).hexdigest()

        invalid_inputs = [
            "k\nADMIN_TOKEN=evil",
            "k\rHOST=evil",
            "k\x00",
            "A" * 513,
            "a#b",
            "kéy",
            'a"b',
            "a'b",
            "a\\b",
        ]

        async def _run():
            async with TestClient(TestServer(srv._app)) as client:
                for bad_val in invalid_inputs:
                    # Also test coupled with a valid field to prove atomic pre-validation
                    r = await client.post(
                        "/api/config",
                        json={
                            "twelvedata_api_key": bad_val,
                            "telegram_bot_token": "valid_token_that_must_not_apply",
                        },
                        headers={"Authorization": f"Bearer {admin_tok}"},
                    )
                    self.assertEqual(r.status, 400, f"Expected 400 for {bad_val!r}")
                    body = await r.json()
                    self.assertEqual(body.get("code"), "invalid_value")

                    with open(self._tmp_env, "rb") as f:
                        sha_after = hashlib.sha256(f.read()).hexdigest()
                    self.assertEqual(sha_before, sha_after, f".env mutated for {bad_val!r}")
                    self.assertEqual(os.environ.get("ADMIN_TOKEN"), admin_tok)
                    self.assertEqual(CONFIG["twelvedata_api_key"], "initial_td_key")
                    self.assertEqual(CONFIG["telegram_bot_token"], "initial_tg_token")
                    self.assertEqual(CONFIG["telegram_chat_id"], "initial_tg_chat")

            await orch._tg.close()

        asyncio.run(_run())

    def test_c6d_raw_socket_non_ascii_bearer_returns_401_and_counts_rate_limit(self):
        import socket
        from aiohttp.test_utils import TestServer

        admin_tok = "ValidLongAdminSecretToken_C6D_1234567890"
        os.environ["ADMIN_TOKEN"] = admin_tok
        orch = self._make_dummy_orch()
        srv = DashboardServer(orch, "127.0.0.1", 0)

        def _send_raw_non_ascii_auth(port: int) -> int:
            raw_req = (
                b"POST /api/config HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{port}\r\n".encode("ascii")
                + b"Authorization: Bearer \xc3\xa9\r\n"
                + b"Content-Type: application/json\r\n"
                + b"Content-Length: 2\r\n"
                + b"Connection: close\r\n\r\n"
                + b"{}"
            )
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                sock.sendall(raw_req)
                chunks = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
            resp_bytes = b"".join(chunks)
            status_line = resp_bytes.split(b"\r\n", 1)[0].decode("latin-1")
            return int(status_line.split()[1])

        async def _run():
            server = TestServer(srv._app)
            await server.start_server()
            try:
                loop = asyncio.get_running_loop()
                # First 5 attempts with raw 0xC3 0xA9 must return 401 (never 500) and count toward rate-limit
                for i in range(5):
                    code = await loop.run_in_executor(None, _send_raw_non_ascii_auth, server.port)
                    self.assertEqual(code, 401, f"Attempt {i+1} returned {code} instead of 401")
                # 6th attempt must return 429
                code_6th = await loop.run_in_executor(None, _send_raw_non_ascii_auth, server.port)
                self.assertEqual(code_6th, 429)
            finally:
                await server.close()
                await orch._tg.close()

        asyncio.run(_run())

    def test_c6e_weak_admin_token_under_32_chars_logs_warning_without_leaking(self):
        import io
        import logging
        from engine import logger

        weak_secret = "ShortToken_Under32_XyZ99"
        self.assertLess(len(weak_secret), 32)
        os.environ["ADMIN_TOKEN"] = weak_secret

        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        h.setLevel(logging.WARNING)
        logger.addHandler(h)
        try:
            orch = self._make_dummy_orch()
            _ = DashboardServer(orch, "127.0.0.1", 0)
            log_text = buf.getvalue()
            self.assertIn("ADMIN_TOKEN", log_text)
            self.assertIn("32", log_text)
            self.assertNotIn(weak_secret, log_text)
            asyncio.run(orch._tg.close())
        finally:
            logger.removeHandler(h)

    def test_c7_production_setup_logging_filter_and_logger_exception_and_normal_logs(self):
        import logging
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import RedactingLogFilter, redact, setup_logging

        orig_log_file = CONFIG.get("log_file")
        tmp_prod_log = os.path.join(self._tmp_dir.name, "prod_c7.log")
        CONFIG["log_file"] = tmp_prod_log
        FAKE_KEY = "fake_c7_twelvedata_secret_key_9988776655"

        try:
            ind_logger = setup_logging()
            root_logger = logging.getLogger()

            # 1. Assert every handler of root and indicator has RedactingLogFilter
            self.assertGreaterEqual(len(root_logger.handlers), 1)
            for h in root_logger.handlers:
                self.assertTrue(
                    any(isinstance(flt, RedactingLogFilter) for flt in h.filters),
                    f"Root handler {h} missing RedactingLogFilter",
                )
            for h in ind_logger.handlers:
                self.assertTrue(
                    any(isinstance(flt, RedactingLogFilter) for flt in h.filters),
                    f"Indicator handler {h} missing RedactingLogFilter",
                )
            self.assertTrue(any(isinstance(flt, RedactingLogFilter) for flt in root_logger.filters))
            self.assertTrue(any(isinstance(flt, RedactingLogFilter) for flt in ind_logger.filters))

            # 2. Trigger real aiohttp.ClientResponseError with fake key and call logger.exception
            async def _trigger_cre():
                async def _err(request):
                    return web.Response(status=401, text="Unauthorized")

                app = web.Application()
                app.router.add_get("/time_series", _err)
                server = TestServer(app)
                await server.start_server()
                try:
                    async with aiohttp.ClientSession() as session:
                        try:
                            async with session.get(
                                f"http://127.0.0.1:{server.port}/time_series?symbol=XAU/USD&apikey={FAKE_KEY}"
                            ) as resp:
                                resp.raise_for_status()
                        except aiohttp.ClientResponseError as cre:
                            self.assertIn(FAKE_KEY, str(cre))
                            ind_logger.exception("C7 exception with real ClientResponseError", exc_info=cre)
                finally:
                    await server.close()

            asyncio.run(_trigger_cre())
            for h in root_logger.handlers:
                h.flush()

            with open(tmp_prod_log, "r", encoding="utf-8") as f:
                disk_content = f.read()

            self.assertIn("C7 exception with real ClientResponseError", disk_content)
            self.assertIn("ClientResponseError", disk_content)
            self.assertNotIn(FAKE_KEY, disk_content)
            self.assertIn("apikey=****", disk_content)

            # 3. 5 normal log lines must pass through redact() completely unchanged
            os.environ["ADMIN_TOKEN"] = "ValidLongAdminSecretToken_C7_1234567890"
            normal_lines = [
                "2026-11-17T16:00:05 [INFO    ] indicator: [BTC 1h] close=91234.5000 RSI=54.2 ATR=612.3400",
                "Candle closed at ts=1776301200 for asset BTC 1h",
                "Ratio check 1234:5678 passed without conflict",
                '127.0.0.1 [17/Nov/2026:16:00:05 +0000] "GET /api/snapshot HTTP/1.1" 200 1842',
                "2026-11-17T16:00:06 [INFO    ] indicator: [Tracker] Track 408a5f8e evaluated at ts=1794931199",
            ]
            for line in normal_lines:
                self.assertEqual(redact(line), line, f"Normal log line was modified: {line!r}")
        finally:
            CONFIG["log_file"] = orig_log_file
            setup_logging()


class TestWP2AndTrackerAndMTFAndDiscordAndQ1(unittest.TestCase):
    """Comprehensive tests for Gói 1 (WP-2), Gói 2 (D1/D2/D5/WP-3), Gói 3 (D3/D4/T3), Gói 4 (WP-DISCORD & Q1)."""

    def test_wp2_twelvedata_utc_parsing_unclosed_and_weekend_filters(self):
        """Gói 1: TwelveData passes timezone=UTC, parses UTC independent of OS TZ, drops unclosed & weekend flat bars."""
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        captured_params = {}

        async def _run():
            async def handle_ts(request: web.Request) -> web.Response:
                captured_params.update(dict(request.query))
                sym = request.query.get("symbol", "")
                if sym == "USO":
                    # Poll at 2026-11-18 16:00:21 UTC (Wednesday):
                    # Bar 1: 14:30..15:30 UTC (closed -> keep)
                    # Bar 2: 15:30..16:30 UTC (unclosed at 16:00:21 -> drop)
                    # Bar 3: Saturday 2026-11-14 15:30..16:30 UTC (weekend -> drop)
                    values = [
                        {"datetime": "2026-11-14 15:30:00", "open": "70.0", "high": "70.0", "low": "70.0", "close": "70.0", "volume": "0"},
                        {"datetime": "2026-11-18 14:30:00", "open": "71.0", "high": "72.0", "low": "70.5", "close": "71.5", "volume": "1000"},
                        {"datetime": "2026-11-18 15:30:00", "open": "71.5", "high": "72.5", "low": "71.0", "close": "72.0", "volume": "500"},
                    ]
                else:
                    # XAU/USD: one flat Saturday synthetic bar + one valid weekday bar
                    values = [
                        {"datetime": "2026-11-14 12:00:00", "open": "4100.0", "high": "4100.0", "low": "4100.0", "close": "4100.0", "volume": "0"},
                        {"datetime": "2026-11-18 14:00:00", "open": "4100.0", "high": "4120.0", "low": "4095.0", "close": "4115.0", "volume": "0"},
                    ]
                return web.json_response({"status": "ok", "values": values})

            app = web.Application()
            app.router.add_get("/time_series", handle_ts)
            server = TestServer(app)
            await server.start_server()
            try:
                async with aiohttp.ClientSession() as session:
                    td = TwelveDataFetcher(session, "fake_td_key_123456", min_gap=0.0)
                    td._BASE = f"http://127.0.0.1:{server.port}"

                    import datetime as _dt
                    obs_ts = int(_dt.datetime(2026, 11, 18, 16, 0, 21, tzinfo=_dt.timezone.utc).timestamp())

                    uso_candles = await td.fetch_candles("USO", "1h", limit=5, observed_at_utc=obs_ts)
                    self.assertEqual(captured_params.get("timezone"), "UTC")
                    self.assertEqual(len(uso_candles), 1)
                    expected_open = int(_dt.datetime(2026, 11, 18, 14, 30, 0, tzinfo=_dt.timezone.utc).timestamp())
                    self.assertEqual(uso_candles[0].open_ts_utc, expected_open)
                    self.assertEqual(uso_candles[0].close_ts_utc, expected_open + 3600)

                    xau_candles = await td.fetch_candles("XAU/USD", "1h", limit=5, observed_at_utc=obs_ts)
                    self.assertEqual(len(xau_candles), 1)
                    expected_xau_open = int(_dt.datetime(2026, 11, 18, 14, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
                    self.assertEqual(xau_candles[0].ts, expected_xau_open + 3600)
            finally:
                await server.close()

        asyncio.run(_run())

    def test_wp2_circular_buffer_monotonic_dedup_and_out_of_order(self):
        """Gói 1: CircularBuffer.push() ignores ts < last_ts and replaces ts == last_ts."""
        buf = CircularBuffer(10, "BTC", "1h")
        buf.push(Candle(ts=3600, open=100, high=105, low=95, close=102))
        buf.push(Candle(ts=7200, open=102, high=108, low=101, close=107))
        # Out-of-order candle -> ignored
        buf.push(Candle(ts=3600, open=90, high=91, low=89, close=90))
        self.assertEqual(len(buf), 2)
        self.assertEqual(buf.latest.ts, 7200)
        # Same ts -> replaced in place
        buf.push(Candle(ts=7200, open=102, high=109, low=100, close=108.5))
        self.assertEqual(len(buf), 2)
        self.assertEqual(buf.latest.close, 108.5)

    def test_wp2_scheduler_oil_phase_offset_xag_disabled_and_data_quality_migration(self):
        """Gói 1 + Task 4: legacy OIL :30 helper + 20s settle offsets + XAG/WTI/BRENT Yahoo active + SQLite data_quality migration."""
        from engine import seconds_until_next_close
        import sqlite3

        self.assertEqual(CONFIG["twelvedata_poll_offset_seconds"], 20)
        self.assertEqual(CONFIG["yahoo_poll_offset_seconds"], 20)
        self.assertTrue(CONFIG["assets"]["XAG"].get("enabled", False))
        self.assertEqual(CONFIG["assets"]["XAG"].get("source"), "yahoo")
        self.assertEqual(CONFIG["assets"]["XAG"].get("symbol"), "SI=F")
        self.assertEqual(CONFIG["assets"]["WTI"].get("symbol"), "CL=F")
        self.assertEqual(CONFIG["assets"]["BRENT"].get("symbol"), "BZ=F")

        # At 15:00:00 UTC (epoch divisible by 3600), OIL with phase_offset=1800 closes at 15:30:00 UTC (+20s = 1820s)
        wait_oil = seconds_until_next_close(3600, offset=20, phase_offset_seconds=1800, now_ts=1700002800.0)
        self.assertAlmostEqual(wait_oil, 1820.0, places=2)

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "legacy.db")
            # Create legacy table without data_quality column and insert old XAU + BTC records
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL,
                    asset TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                    confidence TEXT NOT NULL, confidence_score INTEGER NOT NULL, status TEXT NOT NULL,
                    entry_type TEXT NOT NULL, planned_entry REAL NOT NULL, actual_entry REAL,
                    stop_loss REAL, tp1 REAL, tp2 REAL, tp3 REAL,
                    realized_r REAL DEFAULT 0, realized_margin_pnl_pct REAL DEFAULT 0,
                    entry_filled_at_ts INTEGER, closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL,
                    result_note TEXT, payload_json TEXT NOT NULL
                )
            """)
            conn.execute("CREATE TABLE tracker_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO tracker_meta(key, value) VALUES ('x5dca_v2_migration_done', '1')")
            conn.execute(
                "INSERT INTO signal_tracks VALUES ('old_xau', 1700000000, 'XAU', '1h', 'BUY', 'Cao', 4, 'closed_tp3', 'now', 2000, 2000, NULL, 2020, 2030, 2040, 1.5, 5.0, 1700003600, 1700007200, 0, '', '{}')"
            )
            conn.execute(
                "INSERT INTO signal_tracks VALUES ('old_btc', 1700000000, 'BTC', '1h', 'BUY', 'Cao', 4, 'closed_tp3', 'now', 50000, 50000, NULL, 50500, 50750, 51000, 1.5, 5.0, 1700003600, 1700007200, 0, '', '{}')"
            )
            conn.commit()
            conn.close()

            tracker = SignalOutcomeTracker(db_path=db_path)
            with tracker._get_connection() as c:
                rows = {r["track_id"]: r["data_quality"] for r in c.execute("SELECT track_id, data_quality FROM signal_tracks").fetchall()}
            self.assertEqual(rows["old_xau"], "suspect_tz")
            self.assertEqual(rows["old_btc"], "clean")

            # Default get_performance_summary excludes suspect_tz (only old_btc counted)
            m_clean = tracker.get_performance_summary()
            self.assertEqual(m_clean["closed_count"], 1)
            m_all = tracker.get_performance_summary(include_suspect=True)
            self.assertEqual(m_all["closed_count"], 2)

    def test_d1_d2_d5_restart_idempotent_unique_track_and_backfill(self):
        """Gói 2: UNIQUE(asset, timeframe, signal_candle_ts) + backfill missed candles after restart without double-eval."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "restart.db")
            tracker1 = SignalOutcomeTracker(db_path=db_path)
            adv = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4,
                entry_type="now", entry_price=100.0, stop_loss=None,
                take_profit_1=101.0, take_profit_2=102.0,
            )
            t1 = tracker1.record_advice("BTC", "1h", adv, candle_ts=10000)
            self.assertIsNotNone(t1)
            # Duplicate on same signal_candle_ts must be ignored
            t_dup = tracker1.record_advice("BTC", "1h", adv, candle_ts=10000)
            self.assertIsNone(t_dup)

            # Simulate reboot: new tracker loads active track from SQLite
            tracker2 = SignalOutcomeTracker(db_path=db_path)
            self.assertIn("BTC_1h", tracker2._active_tracks)

            # Backfill 3 candles: ts=10000 (already eval -> skip), ts=13600 (fills entry at open=100), ts=17200 (hits TP1=101.0, < TP2=101.5)
            missed = [
                Candle(ts=10000, open=99.0, high=101.0, low=98.0, close=100.0),
                Candle(ts=13600, open=100.0, high=102.0, low=99.0, close=100.0),
                Candle(ts=17200, open=100.2, high=101.2, low=99.9, close=101.1),
            ]
            tracker2.backfill_active_tracks("BTC", "1h", missed)
            active = tracker2._active_tracks["BTC_1h"]
            self.assertEqual(active.status, TrackStatus.PARTIAL_TP1.value)
            self.assertTrue(active.sl_active)
            self.assertEqual(active.last_evaluated_candle_ts, 17200)

            # Re-running backfill with same candles is completely idempotent
            prev_r = active.realized_r
            tracker2.backfill_active_tracks("BTC", "1h", missed)
            self.assertEqual(tracker2._active_tracks["BTC_1h"].realized_r, prev_r)

    def test_wp3_mtf_as_of_three_cases_order_invariant_and_qa_penalty_and_conflict_window(self):
        """Gói 2: MTF Before/Simultaneous/After(no future leak), 1h_first==4h_first, mtf_agree=None -1 penalty, conflict lookback=2."""
        def _build_trend_candles(start_ts: int, step_sec: int, n: int, start_price: float, delta: float):
            out = []
            for i in range(n):
                p = start_price + i * delta
                out.append(Candle(ts=start_ts + (i + 1) * step_sec, open=p, high=p + 2.0, low=p - 2.0, close=p + delta * 0.5))
            return out

        # Case 1 & 2: Simultaneous close at T = 1000000 (divisible by 14400) -> 1h_first == 4h_first
        t_base = 1700006400  # divisible by 14400
        c_1h_hist = _build_trend_candles(t_base - 60 * 3600, 3600, 59, 100.0, 1.0)
        c_4h_hist = _build_trend_candles(t_base - 60 * 14400, 14400, 59, 100.0, 2.0)
        c_1h_now = Candle(ts=t_base, open=159.0, high=162.0, low=158.0, close=160.0)
        c_4h_now = Candle(ts=t_base, open=218.0, high=222.0, low=217.0, close=220.0)

        orch_a = IndicatorOrchestrator()
        orch_b = IndicatorOrchestrator()
        for o in (orch_a, orch_b):
            o._bufs["BTC"] = {
                "1h": CircularBuffer(300, "BTC", "1h"),
                "4h": CircularBuffer(300, "BTC", "4h"),
            }
            for c in c_1h_hist:
                o._bufs["BTC"]["1h"].push(c)
            for c in c_4h_hist:
                o._bufs["BTC"]["4h"].push(c)

        res_1h_first = orch_a.process_simultaneous_closes("BTC", {"1h": c_1h_now, "4h": c_4h_now})
        res_4h_first = orch_b.process_simultaneous_closes("BTC", {"4h": c_4h_now, "1h": c_1h_now})
        self.assertEqual(res_1h_first["1h"].to_dict(), res_4h_first["1h"].to_dict())
        self.assertEqual(res_1h_first["4h"].to_dict(), res_4h_first["4h"].to_dict())

        # Case 3 (After / Future-bar excluded): Add a bearish future 4h candle at t_base + 14400 to orch_a
        # Evaluating 1h as-of t_base MUST ignore the future 4h candle and match res_1h_first["1h"]
        orch_a._bufs["BTC"]["4h"].push(Candle(ts=t_base + 14400, open=220.0, high=221.0, low=10.0, close=10.0))
        ind_1h_t = orch_a._latest_indicators["BTC"]["1h"]
        adv_as_of = orch_a._compute_advice_for_asset("BTC", "1h", ind_1h_t, decision_ts_utc=t_base)
        self.assertEqual(adv_as_of.action, res_1h_first["1h"].action)
        self.assertEqual(adv_as_of.mtf_agreement, res_1h_first["1h"].mtf_agreement)

        # Q-A: mtf_agree is None receives -1 confidence_score penalty vs mtf_agree is True
        ce = ConfluenceDecisionEngine(CONFIG)
        snap = {
            "ts": t_base, "close": 60600.0, "ema_fast": 60500.0, "ema_slow": 60000.0,
            "rsi": 55.0, "bb_upper": 61000.0, "bb_mid": 60250.0, "bb_lower": 59500.0, "atr": 500.0,
        }
        adv_none = ce.decide("BTC", "1h", snap, [], other_tf_snapshot=None)
        adv_agree = ce.decide("BTC", "1h", snap, [], other_tf_snapshot={"ema_fast": 60500.0, "ema_slow": 60000.0, "atr": 500.0})
        self.assertIsNone(adv_none.mtf_agreement)
        self.assertTrue(adv_agree.mtf_agreement)
        self.assertLess(adv_none.confidence_score, adv_agree.confidence_score)

        # Conflict lookback=2 candles: old signal > 2*3600s ago must NOT trigger conflict
        old_sig = [{"asset": "BTC", "timeframe": "1h", "signal_type": "EMA_CROSS_DOWN", "ts": t_base - 3 * 3600}]
        self.assertFalse(ce.detect_conflict(old_sig, "BTC", "1h", TrendState.STRONG_UP, current_candle_ts=t_base))
        recent_sig = [{"asset": "BTC", "timeframe": "1h", "signal_type": "EMA_CROSS_DOWN", "ts": t_base - 2 * 3600}]
        self.assertTrue(ce.detect_conflict(recent_sig, "BTC", "1h", TrendState.STRONG_UP, current_candle_ts=t_base))

    def test_goi3_pullback_side_limit_gap_expiry_precedence_sl_gap_and_t3_metrics(self):
        """Gói 3: Q-B side check, D4 fill/gap, D3 SL/TP before expiry on 72nd bar, gap-through-SL, T3 metrics."""
        ce = ConfluenceDecisionEngine(CONFIG)
        # Q-B: BUY where ema20 > close must force entry_type="now" at close
        snap_buy_above = {
            "close": 100.0, "ema_fast": 105.0, "ema_slow": 95.0,
            "rsi": 55.0, "bb_upper": 110.0, "bb_mid": 100.0, "bb_lower": 90.0, "atr": 5.0,
        }
        adv_b = ce.decide("BTC", "1h", snap_buy_above, [])
        self.assertEqual(adv_b.action, "BUY")
        self.assertEqual(adv_b.entry_type, "now")
        self.assertEqual(adv_b.entry_price, 100.0)

        # Q-B: SELL where ema20 < close must force entry_type="now" at close
        snap_sell_below = {
            "close": 100.0, "ema_fast": 95.0, "ema_slow": 105.0,
            "rsi": 45.0, "bb_upper": 110.0, "bb_mid": 100.0, "bb_lower": 90.0, "atr": 5.0,
        }
        adv_s = ce.decide("BTC", "1h", snap_sell_below, [])
        self.assertEqual(adv_s.action, "SELL")
        self.assertEqual(adv_s.entry_type, "now")
        self.assertEqual(adv_s.entry_price, 100.0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "goi3.db")
            cfg = dict(CONFIG)
            cfg["TRACK_PENDING_EXPIRY_CANDLES"] = {"1h": 2, "4h": 5}
            tracker = SignalOutcomeTracker(db_path=db_path, config=cfg)

            # 1. BUY Limit with favorable gap open < planned_entry -> actual_entry = min(planned, open) = open
            adv_lim = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4,
                entry_type="wait_pullback", entry_zone=100.0, stop_loss=None,
                take_profit_1=101.0,
            )
            tracker.maybe_create_track("BTC", "1h", adv_lim, candle_ts=1000)
            filled = tracker.process_closed_candle("BTC", "1h", Candle(ts=4600, open=98.0, high=101.0, low=97.0, close=99.0))
            self.assertEqual(filled.status, TrackStatus.OPEN.value)
            self.assertEqual(filled.actual_entry, 98.0)

            # 2. X5-DCA: Bar 1 hits TP1 (98*1.01=98.98) -> activates BE SL @ 98.0; Bar 2 pullback closes CLOSED_SL @ 98.0
            tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=98.2, high=99.1, low=98.1, close=98.8))
            self.assertEqual(tracker._active_tracks["BTC_1h"].status, TrackStatus.PARTIAL_TP1.value)
            sl_res = tracker.process_closed_candle("BTC", "1h", Candle(ts=11800, open=98.5, high=99.0, low=97.5, close=97.8))
            self.assertEqual(sl_res.status, TrackStatus.CLOSED_SL.value)

            # 3. Pending expired track (actual_entry is None) must be separated into pending_expired_count, NOT closed_count
            tracker.maybe_create_track("ETH", "1h", adv_lim, candle_ts=2000)
            tracker.process_closed_candle("ETH", "1h", Candle(ts=5600, open=105.0, high=108.0, low=104.0, close=106.0))
            exp_res = tracker.process_closed_candle("ETH", "1h", Candle(ts=9200, open=106.0, high=109.0, low=105.0, close=107.0))
            self.assertEqual(exp_res.status, TrackStatus.EXPIRED.value)
            self.assertIsNone(exp_res.actual_entry)

            # 4. Liquidation on XAU -> closed_count includes BTC CLOSED_SL + XAU LIQUIDATED (excludes ETH pending_expired)
            adv_liq = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4,
                entry_type="now", entry_price=100.0, stop_loss=None, take_profit_1=101.0,
            )
            tracker.maybe_create_track("XAU", "1h", adv_liq, candle_ts=3000)
            tracker.process_closed_candle("XAU", "1h", Candle(ts=6600, open=100.0, high=100.5, low=99.5, close=100.0))
            liq_res = tracker.process_closed_candle("XAU", "1h", Candle(ts=10200, open=90.0, high=90.5, low=75.0, close=76.0))
            self.assertEqual(liq_res.status, TrackStatus.LIQUIDATED.value)

            summary = tracker.get_performance_summary()
            self.assertEqual(summary["closed_count"], 2)
            self.assertEqual(summary["pending_expired_count"], 1)
            self.assertEqual(summary["liquidated_count"], 1)
            self.assertIn("free_cash", summary)
            self.assertIn("net_pnl_usdt", summary)
            for k in (
                "raw_win_rate", "raw_expectancy_r",
                "conservative_win_rate", "conservative_expectancy_r",
                "optimistic_win_rate", "optimistic_expectancy_r",
            ):
                self.assertIn(k, summary)

    def test_goi4_discord_notifier_204_429_timeout_cooldown_redaction_and_q1_geometry(self):
        """Gói 4: DiscordNotifier HTTP 204, 429 retry_after, timeout, cooldown/dedup, redaction & Q1 geometry comparison."""
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, compare_tp_sl_geometries, redact

        attempts = {"429": 0}

        async def _run():
            async def h_ok(request: web.Request) -> web.Response:
                return web.Response(status=204)

            async def h_429(request: web.Request) -> web.Response:
                attempts["429"] += 1
                if attempts["429"] == 1:
                    return web.json_response({"retry_after": 0.02}, status=429)
                return web.Response(status=204)

            async def h_slow(request: web.Request) -> web.Response:
                await asyncio.sleep(0.3)
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/111/secret_ok_token_xyz", h_ok)
            app.router.add_post("/api/webhooks/222/secret_429_token_xyz", h_429)
            app.router.add_post("/api/webhooks/333/secret_slow_token_xyz", h_slow)
            server = TestServer(app)
            await server.start_server()
            base = f"http://127.0.0.1:{server.port}"
            try:
                # 1. HTTP 204 success + dedup/cooldown + alert_history (explicitly opt into rule signal for transport test)
                dn_ok = DiscordNotifier(
                    f"{base}/api/webhooks/111/secret_ok_token_xyz",
                    alert_cooldown_minutes=15,
                    dedup_window_seconds=300,
                    allow_loopback_for_test=True,
                )
                sig = Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="Golden Cross", price=60000.0)
                _orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
                _orig_rule = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED")
                CONFIG["DISCORD_ALERT_WHITELIST"] = ("EMA_CROSS_UP",)
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                try:
                    sent1 = await dn_ok.dispatch_signal(sig, now_ts=1000.0)
                    sent2 = await dn_ok.dispatch_signal(sig, now_ts=1010.0)  # suppressed by dedup
                finally:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = _orig_wl
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = _orig_rule
                self.assertTrue(sent1)
                self.assertFalse(sent2)
                self.assertEqual(len(dn_ok.alert_history), 1)
                await dn_ok.close()

                # 2. HTTP 429 retry_after -> succeeds on retry
                dn_429 = DiscordNotifier(
                    f"{base}/api/webhooks/222/secret_429_token_xyz",
                    allow_loopback_for_test=True,
                )
                ok_429 = await dn_429.send("Rate limit test", retries=2)
                self.assertTrue(ok_429)
                self.assertEqual(attempts["429"], 2)
                await dn_429.close()

                # 3. Timeout handling
                dn_slow = DiscordNotifier(
                    f"{base}/api/webhooks/333/secret_slow_token_xyz",
                    timeout_seconds=0.05,
                    allow_loopback_for_test=True,
                )
                ok_slow = await dn_slow.send("Timeout test", retries=1)
                self.assertFalse(ok_slow)
                await dn_slow.close()
            finally:
                await server.close()

        asyncio.run(_run())

        # Redaction check on Discord webhook URL
        secret_url = "https://discord.com/api/webhooks/1234567890/SuperSecretDiscordToken_ABC987"
        self.assertNotIn("SuperSecretDiscordToken_ABC987", redact(f"Failed POST {secret_url}"))

        # Q1: Fair comparison of TP/SL geometries on UTC closed candles — identical closed_count across all geometries
        candles = [
            Candle(ts=1700000000 + i * 3600, open=100.0 + i * 0.5, high=102.0 + i * 0.8, low=99.0 + i * 0.3, close=100.5 + i * 0.5)
            for i in range(15)
        ]
        entries = [
            {"candle_index": 0, "direction": "BUY", "entry_type": "now", "planned_entry": 100.5, "atr": 2.0},
            {"candle_index": 2, "direction": "BUY", "entry_type": "now", "planned_entry": 101.5, "atr": 2.0},
        ]
        q1_res = compare_tp_sl_geometries(candles, entries)
        self.assertIn("baseline_1.5_2.0_3.0", q1_res)
        self.assertIn("tight_1.5_1.5_2.5", q1_res)
        self.assertIn("wide_2.0_2.5_4.0", q1_res)
        counts = {m["evaluated_sample_count"] for m in q1_res.values()}
        self.assertEqual(counts, {2})
        self.assertEqual({m["closed_count"] for m in q1_res.values()}, {2})
        for name, metrics in q1_res.items():
            self.assertGreater(metrics["raw_expectancy_r"], 0.0)
            self.assertEqual(metrics["conservative_expectancy_r"], metrics["raw_expectancy_r"])
            self.assertEqual(metrics["optimistic_expectancy_r"], metrics["raw_expectancy_r"])


class TestRound2AuditFixes(unittest.TestCase):
    """Targeted verification tests for every Blocker, Major, and Minor item in Round 1 AUDIT.md."""

    def test_blocker1_scheduler_mtf_order_invariant_across_fetch_return_order(self):
        """Blocker 1: _process_asset_close() produces identical MTF advice whether 1h or 4h fetch finishes first."""
        t_base = 1700006400  # divisible by 14400
        c_1h_hist = [
            Candle(ts=t_base - (59 - i) * 3600, open=100 + i, high=102 + i, low=99 + i, close=101 + i)
            for i in range(59)
        ]
        # Historical 4h bearish, then new 4h bar flips bullish at t_base
        c_4h_hist = [
            Candle(ts=t_base - (59 - i) * 14400, open=200 - i * 0.5, high=202 - i * 0.5, low=198 - i * 0.5, close=199 - i * 0.5)
            for i in range(59)
        ]
        c_1h_new = Candle(ts=t_base, open=159.0, high=162.0, low=158.0, close=160.0)
        c_4h_new = Candle(ts=t_base, open=170.0, high=260.0, low=169.0, close=255.0)

        async def _run_order(delay_1h: float, delay_4h: float):
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "mtf.db"))
                orch._bufs["BTC"] = {
                    "1h": CircularBuffer(300, "BTC", "1h"),
                    "4h": CircularBuffer(300, "BTC", "4h"),
                }
                for c in c_1h_hist:
                    orch._bufs["BTC"]["1h"].push(c)
                for c in c_4h_hist:
                    orch._bufs["BTC"]["4h"].push(c)

                async def mock_fetch(asset, cfg, tf, limit=2, observed_at_utc=None):
                    if tf == "1h":
                        await asyncio.sleep(delay_1h)
                        return [c_1h_new]
                    await asyncio.sleep(delay_4h)
                    return [c_4h_new]

                orch._fetch = mock_fetch
                res = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t_base)
                return res["1h"].to_dict(), res["4h"].to_dict()

        adv1_a, adv4_a = asyncio.run(_run_order(0.0, 0.03))  # 1h returns first
        adv1_b, adv4_b = asyncio.run(_run_order(0.03, 0.0))  # 4h returns first
        self.assertEqual(adv1_a, adv1_b)
        self.assertEqual(adv4_a, adv4_b)

    def test_blocker2_legacy_db_migration_preserves_suspect_tz_and_checkpoint_via_init_buffers(self):
        """Blocker 2: Legacy baseline open XAU track preserves data_quality='suspect_tz' and does not re-evaluate fill bar."""
        import json as _json
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "legacy_open.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL,
                    asset TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                    confidence TEXT NOT NULL, confidence_score INTEGER NOT NULL, status TEXT NOT NULL,
                    entry_type TEXT NOT NULL, planned_entry REAL NOT NULL, actual_entry REAL,
                    stop_loss REAL, tp1 REAL, tp2 REAL, tp3 REAL,
                    realized_r REAL DEFAULT 0, realized_margin_pnl_pct REAL DEFAULT 0,
                    entry_filled_at_ts INTEGER, closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL,
                    result_note TEXT, payload_json TEXT NOT NULL
                )
            """)
            conn.execute("CREATE TABLE tracker_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO tracker_meta(key, value) VALUES ('x5dca_v2_migration_done', '1')")
            legacy_payload = {
                "track_id": "legacy_xau_1",
                "created_at_ts": 1700000000,
                "created_at_str": "2023-11-14 22:13:20 UTC",
                "asset": "XAU",
                "timeframe": "1h",
                "direction": "BUY",
                "confidence": "Cao",
                "confidence_score": 4,
                "status": "open",
                "entry_type": "now",
                "planned_entry": 2000.0,
                "actual_entry": 2000.0,
                "entry_filled_at_ts": 1700003600,
                "stop_loss": 1990.0,
                "tp_levels": [{"label": "TP1", "price": 2020.0, "close_pct": 1.0, "margin_profit_pct": 5.0}],
                "initial_advice_validity": "fresh",
                "advice_reasoning": [],
                "expiry_at_ts": 1700262800,
                "result_note": "open",
            }
            conn.execute(
                "INSERT INTO signal_tracks VALUES ('legacy_xau_1', 1700000000, 'XAU', '1h', 'BUY', 'Cao', 4, 'open', 'now', 2000.0, 2000.0, 1990.0, 2020.0, NULL, NULL, 0.0, 0.0, 1700003600, NULL, 1700262800, 'open', ?)",
                (_json.dumps(legacy_payload),),
            )
            conn.commit()
            conn.close()

            orch = IndicatorOrchestrator()
            orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)

            # Fill bar at 1700003600 had low=1980 (below SL=1990), next bar at 1700007200 stays safe [1995..2010]
            async def mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None):
                if asset == "XAU" and tf == "1h":
                    return [
                        Candle(ts=1700000000, open=1999, high=2002, low=1998, close=2000),
                        Candle(ts=1700003600, open=2000, high=2005, low=1980, close=2001),
                        Candle(ts=1700007200, open=2001, high=2010, low=1995, close=2005),
                    ]
                return []

            orch._fetch = mock_fetch
            asyncio.run(orch._init_buffers())

            # Track MUST remain open (fill bar 1700003600 was NOT re-evaluated) and data_quality MUST stay suspect_tz
            active = orch.outcome_tracker._active_tracks.get("XAU_1h")
            self.assertIsNotNone(active)
            self.assertEqual(active.status, TrackStatus.OPEN.value)
            self.assertEqual(active.data_quality, "suspect_tz")
            self.assertEqual(active.last_evaluated_candle_ts, 1700007200)
            with orch.outcome_tracker._get_connection() as c:
                dq = c.execute("SELECT data_quality FROM signal_tracks WHERE track_id='legacy_xau_1'").fetchone()["data_quality"]
            self.assertEqual(dq, "suspect_tz")

    def test_major1_binance_and_twelvedata_share_identical_utc_boundaries(self):
        """Major 1: Binance & TwelveData produce identical open_ts_utc and close_ts_utc (12:00:00 UTC) for 11:00..12:00 bar."""
        import aiohttp
        import datetime as _dt
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import BinanceFetcher

        open_ts = int(_dt.datetime(2026, 11, 18, 11, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        close_ts = open_ts + 3600  # 12:00:00 UTC
        obs_ts = close_ts + 25

        async def _run():
            async def handle_binance(request: web.Request) -> web.Response:
                # Binance kline: [open_ms, o, h, l, c, v, close_ms=11:59:59.999]
                return web.json_response([
                    [open_ts * 1000, "60000", "60500", "59900", "60200", "100", close_ts * 1000 - 1],
                ])

            async def handle_td(request: web.Request) -> web.Response:
                return web.json_response({
                    "status": "ok",
                    "values": [
                        {"datetime": "2026-11-18 11:00:00", "open": "4100", "high": "4120", "low": "4090", "close": "4110", "volume": "10"},
                    ],
                })

            app = web.Application()
            app.router.add_get("/api/v3/klines", handle_binance)
            app.router.add_get("/time_series", handle_td)
            srv = TestServer(app)
            await srv.start_server()
            base = f"http://127.0.0.1:{srv.port}"
            try:
                async with aiohttp.ClientSession() as session:
                    bf = BinanceFetcher(session)
                    bf._BASE = base
                    td = TwelveDataFetcher(session, "fake_key_123456", min_gap=0.0)
                    td._BASE = base
                    b_c = await bf.fetch_candles("BTCUSDT", "1h", limit=5, observed_at_utc=obs_ts)
                    t_c = await td.fetch_candles("XAU/USD", "1h", limit=5, observed_at_utc=obs_ts)
                    self.assertEqual(len(b_c), 1)
                    self.assertEqual(len(t_c), 1)
                    self.assertEqual(b_c[0].open_ts_utc, open_ts)
                    self.assertEqual(t_c[0].open_ts_utc, open_ts)
                    self.assertEqual(b_c[0].close_ts_utc, close_ts)
                    self.assertEqual(t_c[0].close_ts_utc, close_ts)
            finally:
                await srv.close()

        asyncio.run(_run())

    def test_major2_settle_window_not_skipped_and_oil_nyse_schedule(self):
        """Major 2: Starting at 16:30:10 inside 20s settle window sleeps 10s (not 3610s); OIL 1h/4h anchored to NYSE."""
        import datetime as _dt
        from engine import seconds_until_next_close, next_oil_nyse_poll_schedule

        # 16:30:10 UTC with phase=1800, offset=20 -> 10s until 16:30:20
        t_in_settle = int(_dt.datetime(2026, 11, 18, 16, 30, 10, tzinfo=_dt.timezone.utc).timestamp())
        self.assertAlmostEqual(seconds_until_next_close(3600, offset=20, phase_offset_seconds=1800, now_ts=t_in_settle), 10.0, places=2)

        # Wednesday 18:30:10 UTC (= 13:30:10 EST, inside 20s settle window for BOTH 1h and 4h NYSE close!)
        t_nyse_4h = int(_dt.datetime(2026, 11, 18, 18, 30, 10, tzinfo=_dt.timezone.utc).timestamp())
        wait, close_ts, due = next_oil_nyse_poll_schedule(["1h", "4h"], offset=20, now_ts=t_nyse_4h)
        self.assertAlmostEqual(wait, 10.0, places=2)
        self.assertEqual(set(due), {"1h", "4h"})

    def test_major3_sqlite_write_failure_preserves_active_track_for_retry(self):
        """Major 3: Failed SQLite commit rolls back track state and keeps it active for retry on next poll."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "fail.db"))
            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, stop_loss=95.0, take_profit_1=105.0)
            tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            tracker.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=101.0, low=99.0, close=100.0))

            orig_save = tracker._save_track
            tracker._save_track = lambda *a, **kw: False
            res_fail = tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.5, high=101.2, low=99.0, close=99.5))
            self.assertIsNone(res_fail)
            self.assertIn("BTC_1h", tracker._active_tracks)
            self.assertEqual(tracker._active_tracks["BTC_1h"].status, TrackStatus.OPEN.value)
            self.assertEqual(tracker._active_tracks["BTC_1h"].last_evaluated_candle_ts, 4600)

            # Restore DB write -> retry succeeds cleanly
            tracker._save_track = orig_save
            res_ok = tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.5, high=101.2, low=99.0, close=99.5))
            self.assertEqual(res_ok.status, TrackStatus.CLOSED_SL.value)
            self.assertNotIn("BTC_1h", tracker._active_tracks)

    def test_major4_gap_through_sl_at_fill_buy_and_sell(self):
        """Major 4 (Round 3): X5-DCA favorable gap pricing at fill bar + entry-bar suppression."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "gap_fill.db"))
            for idx, (entry_type, direction, tp1, gap_open) in enumerate([
                ("now", "BUY", 101.0, 90.0),
                ("wait_pullback", "BUY", 101.0, 90.0),
                ("now", "SELL", 99.0, 110.0),
                ("wait_pullback", "SELL", 99.0, 110.0),
            ]):
                asset = f"GAP_{idx}"
                adv = TradeAdvice(
                    action=direction, confidence="Cao", confidence_score=4,
                    entry_type=entry_type,
                    entry_price=100.0 if entry_type == "now" else None,
                    entry_zone=100.0 if entry_type == "wait_pullback" else None,
                    stop_loss=None, take_profit_1=tp1,
                )
                tracker.maybe_create_track(asset, "1h", adv, candle_ts=1000)
                c_gap = Candle(ts=4600, open=gap_open, high=gap_open + 2.0, low=gap_open - 2.0, close=gap_open)
                res = tracker.process_closed_candle(asset, "1h", c_gap)
                self.assertEqual(res.status, TrackStatus.OPEN.value)
                self.assertAlmostEqual(res.actual_entry, gap_open, places=4)
                self.assertEqual(res.dca_count, 0)

    def test_major5_and_6_breakeven_72nd_bar_expiry_and_two_tp_full_close(self):
        """Major 5 & 6: 3-TP X5-DCA closes 100%, active OPEN stays OPEN at 72nd bar (no time expiry), breakeven BE SL included in win_rate."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "m56.db"))
            # 1. X5-DCA 3-TP closes 100% as CLOSED_TP3 with net_pnl_usdt > 0
            adv_tp = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4,
                entry_type="now", entry_price=100.0, stop_loss=None, take_profit_1=101.0, take_profit_2=102.0,
            )
            tracker.maybe_create_track("BTC", "1h", adv_tp, candle_ts=1000)
            tracker.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            res_tp = tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=102.5, low=100.0, close=102.2))
            self.assertEqual(res_tp.status, TrackStatus.CLOSED_TP3.value)
            self.assertIsNotNone(res_tp.closed_at_ts)
            self.assertGreater(res_tp.net_pnl_usdt, 0.0)

            # 2. X5-DCA: No 72-bar expiry -> stays OPEN on 72nd bar, then hits Liquidation on bar 73
            adv_open = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4,
                entry_type="now", entry_price=100.0, stop_loss=None, take_profit_1=101.0,
            )
            tracker.maybe_create_track("ETH", "1h", adv_open, candle_ts=1000)
            tracker.process_closed_candle("ETH", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            for i in range(1, 73):
                r_mid = tracker.process_closed_candle("ETH", "1h", Candle(ts=4600 + i * 3600, open=100.0, high=100.5, low=99.0, close=100.0))
                self.assertEqual(r_mid.status, TrackStatus.OPEN.value)

            # Bar 73 drops below post-DCA liquidation_proxy (~77.55) -> LIQUIDATED (loss)
            r_liq = tracker.process_closed_candle("ETH", "1h", Candle(ts=4600 + 73 * 3600, open=90.0, high=90.5, low=75.0, close=76.0))
            self.assertEqual(r_liq.status, TrackStatus.LIQUIDATED.value)
            m = tracker.get_performance_summary()
            self.assertEqual(m["closed_count"], 2)
            self.assertEqual(m["win_count"], 1)
            self.assertEqual(m["loss_count"], 1)
            self.assertEqual(m["win_rate"], 50.0)

    def test_major7_8_9_and_minor1_ssrf_concurrency_conflict_mtf_neutral_and_modal(self):
        """Major 7 (SSRF/redirect), Major 8 (concurrent dedup/cooldown), Major 9 (all signals in 2-bar window), Minor 1 & 2."""
        from aiohttp.test_utils import TestClient, TestServer
        from engine import DiscordNotifier, HTML_DASHBOARD, _is_valid_discord_webhook_url

        # Major 7: SSRF URL rejection
        self.assertFalse(_is_valid_discord_webhook_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(_is_valid_discord_webhook_url("https://evil.example.com/api/webhooks/123/abcdefghij1234"))
        self.assertFalse(_is_valid_discord_webhook_url("http://discord.com/api/webhooks/123/abcdefghij1234"))
        self.assertTrue(_is_valid_discord_webhook_url("https://discord.com/api/webhooks/123456789/ValidToken_AbCdEf123456"))

        # POST /api/config rejects SSRF URL with 400; GET /api/config reports discord_configured=True without leaking URL
        orig_tok = os.environ.get("ADMIN_TOKEN")
        orig_url = CONFIG.get("discord_webhook_url")
        orig_env = CONFIG.get("DOTENV_PATH")
        with tempfile.TemporaryDirectory() as tmp_dir:
            CONFIG["DOTENV_PATH"] = os.path.join(tmp_dir, ".env")
            os.environ["ADMIN_TOKEN"] = "ValidLongAdminSecretToken_Round2_123456"
            try:
                orch = IndicatorOrchestrator()
                orch._notifier = DiscordNotifier("")
                srv = DashboardServer(orch, "127.0.0.1", 0)
                valid_wh = "https://discord.com/api/webhooks/999888777/SecretDiscordWebhookToken_999"

                async def _run_cfg():
                    async with TestClient(TestServer(srv._app)) as client:
                        r_bad = await client.post(
                            "/api/config",
                            json={"discord_webhook_url": "https://evil.example.com/hook"},
                            headers={"Authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"},
                        )
                        self.assertEqual(r_bad.status, 400)

                        r_ok = await client.post(
                            "/api/config",
                            json={"discord_webhook_url": valid_wh},
                            headers={"Authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"},
                        )
                        self.assertEqual(r_ok.status, 200)

                        r_get = await client.get("/api/config")
                        self.assertEqual(r_get.status, 200)
                        g_json = await r_get.json()
                        g_raw = await r_get.text()
                        self.assertTrue(g_json["discord_configured"])
                        self.assertNotIn("SecretDiscordWebhookToken_999", g_raw)

                asyncio.run(_run_cfg())
            finally:
                CONFIG["discord_webhook_url"] = orig_url
                CONFIG["DOTENV_PATH"] = orig_env
                if orig_tok is None:
                    os.environ.pop("ADMIN_TOKEN", None)
                else:
                    os.environ["ADMIN_TOKEN"] = orig_tok

        # Major 8: Concurrent dispatch_signal with same key AND second signal type within stream cooldown -> only 1 sent
        async def _run_conc():
            dn = DiscordNotifier(
                "https://discord.com/api/webhooks/123456/ConcurrentTestToken_123456",
                alert_cooldown_minutes=15,
                dedup_window_seconds=300,
            )
            send_calls = []

            async def fake_send(text, retries=3):
                await asyncio.sleep(0.03)
                send_calls.append(text)
                return True

            dn.send = fake_send
            s1 = Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="S1", price=100.0)
            s2 = Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="S2", price=100.0)
            s3 = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="S3", price=100.0)
            _orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            _orig_rule = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED")
            CONFIG["DISCORD_ALERT_WHITELIST"] = ("EMA_CROSS_UP", "BB_BREAKOUT_UP")
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
            try:
                res = await asyncio.gather(
                    dn.dispatch_signal(s1, now_ts=1000.0),
                    dn.dispatch_signal(s2, now_ts=1000.0),
                    dn.dispatch_signal(s3, now_ts=1000.0),
                )
            finally:
                CONFIG["DISCORD_ALERT_WHITELIST"] = _orig_wl
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = _orig_rule
            self.assertEqual(sum(1 for x in res if x), 1)
            self.assertEqual(len(send_calls), 1)

        asyncio.run(_run_conc())

        # Major 9: Conflict checks ALL signals within 2-bar window (2 newer signals on same bar do not evict prior bar conflict)
        ce = ConfluenceDecisionEngine(CONFIG)
        t_now = 1700007200
        sigs = [
            {"asset": "BTC", "timeframe": "1h", "signal_type": "EMA_CROSS_DOWN", "ts": t_now - 3600},
            {"asset": "BTC", "timeframe": "1h", "signal_type": "EMA_CROSS_UP", "ts": t_now},
            {"asset": "BTC", "timeframe": "1h", "signal_type": "BB_BREAKOUT_UP", "ts": t_now},
        ]
        self.assertTrue(ce.detect_conflict(sigs, "BTC", "1h", TrendState.STRONG_UP, current_candle_ts=t_now))

        # Minor 1: check_mtf_agreement returns None when other_tf is NEUTRAL or missing
        self.assertIsNone(ce.check_mtf_agreement(TrendState.STRONG_UP, None))
        self.assertIsNone(ce.check_mtf_agreement(TrendState.STRONG_UP, TrendState.NEUTRAL))

        # Minor 2: Modal HTML updated to Discord Webhook password input
        self.assertIn('id="cfgDiscordWebhook"', HTML_DASHBOARD)
        self.assertIn("discord_configured", HTML_DASHBOARD)


class TestRound3AuditFixes(unittest.TestCase):
    """Targeted verification for every Blocker, Major, and Minor item in Round 2 AUDIT.md."""

    def test_blocker1_legacy_binance_minus_1s_normalization_no_reeval_or_dup(self):
        """Blocker 1: Legacy Binance track (3599/7199) normalizes to 3600/7200; replay does not re-eval fill bar or duplicate key."""
        import json as _json
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "legacy_binance.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL,
                    asset TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                    confidence TEXT NOT NULL, confidence_score INTEGER NOT NULL, status TEXT NOT NULL,
                    entry_type TEXT NOT NULL, planned_entry REAL NOT NULL, actual_entry REAL,
                    stop_loss REAL, tp1 REAL, tp2 REAL, tp3 REAL,
                    realized_r REAL DEFAULT 0, realized_margin_pnl_pct REAL DEFAULT 0,
                    entry_filled_at_ts INTEGER, closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL,
                    result_note TEXT, payload_json TEXT NOT NULL
                )
            """)
            conn.execute("CREATE TABLE tracker_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO tracker_meta(key, value) VALUES ('x5dca_v2_migration_done', '1')")
            pj = {
                "track_id": "bin_legacy_1",
                "created_at_ts": 3599,
                "created_at_str": "1970-01-01 00:59:59 UTC",
                "asset": "BTC",
                "timeframe": "1h",
                "direction": "BUY",
                "confidence": "Cao",
                "confidence_score": 4,
                "status": "open",
                "entry_type": "now",
                "planned_entry": 60000.0,
                "actual_entry": 60000.0,
                "entry_filled_at_ts": 7199,
                "stop_loss": 59000.0,
                "tp_levels": [{"label": "TP1", "price": 62000.0, "close_pct": 1.0, "margin_profit_pct": 5.0}],
                "initial_advice_validity": "fresh",
                "advice_reasoning": [],
                "expiry_at_ts": 266399,
                "result_note": "open",
            }
            conn.execute(
                "INSERT INTO signal_tracks VALUES ('bin_legacy_1', 3599, 'BTC', '1h', 'BUY', 'Cao', 4, 'open', 'now', 60000.0, 60000.0, 59000.0, 62000.0, NULL, NULL, 0.0, 0.0, 7199, NULL, 266399, 'open', ?)",
                (_json.dumps(pj),),
            )
            conn.commit()
            conn.close()

            tracker = SignalOutcomeTracker(db_path=db_path)
            active = tracker._active_tracks["BTC_1h"]
            self.assertEqual(active.signal_candle_ts, 3600)
            self.assertEqual(active.last_evaluated_candle_ts, 7200)

            # Bar at 7200 had low=58000 (below SL=59000) -> MUST NOT be re-evaluated!
            tracker.backfill_active_tracks("BTC", "1h", [
                Candle(ts=3600, open=59900, high=60100, low=59800, close=60000),
                Candle(ts=7200, open=60000, high=60200, low=58000, close=60100),
            ])
            self.assertEqual(tracker._active_tracks["BTC_1h"].status, TrackStatus.OPEN.value)

            # Creating a track on the same signal candle ts=3600 must be ignored (no 3599+3600 duplicate)
            adv_dup = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=60000.0, stop_loss=59000.0, take_profit_1=62000.0)
            tracker._active_tracks.pop("BTC_1h", None)
            self.assertIsNone(tracker.maybe_create_track("BTC", "1h", adv_dup, candle_ts=3600))

    def test_blocker2_backfill_stops_immediately_on_sqlite_write_error_no_skip(self):
        """Blocker 2: If candle 10800 (TP1+BE SL) fails SQLite write, backfill halts and NEVER skips to candle 14400."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "bf_halt.db"))
            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("BTC", "1h", adv, candle_ts=3600)
            tracker.process_closed_candle("BTC", "1h", Candle(ts=7200, open=100.0, high=100.5, low=99.0, close=100.0))

            orig_save = tracker._save_track
            fail_once = {"done": False}

            def flaky_save(tr, *a, **kw):
                if not fail_once["done"] and tr.last_evaluated_candle_ts == 10800:
                    fail_once["done"] = True
                    return False
                return orig_save(tr, *a, **kw)

            tracker._save_track = flaky_save
            candles = [
                Candle(ts=10800, open=100.2, high=101.2, low=99.0, close=99.5),   # TP1+BE SL hit -> fails write once
                Candle(ts=14400, open=98.0, high=102.0, low=97.0, close=101.0),   # Safe bar -> MUST NOT run
            ]
            tracker.backfill_active_tracks("BTC", "1h", candles)
            self.assertFalse(tracker.last_backfill_ok)
            self.assertEqual(tracker._active_tracks["BTC_1h"].status, TrackStatus.OPEN.value)
            self.assertEqual(tracker._active_tracks["BTC_1h"].last_evaluated_candle_ts, 7200)

            # After DB recovers, replay catches the SL at 10800
            tracker._save_track = orig_save
            tracker.backfill_active_tracks("BTC", "1h", candles)
            self.assertTrue(tracker.last_backfill_ok)
            self.assertNotIn("BTC_1h", tracker._active_tracks)
            with tracker._get_connection() as c:
                row = c.execute("SELECT status, closed_at_ts FROM signal_tracks WHERE asset='BTC'").fetchone()
            self.assertEqual(row["status"], TrackStatus.CLOSED_SL.value)
            self.assertEqual(row["closed_at_ts"], 10800)

    def test_major1_delayed_4h_defers_batch_then_evaluates_on_retry(self):
        """Major 1: Simultaneous batch defers when 4h missing after retries; evaluates identically once 4h arrives on retry."""
        t_base = 1700006400
        c_1h_hist = [Candle(ts=t_base - (59 - i) * 3600, open=100 + i, high=102 + i, low=99 + i, close=101 + i) for i in range(59)]
        c_4h_hist = [Candle(ts=t_base - (59 - i) * 14400, open=200 - i * 0.5, high=202 - i * 0.5, low=198 - i * 0.5, close=199 - i * 0.5) for i in range(59)]
        c_1h_new = Candle(ts=t_base, open=159.0, high=162.0, low=158.0, close=160.0)
        c_4h_new = Candle(ts=t_base, open=170.0, high=260.0, low=169.0, close=255.0)

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "defer.db"))
                orch._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h"), "4h": CircularBuffer(300, "BTC", "4h")}
                for c in c_1h_hist:
                    orch._bufs["BTC"]["1h"].push(c)
                for c in c_4h_hist:
                    orch._bufs["BTC"]["4h"].push(c)

                # Case A: 4h never arrives -> batch deferred, returns {}, 1h checkpoint NOT advanced
                async def fetch_missing_4h(asset, cfg, tf, limit=2, observed_at_utc=None):
                    return [c_1h_new] if tf == "1h" else [c_4h_hist[-1]]

                orch._fetch = fetch_missing_4h
                res_defer = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t_base, max_retries=1)
                self.assertEqual(res_defer, {})
                self.assertIn("BTC", orch._pending_simultaneous_batches)
                self.assertNotEqual(orch._last_processed_close_ts.get(("BTC", "1h")), t_base)

                # Case B: 4h arrives on retry attempt #2 -> both 1h and 4h evaluated together
                calls = {"4h": 0}

                async def fetch_4h_on_retry(asset, cfg, tf, limit=2, observed_at_utc=None):
                    if tf == "1h":
                        return [c_1h_new]
                    calls["4h"] += 1
                    return [c_4h_hist[-1]] if calls["4h"] == 1 else [c_4h_new]

                orch._fetch = fetch_4h_on_retry
                res_ok = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t_base, max_retries=2)
                self.assertIn("1h", res_ok)
                self.assertIn("4h", res_ok)
                self.assertNotIn("BTC", orch._pending_simultaneous_batches)

        asyncio.run(_run())

    def test_major2_oil_end_of_session_1600_et_shared_between_fetcher_and_scheduler(self):
        """Major 2 / Round 6 Major 4: OIL uses unified close_ts_utc = open_ts_utc + TF_SECONDS[tf] across fetcher & scheduler."""
        import aiohttp
        import datetime as _dt
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import next_oil_nyse_poll_schedule

        # Wednesday 2026-11-18 (EST = UTC-5):
        # 1h bar open 15:30 ET (20:30 UTC) -> close_ts_utc = 16:30 ET (21:30 UTC)
        # 4h bar open 13:30 ET (18:30 UTC) -> close_ts_utc = 17:30 ET (22:30 UTC)
        close_1h_utc = int(_dt.datetime(2026, 11, 18, 21, 30, 0, tzinfo=_dt.timezone.utc).timestamp())
        close_4h_utc = int(_dt.datetime(2026, 11, 18, 22, 30, 0, tzinfo=_dt.timezone.utc).timestamp())
        obs_160020_utc = close_1h_utc - 1800 + 20  # 16:00:20 ET -> both bars still unclosed!

        # Scheduler at 16:29:50 ET schedules 1h at 16:30 ET (21:30 UTC)
        _, sched_1h, due_1h = next_oil_nyse_poll_schedule(["1h", "4h"], offset=20, now_ts=close_1h_utc - 10)
        self.assertEqual(sched_1h, close_1h_utc)
        self.assertEqual(due_1h, ["1h"])

        # Scheduler at 17:29:50 ET schedules 4h at 17:30 ET (22:30 UTC)
        _, sched_4h, due_4h = next_oil_nyse_poll_schedule(["1h", "4h"], offset=20, now_ts=close_4h_utc - 10)
        self.assertEqual(sched_4h, close_4h_utc)
        self.assertEqual(due_4h, ["4h"])

        async def _run():
            async def handle_td(request: web.Request) -> web.Response:
                iv = request.query.get("interval")
                dt_str = "2026-11-18 20:30:00" if iv == "1h" else "2026-11-18 18:30:00"
                return web.json_response({
                    "status": "ok",
                    "values": [{"datetime": dt_str, "open": "71.0", "high": "72.0", "low": "70.5", "close": "71.8", "volume": "500"}],
                })

            app = web.Application()
            app.router.add_get("/time_series", handle_td)
            srv = TestServer(app)
            await srv.start_server()
            try:
                async with aiohttp.ClientSession() as session:
                    td = TwelveDataFetcher(session, "fake_td_key_123456", min_gap=0.0)
                    td._BASE = f"http://127.0.0.1:{srv.port}"
                    # At 16:00:20 ET, both bars have close_ts_utc > observed_at_utc -> strictly filtered out!
                    self.assertEqual(await td.fetch_candles("USO", "1h", limit=5, observed_at_utc=obs_160020_utc), [])
                    self.assertEqual(await td.fetch_candles("USO", "4h", limit=5, observed_at_utc=obs_160020_utc), [])
                    # At 16:30:20 ET and 17:30:20 ET respectively -> accepted with exact open + TF_SECONDS!
                    c1 = await td.fetch_candles("USO", "1h", limit=5, observed_at_utc=close_1h_utc + 20)
                    c4 = await td.fetch_candles("USO", "4h", limit=5, observed_at_utc=close_4h_utc + 20)
                    self.assertEqual(len(c1), 1)
                    self.assertEqual(len(c4), 1)
                    self.assertEqual(c1[0].close_ts_utc, close_1h_utc)
                    self.assertEqual(c4[0].close_ts_utc, close_4h_utc)
            finally:
                await srv.close()

        asyncio.run(_run())

    def test_major4_legacy_ambiguous_missing_bounds_not_fabricated(self):
        """Major 4: Legacy ambiguous track without stored conservative_r/optimistic_r is not assigned hardcoded -1/0."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "amb_legacy.db"))
            t_win = SignalTrack(
                track_id="w1", created_at_ts=100, created_at_str="", asset="BTC", timeframe="1h",
                direction="BUY", confidence="Cao", confidence_score=4, status=TrackStatus.CLOSED_TP3.value,
                entry_type="now", planned_entry=100.0, actual_entry=100.0, entry_filled_at_ts=100,
                stop_loss=95.0, tp_levels=[], initial_advice_validity="fresh", advice_reasoning=[], realized_r=2.0,
            )
            t_amb_legacy = SignalTrack(
                track_id="a1", created_at_ts=200, created_at_str="", asset="BTC", timeframe="1h",
                direction="BUY", confidence="Cao", confidence_score=4, status=TrackStatus.AMBIGUOUS.value,
                entry_type="now", planned_entry=100.0, actual_entry=100.0, entry_filled_at_ts=200,
                stop_loss=95.0, tp_levels=[], initial_advice_validity="fresh", advice_reasoning=[],
                realized_r=0.0, conservative_r=None, optimistic_r=None,
            )
            tracker._save_track(t_win)
            tracker._save_track(t_amb_legacy)
            m = tracker.get_performance_summary()
            self.assertEqual(m["closed_count"], 1)
            self.assertEqual(m["ambiguous_count"], 1)
            self.assertEqual(m["ambiguous_missing_bounds_count"], 1)
            self.assertEqual(m["bounds_sample_count"], 1)
            self.assertAlmostEqual(m["conservative_expectancy_r"], 2.0, places=2)
            self.assertAlmostEqual(m["optimistic_expectancy_r"], 2.0, places=2)

    def test_major5_malformed_discord_port_returns_400_and_safe_console_fallback(self):
        """Major 5: Malformed port on Discord host returns False (no ValueError), POST /api/config -> 400, startup safe."""
        from aiohttp.test_utils import TestClient, TestServer
        from engine import DiscordNotifier, _is_valid_discord_webhook_url

        bad_port_url = "https://discord.com:badport/api/webhooks/123456789/ValidToken_AbCdEf123456"
        explicit_port_url = "https://discord.com:443/api/webhooks/123456789/ValidToken_AbCdEf123456"
        self.assertFalse(_is_valid_discord_webhook_url(bad_port_url))
        self.assertFalse(_is_valid_discord_webhook_url(explicit_port_url))

        dn = DiscordNotifier(bad_port_url)
        self.assertFalse(dn.is_enabled)

        orig_tok = os.environ.get("ADMIN_TOKEN")
        os.environ["ADMIN_TOKEN"] = "ValidLongAdminSecretToken_PortTest_12345"
        try:
            orch = IndicatorOrchestrator()
            orch._notifier = dn
            srv = DashboardServer(orch, "127.0.0.1", 0)

            async def _run():
                async with TestClient(TestServer(srv._app)) as client:
                    r = await client.post(
                        "/api/config",
                        json={"discord_webhook_url": bad_port_url},
                        headers={"Authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"},
                    )
                    self.assertEqual(r.status, 400)

            asyncio.run(_run())
        finally:
            if orig_tok is None:
                os.environ.pop("ADMIN_TOKEN", None)
            else:
                os.environ["ADMIN_TOKEN"] = orig_tok

    def test_major6_and_minor1_q1_gap_ambiguous_tz_independence_and_72nd_bar_tp_sl(self):
        """Major 6 & Minor 1: Q1 fixture with gap+ambiguous bounds, UTC parsing under 2 TZ configs, TP & SL on exact 72nd bar."""
        import aiohttp
        import datetime as _dt
        import time as _time
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import compare_tp_sl_geometries

        # 1. Q1 fixture under X5-DCA: compare_tp_sl_geometries runs cleanly with closed_count=2
        candles_q1 = [
            Candle(ts=1700000000, open=100.0, high=101.0, low=99.0, close=100.0),   # idx 0: signal 1
            Candle(ts=1700003600, open=100.0, high=101.0, low=99.5, close=100.5),   # idx 1: fill signal 1
            Candle(ts=1700007200, open=100.5, high=101.2, low=99.0, close=99.5),    # idx 2: hits TP1 (101) & closes BE SL
            Candle(ts=1700010800, open=101.0, high=102.0, low=100.0, close=101.0),  # idx 3: signal 2
            Candle(ts=1700014400, open=101.0, high=102.0, low=100.5, close=101.0),  # idx 4: fill signal 2
            Candle(ts=1700018000, open=101.0, high=104.0, low=100.5, close=103.5),  # idx 5: hits TP1..TP3 -> CLOSED_TP3
        ]
        entries_q1 = [
            {"candle_index": 0, "direction": "BUY", "entry_type": "now", "planned_entry": 100.0, "atr": 2.0},
            {"candle_index": 3, "direction": "BUY", "entry_type": "now", "planned_entry": 101.0, "atr": 2.0},
        ]
        q1_res = compare_tp_sl_geometries(candles_q1, entries_q1)
        self.assertEqual({m["evaluated_sample_count"] for m in q1_res.values()}, {2})
        for name, m in q1_res.items():
            self.assertEqual(m["ambiguous_count"], 0)
            self.assertEqual(m["closed_count"] + m["fixture_expired_count"], 2)

        # 2. UTC parsing independence across two OS TZ settings
        orig_tz = os.environ.get("TZ")
        parsed_by_tz = []

        async def _fetch_under_tz(tz_val: str):
            os.environ["TZ"] = tz_val
            if hasattr(_time, "tzset"):
                _time.tzset()

            async def handle_td(request: web.Request) -> web.Response:
                return web.json_response({
                    "status": "ok",
                    "values": [{"datetime": "2026-11-18 14:00:00", "open": "4100", "high": "4110", "low": "4090", "close": "4105", "volume": "10"}],
                })

            app = web.Application()
            app.router.add_get("/time_series", handle_td)
            srv = TestServer(app)
            await srv.start_server()
            try:
                async with aiohttp.ClientSession() as session:
                    td = TwelveDataFetcher(session, "fake_key_123456", min_gap=0.0)
                    td._BASE = f"http://127.0.0.1:{srv.port}"
                    obs = int(_dt.datetime(2026, 11, 18, 16, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
                    c = await td.fetch_candles("XAU/USD", "1h", limit=5, observed_at_utc=obs)
                    return c[0].open_ts_utc, c[0].close_ts_utc
            finally:
                await srv.close()

        try:
            for tz_name in ("UTC", "Asia/Ho_Chi_Minh"):
                parsed_by_tz.append(asyncio.run(_fetch_under_tz(tz_name)))
            self.assertEqual(parsed_by_tz[0], parsed_by_tz[1])
            expected_open = int(_dt.datetime(2026, 11, 18, 14, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
            self.assertEqual(parsed_by_tz[0], (expected_open, expected_open + 3600))
        finally:
            if orig_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = orig_tz
            if hasattr(_time, "tzset"):
                _time.tzset()

        # 3. X5-DCA: No 72-bar expiry; 72nd-bar TP sweep closes CLOSED_TP3 and 72nd-bar TP1+pullback closes CLOSED_SL
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "bar72.db"))
            adv_tp = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                entry_price=100.0, stop_loss=None, take_profit_1=101.0,
            )
            tracker.maybe_create_track("BTC", "1h", adv_tp, candle_ts=1000)
            tracker.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.0, close=100.0))
            for i in range(1, 72):
                tracker.process_closed_candle("BTC", "1h", Candle(ts=4600 + i * 3600, open=100.0, high=100.5, low=99.0, close=100.0))
            r72_tp = tracker.process_closed_candle("BTC", "1h", Candle(ts=4600 + 72 * 3600, open=100.0, high=102.5, low=100.0, close=102.2))
            self.assertEqual(r72_tp.status, TrackStatus.CLOSED_TP3.value)

            tracker.maybe_create_track("ETH", "1h", adv_tp, candle_ts=1000)
            tracker.process_closed_candle("ETH", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.0, close=100.0))
            for i in range(1, 72):
                tracker.process_closed_candle("ETH", "1h", Candle(ts=4600 + i * 3600, open=100.0, high=100.5, low=99.0, close=100.0))
            r72_sl = tracker.process_closed_candle("ETH", "1h", Candle(ts=4600 + 72 * 3600, open=100.2, high=101.2, low=99.0, close=99.5))
            self.assertEqual(r72_sl.status, TrackStatus.CLOSED_SL.value)


class TestRound4AuditFixes(unittest.TestCase):
    """Targeted verification for every Blocker and Major item in Round 3 AUDIT.md."""

    def test_blocker1_late_arriving_sl_candle_not_skipped_on_live_poll_path(self):
        """Blocker 1: Poll 1 returns T+3h (missing T+2h SL bar) -> deferred; Poll 2 returns [T+2h, T+3h] -> SL caught at T+2h."""
        t0 = 1700000000
        t1 = t0 + 3600
        t2 = t0 + 2 * 3600  # SL bar (arrives late)
        t3 = t0 + 3 * 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "late_bar.db"))
                buf = CircularBuffer(300, "BTC", "1h")
                buf.push(Candle(ts=t0, open=100, high=101, low=99, close=100))
                buf.push(Candle(ts=t1, open=100, high=101, low=99, close=100))
                orch._bufs["BTC"] = {"1h": buf}
                orch._last_processed_close_ts[("BTC", "1h")] = t1

                adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, stop_loss=95.0, take_profit_1=110.0)
                orch.outcome_tracker.maybe_create_track("BTC", "1h", adv, candle_ts=t0)
                orch.outcome_tracker.process_closed_candle("BTC", "1h", Candle(ts=t1, open=100, high=101, low=99, close=100))
                self.assertEqual(orch.outcome_tracker._active_tracks["BTC_1h"].status, TrackStatus.OPEN.value)

                # Poll 1: T+2h missing, only T+3h returned -> MUST NOT advance checkpoint or push T+3h
                async def fetch_poll1(asset, cfg, tf, limit=5, observed_at_utc=None):
                    return [Candle(ts=t3, open=100, high=102, low=99, close=101)]

                orch._fetch = fetch_poll1
                await orch._process_asset_close("BTC", ["1h"], target_close_ts=t3)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t1)
                self.assertEqual(orch.outcome_tracker._active_tracks["BTC_1h"].status, TrackStatus.OPEN.value)

                # Poll 2: T+2h (TP1 + BE SL bar) and T+3h both present -> replayed in order, closed CLOSED_SL at T+2h!
                async def fetch_poll2(asset, cfg, tf, limit=5, observed_at_utc=None):
                    return [
                        Candle(ts=t2, open=100.2, high=101.2, low=99.0, close=99.5),
                        Candle(ts=t3, open=100, high=102, low=99, close=101),
                    ]

                orch._fetch = fetch_poll2
                await orch._process_asset_close("BTC", ["1h"], target_close_ts=t3)
                self.assertNotIn("BTC_1h", orch.outcome_tracker._active_tracks)
                with orch.outcome_tracker._get_connection() as c:
                    row = c.execute("SELECT status, closed_at_ts FROM signal_tracks WHERE asset='BTC'").fetchone()
                self.assertEqual(row["status"], TrackStatus.CLOSED_SL.value)
                self.assertEqual(row["closed_at_ts"], t2)

        asyncio.run(_run())

    def test_blocker2_scheduler_loop_retries_deferred_simultaneous_batch_at_exact_t(self):
        """Blocker 2: _asset_scheduler_loop() picks up _pending_simultaneous_batches and resolves T once 4h arrives."""
        t_base = 1700006400
        c_1h_hist = [Candle(ts=t_base - (59 - i) * 3600, open=100 + i, high=102 + i, low=99 + i, close=101 + i) for i in range(59)]
        c_4h_hist = [Candle(ts=t_base - (59 - i) * 14400, open=200 - i * 0.5, high=202 - i * 0.5, low=198 - i * 0.5, close=199 - i * 0.5) for i in range(59)]
        c_1h_t = Candle(ts=t_base, open=159.0, high=162.0, low=158.0, close=160.0)
        c_4h_t = Candle(ts=t_base, open=170.0, high=260.0, low=169.0, close=255.0)

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "sched_retry.db"))
                orch._pending_batch_retry_seconds = 0.01
                orch._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h"), "4h": CircularBuffer(300, "BTC", "4h")}
                for c in c_1h_hist:
                    orch._bufs["BTC"]["1h"].push(c)
                for c in c_4h_hist:
                    orch._bufs["BTC"]["4h"].push(c)

                state = {"cycle": 0, "resolved_at_t": False}

                def fake_next_schedule(asset, now_ts=None):
                    return 0.01, t_base, ["1h", "4h"]

                orch._next_asset_schedule = fake_next_schedule

                async def fake_fetch(asset, cfg, tf, limit=5, observed_at_utc=None):
                    if tf == "1h":
                        return [c_1h_t]
                    state["cycle"] += 1
                    # First 3 calls (initial + 2 retries) missing 4h at T -> deferred; 4th call (scheduler retry) arrives!
                    if state["cycle"] <= 3:
                        return [c_4h_hist[-1]]
                    return [c_4h_t]

                orch._fetch = fake_fetch
                orig_proc = orch._process_asset_close

                async def spy_proc(asset, due_tfs, target_close_ts=None, retry_delay_seconds=0.0, max_retries=2):
                    res = await orig_proc(asset, due_tfs, target_close_ts=target_close_ts, retry_delay_seconds=0.0, max_retries=max_retries)
                    if res and target_close_ts == t_base:
                        state["resolved_at_t"] = True
                        raise asyncio.CancelledError()
                    if state["cycle"] > 10:
                        raise AssertionError("Scheduler retry loop exceeded safety limit without resolving batch")
                    return res

                orch._process_asset_close = spy_proc
                with self.assertRaises(asyncio.CancelledError):
                    await orch._asset_scheduler_loop("BTC")

                self.assertTrue(state["resolved_at_t"])
                self.assertNotIn("BTC", orch._pending_simultaneous_batches)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t_base)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t_base)

        asyncio.run(_run())

    def test_major1_sqlite_error_isolated_per_stream_and_create_error_retries(self):
        """Major 1: 1h SQLite write error does not block 4h; DB error on maybe_create_track rolls back checkpoint for retry."""
        t0 = 1700006400
        c_1h_hist = [Candle(ts=t0 - (59 - i) * 3600, open=100 + i, high=102 + i, low=99 + i, close=101 + i) for i in range(59)]
        c_4h_hist = [Candle(ts=t0 - (59 - i) * 14400, open=100 + i * 2, high=104 + i * 2, low=98 + i * 2, close=102 + i * 2) for i in range(59)]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "iso.db"))
                orch.outcome_tracker = tracker
                orch._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h"), "4h": CircularBuffer(300, "BTC", "4h")}
                for c in c_1h_hist:
                    orch._bufs["BTC"]["1h"].push(c)
                for c in c_4h_hist:
                    orch._bufs["BTC"]["4h"].push(c)

                # Active track on BTC 1h ONLY (4h has no track yet)
                adv_1h = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=150.0, stop_loss=140.0, take_profit_1=170.0)
                tracker.maybe_create_track("BTC", "1h", adv_1h, candle_ts=t0 - 3600)

                # Fail SQLite write ONLY for 1h -> 4h must still succeed and advance its checkpoint!
                orig_status = tracker._save_track_status

                def fail_1h_only(tr, insert_or_ignore=False):
                    if tr.timeframe == "1h":
                        return "error"
                    return orig_status(tr, insert_or_ignore=insert_or_ignore)

                tracker._save_track_status = fail_1h_only

                async def fetch_both(asset, cfg, tf, limit=5, observed_at_utc=None):
                    if tf == "1h":
                        return [Candle(ts=t0, open=160, high=162, low=158, close=161)]
                    return [Candle(ts=t0, open=220, high=225, low=218, close=223)]

                orch._fetch = fetch_both
                await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t0)
                self.assertNotEqual(orch._last_processed_close_ts.get(("BTC", "1h")), t0)

                # Test maybe_create_track DB error vs duplicate distinction
                tracker._save_track_status = lambda *a, **kw: "error"
                adv_new = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, stop_loss=95.0, take_profit_1=110.0)
                res_err = tracker.maybe_create_track("ETH", "1h", adv_new, candle_ts=t0)
                self.assertIsNone(res_err)
                self.assertEqual(tracker._stream_create_status[("ETH", "1h")], "error")

                # Restore DB -> same candle now inserts cleanly
                tracker._save_track_status = orig_status
                res_ok = tracker.maybe_create_track("ETH", "1h", adv_new, candle_ts=t0)
                self.assertIsNotNone(res_ok)
                self.assertEqual(tracker._stream_create_status[("ETH", "1h")], "ok")

        asyncio.run(_run())

    def test_major2_and_3_open_first_intrabar_ordering_and_final_tp_full_weight(self):
        """Major 2 & 3 (X5-DCA): Entry-bar suppression holds on fill bar; open-gap past BE SL precedes TP; TP3 closes 100%."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "m23.db"))

            # 1. Entry-bar suppression: Market BUY fills at open=100, low=70 on fill bar -> stays OPEN!
            adv_m = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("MKT", "1h", adv_m, candle_ts=1000)
            r_m = tracker.process_closed_candle("MKT", "1h", Candle(ts=4600, open=100.0, high=102.0, low=70.0, close=96.0))
            self.assertEqual(r_m.status, TrackStatus.OPEN.value)

            # 2. BUY after TP1 (sl_active=True @ 100.0): next bar opens at 95 (gap below BE SL) then rallies to 105 -> deterministic CLOSED_SL!
            adv_gap_b = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("GAPB", "1h", adv_gap_b, candle_ts=1000)
            tracker.process_closed_candle("GAPB", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            tracker.process_closed_candle("GAPB", "1h", Candle(ts=8200, open=100.2, high=101.2, low=100.1, close=101.1))
            r_gb = tracker.process_closed_candle("GAPB", "1h", Candle(ts=11800, open=95.0, high=106.0, low=94.0, close=105.0))
            self.assertEqual(r_gb.status, TrackStatus.CLOSED_SL.value)

            # Symmetric SELL after TP1 (sl_active=True @ 100.0): next bar opens at 105 (gap above BE SL) then drops -> CLOSED_SL!
            adv_gap_s = TradeAdvice(action="SELL", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=99.0)
            tracker.maybe_create_track("GAPS", "1h", adv_gap_s, candle_ts=1000)
            tracker.process_closed_candle("GAPS", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            tracker.process_closed_candle("GAPS", "1h", Candle(ts=8200, open=99.8, high=99.9, low=98.8, close=98.9))
            r_gs = tracker.process_closed_candle("GAPS", "1h", Candle(ts=11800, open=105.0, high=106.0, low=94.0, close=95.0))
            self.assertEqual(r_gs.status, TrackStatus.CLOSED_SL.value)

            # 3. 3-tier TP sweep (101, 101.5, 102) -> CLOSED_TP3 at 100%
            adv_3tp = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("TP3ALL", "1h", adv_3tp, candle_ts=1000)
            tracker.process_closed_candle("TP3ALL", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            r_3tp = tracker.process_closed_candle("TP3ALL", "1h", Candle(ts=8200, open=100.2, high=102.5, low=100.0, close=102.2))
            self.assertEqual(r_3tp.status, TrackStatus.CLOSED_TP3.value)
            self.assertGreater(r_3tp.net_pnl_usdt, 0.0)

    def test_major4_discord_http_400_plain_token_never_leaks_in_logs(self):
        """Major 4: Even if HTTP 400 echoes bare Discord webhook token in plain text, it NEVER appears in logs."""
        import io
        import logging
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, logger, RedactingLogFilter

        BARE_TOKEN = "BareDiscordSecretToken_XYZ987654321"
        log_buf = io.StringIO()
        h = logging.StreamHandler(log_buf)
        h.addFilter(RedactingLogFilter())
        logger.addHandler(h)

        async def _run():
            async def h_400(request: web.Request) -> web.Response:
                return web.Response(status=400, text=f"Invalid webhook token {BARE_TOKEN}")

            app = web.Application()
            app.router.add_post(f"/api/webhooks/123456/{BARE_TOKEN}", h_400)
            srv = TestServer(app)
            await srv.start_server()
            try:
                dn = DiscordNotifier(
                    f"http://127.0.0.1:{srv.port}/api/webhooks/123456/{BARE_TOKEN}",
                    allow_loopback_for_test=True,
                )
                ok = await dn.send("hello", retries=1)
                self.assertFalse(ok)
                await dn.close()
                # Also verify rejected invalid URL does not log bare token
                dn_bad = DiscordNotifier(f"https://evil.example.com/api/webhooks/123/{BARE_TOKEN}")
                self.assertFalse(dn_bad.is_enabled)
            finally:
                await srv.close()

        try:
            asyncio.run(_run())
            logged = log_buf.getvalue()
            self.assertNotIn(BARE_TOKEN, logged)
            self.assertIn("HTTP 400", logged)
        finally:
            logger.removeHandler(h)


class TestRound5AuditFixes(unittest.TestCase):
    """Targeted verification for every Blocker and Major item in Round 4 AUDIT.md."""

    def test_blocker1_xau_skips_weekend_and_evicts_stale_pending_batch(self):
        """Blocker 1: XAU scheduler skips Saturday 12:00 UTC and evicts stale pending batches so Monday session runs."""
        import datetime as _dt
        from engine import _is_xau_weekend_closed_close_ts

        sat_1200 = int(_dt.datetime(2026, 11, 14, 12, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        sun_2300 = int(_dt.datetime(2026, 11, 15, 23, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        mon_0400 = int(_dt.datetime(2026, 11, 16, 4, 0, 0, tzinfo=_dt.timezone.utc).timestamp())

        self.assertTrue(_is_xau_weekend_closed_close_ts(sat_1200))
        self.assertFalse(_is_xau_weekend_closed_close_ts(sun_2300))

        orch = IndicatorOrchestrator()
        # At Saturday 11:50 UTC, next XAU close must skip Saturday completely -> Sunday 23:00 UTC
        wait, next_close, due = orch._next_asset_schedule("XAU", now_ts=sat_1200 - 600)
        self.assertEqual(next_close, sun_2300)
        self.assertEqual(due, ["1h"])

        # Even if a weekend batch was somehow placed in _pending_simultaneous_batches, scheduler evicts it and runs Monday!
        async def _run():
            orch._pending_simultaneous_batches["XAU"] = (sat_1200, ["1h", "4h"], 1, 0.0)
            orch._pending_batch_retry_seconds = 0.005
            seen_targets = []

            def fake_sched(asset, now_ts=None):
                return 0.005, mon_0400, ["1h", "4h"]

            async def fake_proc(asset, due_tfs, target_close_ts=None, retry_delay_seconds=0.0, max_retries=2):
                seen_targets.append(target_close_ts)
                raise asyncio.CancelledError()

            orch._next_asset_schedule = fake_sched
            orch._process_asset_close = fake_proc
            with self.assertRaises(asyncio.CancelledError):
                await orch._asset_scheduler_loop("XAU")

            self.assertNotIn("XAU", orch._pending_simultaneous_batches)
            self.assertEqual(seen_targets, [mon_0400])

        asyncio.run(_run())

    def test_blocker2_startup_and_reload_enforce_contiguous_grid_and_db_checkpoint(self):
        """Blocker 2: _init_buffers() with [T+1h, T+3h] does not skip missing T+2h SL bar; reload DB error preserves checkpoint."""
        t0 = 1700000000
        t1 = t0 + 3600
        t2 = t0 + 2 * 3600
        t3 = t0 + 3 * 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "startup_gap.db")
                # Pre-create open BTC 1h track at checkpoint t1
                tr0 = SignalOutcomeTracker(db_path=db_path)
                adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, stop_loss=95.0, take_profit_1=110.0)
                tr0.maybe_create_track("BTC", "1h", adv, candle_ts=t0)
                tr0.process_closed_candle("BTC", "1h", Candle(ts=t1, open=100, high=101, low=99, close=100))

                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)

                async def fetch_startup_gap(asset, cfg, tf, limit=300, observed_at_utc=None):
                    if asset == "BTC" and tf == "1h":
                        # Missing t2 (SL bar), returns t1 and t3
                        return [
                            Candle(ts=t1, open=100, high=101, low=99, close=100),
                            Candle(ts=t3, open=100, high=102, low=99, close=101),
                        ]
                    return []

                orch._fetch = fetch_startup_gap
                await orch._init_buffers()
                # Must stop at t1 (not advance to t3!)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t1)
                self.assertEqual(orch.outcome_tracker._active_tracks["BTC_1h"].last_evaluated_candle_ts, t1)

                # Subsequent poll returns [t2 (TP1+BE SL), t3] -> SL caught at t2!
                async def fetch_recovered(asset, cfg, tf, limit=5, observed_at_utc=None):
                    return [
                        Candle(ts=t2, open=100.2, high=101.2, low=99.0, close=99.5),
                        Candle(ts=t3, open=100, high=102, low=99, close=101),
                    ]

                orch._fetch = fetch_recovered
                await orch._process_asset_close("BTC", ["1h"], target_close_ts=t3)
                self.assertNotIn("BTC_1h", orch.outcome_tracker._active_tracks)
                with orch.outcome_tracker._get_connection() as c:
                    row = c.execute("SELECT status, closed_at_ts FROM signal_tracks WHERE asset='BTC'").fetchone()
                self.assertEqual(row["status"], TrackStatus.CLOSED_SL.value)
                self.assertEqual(row["closed_at_ts"], t2)

                # Hot-reload SQLite write failure must NOT advance _last_processed_close_ts
                orch.outcome_tracker.maybe_create_track("XAU", "1h", adv, candle_ts=t0)
                orch.outcome_tracker._save_track_status = lambda *a, **kw: "error"

                async def fetch_xau(asset, cfg, tf, limit=300, observed_at_utc=None):
                    if asset == "XAU" and tf == "1h":
                        return [Candle(ts=t0, open=100, high=101, low=99, close=100), Candle(ts=t1, open=100, high=101, low=99, close=100)]
                    return []

                orch._fetch = fetch_xau
                await orch.reload_asset_buffers(["XAU"])
                self.assertNotEqual(orch._last_processed_close_ts.get(("XAU", "1h")), t1)

        asyncio.run(_run())

    def test_major1_simul_batch_holds_when_1h_has_t_but_misses_t_minus_1h(self):
        """Major 1: Even when both 1h and 4h responses include T, missing T-1h in 1h keeps batch deferred (no stale 4h decide)."""
        t_base = 1700006400
        c_1h_hist = [Candle(ts=t_base - (60 - i) * 3600, open=100 + i, high=102 + i, low=99 + i, close=101 + i) for i in range(59)]  # ends at T-2h!
        c_4h_hist = [Candle(ts=t_base - (59 - i) * 14400, open=100 + i, high=102 + i, low=99 + i, close=101 + i) for i in range(59)]  # ends at T-4h

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "simul_gap.db"))
                orch._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h"), "4h": CircularBuffer(300, "BTC", "4h")}
                for c in c_1h_hist:
                    orch._bufs["BTC"]["1h"].push(c)
                for c in c_4h_hist:
                    orch._bufs["BTC"]["4h"].push(c)

                async def fetch_with_1h_gap(asset, cfg, tf, limit=5, observed_at_utc=None):
                    if tf == "1h":
                        # Returns T, missing T-1h!
                        return [Candle(ts=t_base, open=160, high=162, low=158, close=161)]
                    return [Candle(ts=t_base, open=160, high=162, low=158, close=161)]

                orch._fetch = fetch_with_1h_gap
                res = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t_base, max_retries=0)
                self.assertEqual(res, {})
                self.assertIn("BTC", orch._pending_simultaneous_batches)
                self.assertNotIn("4h", orch._latest_advice.get("BTC", {}))

        asyncio.run(_run())

    def test_major2_failed_buy_insert_recovered_when_next_poll_has_newer_bar(self):
        """Major 2: Failed BUY insert at T+1h is retried & persisted when poll #2 brings [T+1h, T+2h] even if T+2h is WAIT."""
        t0 = 1700000000
        t1 = t0 + 3600
        t2 = t0 + 2 * 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "retry_adv.db"))
                orch.outcome_tracker = tracker
                buf = CircularBuffer(300, "BTC", "1h")
                buf.push(Candle(ts=t0, open=100, high=101, low=99, close=100))
                orch._bufs["BTC"] = {"1h": buf}
                orch._last_processed_close_ts[("BTC", "1h")] = t0

                buy_adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, stop_loss=95.0, take_profit_1=110.0)
                wait_adv = TradeAdvice(action="WAIT", confidence="Thấp", confidence_score=0)

                orig_status = tracker._save_track_status
                tracker._save_track_status = lambda *a, **kw: "error"
                orch._compute_advice_for_asset = lambda a, tf, ind, decision_ts_utc=None: buy_adv

                async def fetch_t1(asset, cfg, tf, limit=5, observed_at_utc=None):
                    return [Candle(ts=t1, open=100, high=101, low=99, close=100)]

                orch._fetch = fetch_t1
                await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                self.assertIn(("BTC", "1h"), orch._pending_advice_inserts)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0)

                # DB recovers; poll #2 returns [t1, t2] and new advice at t2 is WAIT -> pending BUY at t1 MUST be inserted & filled on t2!
                tracker._save_track_status = orig_status
                orch._compute_advice_for_asset = lambda a, tf, ind, decision_ts_utc=None: wait_adv

                async def fetch_t1_t2(asset, cfg, tf, limit=5, observed_at_utc=None):
                    return [
                        Candle(ts=t1, open=100, high=101, low=99, close=100),
                        Candle(ts=t2, open=100, high=102, low=99, close=101),
                    ]

                orch._fetch = fetch_t1_t2
                await orch._process_asset_close("BTC", ["1h"], target_close_ts=t2)
                self.assertNotIn(("BTC", "1h"), orch._pending_advice_inserts)
                self.assertIn("BTC_1h", tracker._active_tracks)
                self.assertEqual(tracker._active_tracks["BTC_1h"].signal_candle_ts, t1)
                self.assertEqual(tracker._active_tracks["BTC_1h"].status, TrackStatus.OPEN.value)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t2)

        asyncio.run(_run())

    def test_major3_intrabar_limit_same_side_sl_and_open_tp_before_high_low(self):
        """Major 3 (X5-DCA): Limit fill respects entry-bar suppression; open-at-TP closes CLOSED_TP3 deterministically before low pullback."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "m3_r5.db"))

            # 1. BUY/SELL limit fills intrabar -> entry-bar suppression keeps OPEN on fill bar
            adv_lb = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("LB", "1h", adv_lb, candle_ts=1000)
            r_lb = tracker.process_closed_candle("LB", "1h", Candle(ts=4600, open=102.0, high=104.0, low=94.0, close=96.0))
            self.assertEqual(r_lb.status, TrackStatus.OPEN.value)

            adv_ls = TradeAdvice(action="SELL", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=100.0, take_profit_1=99.0)
            tracker.maybe_create_track("LS", "1h", adv_ls, candle_ts=1000)
            r_ls = tracker.process_closed_candle("LS", "1h", Candle(ts=4600, open=98.0, high=106.0, low=96.0, close=104.0))
            self.assertEqual(r_ls.status, TrackStatus.OPEN.value)

            # 2. Already-open BUY (entry=100): next bar opens at 103 (gap past TP1/TP2/TP3=102), low=94 -> CLOSED_TP3 at Open before low!
            adv_ob = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("OB", "1h", adv_ob, candle_ts=1000)
            tracker.process_closed_candle("OB", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.0, close=100.0))
            r_ob = tracker.process_closed_candle("OB", "1h", Candle(ts=8200, open=103.0, high=104.0, low=94.0, close=96.0))
            self.assertEqual(r_ob.status, TrackStatus.CLOSED_TP3.value)

            # Symmetric SELL (entry=100): next bar opens at 97 (gap past TP1/TP2/TP3=98), high=106 -> CLOSED_TP3 at Open before high!
            adv_os = TradeAdvice(action="SELL", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=99.0)
            tracker.maybe_create_track("OS", "1h", adv_os, candle_ts=1000)
            tracker.process_closed_candle("OS", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.0, close=100.0))
            r_os = tracker.process_closed_candle("OS", "1h", Candle(ts=8200, open=97.0, high=106.0, low=96.0, close=104.0))
            self.assertEqual(r_os.status, TrackStatus.CLOSED_TP3.value)


class TestRound6AuditFixes(unittest.TestCase):
    """Targeted verification for every Blocker and Major item in Round 5 AUDIT.md."""

    def test_blocker1_binance_recovers_after_6_bars_and_over_300_bars_with_no_active_track(self):
        """Blocker 1: BTC 1h without active track recovers after missing 6 bars and after missing 350 bars via pagination."""
        t0 = 1700000000

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                # Case A: 6 missed bars with NO active track
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "gap6.db"))
                buf = CircularBuffer(300, "BTC", "1h")
                buf.push(Candle(ts=t0, open=100, high=101, low=99, close=100))
                orch._bufs["BTC"] = {"1h": buf}
                orch._last_processed_close_ts[("BTC", "1h")] = t0

                all_6 = [Candle(ts=t0 + i * 3600, open=100 + i, high=101 + i, low=99 + i, close=100 + i) for i in range(1, 7)]

                async def fetch_6(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    return all_6[-limit:]

                orch._fetch = fetch_6
                await orch._process_asset_close("BTC", ["1h"], target_close_ts=t0 + 6 * 3600)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0 + 6 * 3600)

                # Case B: 350 missed bars -> paginated forward from start_ts_utc
                orch2 = IndicatorOrchestrator()
                orch2.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "gap350.db"))
                buf2 = CircularBuffer(300, "BTC", "1h")
                buf2.push(Candle(ts=t0, open=100, high=101, low=99, close=100))
                orch2._bufs["BTC"] = {"1h": buf2}
                orch2._last_processed_close_ts[("BTC", "1h")] = t0

                all_350 = [Candle(ts=t0 + i * 3600, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(1, 351)]

                async def fetch_350(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if start_ts_utc is not None:
                        eligible = [c for c in all_350 if c.ts > start_ts_utc]
                        return eligible[:limit]
                    return all_350[-limit:]

                orch2._fetch = fetch_350
                await orch2._process_asset_close("BTC", ["1h"], target_close_ts=t0 + 350 * 3600)
                self.assertEqual(orch2._last_processed_close_ts[("BTC", "1h")], t0 + 350 * 3600)

        asyncio.run(_run())

    def test_major1_xau_midweek_late_sl_candle_not_skipped_on_consecutive_polls(self):
        """Major 1: Midweek XAU 1h open track does not skip missing T+1h SL bar when T+2h arrives first across consecutive polls."""
        import datetime as _dt

        # Wednesday 2026-11-18 10:00 UTC (midweek active metals session)
        t0 = int(_dt.datetime(2026, 11, 18, 10, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        t1 = t0 + 3600
        t2 = t0 + 2 * 3600  # SL bar arrives late
        t3 = t0 + 3 * 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "xau_gap.db")
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
                buf = CircularBuffer(300, "XAU", "1h")
                buf.push(Candle(ts=t0, open=2000, high=2005, low=1995, close=2000))
                buf.push(Candle(ts=t1, open=2000, high=2005, low=1995, close=2000))
                orch._bufs["XAU"] = {"1h": buf}
                orch._last_processed_close_ts[("XAU", "1h")] = t1

                adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=2000.0, stop_loss=1990.0, take_profit_1=2020.0)
                orch.outcome_tracker.maybe_create_track("XAU", "1h", adv, candle_ts=t0)
                orch.outcome_tracker.process_closed_candle("XAU", "1h", Candle(ts=t1, open=2000, high=2005, low=1995, close=2000))

                # Poll 1: returns T+3h (missing T+2h SL bar) -> checkpoint stays at T+1h
                async def fetch_missing(asset, cfg, tf, limit=5, observed_at_utc=None):
                    return [Candle(ts=t3, open=2001, high=2008, low=1998, close=2005)]

                orch._fetch = fetch_missing
                await orch._process_asset_close("XAU", ["1h"], target_close_ts=t3)
                self.assertEqual(orch._last_processed_close_ts[("XAU", "1h")], t1)
                self.assertEqual(orch.outcome_tracker._active_tracks["XAU_1h"].status, TrackStatus.OPEN.value)

                # Poll 2: T+2h TP1+BE SL bar arrives -> replayed in order, closed CLOSED_SL at T+2h!
                async def fetch_full(asset, cfg, tf, limit=5, observed_at_utc=None):
                    return [
                        Candle(ts=t2, open=2002, high=2022, low=1998, close=1999),
                        Candle(ts=t3, open=2001, high=2008, low=1998, close=2005),
                    ]

                orch._fetch = fetch_full
                await orch._process_asset_close("XAU", ["1h"], target_close_ts=t3)
                self.assertNotIn("XAU_1h", orch.outcome_tracker._active_tracks)
                with orch.outcome_tracker._get_connection() as c:
                    row = c.execute("SELECT status, closed_at_ts FROM signal_tracks WHERE asset='XAU'").fetchone()
                self.assertEqual(row["status"], TrackStatus.CLOSED_SL.value)
                self.assertEqual(row["closed_at_ts"], t2)

        asyncio.run(_run())

    def test_major2_simul_batch_with_t_and_t_plus_1h_never_creates_overlapping_track_at_t(self):
        """Major 2: Delayed simultaneous batch returning [T, T+1h] evaluates T before T+1h so no overlapping track is created at T."""
        t_base = 1700006400
        t_plus_1h = t_base + 3600
        c_1h_hist = [Candle(ts=t_base - (59 - i) * 3600, open=100 + i, high=102 + i, low=99 + i, close=101 + i) for i in range(59)]
        c_4h_hist = [Candle(ts=t_base - (59 - i) * 14400, open=100 + i, high=102 + i, low=99 + i, close=101 + i) for i in range(59)]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "no_overlap.db"))
                orch.outcome_tracker = tracker
                orch._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h"), "4h": CircularBuffer(300, "BTC", "4h")}
                for c in c_1h_hist:
                    orch._bufs["BTC"]["1h"].push(c)
                for c in c_4h_hist:
                    orch._bufs["BTC"]["4h"].push(c)

                # Existing BUY track still OPEN at t_base (155.0), will hit TP1 (156.55) + BE SL at t_plus_1h!
                old_adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=155.0, take_profit_1=156.55)
                tracker.maybe_create_track("BTC", "1h", old_adv, candle_ts=t_base - 2 * 3600)
                tracker.process_closed_candle("BTC", "1h", Candle(ts=t_base - 3600, open=155.0, high=156.0, low=154.0, close=155.0))

                async def fetch_t_and_t1(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if tf == "1h":
                        return [
                            Candle(ts=t_base, open=155.0, high=156.0, low=154.0, close=155.5),        # old track still OPEN at T!
                            Candle(ts=t_plus_1h, open=155.5, high=157.0, low=153.0, close=154.0),     # old track hits TP1 & BE SL at T+1h!
                        ]
                    return [Candle(ts=t_base, open=155.0, high=156.0, low=154.0, close=155.5)]

                orch._fetch = fetch_t_and_t1
                await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t_base)

                with tracker._get_connection() as c:
                    rows = c.execute("SELECT signal_candle_ts, status, closed_at_ts FROM signal_tracks WHERE asset='BTC' AND timeframe='1h' ORDER BY signal_candle_ts").fetchall()
                # Must NOT have any track with signal_candle_ts == t_base (old track was still open at t_base!)
                self.assertFalse(any(r["signal_candle_ts"] == t_base for r in rows))
                self.assertEqual(rows[0]["status"], TrackStatus.CLOSED_SL.value)
                self.assertEqual(rows[0]["closed_at_ts"], t_plus_1h)

        asyncio.run(_run())

    def test_major3_intrabar_limit_fill_with_open_past_tp_never_credits_open_tp(self):
        """Major 3 (X5-DCA): BUY/SELL limit filled when open was already past TP triggers entry-bar suppression (stays OPEN on fill bar)."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "lim_open_tp.db"))

            # BUY limit 100, open=112 (>100): limit fills at min(100, 112)=100; entry-bar suppression holds OPEN (no TP/DCA/Liq on fill bar)
            adv_b = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("LIMB", "1h", adv_b, candle_ts=1000)
            rb = tracker.process_closed_candle("LIMB", "1h", Candle(ts=4600, open=112.0, high=112.0, low=94.0, close=96.0))
            self.assertEqual(rb.status, TrackStatus.OPEN.value)
            self.assertEqual(rb.actual_entry, 100.0)

            # Symmetric SELL limit 100, open=88 (<100): limit fills at max(100, 88)=100; entry-bar suppression holds OPEN
            adv_s = TradeAdvice(action="SELL", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=100.0, take_profit_1=99.0)
            tracker.maybe_create_track("LIMS", "1h", adv_s, candle_ts=1000)
            rs = tracker.process_closed_candle("LIMS", "1h", Candle(ts=4600, open=88.0, high=106.0, low=88.0, close=104.0))
            self.assertEqual(rs.status, TrackStatus.OPEN.value)
            self.assertEqual(rs.actual_entry, 100.0)


class TestRound7AuditFixes(unittest.TestCase):
    """Regression suite for Round 6 Audit findings (2 Blockers, 3 Majors, 1 Minor)."""

    def test_blocker1_binance_fetcher_pagination_preserves_first_bar_across_pages(self):
        """Blocker 1: BinanceFetcher with start_ts_utc keeps leading page bars ([:limit]) so 350-bar pagination never drops T+1h."""
        from engine import BinanceFetcher, IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700000400  # close_ts of last processed bar (= open_ts of T+1h)
        # 350 closed 1h klines: open_ts = t0 + (i-1)*3600, close_ts = t0 + i*3600 for i=1..350
        all_rows = [
            [(t0 + (i - 1) * 3600) * 1000, "100.0", "101.0", "99.0", "100.5", "10.0"]
            for i in range(1, 351)
        ]
        obs_ts = t0 + 350 * 3600

        class _FakeResp:
            status = 200
            def __init__(self, payload):
                self._payload = payload
            async def json(self, content_type=None):
                return self._payload
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False

        class _FakeSession:
            def __init__(self):
                self.calls = []
            def get(self, url, params=None, timeout=None):
                self.calls.append(dict(params or {}))
                lim = int(params.get("limit", 300))
                st = params.get("startTime")
                if st is not None:
                    eligible = [r for r in all_rows if r[0] >= int(st)]
                    return _FakeResp(eligible[:lim])
                return _FakeResp(all_rows[-lim:])

        async def _run():
            session = _FakeSession()
            fetcher = BinanceFetcher(session)
            # Direct fetcher check: page 1 with limit=300 and start_ts_utc=t0 returns 301 rows from mock -> MUST keep T+1h..T+300h!
            page1 = await fetcher.fetch_candles("BTCUSDT", "1h", limit=300, observed_at_utc=obs_ts, start_ts_utc=t0)
            self.assertEqual(len(page1), 300)
            self.assertEqual(page1[0].ts, t0 + 3600)
            self.assertEqual(page1[-1].ts, t0 + 300 * 3600)

            # Full orchestrator pagination via real BinanceFetcher across 2 pages -> all 350 bars contiguous!
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                orch._binance = fetcher
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "b1.db"))
                buf = CircularBuffer(300, "BTC", "1h")
                buf.push(Candle(ts=t0, open=100, high=101, low=99, close=100))
                orch._bufs["BTC"] = {"1h": buf}
                orch._last_processed_close_ts[("BTC", "1h")] = t0

                cfg = CONFIG["assets"]["BTC"]
                fetched = await orch._fetch_from_checkpoint("BTC", cfg, "1h", obs_ts=obs_ts)
                self.assertEqual(len(fetched), 350)
                self.assertEqual(fetched[0].ts, t0 + 3600)
                self.assertEqual(fetched[-1].ts, obs_ts)

        asyncio.run(_run())

    def test_blocker2_long_350_bar_replay_never_drops_first_sl_and_mtf_never_looks_ahead(self):
        """Blocker 2: 350-bar batch replays T+1h SL before buffer eviction, and simultaneous batch at T never uses future T+350h snapshot."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice

        t_base = 1700006400  # 4h & 1h simultaneous close boundary T

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                # Case A: 350 contiguous bars where bar 1 (T+1h) breaches SL -> MUST record CLOSED_SL at T+1h, NOT expired!
                orch = IndicatorOrchestrator()
                tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "b2a.db"))
                orch.outcome_tracker = tracker
                buf = CircularBuffer(300, "BTC", "1h")
                buf.push(Candle(ts=t_base - 3600, open=100, high=101, low=99, close=100))
                buf.push(Candle(ts=t_base, open=100, high=101, low=99, close=100))
                orch._bufs["BTC"] = {"1h": buf}
                orch._last_processed_close_ts[("BTC", "1h")] = t_base

                adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
                tracker.maybe_create_track("BTC", "1h", adv, candle_ts=t_base - 3600)
                tracker.process_closed_candle("BTC", "1h", Candle(ts=t_base, open=100, high=100.5, low=99, close=100))

                bars_350 = []
                for i in range(1, 351):
                    ts_i = t_base + i * 3600
                    if i == 1:
                        bars_350.append(Candle(ts=ts_i, open=100.2, high=101.2, low=99.0, close=99.5))  # TP1+BE SL hit on bar 1!
                    else:
                        bars_350.append(Candle(ts=ts_i, open=100.0, high=100.5, low=99.0, close=100.0))

                async def fetch_350(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if start_ts_utc is not None:
                        elig = [c for c in bars_350 if c.ts > start_ts_utc]
                        return elig[:limit]
                    return bars_350[-limit:]

                orch._fetch = fetch_350
                await orch._process_asset_close("BTC", ["1h"], target_close_ts=t_base + 350 * 3600)

                with tracker._get_connection() as conn:
                    row = conn.execute("SELECT status, closed_at_ts FROM signal_tracks WHERE asset='BTC' ORDER BY created_at_ts ASC LIMIT 1").fetchone()
                self.assertEqual(row["status"], TrackStatus.CLOSED_SL.value)
                self.assertEqual(row["closed_at_ts"], t_base + 3600)

                # Case B: Simultaneous 1h/4h batch at target_close_ts=T with 350 extra 1h bars after T ->
                # 1h snapshot passed to decide() at T MUST have candle close/ts from T, NOT T+350h!
                orch2 = IndicatorOrchestrator()
                orch2.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "b2b.db"))
                buf_1h = CircularBuffer(300, "BTC", "1h")
                buf_4h = CircularBuffer(300, "BTC", "4h")
                for i in range(59):
                    buf_1h.push(Candle(ts=t_base - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0))
                    buf_4h.push(Candle(ts=t_base - (59 - i) * 14400, open=100.0, high=101.0, low=99.0, close=100.0))
                orch2._bufs["BTC"] = {"1h": buf_1h, "4h": buf_4h}
                orch2._last_processed_close_ts[("BTC", "1h")] = t_base - 3600
                orch2._last_processed_close_ts[("BTC", "4h")] = t_base - 14400

                # Bar at T has close=200.0; bars T+1h..T+350h have close=999.0
                bars_1h_long = [Candle(ts=t_base, open=199.0, high=201.0, low=198.0, close=200.0)] + [
                    Candle(ts=t_base + i * 3600, open=999.0, high=1000.0, low=998.0, close=999.0)
                    for i in range(1, 351)
                ]
                bars_4h = [Candle(ts=t_base, open=199.0, high=201.0, low=198.0, close=200.0)]

                async def fetch_simul(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    src = bars_1h_long if tf == "1h" else bars_4h
                    if start_ts_utc is not None:
                        elig = [c for c in src if c.ts > start_ts_utc]
                        return elig[:limit]
                    return src[-limit:]

                orch2._fetch = fetch_simul

                seen_at_t = {}
                orig_compute = orch2._compute_advice_for_asset
                def spy_compute(asset, tf, ind, decision_ts_utc=None):
                    if decision_ts_utc == t_base and tf == "1h":
                        seen_at_t["ind_close"] = ind.get("close")
                        seen_at_t["ind_ts"] = ind.get("ts")
                        seen_at_t["buf_latest_ts"] = orch2._bufs[asset][tf].latest.ts
                    return orig_compute(asset, tf, ind, decision_ts_utc=decision_ts_utc)

                orch2._compute_advice_for_asset = spy_compute
                await orch2._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t_base)

                self.assertEqual(seen_at_t.get("buf_latest_ts"), t_base)
                self.assertEqual(seen_at_t.get("ind_ts"), t_base)
                self.assertAlmostEqual(seen_at_t.get("ind_close"), 200.0, places=2)

        asyncio.run(_run())

    def test_major1_restart_350_bar_backfill_and_twelvedata_utc_start_date(self):
        """Major 1: True restart with new tracker reloads DB and backfills 350 bars via _init_buffers; TwelveData sends UTC start_date/end_date."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TwelveDataFetcher, TrackStatus, TradeAdvice, CONFIG

        t0 = 1700000400
        obs_ts = t0 + 350 * 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "restart_350.db")
                # Instance 1 opens a BUY track at t0 and then shuts down
                tr1 = SignalOutcomeTracker(db_path=db_path)
                adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
                tr1.maybe_create_track("BTC", "1h", adv, candle_ts=t0 - 3600)
                tr1.process_closed_candle("BTC", "1h", Candle(ts=t0, open=100, high=100.5, low=99, close=100))
                del tr1

                # Instance 2 restarts with fresh tracker reloading the same DB & empty buffers
                orch2 = IndicatorOrchestrator()
                orch2.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
                self.assertIn("BTC_1h", orch2.outcome_tracker._active_tracks)

                bars_350 = [
                    Candle(ts=t0 + 3600, open=100.2, high=101.2, low=99.0, close=99.5)
                ] + [
                    Candle(ts=t0 + i * 3600, open=100.0, high=100.5, low=99.0, close=100.0)
                    for i in range(2, 351)
                ]

                async def mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                    if asset == "BTC" and tf == "1h":
                        if start_ts_utc is not None:
                            elig = [c for c in bars_350 if c.ts > start_ts_utc]
                            return elig[:limit]
                        return bars_350[-limit:]
                    return []

                orch2._fetch = mock_fetch
                orch2._effective_observed_ts = lambda cfg, now_ts=None: obs_ts

                # Temporarily limit CONFIG assets to BTC 1h and patch asyncio.sleep to 0 for fast test
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}
                    async def _no_sleep(_):
                        return None
                    asyncio.sleep = _no_sleep
                    await orch2._init_buffers()
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

                # Buffer MUST be populated (300 bars), NOT empty, and track MUST be CLOSED_SL at t0+3600!
                self.assertEqual(len(orch2._bufs["BTC"]["1h"]), 300)
                self.assertNotIn("BTC_1h", orch2.outcome_tracker._active_tracks)
                with orch2.outcome_tracker._get_connection() as conn:
                    row = conn.execute("SELECT status, closed_at_ts FROM signal_tracks WHERE asset='BTC' ORDER BY created_at_ts ASC LIMIT 1").fetchone()
                self.assertEqual(row["status"], TrackStatus.CLOSED_SL.value)
                self.assertEqual(row["closed_at_ts"], t0 + 3600)

            # Part B: TwelveDataFetcher transmits UTC start_date & end_date when start_ts_utc is given
            captured_params = {}
            class _FakeTDResp:
                status = 200
                async def json(self, content_type=None):
                    return {
                        "status": "ok",
                        "values": [
                            {"datetime": "2026-11-18 10:00:00", "open": "2000", "high": "2010", "low": "1995", "close": "2005", "volume": "10"},
                            {"datetime": "2026-11-18 11:00:00", "open": "2005", "high": "2015", "low": "2000", "close": "2010", "volume": "10"},
                        ],
                    }
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *args):
                    return False

            class _FakeTDSession:
                def get(self, url, params=None, timeout=None):
                    captured_params.update(params or {})
                    return _FakeTDResp()

            import datetime as _dt
            start_utc = int(_dt.datetime(2026, 11, 18, 10, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
            end_obs = int(_dt.datetime(2026, 11, 18, 15, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
            td = TwelveDataFetcher(_FakeTDSession(), api_key="test_td_key", min_gap=0.0)
            res = await td.fetch_candles("XAU/USD", "1h", limit=1, observed_at_utc=end_obs, start_ts_utc=start_utc)
            self.assertEqual(captured_params.get("timezone"), "UTC")
            self.assertEqual(captured_params.get("start_date"), "2026-11-18 10:00:00")
            self.assertIn("end_date", captured_params)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0].open_ts_utc, start_utc)  # kept leading bar, not trailing!

        asyncio.run(_run())

    def test_major2_oil_nyse_holiday_thanksgiving_and_early_close_black_friday(self):
        """Major 2: OIL schedule & contiguous filter skip Thanksgiving 2026 holiday and respect 13:00 ET Black Friday early close."""
        import datetime as _dt
        from engine import IndicatorOrchestrator, next_oil_nyse_poll_schedule, _get_nyse_tz

        ny_tz = _get_nyse_tz()
        def _et_ts(y, m, d, hh, mm):
            return int(_dt.datetime(y, m, d, hh, mm, 0, tzinfo=ny_tz).astimezone(_dt.timezone.utc).timestamp())

        # Last 1h bar before Thanksgiving 2026: Wed 2026-11-25 16:30 ET; last 4h bar: Wed 17:30 ET
        wed_1630 = _et_ts(2026, 11, 25, 16, 30)
        wed_1730 = _et_ts(2026, 11, 25, 17, 30)
        # Thu 2026-11-26 is Thanksgiving (FULL HOLIDAY) -> next bar MUST be Fri 2026-11-27 10:30 ET!
        fri_1030 = _et_ts(2026, 11, 27, 10, 30)
        fri_1130 = _et_ts(2026, 11, 27, 11, 30)
        fri_1230 = _et_ts(2026, 11, 27, 12, 30)
        fri_1330 = _et_ts(2026, 11, 27, 13, 30)  # Early close at 13:00 ET -> last 1h & 4h bar closes at 13:30 ET
        mon_1030 = _et_ts(2026, 11, 30, 10, 30)  # Next regular session open bar closes Mon 10:30 ET

        # For 1h after Wed 16:30 ET -> skips Thu Thanksgiving -> Fri 10:30 ET
        _, sched_1h, sched_1h_tfs = next_oil_nyse_poll_schedule(["1h"], offset=20, now_ts=float(wed_1630 + 30))
        self.assertEqual(sched_1h, fri_1030)
        self.assertEqual(sched_1h_tfs, ["1h"])

        # For [1h, 4h] after Wed 17:30 ET -> skips Thu Thanksgiving -> Fri 10:30 ET
        _, sched_next, sched_tfs = next_oil_nyse_poll_schedule(["1h", "4h"], offset=20, now_ts=float(wed_1730 + 30))
        self.assertEqual(sched_next, fri_1030)
        self.assertEqual(sched_tfs, ["1h"])

        # After Fri 13:30 ET (early close), next 1h/4h poll MUST skip Fri afternoon & weekend -> Mon 10:30 ET
        _, sched_mon, sched_mon_tfs = next_oil_nyse_poll_schedule(["1h", "4h"], offset=20, now_ts=float(fri_1330 + 30))
        self.assertEqual(sched_mon, mon_1030)
        self.assertEqual(sched_mon_tfs, ["1h"])

        # Contiguous filter across Thanksgiving holiday -> Black Friday early close -> Monday open
        orch = IndicatorOrchestrator()
        feed = [
            Candle(ts=fri_1030, open=70, high=71, low=69, close=70.5),
            Candle(ts=fri_1130, open=70.5, high=71.5, low=70, close=71),
            Candle(ts=fri_1230, open=71, high=72, low=70.5, close=71.5),
            Candle(ts=fri_1330, open=71.5, high=72, low=71, close=71.8),
            Candle(ts=mon_1030, open=72, high=73, low=71.5, close=72.5),
        ]
        to_push, new_closed = orch._filter_contiguous_candles("OIL", "1h", feed, last_proc=wed_1630, obs_ts=mon_1030 + 60)
        self.assertEqual([c.ts for c in new_closed], [fri_1030, fri_1130, fri_1230, fri_1330, mon_1030])

    def test_major3_intrabar_limit_fill_close_confirmed_tp_buy_and_sell(self):
        """Major 3 (X5-DCA): Limit fill obeys entry-bar suppression on fill bar, then next bar hits TP3 / stays OPEN if wick doesn't reach TP."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "lim_close_tp.db"))

            # BUY limit 100: fill bar respects entry-bar suppression -> bar 2 hits TP3 (102) -> CLOSED_TP3
            adv_b = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("LIMB_TP", "1h", adv_b, candle_ts=1000)
            rb1 = tracker.process_closed_candle("LIMB_TP", "1h", Candle(ts=4600, open=102.0, high=104.0, low=99.0, close=103.0))
            self.assertEqual(rb1.status, TrackStatus.OPEN.value)
            rb = tracker.process_closed_candle("LIMB_TP", "1h", Candle(ts=8200, open=100.2, high=102.5, low=100.0, close=102.2))
            self.assertEqual(rb.status, TrackStatus.CLOSED_TP3.value)
            self.assertEqual(rb.tp3_hit_at_ts, 8200)
            self.assertGreater(rb.net_pnl_usdt, 0.0)

            # SELL limit 100: fill bar respects entry-bar suppression -> bar 2 hits TP3 (98) -> CLOSED_TP3
            adv_s = TradeAdvice(action="SELL", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=100.0, take_profit_1=99.0)
            tracker.maybe_create_track("LIMS_TP", "1h", adv_s, candle_ts=1000)
            rs1 = tracker.process_closed_candle("LIMS_TP", "1h", Candle(ts=4600, open=98.0, high=101.0, low=96.0, close=97.0))
            self.assertEqual(rs1.status, TrackStatus.OPEN.value)
            rs = tracker.process_closed_candle("LIMS_TP", "1h", Candle(ts=8200, open=99.8, high=100.0, low=97.5, close=97.8))
            self.assertEqual(rs.status, TrackStatus.CLOSED_TP3.value)
            self.assertEqual(rs.tp3_hit_at_ts, 8200)
            self.assertGreater(rs.net_pnl_usdt, 0.0)

            # Bar 2 below TP1 (high=100.9 < 101) -> remains OPEN
            adv_w = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("LIMB_WICK", "1h", adv_w, candle_ts=1000)
            tracker.process_closed_candle("LIMB_WICK", "1h", Candle(ts=4600, open=102.0, high=103.0, low=99.0, close=100.5))
            rw = tracker.process_closed_candle("LIMB_WICK", "1h", Candle(ts=8200, open=100.5, high=100.9, low=99.5, close=100.5))
            self.assertEqual(rw.status, TrackStatus.OPEN.value)
            self.assertIsNone(rw.tp1_hit_at_ts)


class TestRound8AuditFixes(unittest.TestCase):
    """Regression suite for Round 7 Audit findings (2 Blockers, 3 Majors)."""

    def test_blocker1_simultaneous_long_batch_order_independent_for_both_1h_and_4h(self):
        """Blocker 1: Simultaneous 1h/4h batch with 300 extra 1h bars after T yields identical 1h & 4h MTF decisions regardless of due_tfs order."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker

        t_base = 1700006400  # 1h & 4h simultaneous close boundary T

        def _build_orch(db_path: str):
            orch = IndicatorOrchestrator()
            orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
            buf_1h = CircularBuffer(300, "BTC", "1h")
            buf_4h = CircularBuffer(300, "BTC", "4h")
            # Strong uptrend up to T so both 1h and 4h agree bullishly at T
            for i in range(59):
                p = 100.0 + i * 0.5
                buf_1h.push(Candle(ts=t_base - (59 - i) * 3600, open=p - 0.2, high=p + 0.5, low=p - 0.5, close=p))
                buf_4h.push(Candle(ts=t_base - (59 - i) * 14400, open=p - 0.2, high=p + 0.5, low=p - 0.5, close=p))
            orch._bufs["BTC"] = {"1h": buf_1h, "4h": buf_4h}
            orch._last_processed_close_ts[("BTC", "1h")] = t_base - 3600
            orch._last_processed_close_ts[("BTC", "4h")] = t_base - 14400

            bars_1h = [Candle(ts=t_base, open=129.5, high=131.0, low=129.0, close=130.5)] + [
                Candle(ts=t_base + i * 3600, open=50.0, high=51.0, low=49.0, close=50.0)
                for i in range(1, 305)
            ]
            bars_4h = [Candle(ts=t_base, open=129.5, high=131.0, low=129.0, close=130.5)]

            async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                src = bars_1h if tf == "1h" else bars_4h
                if start_ts_utc is not None:
                    return [c for c in src if c.ts > start_ts_utc][:limit]
                return src[-limit:]

            orch._fetch = _mock_fetch
            return orch

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                o_1h_first = _build_orch(os.path.join(tmp_dir, "o1.db"))
                o_4h_first = _build_orch(os.path.join(tmp_dir, "o2.db"))

                res_1h_first = await o_1h_first._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t_base)
                res_4h_first = await o_4h_first._process_asset_close("BTC", ["4h", "1h"], target_close_ts=t_base)

                for tf in ("1h", "4h"):
                    a1 = res_1h_first[tf]
                    a2 = res_4h_first[tf]
                    self.assertIsNotNone(a1)
                    self.assertIsNotNone(a2)
                    self.assertEqual(a1.action, a2.action)
                    self.assertEqual(a1.confidence_score, a2.confidence_score)
                    self.assertEqual(a1.mtf_agreement, a2.mtf_agreement)
                    self.assertIsNotNone(a1.mtf_agreement)

        asyncio.run(_run())

    def test_blocker2_legacy_off_grid_xau_4h_suspect_tz_quarantined_and_stream_recovers(self):
        """Blocker 2: Legacy XAU 4h track with off-grid 05:00 UTC checkpoint (UTC+7 host) is quarantined so canonical 00/04/08/12/16/20 UTC stream recovers."""
        import sqlite3
        import json as _json
        import datetime as _dt
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, CONFIG

        # Legacy off-grid 05:00 UTC (12:00 UTC saved on UTC+7 host) on 2026-11-18
        off_grid_ts = int(_dt.datetime(2026, 11, 18, 5, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        # Canonical UTC 4h grid: 04:00, 08:00, 12:00, 16:00, 20:00 UTC
        utc_04 = int(_dt.datetime(2026, 11, 18, 4, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        utc_08 = int(_dt.datetime(2026, 11, 18, 8, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        utc_12 = int(_dt.datetime(2026, 11, 18, 12, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        utc_16 = int(_dt.datetime(2026, 11, 18, 16, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        utc_20 = int(_dt.datetime(2026, 11, 18, 20, 0, 0, tzinfo=_dt.timezone.utc).timestamp())

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "legacy_xau_4h.db")
                conn = sqlite3.connect(db_path)
                conn.execute("""
                    CREATE TABLE signal_tracks (
                        track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL, asset TEXT NOT NULL,
                        timeframe TEXT NOT NULL, direction TEXT NOT NULL, confidence TEXT NOT NULL,
                        confidence_score INTEGER NOT NULL, status TEXT NOT NULL, entry_type TEXT NOT NULL,
                        planned_entry REAL NOT NULL, actual_entry REAL, stop_loss REAL,
                        tp1 REAL, tp2 REAL, tp3 REAL, realized_r REAL DEFAULT 0.0,
                        realized_margin_pnl_pct REAL DEFAULT 0.0,
                        entry_filled_at_ts INTEGER, closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL,
                        result_note TEXT, payload_json TEXT NOT NULL
                    )
                """)
                conn.execute("CREATE TABLE tracker_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute("INSERT INTO tracker_meta(key, value) VALUES ('x5dca_v2_migration_done', '1')")
                payload = {
                    "track_id": "legacy_xau_4h_offgrid",
                    "created_at_ts": off_grid_ts - 14400,
                    "created_at_str": "2026-11-18 01:00:00 UTC",
                    "asset": "XAU",
                    "timeframe": "4h",
                    "direction": "BUY",
                    "confidence": "Cao",
                    "confidence_score": 4,
                    "status": "open",
                    "entry_type": "now",
                    "planned_entry": 2000.0,
                    "actual_entry": 2000.0,
                    "entry_filled_at_ts": off_grid_ts,
                    "stop_loss": None,
                    "tp_levels": [{"label": "TP1", "price": 2020.0, "close_pct": 0.4, "margin_profit_pct": 5.0}],
                    "initial_advice_validity": "fresh",
                    "advice_reasoning": [],
                    "expiry_at_ts": 0,
                    "result_note": "open",
                }
                conn.execute(
                    "INSERT INTO signal_tracks VALUES ('legacy_xau_4h_offgrid', ?, 'XAU', '4h', 'BUY', 'Cao', 4, 'open', 'now', 2000.0, 2000.0, NULL, 2020.0, NULL, NULL, 0.0, 0.0, ?, NULL, 0, 'open', ?)",
                    (off_grid_ts - 14400, off_grid_ts, _json.dumps(payload)),
                )
                conn.commit()
                conn.close()

                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)

                init_candles = [
                    Candle(ts=utc_04, open=2000, high=2005, low=1998, close=2002),
                    Candle(ts=utc_08, open=2002, high=2008, low=2000, close=2006),
                    Candle(ts=utc_12, open=2006, high=2010, low=2003, close=2008),
                    Candle(ts=utc_16, open=2008, high=2012, low=2005, close=2010),
                ]
                poll_candles = init_candles + [
                    Candle(ts=utc_20, open=2010, high=2011, low=1980, close=1985),
                ]
                stage = {"poll": False}

                async def mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                    if asset == "XAU" and tf == "4h":
                        return poll_candles if stage["poll"] else init_candles
                    return []

                orch._fetch = mock_fetch
                orch._effective_observed_ts = lambda cfg, now_ts=None: (utc_20 + 60) if stage["poll"] else (utc_16 + 60)

                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"XAU": {**orig_assets["XAU"], "timeframes": ["4h"]}}
                    async def _no_sleep(_):
                        return None
                    asyncio.sleep = _no_sleep
                    await orch._init_buffers()
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

                # Off-grid suspect_tz track MUST be quarantined, buffer MUST NOT be empty, and checkpoint advances to utc_16!
                self.assertEqual(len(orch._bufs["XAU"]["4h"]), 4)
                self.assertEqual(orch._last_processed_close_ts[("XAU", "4h")], utc_16)
                self.assertNotIn("XAU_4h", orch.outcome_tracker._active_tracks)
                with orch.outcome_tracker._get_connection() as c:
                    row = c.execute("SELECT status, data_quality FROM signal_tracks WHERE track_id='legacy_xau_4h_offgrid'").fetchone()
                self.assertEqual(row["status"], TrackStatus.EXPIRED.value)
                self.assertEqual(row["data_quality"], "suspect_tz")

                # Subsequent live poll with 20:00 UTC bar succeeds normally
                stage["poll"] = True
                await orch._process_asset_close("XAU", ["4h"], target_close_ts=utc_20)
                self.assertEqual(orch._last_processed_close_ts[("XAU", "4h")], utc_20)

        asyncio.run(_run())

    def test_major1_oil_schedule_and_filter_accurate_for_edt_and_est_without_iana_tzdata(self):
        """Major 1: Even when ZoneInfo('America/New_York') raises ZoneInfoNotFoundError, OIL schedule & filter use exact EDT (UTC-4) and EST (UTC-5)."""
        import datetime as _dt
        import zoneinfo
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, next_oil_nyse_poll_schedule

        # Summer EDT: Mon 2026-06-01 -> 10:30 ET == 14:30 UTC (NOT 15:30 UTC!)
        summer_open_poll = int(_dt.datetime(2026, 6, 1, 13, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        summer_1430_utc = int(_dt.datetime(2026, 6, 1, 14, 30, 0, tzinfo=_dt.timezone.utc).timestamp())
        summer_1530_utc = int(_dt.datetime(2026, 6, 1, 15, 30, 0, tzinfo=_dt.timezone.utc).timestamp())
        summer_1630_utc = int(_dt.datetime(2026, 6, 1, 16, 30, 0, tzinfo=_dt.timezone.utc).timestamp())
        # Previous regular session close: Fri 2026-05-29 16:30 EDT == 20:30 UTC
        summer_prev_close = int(_dt.datetime(2026, 5, 29, 20, 30, 0, tzinfo=_dt.timezone.utc).timestamp())

        # Winter EST: Wed 2026-11-18 -> 10:30 ET == 15:30 UTC
        winter_open_poll = int(_dt.datetime(2026, 11, 18, 14, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        winter_1530_utc = int(_dt.datetime(2026, 11, 18, 15, 30, 0, tzinfo=_dt.timezone.utc).timestamp())

        with patch.object(zoneinfo, "ZoneInfo", side_effect=zoneinfo.ZoneInfoNotFoundError("no tzdata")):
            _, nxt_summer, tfs_summer = next_oil_nyse_poll_schedule(["1h"], offset=20, now_ts=float(summer_open_poll))
            self.assertEqual(nxt_summer, summer_1430_utc)
            self.assertEqual(tfs_summer, ["1h"])

            _, nxt_winter, tfs_winter = next_oil_nyse_poll_schedule(["1h"], offset=20, now_ts=float(winter_open_poll))
            self.assertEqual(nxt_winter, winter_1530_utc)
            self.assertEqual(tfs_winter, ["1h"])

            orch = IndicatorOrchestrator()
            summer_feed = [
                Candle(ts=summer_1430_utc, open=70, high=71, low=69, close=70.5),
                Candle(ts=summer_1530_utc, open=70.5, high=71.5, low=70, close=71),
                Candle(ts=summer_1630_utc, open=71, high=72, low=70.5, close=71.5),
            ]
            _, new_closed = orch._filter_contiguous_candles("OIL", "1h", summer_feed, last_proc=summer_prev_close, obs_ts=summer_1630_utc + 60)
            self.assertEqual([c.ts for c in new_closed], [summer_1430_utc, summer_1530_utc, summer_1630_utc])

    def test_major2_legacy_partial_tp1_migration_restores_open_bars_elapsed_and_expires_at_72(self):
        """Major 2 (X5-DCA): Restarting with an active partial_tp1 track restores open_bars_elapsed=30 and keeps track OPEN past bar 72 (no time expiry)."""
        import sqlite3
        import json as _json
        from engine import SignalOutcomeTracker, TrackStatus

        t_fill = 1700006400
        t_tp1 = t_fill + 30 * 3600

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "legacy_partial.db")
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL, asset TEXT NOT NULL,
                    timeframe TEXT NOT NULL, direction TEXT NOT NULL, confidence TEXT NOT NULL,
                    confidence_score INTEGER NOT NULL, status TEXT NOT NULL, entry_type TEXT NOT NULL,
                    planned_entry REAL NOT NULL, actual_entry REAL, stop_loss REAL,
                    tp1 REAL, tp2 REAL, tp3 REAL, realized_r REAL DEFAULT 0.0,
                    realized_margin_pnl_pct REAL DEFAULT 0.0,
                    entry_filled_at_ts INTEGER, closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL,
                    result_note TEXT, payload_json TEXT NOT NULL
                )
            """)
            conn.execute("CREATE TABLE tracker_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO tracker_meta(key, value) VALUES ('x5dca_v2_migration_done', '1')")
            conn.execute("INSERT INTO tracker_meta(key, value) VALUES ('x5dca_free_cash', '88.1113')")
            payload = {
                "track_id": "legacy_btc_partial",
                "created_at_ts": t_fill - 3600,
                "created_at_str": "2023-11-15 00:00:00 UTC",
                "asset": "BTC",
                "timeframe": "1h",
                "direction": "BUY",
                "confidence": "Cao",
                "confidence_score": 4,
                "status": "partial_tp1",
                "entry_type": "now",
                "planned_entry": 100.0,
                "actual_entry": 100.0,
                "entry_filled_at_ts": t_fill,
                "tp1_hit_at_ts": t_tp1,
                "stop_loss": None,
                "avg_entry": 100.0,
                "qty": 0.45,
                "ladder_base_qty": 0.75,
                "initial_notional": 75.0,
                "current_notional": 45.0,
                "initial_margin": 15.0,
                "margin_balance": 9.0,
                "sl_active": True,
                "sl_price": 100.0,
                "tp_hit_flags": [True, False, False],
                "tp_levels": [
                    {"label": "TP1", "price": 101.0, "close_pct": 0.40, "margin_profit_pct": 5.0},
                    {"label": "TP2", "price": 101.5, "close_pct": 0.35, "margin_profit_pct": 7.5},
                    {"label": "TP3", "price": 102.0, "close_pct": 0.25, "margin_profit_pct": 10.0},
                ],
                "initial_advice_validity": "fresh",
                "advice_reasoning": [],
                "expiry_at_ts": 0,
                "result_note": "partial_tp1",
            }
            conn.execute(
                "INSERT INTO signal_tracks VALUES ('legacy_btc_partial', ?, 'BTC', '1h', 'BUY', 'Cao', 4, 'partial_tp1', 'now', 100.0, 100.0, NULL, 101.0, 101.5, 102.0, 0.0, 0.0, ?, NULL, 0, 'partial_tp1', ?)",
                (t_fill - 3600, t_fill, _json.dumps(payload)),
            )
            conn.commit()
            conn.close()

            tracker = SignalOutcomeTracker(db_path=db_path)
            loaded = tracker._active_tracks["BTC_1h"]
            self.assertEqual(loaded.open_bars_elapsed, 30)
            self.assertTrue(loaded.sl_active)

            # Replay bars 31..72 within [100.2, 101.2] (< TP2=101.5, > BE SL=100.0) -> stays PARTIAL_TP1 at bar 72 (NO expiry!)
            rem_bars = [
                Candle(ts=t_fill + i * 3600, open=100.5, high=101.2, low=100.2, close=100.8)
                for i in range(31, 73)
            ]
            tracker.backfill_active_tracks("BTC", "1h", rem_bars)
            self.assertIn("BTC_1h", tracker._active_tracks)
            with tracker._get_connection() as c:
                row = c.execute("SELECT status, open_bars_elapsed, closed_at_ts FROM signal_tracks WHERE track_id='legacy_btc_partial'").fetchone()
            self.assertEqual(row["status"], TrackStatus.PARTIAL_TP1.value)
            self.assertEqual(row["open_bars_elapsed"], 72)
            self.assertIsNone(row["closed_at_ts"])

    def test_major3_discord_429_respects_retry_after_header_and_aborts_over_budget(self):
        """Major 3: DiscordNotifier aborts >60s 429 without early retry, and falls back to Retry-After header when valid JSON omits retry_after."""
        from unittest.mock import patch
        from engine import DiscordNotifier

        class _MockResp:
            def __init__(self, status, body, headers=None):
                self.status = status
                self._body = body
                self.headers = headers or {}
            async def json(self, content_type=None):
                return self._body
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False

        class _MockSession:
            closed = False
            def __init__(self, responses):
                self._responses = list(responses)
                self.call_count = 0
            def post(self, *args, **kwargs):
                self.call_count += 1
                return self._responses.pop(0)

        async def _run():
            # Case A: retry_after=64.57 (>60s budget) -> MUST NOT sleep 60s & retry early; abort immediately after 1 attempt!
            sess_a = _MockSession([
                _MockResp(429, {"message": "rate limited", "retry_after": 64.57}, {"Retry-After": "65"}),
                _MockResp(204, {}),
            ])
            sleeps_a = []
            async def _spy_sleep_a(s):
                sleeps_a.append(s)

            notifier_a = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc")
            notifier_a._session = sess_a
            with patch("engine.asyncio.sleep", side_effect=_spy_sleep_a):
                ok_a = await notifier_a.send("hello", retries=3)
            self.assertFalse(ok_a)
            self.assertEqual(sess_a.call_count, 1)
            self.assertEqual(sleeps_a, [])

            # Case B: Valid JSON missing retry_after field + Retry-After: 5 header -> MUST sleep 5.0s (not 1.0s) and succeed on retry!
            sess_b = _MockSession([
                _MockResp(429, {"message": "You are being rate limited."}, {"Retry-After": "5"}),
                _MockResp(204, {}),
            ])
            sleeps_b = []
            async def _spy_sleep_b(s):
                sleeps_b.append(s)

            notifier_b = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc")
            notifier_b._session = sess_b
            with patch("engine.asyncio.sleep", side_effect=_spy_sleep_b):
                ok_b = await notifier_b.send("hello", retries=3)
            self.assertTrue(ok_b)
            self.assertEqual(sess_b.call_count, 2)
            self.assertEqual(sleeps_b, [5.0])

        asyncio.run(_run())


class TestRound9AuditFixes(unittest.TestCase):
    """Regression suite for Round 8 Audit findings (1 Blocker, 3 Majors)."""

    def test_blocker1_phase2b_multi_simultaneous_closes_order_independent(self):
        """Blocker 1: When a single batch spans TWO simultaneous close boundaries (T and T+4h), advice at BOTH T and T+4h is identical regardless of due_tfs order."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker

        t0 = 1700006400  # Simultaneous 1h & 4h close T
        t4 = t0 + 4 * 3600  # Second simultaneous 1h & 4h close T+4h

        def _build_orch(db_path: str):
            orch = IndicatorOrchestrator()
            orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
            buf_1h = CircularBuffer(300, "BTC", "1h")
            buf_4h = CircularBuffer(300, "BTC", "4h")
            for i in range(59):
                p = 100.0 + i * 0.5
                buf_1h.push(Candle(ts=t0 - (59 - i) * 3600, open=p - 0.2, high=p + 0.5, low=p - 0.5, close=p))
                buf_4h.push(Candle(ts=t0 - (59 - i) * 14400, open=p - 0.2, high=p + 0.5, low=p - 0.5, close=p))
            orch._bufs["BTC"] = {"1h": buf_1h, "4h": buf_4h}
            orch._last_processed_close_ts[("BTC", "1h")] = t0 - 3600
            orch._last_processed_close_ts[("BTC", "4h")] = t0 - 14400

            # At T: bullish continuation. At T+4h: 4h turns sharply bearish while 1h rebounds -> order matters if not synchronized!
            bars_1h = [
                Candle(ts=t0, open=129.5, high=131.0, low=129.0, close=130.5),
                Candle(ts=t0 + 3600, open=130.5, high=131.0, low=125.0, close=126.0),
                Candle(ts=t0 + 2 * 3600, open=126.0, high=127.0, low=120.0, close=121.0),
                Candle(ts=t0 + 3 * 3600, open=121.0, high=122.0, low=115.0, close=116.0),
                Candle(ts=t4, open=116.0, high=132.0, low=115.0, close=131.5),
            ]
            bars_4h = [
                Candle(ts=t0, open=129.5, high=131.0, low=129.0, close=130.5),
                Candle(ts=t4, open=130.5, high=131.0, low=95.0, close=96.0),
            ]

            async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                return bars_1h if tf == "1h" else bars_4h

            orch._fetch = _mock_fetch
            recorded = {}
            orig_compute = orch._compute_advice_for_asset
            def _spy_compute(asset, tf, ind, decision_ts_utc=None):
                adv = orig_compute(asset, tf, ind, decision_ts_utc=decision_ts_utc)
                recorded[(tf, int(decision_ts_utc))] = (adv.action, adv.confidence_score, adv.mtf_agreement) if adv else None
                return adv

            orch._compute_advice_for_asset = _spy_compute
            return orch, recorded

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                o1, rec1 = _build_orch(os.path.join(tmp_dir, "r9_o1.db"))
                o2, rec2 = _build_orch(os.path.join(tmp_dir, "r9_o2.db"))

                await o1._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)
                await o2._process_asset_close("BTC", ["4h", "1h"], target_close_ts=t0)

                for ts_chk in (t0, t4):
                    for tf_chk in ("1h", "4h"):
                        self.assertIn((tf_chk, ts_chk), rec1)
                        self.assertIn((tf_chk, ts_chk), rec2)
                        self.assertEqual(rec1[(tf_chk, ts_chk)], rec2[(tf_chk, ts_chk)])

        asyncio.run(_run())

    def test_major1_twelvedata_delayed_poll_respects_20s_settle_delay(self):
        """Major 1: Delayed XAU poll at T+1h+5s MUST NOT ingest T+1h bar; it is ingested only once now >= T+1h+20s."""
        import datetime as _dt
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, SignalOutcomeTracker

        t0 = int(_dt.datetime(2026, 11, 18, 10, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        t1 = t0 + 3600  # T+1h close boundary

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "td20.db"))
                buf = CircularBuffer(300, "XAU", "1h")
                buf.push(Candle(ts=t0, open=2000, high=2005, low=1995, close=2000))
                orch._bufs["XAU"] = {"1h": buf}
                orch._last_processed_close_ts[("XAU", "1h")] = t0

                feed = [
                    Candle(ts=t0, open=2000, high=2005, low=1995, close=2000),
                    Candle(ts=t1, open=2000, high=2010, low=1998, close=2008),
                ]

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    return [c for c in feed if c.ts <= int(observed_at_utc)]

                orch._fetch = _mock_fetch

                # Poll delayed until T+1h+5s -> eff_obs = T+1h-15s < T+1h -> T+1h MUST NOT be accepted yet!
                with patch("engine.time.time", return_value=float(t1 + 5)):
                    await orch._process_asset_close("XAU", ["1h"], target_close_ts=t0)
                self.assertEqual(orch._last_processed_close_ts[("XAU", "1h")], t0)

                # At T+1h+20s -> eff_obs = T+1h -> T+1h IS accepted and checkpoint advances to T+1h!
                with patch("engine.time.time", return_value=float(t1 + 20)):
                    await orch._process_asset_close("XAU", ["1h"], target_close_ts=t1)
                self.assertEqual(orch._last_processed_close_ts[("XAU", "1h")], t1)

        asyncio.run(_run())

    def test_major2_quarantine_db_write_failure_rolls_back_ram_and_retries_next_poll(self):
        """Major 2: If SQLite write fails during suspect_tz quarantine, RAM stays open, checkpoint does not advance, and next poll retries & succeeds."""
        import sqlite3
        import json as _json
        import datetime as _dt
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus

        off_grid_ts = int(_dt.datetime(2026, 11, 18, 5, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        utc_04 = int(_dt.datetime(2026, 11, 18, 4, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        utc_08 = int(_dt.datetime(2026, 11, 18, 8, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        utc_12 = int(_dt.datetime(2026, 11, 18, 12, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        utc_16 = int(_dt.datetime(2026, 11, 18, 16, 0, 0, tzinfo=_dt.timezone.utc).timestamp())

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "quarantine_fail.db")
                conn = sqlite3.connect(db_path)
                conn.execute("""
                    CREATE TABLE signal_tracks (
                        track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL, asset TEXT NOT NULL,
                        timeframe TEXT NOT NULL, direction TEXT NOT NULL, confidence TEXT NOT NULL,
                        confidence_score INTEGER NOT NULL, status TEXT NOT NULL, entry_type TEXT NOT NULL,
                        planned_entry REAL NOT NULL, actual_entry REAL, stop_loss REAL,
                        tp1 REAL, tp2 REAL, tp3 REAL, realized_r REAL DEFAULT 0.0,
                        realized_margin_pnl_pct REAL DEFAULT 0.0,
                        entry_filled_at_ts INTEGER, closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL,
                        result_note TEXT, payload_json TEXT NOT NULL
                    )
                """)
                conn.execute("CREATE TABLE tracker_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute("INSERT INTO tracker_meta(key, value) VALUES ('x5dca_v2_migration_done', '1')")
                payload = {
                    "track_id": "legacy_xau_fail_1",
                    "created_at_ts": off_grid_ts - 14400,
                    "created_at_str": "2026-11-18 01:00:00 UTC",
                    "asset": "XAU",
                    "timeframe": "4h",
                    "direction": "BUY",
                    "confidence": "Cao",
                    "confidence_score": 4,
                    "status": "open",
                    "entry_type": "now",
                    "planned_entry": 2000.0,
                    "actual_entry": 2000.0,
                    "entry_filled_at_ts": off_grid_ts,
                    "stop_loss": None,
                    "tp_levels": [{"label": "TP1", "price": 2020.0, "close_pct": 0.4, "margin_profit_pct": 5.0}],
                    "initial_advice_validity": "fresh",
                    "advice_reasoning": [],
                    "expiry_at_ts": 0,
                    "result_note": "open",
                }
                conn.execute(
                    "INSERT INTO signal_tracks VALUES ('legacy_xau_fail_1', ?, 'XAU', '4h', 'BUY', 'Cao', 4, 'open', 'now', 2000.0, 2000.0, NULL, 2020.0, NULL, NULL, 0.0, 0.0, ?, NULL, 0, 'open', ?)",
                    (off_grid_ts - 14400, off_grid_ts, _json.dumps(payload)),
                )
                conn.commit()
                conn.close()

                orch = IndicatorOrchestrator()
                tracker = SignalOutcomeTracker(db_path=db_path)
                orch.outcome_tracker = tracker

                feed = [
                    Candle(ts=utc_04, open=2000, high=2005, low=1998, close=2002),
                    Candle(ts=utc_08, open=2002, high=2008, low=2000, close=2006),
                    Candle(ts=utc_12, open=2006, high=2010, low=2003, close=2008),
                    Candle(ts=utc_16, open=2008, high=2012, low=2005, close=2010),
                ]
                async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                    return feed

                orch._fetch = _mock_fetch
                orig_save = tracker._save_track

                # Poll 1: Simulate SQLite write failure -> RAM MUST stay 'open', stream checkpoint MUST NOT advance!
                tracker._save_track = lambda track, insert_or_ignore=False: False
                await orch._process_asset_close("XAU", ["4h"], target_close_ts=utc_16)
                self.assertIn("XAU_4h", tracker._active_tracks)
                self.assertEqual(tracker._active_tracks["XAU_4h"].status, TrackStatus.OPEN.value)
                self.assertEqual(orch._last_processed_close_ts.get(("XAU", "4h"), 0), 0)

                # Poll 2: Restore SQLite write -> quarantine succeeds, track closed in DB, stream recovers to utc_16!
                tracker._save_track = orig_save
                await orch._process_asset_close("XAU", ["4h"], target_close_ts=utc_16)
                self.assertNotIn("XAU_4h", tracker._active_tracks)
                self.assertEqual(orch._last_processed_close_ts[("XAU", "4h")], utc_16)
                with tracker._get_connection() as c:
                    row = c.execute("SELECT status, data_quality FROM signal_tracks WHERE track_id='legacy_xau_fail_1'").fetchone()
                self.assertEqual(row["status"], TrackStatus.EXPIRED.value)
                self.assertEqual(row["data_quality"], "suspect_tz")

        asyncio.run(_run())

    def test_major3_q1_comparison_reports_raw_sample_count_and_paired_clean_subset(self):
        """Major 3: Under X5-DCA, Q1 comparison exposes closed_count, raw_sample_count, bounds_sample_count, paired_clean_sample_count identically."""
        from engine import compare_tp_sl_geometries

        base = 1700000400
        candles = [
            Candle(ts=base + 0 * 3600, open=100, high=100.5, low=99.5, close=100),
            Candle(ts=base + 1 * 3600, open=100, high=100.5, low=99.5, close=100),
            Candle(ts=base + 2 * 3600, open=100, high=101.2, low=99.0, close=99.5),
            Candle(ts=base + 3 * 3600, open=100, high=100.5, low=99.5, close=100),
            Candle(ts=base + 4 * 3600, open=100, high=103.0, low=99.8, close=102.5),
            Candle(ts=base + 5 * 3600, open=102.5, high=103.5, low=102.0, close=103.0),
        ]
        entries = [
            {"candle_index": 0, "direction": "BUY", "entry_type": "now", "planned_entry": 100.0, "atr": 2.0},
            {"candle_index": 2, "direction": "BUY", "entry_type": "now", "planned_entry": 100.0, "atr": 2.0},
        ]
        res = compare_tp_sl_geometries(candles, entries)
        b = res["baseline_1.5_2.0_3.0"]
        w = res["wide_2.0_2.5_4.0"]
        self.assertEqual(b["evaluated_sample_count"], 2)
        self.assertEqual(w["evaluated_sample_count"], 2)
        self.assertEqual(b["ambiguous_count"], 0)
        self.assertEqual(w["ambiguous_count"], 0)
        self.assertEqual(b["raw_sample_count"], b["closed_count"])
        self.assertEqual(w["raw_sample_count"], w["closed_count"])
        self.assertEqual(b["bounds_sample_count"], b["closed_count"])
        self.assertEqual(w["bounds_sample_count"], w["closed_count"])
        self.assertEqual(b["paired_clean_sample_count"], 2)
        self.assertEqual(w["paired_clean_sample_count"], 2)


class TestRound10AuditFixes(unittest.TestCase):
    """Regression suite for Round 9 Audit findings (1 Blocker, 3 Majors)."""

    def test_blocker1_late_4h_and_delayed_1h_halt_before_shared_close_boundary(self):
        """Blocker 1: Late 4h bar at T+4h halts 1h catch-up before T+4h; delayed single-TF 1h poll also halts before T+4h until 4h arrives."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker

        t0 = 1700006400
        t4 = t0 + 4 * 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                # Case A: Simultaneous batch at T where 1h also has T+1h..T+4h, but 4h at T+4h arrives late
                orch = IndicatorOrchestrator()
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r10_b1a.db"))
                buf_1h = CircularBuffer(300, "BTC", "1h")
                buf_4h = CircularBuffer(300, "BTC", "4h")
                for i in range(59):
                    p = 100.0 + i * 0.5
                    buf_1h.push(Candle(ts=t0 - (59 - i) * 3600, open=p - 0.2, high=p + 0.5, low=p - 0.5, close=p))
                    buf_4h.push(Candle(ts=t0 - (59 - i) * 14400, open=p - 0.2, high=p + 0.5, low=p - 0.5, close=p))
                orch._bufs["BTC"] = {"1h": buf_1h, "4h": buf_4h}
                orch._last_processed_close_ts[("BTC", "1h")] = t0 - 3600
                orch._last_processed_close_ts[("BTC", "4h")] = t0 - 14400

                bars_1h = [
                    Candle(ts=t0, open=129.5, high=131.0, low=129.0, close=130.5),
                    Candle(ts=t0 + 3600, open=130.5, high=131.0, low=125.0, close=126.0),
                    Candle(ts=t0 + 2 * 3600, open=126.0, high=127.0, low=120.0, close=121.0),
                    Candle(ts=t0 + 3 * 3600, open=121.0, high=122.0, low=115.0, close=116.0),
                    Candle(ts=t4, open=116.0, high=132.0, low=115.0, close=131.5),
                ]
                bars_4h_late = [Candle(ts=t0, open=129.5, high=131.0, low=129.0, close=130.5)]
                bars_4h_full = bars_4h_late + [Candle(ts=t4, open=130.5, high=131.0, low=95.0, close=96.0)]
                state = {"has_4h_t4": False}

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if tf == "1h":
                        return bars_1h
                    return bars_4h_full if state["has_4h_t4"] else bars_4h_late

                orch._fetch = _mock_fetch
                await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)

                # 1h MUST halt at T+3h (NOT advance to T+4h without 4h at T+4h!), and T+4h batch is queued
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0 + 3 * 3600)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t0)
                self.assertIn("BTC", orch._pending_simultaneous_batches)
                self.assertEqual(orch._pending_simultaneous_batches["BTC"][0], t4)

                # Once 4h at T+4h arrives, simultaneous batch at T+4h succeeds and advances BOTH to T+4h!
                state["has_4h_t4"] = True
                res_t4 = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t4)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t4)
                self.assertIsNotNone(res_t4.get("1h"))
                self.assertIsNotNone(res_t4.get("4h"))

                # Case B: Single-TF 1h poll delayed from T+1h past T+4h MUST halt at T+3h when 4h buffer is still at T
                orch2 = IndicatorOrchestrator()
                orch2.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r10_b1b.db"))
                buf2_1h = CircularBuffer(300, "BTC", "1h")
                buf2_4h = CircularBuffer(300, "BTC", "4h")
                for i in range(59):
                    p = 100.0 + i * 0.5
                    buf2_1h.push(Candle(ts=t0 - (59 - i) * 3600, open=p - 0.2, high=p + 0.5, low=p - 0.5, close=p))
                    buf2_4h.push(Candle(ts=t0 - (59 - i) * 14400, open=p - 0.2, high=p + 0.5, low=p - 0.5, close=p))
                buf2_1h.push(bars_1h[0])
                buf2_4h.push(bars_4h_late[0])
                orch2._bufs["BTC"] = {"1h": buf2_1h, "4h": buf2_4h}
                orch2._last_processed_close_ts[("BTC", "1h")] = t0
                orch2._last_processed_close_ts[("BTC", "4h")] = t0

                async def _mock_fetch_1h_only(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    return bars_1h[1:]

                orch2._fetch = _mock_fetch_1h_only
                await orch2._process_asset_close("BTC", ["1h"], target_close_ts=t0 + 3600)
                self.assertEqual(orch2._last_processed_close_ts[("BTC", "1h")], t0 + 3 * 3600)
                self.assertIn("BTC", orch2._pending_simultaneous_batches)
                self.assertEqual(orch2._pending_simultaneous_batches["BTC"][0], t4)

        asyncio.run(_run())

    def test_major1_catchup_replay_matches_ontime_poll_signals_and_advice(self):
        """Major 1: Delayed catch-up replay runs RuleEngine in candle order, matching on-time polling signal history & advice at T+4h."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker

        t0 = 1700006400
        t4 = t0 + 4 * 3600

        def _make_base_bars():
            b1 = [Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(59)]
            b4 = [Candle(ts=t0 - (59 - i) * 14400, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(59)]
            # Sharp drop at T+3h triggers BB_BREAKOUT_DOWN, then sharp rebound at T+4h
            new_1h = [
                Candle(ts=t0, open=100.0, high=101.0, low=99.0, close=100.0),
                Candle(ts=t0 + 3600, open=100.0, high=100.5, low=99.0, close=99.5),
                Candle(ts=t0 + 2 * 3600, open=99.5, high=100.0, low=98.0, close=98.5),
                Candle(ts=t0 + 3 * 3600, open=98.5, high=99.0, low=80.0, close=82.0),  # BB breakout down!
                Candle(ts=t4, open=82.0, high=110.0, low=81.0, close=109.0),
            ]
            new_4h = [
                Candle(ts=t0, open=100.0, high=101.0, low=99.0, close=100.0),
                Candle(ts=t4, open=100.0, high=110.0, low=80.0, close=109.0),
            ]
            return b1, b4, new_1h, new_4h

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                b1, b4, new_1h, new_4h = _make_base_bars()

                # Orchestrator A: On-time step-by-step polling at T, T+1h, T+2h, T+3h, T+4h
                oa = IndicatorOrchestrator()
                oa.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "ontime.db"))
                oa._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h"), "4h": CircularBuffer(300, "BTC", "4h")}
                for c in b1: oa._bufs["BTC"]["1h"].push(c)
                for c in b4: oa._bufs["BTC"]["4h"].push(c)
                oa._last_processed_close_ts[("BTC", "1h")] = t0 - 3600
                oa._last_processed_close_ts[("BTC", "4h")] = t0 - 14400

                step_limit = {"ts": t0}
                async def _fetch_a(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    src = new_1h if tf == "1h" else new_4h
                    return [c for c in src if c.ts <= step_limit["ts"]]
                oa._fetch = _fetch_a

                await oa._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)
                for h in (1, 2, 3):
                    step_limit["ts"] = t0 + h * 3600
                    await oa._process_asset_close("BTC", ["1h"], target_close_ts=step_limit["ts"])
                step_limit["ts"] = t4
                await oa._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)

                # Orchestrator B: Delayed catch-up in ONE batch covering T..T+4h
                ob = IndicatorOrchestrator()
                ob.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "catchup.db"))
                ob._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h"), "4h": CircularBuffer(300, "BTC", "4h")}
                for c in b1: ob._bufs["BTC"]["1h"].push(c)
                for c in b4: ob._bufs["BTC"]["4h"].push(c)
                ob._last_processed_close_ts[("BTC", "1h")] = t0 - 3600
                ob._last_processed_close_ts[("BTC", "4h")] = t0 - 14400

                async def _fetch_b(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    return new_1h if tf == "1h" else new_4h
                ob._fetch = _fetch_b

                await ob._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)

                sigs_a = [(s["signal_type"], s["ts"]) for s in oa._recent_signals_by_stream.get(("BTC", "1h"), [])]
                sigs_b = [(s["signal_type"], s["ts"]) for s in ob._recent_signals_by_stream.get(("BTC", "1h"), [])]
                self.assertEqual(sigs_a, sigs_b)
                self.assertTrue(any(st == "BB_BREAKOUT_DOWN" and ts == t0 + 3 * 3600 for st, ts in sigs_b))

                adv_a = oa._latest_advice["BTC"]["1h"]
                adv_b = ob._latest_advice["BTC"]["1h"]
                self.assertEqual(adv_a.action, adv_b.action)
                self.assertEqual(adv_a.confidence_score, adv_b.confidence_score)

        asyncio.run(_run())

    def test_major2_binance_early_poll_at_t_minus_1s_never_ingests_unclosed_bar(self):
        """Major 2: Scheduled Binance poll at T-1s MUST NOT ingest candle closing at T; only ingests once now >= T."""
        from unittest.mock import patch
        from engine import BinanceFetcher, IndicatorOrchestrator, SignalOutcomeTracker

        t_close = 1700006400
        t_open = t_close - 3600

        class _FakeResp:
            status = 200
            async def json(self, content_type=None):
                return [
                    [(t_open - 3600) * 1000, "100", "101", "99", "100", "10"],
                    [t_open * 1000, "100", "102", "99", "101", "12"],  # closes at t_close
                ]
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False

        class _FakeSess:
            def get(self, *args, **kwargs): return _FakeResp()

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                orch._binance = BinanceFetcher(_FakeSess())
                orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "early_bn.db"))
                buf = CircularBuffer(300, "BTC", "1h")
                buf.push(Candle(ts=t_open, open=100, high=101, low=99, close=100))
                orch._bufs["BTC"] = {"1h": buf}
                orch._last_processed_close_ts[("BTC", "1h")] = t_open

                # At T-1s: bar closing at T MUST NOT be accepted!
                with patch("engine.time.time", return_value=float(t_close - 1)):
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t_close)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t_open)

                # At T: bar closing at T IS accepted!
                with patch("engine.time.time", return_value=float(t_close)):
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t_close)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t_close)

        asyncio.run(_run())

    def test_major3_api_config_disk_write_failure_returns_500_and_keeps_old_config(self):
        """Major 3: POST /api/config returns HTTP 500 (redacted) and keeps old in-memory Discord webhook when .env write fails."""
        from aiohttp.test_utils import TestServer, TestClient
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DashboardServer, DiscordNotifier, CONFIG

        old_url = "https://discord.com/api/webhooks/111111111111/old_secret_token_xyz"
        new_url = "https://discord.com/api/webhooks/222222222222/new_secret_token_999"

        async def _run():
            orch = IndicatorOrchestrator()
            orch._notifier = DiscordNotifier(old_url)
            orig_cfg_url = CONFIG.get("discord_webhook_url")
            CONFIG["discord_webhook_url"] = old_url
            admin_tok = "test_admin_secret_token_0123456789abcdef"
            try:
                with patch.dict(os.environ, {"ADMIN_TOKEN": admin_tok}):
                    srv = DashboardServer(orch, host="127.0.0.1", port=0)
                    async with TestServer(srv._app) as ts:
                        async with TestClient(ts) as client:
                            with patch("engine._update_dotenv", side_effect=PermissionError("Access denied for new_secret_token_999")):
                                with self.assertLogs("indicator", level="ERROR") as log_cap:
                                    resp = await client.post(
                                        "/api/config",
                                        json={"discord_webhook_url": new_url},
                                        headers={"Authorization": f"Bearer {admin_tok}"},
                                    )
                                body = await resp.json()
                                self.assertEqual(resp.status, 500)
                                self.assertEqual(body.get("status"), "error")
                                self.assertNotIn("new_secret_token_999", str(body))
                                for rec_msg in log_cap.output:
                                    self.assertNotIn("new_secret_token_999", rec_msg)
                                # Old config MUST remain active in both CONFIG and DiscordNotifier!
                                self.assertEqual(CONFIG["discord_webhook_url"], old_url)
                                self.assertEqual(orch._notifier._webhook_url, old_url)
            finally:
                CONFIG["discord_webhook_url"] = orig_cfg_url

        asyncio.run(_run())


class TestRound11AuditFixes(unittest.TestCase):
    """Regression suite for Round 10 Audit findings (1 Blocker, 2 Majors)."""

    def test_blocker1_batch_targeted_at_end_t4_matches_ontime_poll_in_both_tf_orders(self):
        """Blocker 1: Batch targeted at final shared close T+4h runs RuleEngine & advice on T..T+3h too, matching on-time poll in both tf orders."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker

        t0 = 1700006400
        t4 = t0 + 4 * 3600

        b1 = [Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(59)]
        b4 = [Candle(ts=t0 - (59 - i) * 14400, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(59)]
        new_1h = [
            Candle(ts=t0, open=100.0, high=101.0, low=99.0, close=100.0),
            Candle(ts=t0 + 3600, open=100.0, high=100.5, low=99.0, close=99.5),
            Candle(ts=t0 + 2 * 3600, open=99.5, high=100.0, low=98.0, close=98.5),
            Candle(ts=t0 + 3 * 3600, open=98.5, high=99.0, low=80.0, close=82.0),  # BB_BREAKOUT_DOWN at T+3h
            Candle(ts=t4, open=82.0, high=110.0, low=81.0, close=109.0),
        ]
        new_4h = [
            Candle(ts=t0, open=100.0, high=101.0, low=99.0, close=100.0),
            Candle(ts=t4, open=100.0, high=110.0, low=80.0, close=109.0),
        ]

        def _make_orch(db_path: str):
            o = IndicatorOrchestrator()
            o.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
            o._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h"), "4h": CircularBuffer(300, "BTC", "4h")}
            for c in b1: o._bufs["BTC"]["1h"].push(c)
            for c in b4: o._bufs["BTC"]["4h"].push(c)
            o._last_processed_close_ts[("BTC", "1h")] = t0 - 3600
            o._last_processed_close_ts[("BTC", "4h")] = t0 - 14400
            return o

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                # Reference: On-time step-by-step polling
                oa = _make_orch(os.path.join(tmp_dir, "r11_ontime.db"))
                step_limit = {"ts": t0}
                async def _fetch_a(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    src = new_1h if tf == "1h" else new_4h
                    return [c for c in src if c.ts <= step_limit["ts"]]
                oa._fetch = _fetch_a
                await oa._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)
                for h in (1, 2, 3):
                    step_limit["ts"] = t0 + h * 3600
                    await oa._process_asset_close("BTC", ["1h"], target_close_ts=step_limit["ts"])
                step_limit["ts"] = t4
                await oa._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)

                # Batch with target_close_ts = T+4h (end of batch!) in BOTH orders ["1h","4h"] and ["4h","1h"]
                for order_idx, due_order in enumerate((["1h", "4h"], ["4h", "1h"])):
                    ob = _make_orch(os.path.join(tmp_dir, f"r11_batch_{order_idx}.db"))
                    async def _fetch_b(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        return new_1h if tf == "1h" else new_4h
                    ob._fetch = _fetch_b
                    await ob._process_asset_close("BTC", due_order, target_close_ts=t4)

                    sigs_a = [(s["signal_type"], s["ts"]) for s in oa._recent_signals_by_stream.get(("BTC", "1h"), [])]
                    sigs_b = [(s["signal_type"], s["ts"]) for s in ob._recent_signals_by_stream.get(("BTC", "1h"), [])]
                    self.assertEqual(sigs_a, sigs_b)
                    self.assertTrue(any(st == "BB_BREAKOUT_DOWN" and ts == t0 + 3 * 3600 for st, ts in sigs_b))

                    for tf_chk in ("1h", "4h"):
                        adv_a = oa._latest_advice["BTC"][tf_chk]
                        adv_b = ob._latest_advice["BTC"][tf_chk]
                        self.assertEqual(adv_a.action, adv_b.action)
                        self.assertEqual(adv_a.confidence_score, adv_b.confidence_score)
                        self.assertEqual(adv_a.mtf_agreement, adv_b.mtf_agreement)

        asyncio.run(_run())

    def test_major1_startup_and_reload_trim_unpaired_shared_close_and_stay_silent(self):
        """Major 1: Startup and hot-reload halt 1h before T+4h when 4h is still at T, queue retry, and emit zero historical Discord alerts."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        t4 = t0 + 4 * 3600
        bars_1h = [Candle(ts=t0 - (59 - i) * 3600, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(59)] + [
            Candle(ts=t0, open=112, high=113, low=111, close=112.5),
            Candle(ts=t0 + 3600, open=112.5, high=113.5, low=112, close=113),
            Candle(ts=t0 + 2 * 3600, open=113, high=114, low=112.5, close=113.5),
            Candle(ts=t0 + 3 * 3600, open=113.5, high=114.5, low=113, close=114),
            Candle(ts=t4, open=114, high=115, low=113.5, close=114.5),  # unpaired because 4h stops at T!
        ]
        bars_4h = [Candle(ts=t0 - (59 - i) * 14400, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(59)] + [
            Candle(ts=t0, open=112, high=113, low=111, close=112.5),
        ]

        class _SpyNotifier:
            def __init__(self):
                self.sent = []
            async def dispatch_signal(self, sig):
                self.sent.append(sig)

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    # Test A: Startup (_init_buffers)
                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r11_start.db"))
                    spy = _SpyNotifier()
                    orch._notifier = spy
                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return bars_1h if tf == "1h" else bars_4h
                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t4 + 60

                    await orch._init_buffers()
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0 + 3 * 3600)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t0)
                    self.assertEqual(orch._bufs["BTC"]["1h"].latest.ts, t0 + 3 * 3600)
                    self.assertIn("BTC", orch._pending_simultaneous_batches)
                    self.assertEqual(orch._pending_simultaneous_batches["BTC"][0], t4)
                    self.assertEqual(spy.sent, [])  # Zero historical alerts during startup!

                    # Test B: Hot-reload (reload_asset_buffers)
                    orch2 = IndicatorOrchestrator()
                    orch2.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r11_reload.db"))
                    spy2 = _SpyNotifier()
                    orch2._notifier = spy2
                    orch2._fetch = _mock_fetch
                    orch2._effective_observed_ts = lambda cfg, now_ts=None: t4 + 60

                    await orch2.reload_asset_buffers(["BTC"])
                    self.assertEqual(orch2._last_processed_close_ts[("BTC", "1h")], t0 + 3 * 3600)
                    self.assertEqual(orch2._last_processed_close_ts[("BTC", "4h")], t0)
                    self.assertIn("BTC", orch2._pending_simultaneous_batches)
                    self.assertEqual(orch2._pending_simultaneous_batches["BTC"][0], t4)
                    self.assertEqual(spy2.sent, [])
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major2_update_dotenv_read_failure_returns_500_and_preserves_existing_file(self):
        """Major 2: If reading existing .env raises PermissionError, POST /api/config returns HTTP 500 and preserves existing keys on disk and in RAM."""
        import builtins
        from aiohttp.test_utils import TestServer, TestClient
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DashboardServer, DiscordNotifier, CONFIG

        old_url = "https://discord.com/api/webhooks/111111111111/old_secret_token_xyz"
        new_url = "https://discord.com/api/webhooks/222222222222/new_secret_token_999"
        admin_tok = "test_admin_secret_token_0123456789abcdef"

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                env_path = os.path.join(tmp_dir, ".env")
                orig_content = f"HOST=0.0.0.0\nADMIN_TOKEN={admin_tok}\nDISCORD_WEBHOOK_URL={old_url}\n"
                with open(env_path, "w", encoding="utf-8") as f:
                    f.write(orig_content)

                orch = IndicatorOrchestrator()
                orch._notifier = DiscordNotifier(old_url)
                orig_cfg_url = CONFIG.get("discord_webhook_url")
                orig_dotenv_path = CONFIG.get("DOTENV_PATH")
                CONFIG["discord_webhook_url"] = old_url
                CONFIG["DOTENV_PATH"] = env_path
                real_open = builtins.open

                def _fail_read_env(file, mode="r", *args, **kwargs):
                    if os.path.abspath(str(file)) == os.path.abspath(env_path) and "r" in mode:
                        raise PermissionError("Read denied on .env")
                    return real_open(file, mode, *args, **kwargs)

                try:
                    with patch.dict(os.environ, {"ADMIN_TOKEN": admin_tok}):
                        srv = DashboardServer(orch, host="127.0.0.1", port=0)
                        async with TestServer(srv._app) as ts:
                            async with TestClient(ts) as client:
                                with patch("builtins.open", side_effect=_fail_read_env):
                                    resp = await client.post(
                                        "/api/config",
                                        json={"discord_webhook_url": new_url},
                                        headers={"Authorization": f"Bearer {admin_tok}"},
                                    )
                                    body = await resp.json()
                                    self.assertEqual(resp.status, 500)
                                    self.assertEqual(body.get("status"), "error")
                                    self.assertEqual(CONFIG["discord_webhook_url"], old_url)
                                    self.assertEqual(orch._notifier._webhook_url, old_url)
                    # Existing .env file MUST remain completely intact with HOST, ADMIN_TOKEN, and old webhook!
                    with real_open(env_path, "r", encoding="utf-8") as f:
                        self.assertEqual(f.read(), orig_content)
                finally:
                    CONFIG["discord_webhook_url"] = orig_cfg_url
                    if orig_dotenv_path is None:
                        CONFIG.pop("DOTENV_PATH", None)
                    else:
                        CONFIG["DOTENV_PATH"] = orig_dotenv_path

        asyncio.run(_run())


class TestRound12AuditFixes(unittest.TestCase):
    """Regression suite for Round 11 Audit findings (1 Blocker, 2 Majors, 1 Minor)."""

    def test_blocker1_empty_4h_on_startup_holds_1h_and_recovers_with_deep_4h_history(self):
        """Blocker 1: When 4h returns [] on startup, 1h holds back T+4h & publishes no advice; when 4h recovers with deep history (>1h window), both sync cleanly at T+4h."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        t4 = t0 + 4 * 3600
        # 1h has 64 bars (T-59h .. T+4h)
        bars_1h = [Candle(ts=t0 - (59 - i) * 3600, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(59)] + [
            Candle(ts=t0 + h * 3600, open=112 + h * 0.5, high=113 + h * 0.5, low=111 + h * 0.5, close=112.5 + h * 0.5)
            for h in range(5)
        ]
        # 4h has 61 bars spanning T-236h .. T+4h (much older than 1h buffer's oldest bar!)
        bars_4h_full = [Candle(ts=t0 - (59 - i) * 14400, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(59)] + [
            Candle(ts=t0, open=112, high=113, low=111, close=112.5),
            Candle(ts=t4, open=112.5, high=115, low=112, close=114.5),
        ]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r12_b1.db"))
                    state = {"4h_ready": False}

                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h":
                            return bars_1h[-limit:]
                        return bars_4h_full[-limit:] if state["4h_ready"] else []

                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t4 + 60

                    await orch._init_buffers()
                    # 1h MUST hold back T+4h (stop at T+3h), MUST NOT publish advice lacking 4h, and queue T+4h retry!
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0 + 3 * 3600)
                    self.assertNotIn(("BTC", "4h"), orch._last_processed_close_ts)
                    self.assertNotIn("1h", orch._latest_advice.get("BTC", {}))
                    self.assertIn("BTC", orch._pending_simultaneous_batches)
                    self.assertEqual(orch._pending_simultaneous_batches["BTC"][0], t4)

                    # Now 4h recovers with deep history older than 1h's oldest bar -> retry at T+4h succeeds for BOTH!
                    state["4h_ready"] = True
                    res = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t4)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t4)
                    self.assertIsNotNone(res.get("1h"))
                    self.assertIsNotNone(res.get("4h"))
                    self.assertIsNotNone(res["1h"].mtf_agreement)
                    self.assertNotIn("BTC", orch._pending_simultaneous_batches)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major1_missing_target_t4_still_processes_earlier_ready_1h_bars_for_fill_and_sl(self):
        """Major 1: When 4h is missing at T+4h, earlier ready 1h bars (T+1h fill, T+2h SL, T+3h) are processed immediately on first poll."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice

        t0 = 1700006400
        t4 = t0 + 4 * 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator()
                tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r12_m1.db"))
                orch.outcome_tracker = tracker
                buf_1h = CircularBuffer(300, "BTC", "1h")
                buf_4h = CircularBuffer(300, "BTC", "4h")
                for i in range(59):
                    buf_1h.push(Candle(ts=t0 - (59 - i) * 3600, open=100, high=101, low=99, close=100))
                    buf_4h.push(Candle(ts=t0 - (59 - i) * 14400, open=100, high=101, low=99, close=100))
                buf_1h.push(Candle(ts=t0, open=100, high=101, low=99, close=100))
                buf_4h.push(Candle(ts=t0, open=100, high=101, low=99, close=100))
                orch._bufs["BTC"] = {"1h": buf_1h, "4h": buf_4h}
                orch._last_processed_close_ts[("BTC", "1h")] = t0
                orch._last_processed_close_ts[("BTC", "4h")] = t0

                # Market BUY created at T -> pending_entry (fills at T+1h open=100, TP1+BE SL hit at T+2h!)
                adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
                tracker.maybe_create_track("BTC", "1h", adv, candle_ts=t0)
                self.assertEqual(tracker._active_tracks["BTC_1h"].status, TrackStatus.PENDING_ENTRY.value)

                bars_1h = [
                    Candle(ts=t0 + 3600, open=100, high=100.5, low=99, close=100),        # T+1h: fills entry (suppressed)
                    Candle(ts=t0 + 2 * 3600, open=100.2, high=101.2, low=99, close=99.5), # T+2h: TP1+BE SL!
                    Candle(ts=t0 + 3 * 3600, open=99.5, high=100.0, low=99, close=99.8),  # T+3h: ready
                    Candle(ts=t4, open=99.8, high=100.5, low=99.2, close=100.1),          # T+4h: needs 4h
                ]
                bars_4h_missing_t4 = [Candle(ts=t0, open=100, high=101, low=99, close=100)]

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    return bars_1h if tf == "1h" else bars_4h_missing_t4
                orch._fetch = _mock_fetch

                # First poll with 4h missing at T+4h: T+1h..T+3h MUST process immediately (track CLOSED_SL at T+2h, checkpoint=T+3h),
                # while T+4h stays deferred in _pending_simultaneous_batches!
                await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0 + 3 * 3600)
                self.assertIn("BTC", orch._pending_simultaneous_batches)
                self.assertEqual(orch._pending_simultaneous_batches["BTC"][0], t4)
                with tracker._get_connection() as c:
                    row = c.execute("SELECT status, closed_at_ts FROM signal_tracks WHERE asset='BTC' ORDER BY created_at_ts ASC LIMIT 1").fetchone()
                self.assertEqual(row["status"], TrackStatus.CLOSED_SL.value)
                self.assertEqual(row["closed_at_ts"], t0 + 2 * 3600)

        asyncio.run(_run())

    def test_major2_startup_retry_suppresses_historical_discord_alert_then_dispatches_live_bar(self):
        """Major 2: Retry of startup-observed T+4h suppresses historical Discord alert, while subsequent live bar T+5h dispatches normally."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        t4 = t0 + 4 * 3600
        t5 = t0 + 5 * 3600
        base_1h = [Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(59)]
        bars_1h_startup = base_1h + [
            Candle(ts=t0, open=100, high=101, low=99, close=100),
            Candle(ts=t0 + 3600, open=100, high=101, low=99, close=100),
            Candle(ts=t0 + 2 * 3600, open=100, high=101, low=99, close=100),
            Candle(ts=t0 + 3 * 3600, open=100, high=101, low=99, close=100),
            Candle(ts=t4, open=100, high=100.5, low=75, close=76),  # Historical BB_BREAKOUT_DOWN at T+4h!
        ]
        bars_1h_live = bars_1h_startup + [
            Candle(ts=t5, open=76, high=135, low=75, close=134),    # Live BB_BREAKOUT_UP at T+5h!
        ]
        bars_4h_startup = [Candle(ts=t0 - (59 - i) * 14400, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(59)] + [
            Candle(ts=t0, open=100, high=101, low=99, close=100),
        ]
        bars_4h_recovered = bars_4h_startup + [
            Candle(ts=t4, open=100, high=100.5, low=75, close=76),
        ]

        class _SpyNotifier:
            def __init__(self):
                self.sent = []
            async def dispatch_signal(self, sig):
                self.sent.append((sig.signal_type, sig.ts))

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
                orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                    CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                        "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
                        "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
                    )
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r12_m2.db"))
                    spy = _SpyNotifier()
                    orch._notifier = spy
                    phase = {"step": "startup"}

                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h":
                            return bars_1h_live if phase["step"] == "live" else bars_1h_startup
                        return bars_4h_startup if phase["step"] == "startup" else bars_4h_recovered

                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: (t5 + 60) if phase["step"] == "live" else (t4 + 60)

                    # 1) Startup observes T+4h on 1h without 4h -> holds T+4h in pending batch, zero alerts
                    await orch._init_buffers()
                    self.assertEqual(spy.sent, [])

                    # 2) Retry resolves historical T+4h once 4h arrives -> records signal in history, ZERO Discord dispatch!
                    phase["step"] = "retry"
                    await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)
                    await orig_sleep(0)
                    self.assertEqual(spy.sent, [])
                    hist_sigs = [(s["signal_type"], s["ts"]) for s in orch._recent_signals_by_stream.get(("BTC", "1h"), [])]
                    self.assertTrue(any(st == "BB_BREAKOUT_DOWN" and ts == t4 for st, ts in hist_sigs))

                    # 3) Live bar T+5h (> startup cutoff) -> dispatches Discord alert normally!
                    phase["step"] = "live"
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t5)
                    await orig_sleep(0)
                    self.assertTrue(any(ts == t5 for _, ts in spy.sent))
                finally:
                    CONFIG["assets"] = orig_assets
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                    if orig_wl is None:
                        CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                    else:
                        CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())


class TestRound13AuditFixes(unittest.TestCase):
    """Regression suite for Round 12 Audit findings (1 Blocker, 3 Majors)."""

    def test_blocker1_4h_internal_hole_at_t4_halts_startup_and_recovers_both_tfs_when_t4_arrives(self):
        """Blocker 1: When 4h has [T, T+8h] (missing T+4h) and 1h has up to T+4h, startup halts before T+4h and recomputes both on recovery."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        t4 = t0 + 4 * 3600
        t8 = t0 + 8 * 3600
        bars_1h = [Candle(ts=t0 - (59 - i) * 3600, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(59)] + [
            Candle(ts=t0 + h * 3600, open=112 + h * 0.3, high=113 + h * 0.3, low=111 + h * 0.3, close=112.5 + h * 0.3)
            for h in range(5)  # T .. T+4h
        ]
        bars_4h_base = [Candle(ts=t0 - (59 - i) * 14400, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(59)] + [
            Candle(ts=t0, open=112, high=113, low=111, close=112.5),
        ]
        # Internal hole: has T and T+8h, MISSING T+4h!
        bars_4h_hole = bars_4h_base + [Candle(ts=t8, open=114, high=115, low=113, close=114.5)]
        bars_4h_fixed = bars_4h_base + [
            Candle(ts=t4, open=112.5, high=114, low=112, close=113.7),
            Candle(ts=t8, open=114, high=115, low=113, close=114.5),
        ]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r13_b1.db"))
                    state = {"fixed": False}

                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h":
                            return bars_1h[-limit:]
                        return (bars_4h_fixed if state["fixed"] else bars_4h_hole)[-limit:]

                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t8 + 60

                    await orch._init_buffers()
                    # Both 1h and 4h MUST halt strictly before T+4h (1h at T+3h, 4h at T) and queue T+4h!
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0 + 3 * 3600)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t0)
                    self.assertIn("BTC", orch._pending_simultaneous_batches)
                    self.assertEqual(orch._pending_simultaneous_batches["BTC"][0], t4)

                    # Once T+4h arrives on 4h, BOTH 1h and 4h evaluate T+4h synchronously with valid MTF!
                    state["fixed"] = True
                    res = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t4)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t4)
                    self.assertIsNotNone(res.get("1h"))
                    self.assertIsNotNone(res.get("4h"))
                    self.assertIsNotNone(res["1h"].mtf_agreement)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major1_empty_4h_recovery_respects_limit_and_fetches_full_indicator_window(self):
        """Major 1: When empty 4h recovers and mock strictly enforces `limit`, engine requests >=60 bars so ema_slow/atr/mtf_agreement are populated."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        t4 = t0 + 4 * 3600
        bars_1h = [Candle(ts=t0 - (79 - i) * 3600, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(80)] + [
            Candle(ts=t0 + h * 3600, open=116 + h * 0.3, high=117 + h * 0.3, low=115 + h * 0.3, close=116.5 + h * 0.3)
            for h in range(1, 5)
        ]
        bars_4h_80 = [Candle(ts=t0 - (78 - i) * 14400, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(79)] + [
            Candle(ts=t4, open=116, high=118, low=115, close=117.5),
        ]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r13_m1.db"))
                    state = {"4h_ready": False}
                    requested_4h_limits = []

                    async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h":
                            return bars_1h[-limit:]
                        requested_4h_limits.append(limit)
                        return bars_4h_80[-limit:] if state["4h_ready"] else []

                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t4 + 60

                    await orch._init_buffers()
                    self.assertEqual(len(orch._bufs["BTC"]["4h"]), 0)

                    state["4h_ready"] = True
                    res = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)
                    self.assertGreaterEqual(requested_4h_limits[-1], 60)
                    ind_4h = orch._latest_indicators["BTC"]["4h"]
                    self.assertIsNotNone(ind_4h.get("ema_slow"))
                    self.assertIsNotNone(ind_4h.get("atr"))
                    self.assertIsNotNone(res["1h"].mtf_agreement)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major2_first_live_bar_after_startup_emits_transition_signals_while_startup_stays_silent(self):
        """Major 2: Startup seeds RuleEngine._prev silently (0 Discord alerts), and first live bar emits state-transition signals (EMA_CROSS_UP/RSI/ATR)."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        t1 = t0 + 3600
        # Gentle downtrend so EMA_fast < EMA_slow at t0, then sharp breakout candle at t1 crosses EMA_fast > EMA_slow + RSI overbought + ATR spike!
        hist_1h = [
            Candle(ts=t0 - (59 - i) * 3600, open=120 - i * 0.25, high=120.3 - i * 0.25, low=119.7 - i * 0.25, close=120 - i * 0.25)
            for i in range(60)
        ]
        live_bar = Candle(ts=t1, open=105.0, high=190.0, low=104.5, close=188.0)

        class _SpyNotifier:
            def __init__(self):
                self.sent = []
            async def dispatch_signal(self, sig):
                self.sent.append((sig.signal_type, sig.ts))

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
                orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                    CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                        "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
                        "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
                    )
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r13_m2.db"))
                    spy = _SpyNotifier()
                    orch._notifier = spy
                    phase = {"live": False}

                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        src = hist_1h + ([live_bar] if phase["live"] else [])
                        return src[-limit:]

                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: (t1 + 60) if phase["live"] else (t0 + 60)

                    await orch._init_buffers()
                    await orig_sleep(0)
                    # Startup MUST emit zero Discord alerts, while RuleEngine._prev is already seeded!
                    self.assertEqual(spy.sent, [])
                    self.assertIn("1h", orch._rules._prev.get("BTC", {}))

                    # First live bar MUST emit state-transition signals (not just BB_BREAKOUT_UP)!
                    phase["live"] = True
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    await orig_sleep(0)
                    emitted_types = {st for st, ts in spy.sent if ts == t1}
                    self.assertIn("EMA_CROSS_UP", emitted_types)
                    self.assertIn("RSI_OVERBOUGHT", emitted_types)
                    self.assertIn("ATR_SPIKE", emitted_types)
                finally:
                    CONFIG["assets"] = orig_assets
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                    if orig_wl is None:
                        CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                    else:
                        CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major3_startup_backfill_past_trimmed_advice_never_creates_overlapping_track(self):
        """Major 3: When active track [T..T+4h] closes SL at T+4h during startup backfill while 1h advice is trimmed to T+3h, no overlapping track is created at T+3h."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice, CONFIG

        t0 = 1700006400
        t3 = t0 + 3 * 3600
        t4 = t0 + 4 * 3600
        # Strong uptrend up to T+3h (stays below TP1=133.825 after T+1h fill @132.5), then TP1+BE SL closes at T+4h!
        bars_1h = [Candle(ts=t0 - (59 - i) * 3600, open=100 + i * 0.5, high=101 + i * 0.5, low=99 + i * 0.5, close=100.5 + i * 0.5) for i in range(59)] + [
            Candle(ts=t0, open=130, high=131, low=129, close=130.5),
            Candle(ts=t0 + 3600, open=132.5, high=133.2, low=132.0, close=132.8),
            Candle(ts=t0 + 2 * 3600, open=132.8, high=133.4, low=132.2, close=133.0),
            Candle(ts=t3, open=133.0, high=133.6, low=132.4, close=133.5),
            Candle(ts=t4, open=133.5, high=134.0, low=120.0, close=122.0),  # TP1 (133.825) + BE SL (132.5) hit at T+4h!
        ]
        bars_4h_late = [Candle(ts=t0 - (59 - i) * 14400, open=100 + i * 0.5, high=101 + i * 0.5, low=99 + i * 0.5, close=100.5 + i * 0.5) for i in range(59)] + [
            Candle(ts=t0, open=130, high=131, low=129, close=130.5),
        ]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "r13_m3.db")
                # Pre-existing active track created at T (entry 132.5 at T+1h, TP1+BE SL hit at T+4h)
                tr_pre = SignalOutcomeTracker(db_path=db_path)
                adv_t0 = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=130.5, take_profit_1=131.8)
                tr_pre.maybe_create_track("BTC", "1h", adv_t0, candle_ts=t0)
                del tr_pre

                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return (bars_1h if tf == "1h" else bars_4h_late)[-limit:]
                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t4 + 60

                    await orch._init_buffers()

                    with orch.outcome_tracker._get_connection() as c:
                        rows = c.execute(
                            "SELECT track_id, signal_candle_ts, status, closed_at_ts FROM signal_tracks WHERE asset='BTC' AND timeframe='1h' ORDER BY created_at_ts ASC"
                        ).fetchall()
                    # MUST have ONLY the 1 original track (closed_sl at T+4h), NEVER a second overlapping track at T+3h!
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["signal_candle_ts"], t0)
                    self.assertEqual(rows[0]["status"], TrackStatus.CLOSED_SL.value)
                    self.assertEqual(rows[0]["closed_at_ts"], t4)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())


class TestRound14AuditFixes(unittest.TestCase):
    """Regression suite for Round 13 Audit findings (3 Majors, 1 Code Minor)."""

    def test_major1_partial_5_bar_4h_buffer_merges_full_history_on_retry(self):
        """Major 1: When 4h buffer starts with only 5 bars (<60) and retry fetches 80 bars respecting limit, engine merges full history so ema_slow/atr/mtf_agreement are populated."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        t4 = t0 + 4 * 3600
        bars_1h = [Candle(ts=t0 - (79 - i) * 3600, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(80)] + [
            Candle(ts=t0 + h * 3600, open=116 + h * 0.3, high=117 + h * 0.3, low=115 + h * 0.3, close=116.5 + h * 0.3)
            for h in range(1, 5)
        ]
        bars_4h_80 = [Candle(ts=t0 - (78 - i) * 14400, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(79)] + [
            Candle(ts=t4, open=116, high=118, low=115, close=117.5),
        ]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r14_m1.db"))
                    state = {"full_4h": False}

                    async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h":
                            return bars_1h[-limit:]
                        # Startup gives only 5 bars up to T (missing T+4h and missing deep history); retry gives full 80 bars!
                        if not state["full_4h"]:
                            return bars_4h_80[-6:-1]  # 5 bars ending at T
                        return bars_4h_80[-limit:]

                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t4 + 60

                    await orch._init_buffers()
                    self.assertEqual(len(orch._bufs["BTC"]["4h"]), 5)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t0)

                    # Retry with full 80-bar history -> buffer MUST merge older bars (>=60), compute ema_slow/atr & MTF!
                    state["full_4h"] = True
                    res = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)
                    self.assertGreaterEqual(len(orch._bufs["BTC"]["4h"]), 60)
                    ind_4h = orch._latest_indicators["BTC"]["4h"]
                    self.assertIsNotNone(ind_4h.get("ema_slow"))
                    self.assertIsNotNone(ind_4h.get("atr"))
                    self.assertIsNotNone(res["1h"].mtf_agreement)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major2_startup_never_inserts_retroactive_track_before_later_closed_track(self):
        """Major 2: If DB already holds a closed track at [T+4h..T+5h] and startup trims 1h advice back to T+3h, no retroactive track is created at T+3h."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice, CONFIG

        t0 = 1700006400
        t3 = t0 + 3 * 3600
        t4 = t0 + 4 * 3600
        t5 = t0 + 5 * 3600

        bars_1h = [Candle(ts=t0 - (59 - i) * 3600, open=100 + i * 0.5, high=101 + i * 0.5, low=99 + i * 0.5, close=100.5 + i * 0.5) for i in range(59)] + [
            Candle(ts=t0, open=130, high=131, low=129, close=130.5),
            Candle(ts=t0 + 3600, open=130.5, high=132, low=130, close=131.5),
            Candle(ts=t0 + 2 * 3600, open=131.5, high=133, low=131, close=132.5),
            Candle(ts=t3, open=132.5, high=134, low=132, close=133.5),
            Candle(ts=t4, open=133.5, high=135, low=133, close=134.5),
        ]
        bars_4h_late = [Candle(ts=t0 - (59 - i) * 14400, open=100 + i * 0.5, high=101 + i * 0.5, low=99 + i * 0.5, close=100.5 + i * 0.5) for i in range(59)] + [
            Candle(ts=t0, open=130, high=131, low=129, close=130.5),
        ]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "r14_m2.db")
                # Pre-existing CLOSED track starting at T+4h (filled T+5h, closed TP3 at T+6h)
                tr_pre = SignalOutcomeTracker(db_path=db_path)
                adv_t4 = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=134.5, take_profit_1=135.8)
                tr_pre.maybe_create_track("BTC", "1h", adv_t4, candle_ts=t4)
                tr_pre.process_closed_candle("BTC", "1h", Candle(ts=t5, open=134.5, high=135.0, low=134.0, close=134.5))
                tr_pre.process_closed_candle("BTC", "1h", Candle(ts=t5 + 3600, open=134.5, high=145.0, low=134.0, close=142.0))
                del tr_pre

                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return (bars_1h if tf == "1h" else bars_4h_late)[-limit:]
                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t4 + 60

                    await orch._init_buffers()

                    with orch.outcome_tracker._get_connection() as c:
                        rows = c.execute(
                            "SELECT signal_candle_ts, status FROM signal_tracks WHERE asset='BTC' AND timeframe='1h' ORDER BY created_at_ts ASC"
                        ).fetchall()
                    # MUST contain ONLY the original T+4h track, NEVER a retroactive track at T+3h!
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["signal_candle_ts"], t4)
                    self.assertEqual(rows[0]["status"], TrackStatus.CLOSED_TP3.value)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major3_partial_tp_on_expiry_bar_consistent_for_open_and_intrabar_on_1h_and_4h(self):
        """Major 3 (X5-DCA): Partial TP1 hit at bar 72 (1h) / 18 (4h) keeps PARTIAL_TP1 with identical Breakeven SL & net PnL for open vs intrabar."""
        from engine import SignalOutcomeTracker, TrackStatus, TradeAdvice

        for tf, expiry_bars, step_sec in (("1h", 72, 3600), ("4h", 18, 14400)):
            with tempfile.TemporaryDirectory() as tmp_dir:
                t0 = 1700006400
                adv = TradeAdvice(
                    action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                    entry_price=100.0, take_profit_1=101.0,
                )
                # Track A: TP1 hit at candle.open=101.2 on bar 72/18; Track B: TP1 hit intrabar (open=100.8, high=101.2)
                # Use isolated trackers so both start from identical compounding equity=100.0
                results = []
                for asset_tag, exp_open in (("OPEN_TP", 101.2), ("INTRA_TP", 100.8)):
                    tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, f"r14_m3_{tf}_{asset_tag}.db"))
                    tracker.maybe_create_track(asset_tag, tf, adv, candle_ts=t0)
                    tracker.process_closed_candle(asset_tag, tf, Candle(ts=t0 + step_sec, open=100, high=100.5, low=99.5, close=100.2))
                    for b in range(1, expiry_bars):
                        tracker.process_closed_candle(
                            asset_tag, tf,
                            Candle(ts=t0 + (b + 1) * step_sec, open=100.2, high=100.8, low=99.5, close=100.3),
                        )
                    res = tracker.process_closed_candle(
                        asset_tag, tf,
                        Candle(ts=t0 + (expiry_bars + 1) * step_sec, open=exp_open, high=101.2, low=100.2, close=101.1),
                    )
                    self.assertEqual(res.status, TrackStatus.PARTIAL_TP1.value, f"{tf} {asset_tag} should stay partial_tp1")
                    self.assertTrue(res.sl_active)
                    self.assertAlmostEqual(res.sl_price, 100.0, places=4)
                    results.append(round(res.net_pnl_usdt, 6))
                self.assertEqual(results[0], results[1])

    def test_minor1_replay_after_sqlite_failure_never_re_dispatches_already_delivered_signal(self):
        """Minor 1: After a live bar dispatches BB_BREAKOUT_UP and SQLite write fails, retrying the same bar does NOT re-send the delivered alert."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker

        t0 = 1700006400
        t1 = t0 + 3600
        hist = [Candle(ts=t0 - (59 - i) * 3600, open=100, high=101, low=99, close=100) for i in range(60)]
        breakout = Candle(ts=t1, open=100, high=140, low=99, close=138)

        class _SpyNotifier:
            def __init__(self):
                self.sent = []
            async def dispatch_signal(self, sig):
                self.sent.append((sig.signal_type, sig.ts))
                return True

        async def _run():
            orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
            orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
            CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
                "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
            )
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    orch = IndicatorOrchestrator()
                    tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r14_min1.db"))
                    orch.outcome_tracker = tracker
                    spy = _SpyNotifier()
                    orch._notifier = spy
                    buf = CircularBuffer(300, "BTC", "1h")
                    for c in hist: buf.push(c)
                    orch._bufs["BTC"] = {"1h": buf}
                    orch._last_processed_close_ts[("BTC", "1h")] = t0
                    orch._seed_rules_from_buffer("BTC", "1h", buf)

                    async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        return [breakout]
                    orch._fetch = _mock_fetch

                    # Poll 1: Discord succeeds, but SQLite write fails -> checkpoint stays at t0
                    orig_save = tracker._save_track
                    tracker._save_track = lambda *a, **kw: False
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    await asyncio.sleep(0)
                    first_bb_count = sum(1 for st, ts in spy.sent if st == "BB_BREAKOUT_UP" and ts == t1)
                    self.assertEqual(first_bb_count, 1)

                    # Poll 2: SQLite recovers and replays t1 -> BB_BREAKOUT_UP MUST NOT be dispatched a second time!
                    tracker._save_track = orig_save
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    await asyncio.sleep(0)
                    second_bb_count = sum(1 for st, ts in spy.sent if st == "BB_BREAKOUT_UP" and ts == t1)
                    self.assertEqual(second_bb_count, 1)
            finally:
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                if orig_wl is None:
                    CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                else:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl

        asyncio.run(_run())


class TestRound15AuditFixes(unittest.TestCase):
    """Regression suite for Round 14 Audit findings (1 Major, 2 Code Minors)."""

    def test_major1_sparse_5_bar_buffer_same_bottom_merges_internal_history_on_retry(self):
        """Major 1: When 4h starts with 5 sparse bars whose earliest ts equals the full 80-bar bottom, retry merges all 75 internal bars so ema_slow/atr/mtf_agreement populate."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        t4 = t0 + 4 * 3600
        bars_1h_full = [Candle(ts=t0 - (79 - i) * 3600, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(80)] + [
            Candle(ts=t0 + h * 3600, open=116 + h * 0.3, high=117 + h * 0.3, low=115 + h * 0.3, close=116.5 + h * 0.3)
            for h in range(1, 5)
        ]
        bars_4h_80 = [Candle(ts=t0 - (78 - i) * 14400, open=100 + i * 0.2, high=101 + i * 0.2, low=99 + i * 0.2, close=100 + i * 0.2) for i in range(79)] + [
            Candle(ts=t4, open=116, high=118, low=115, close=117.5),
        ]
        # Sparse 5 bars sharing the exact SAME bottom as bars_4h_80[0] and 4 contiguous tail bars ending at t0 (missing bars 1..74 internally!)
        sparse_4h_5 = [bars_4h_80[0], bars_4h_80[75], bars_4h_80[76], bars_4h_80[77], bars_4h_80[78]]
        bars_1h_init = bars_1h_full[-20:]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r15_m1.db"))
                    state = {"full": False}

                    async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h":
                            return (bars_1h_full if state["full"] else bars_1h_init)[-limit:]
                        return bars_4h_80[-limit:] if state["full"] else sparse_4h_5

                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t4 + 60

                    await orch._init_buffers()
                    self.assertEqual(len(orch._bufs["BTC"]["4h"]), 5)
                    self.assertEqual(orch._bufs["BTC"]["4h"]._buf[0].ts, bars_4h_80[0].ts)

                    # Retry delivers full 80 bars with same bottom -> MUST fill internal holes to 80 bars!
                    state["full"] = True
                    res = await orch._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t4)
                    self.assertEqual(len(orch._bufs["BTC"]["4h"]), 80)
                    ind_4h = orch._latest_indicators["BTC"]["4h"]
                    self.assertIsNotNone(ind_4h.get("ema_slow"))
                    self.assertIsNotNone(ind_4h.get("atr"))
                    self.assertIsNotNone(res["1h"].mtf_agreement)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_minor1_sqlite_failure_holds_checkpoint_dedups_delivered_and_retries_failed_signal(self):
        """Minor 1: With an active track causing real SQLite write failure, checkpoint stays held, delivered BB_BREAKOUT_UP is sent once, and failed EMA_CROSS_UP is retried on replay."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice

        t0 = 1700006400
        t1 = t0 + 3600
        hist = [
            Candle(ts=t0 - (59 - i) * 3600, open=120 - i * 0.25, high=120.3 - i * 0.25, low=119.7 - i * 0.25, close=120 - i * 0.25)
            for i in range(60)
        ]
        breakout = Candle(ts=t1, open=105.0, high=190.0, low=104.5, close=188.0)  # Emits both BB_BREAKOUT_UP & EMA_CROSS_UP!

        class _SelectiveNotifier:
            def __init__(self):
                self.attempts = []
                self.fail_ema_once = True
            async def dispatch_signal(self, sig):
                self.attempts.append((sig.signal_type, sig.ts))
                if sig.signal_type == "EMA_CROSS_UP" and self.fail_ema_once:
                    self.fail_ema_once = False
                    return False  # Simulate transient delivery failure
                return True

        async def _run():
            orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
            orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
            CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
                "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
            )
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    orch = IndicatorOrchestrator()
                    tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r15_min1.db"))
                    orch.outcome_tracker = tracker
                    spy = _SelectiveNotifier()
                    orch._notifier = spy

                    buf = CircularBuffer(300, "BTC", "1h")
                    for c in hist: buf.push(c)
                    orch._bufs["BTC"] = {"1h": buf}
                    orch._last_processed_close_ts[("BTC", "1h")] = t0
                    orch._seed_rules_from_buffer("BTC", "1h", buf)

                    # Create a REAL active track so process_closed_candle calls _save_track and triggers _stream_write_failed!
                    adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=105.0, stop_loss=95.0, take_profit_1=250.0)
                    tracker.maybe_create_track("BTC", "1h", adv, candle_ts=t0)

                    async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        return [breakout]
                    orch._fetch = _mock_fetch

                    # Poll 1: SQLite write fails -> checkpoint MUST stay at t0; BB_BREAKOUT_UP succeeds, EMA_CROSS_UP fails once!
                    orig_save = tracker._save_track
                    tracker._save_track = lambda *a, **kw: False
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    await asyncio.sleep(0)
                    self.assertTrue(tracker._stream_write_failed.get(("BTC", "1h")))
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0)
                    self.assertEqual(sum(1 for st, ts in spy.attempts if st == "BB_BREAKOUT_UP" and ts == t1), 1)
                    self.assertEqual(sum(1 for st, ts in spy.attempts if st == "EMA_CROSS_UP" and ts == t1), 1)

                    # Poll 2: SQLite recovers and replays t1 -> checkpoint advances to t1,
                    # BB_BREAKOUT_UP stays at 1 (deduped), EMA_CROSS_UP retries to 2 (succeeds)!
                    tracker._save_track = orig_save
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    await asyncio.sleep(0)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t1)
                    self.assertEqual(sum(1 for st, ts in spy.attempts if st == "BB_BREAKOUT_UP" and ts == t1), 1)
                    self.assertEqual(sum(1 for st, ts in spy.attempts if st == "EMA_CROSS_UP" and ts == t1), 2)
            finally:
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                if orig_wl is None:
                    CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                else:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl

        asyncio.run(_run())

    def test_minor2_market_order_fills_at_open_identically_in_live_and_backfill_even_if_end_advice_invalidated(self):
        """Minor 2: Market order ('now') fills at next candle's open BEFORE end-of-bar advice validity is checked, matching backfill path."""
        from engine import SignalOutcomeTracker, TrackStatus, TradeAdvice, AdviceValidityStatus

        t0 = 1700006400
        t1 = t0 + 3600
        next_bar = Candle(ts=t1, open=102.0, high=104.0, low=101.0, close=103.0)
        adv_buy = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, stop_loss=95.0, take_profit_1=120.0)
        adv_inv = TradeAdvice(action="WAIT", confidence="Thấp", confidence_score=1)
        adv_inv.validity = {"status": AdviceValidityStatus.INVALIDATED.value}

        with tempfile.TemporaryDirectory() as tmp_dir:
            # Path A: Live process_closed_candle with explicit INVALIDATED end-of-bar advice
            tr_live = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "live_mkt.db"))
            tr_live.maybe_create_track("BTC", "1h", adv_buy, candle_ts=t0)
            res_live = tr_live.process_closed_candle("BTC", "1h", next_bar, latest_advice=adv_inv)

            # Path B: Restart backfill (latest_advice=None)
            tr_back = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "back_mkt.db"))
            tr_back.maybe_create_track("BTC", "1h", adv_buy, candle_ts=t0)
            tr_back.backfill_active_tracks("BTC", "1h", [next_bar])
            res_back = tr_back._active_tracks["BTC_1h"]

            self.assertEqual(res_live.status, TrackStatus.OPEN.value)
            self.assertEqual(res_back.status, TrackStatus.OPEN.value)
            self.assertAlmostEqual(res_live.actual_entry, 102.0, places=2)
            self.assertAlmostEqual(res_back.actual_entry, 102.0, places=2)


class TestRound16AuditFixes(unittest.TestCase):
    """Regression suite for Round 15 Audit findings (2 Majors)."""

    def test_major1_buffer_with_60_plus_bars_merges_missing_internal_bar_and_matches_full_snapshot(self):
        """Major 1: When 1h buffer already has 60 bars missing T-2h and joint poll returns T-2h in 5-bar window, buffer merges T-2h and matches full-history EMA50 & ATR at T."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400  # Simultaneous 1h/4h close T
        # Full 62-bar 1h history up to T, with a distinct spike bar at T-2h so missing it changes EMA50 & ATR sharply!
        full_1h = []
        for i in range(62):
            ts_i = t0 - (61 - i) * 3600
            if ts_i == t0 - 2 * 3600:
                full_1h.append(Candle(ts=ts_i, open=100.0, high=180.0, low=99.0, close=175.0))
            else:
                full_1h.append(Candle(ts=ts_i, open=100.0, high=101.0, low=99.0, close=100.0))

        full_4h = [
            Candle(ts=t0 - (60 - i) * 14400, open=100.0, high=101.0, low=99.0, close=100.0)
            for i in range(61)
        ]

        # Startup 1h has 60 bars (T-61h .. T-1h) MISSING T-2h!
        startup_1h_missing_t_minus_2 = [c for c in full_1h[:-1] if c.ts != t0 - 2 * 3600]
        self.assertEqual(len(startup_1h_missing_t_minus_2), 60)
        startup_4h = full_4h[:-1]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    # Reference orchestrator with COMPLETE 1h history from startup
                    orch_ref = IndicatorOrchestrator()
                    orch_ref.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r16_ref.db"))
                    phase_ref = {"poll": False}
                    async def _fetch_ref(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h":
                            return (full_1h if phase_ref["poll"] else full_1h[:-1])[-limit:]
                        return (full_4h if phase_ref["poll"] else startup_4h)[-limit:]
                    orch_ref._fetch = _fetch_ref
                    orch_ref._effective_observed_ts = lambda cfg, now_ts=None: (t0 + 60) if phase_ref["poll"] else (t0 - 3500)
                    await orch_ref._init_buffers()
                    phase_ref["poll"] = True
                    await orch_ref._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)
                    ref_ind = orch_ref._latest_indicators["BTC"]["1h"]

                    # Test orchestrator starting with 60 bars missing T-2h, then receiving T-2h inside 5-bar poll window!
                    orch_gap = IndicatorOrchestrator()
                    orch_gap.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r16_gap.db"))
                    phase_gap = {"poll": False}
                    async def _fetch_gap(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h":
                            return (full_1h[-limit:] if phase_gap["poll"] else startup_1h_missing_t_minus_2[-limit:])
                        return (full_4h if phase_gap["poll"] else startup_4h)[-limit:]
                    orch_gap._fetch = _fetch_gap
                    orch_gap._effective_observed_ts = lambda cfg, now_ts=None: (t0 + 60) if phase_gap["poll"] else (t0 - 3500)
                    await orch_gap._init_buffers()
                    self.assertEqual(len(orch_gap._bufs["BTC"]["1h"]), 60)
                    self.assertNotIn(t0 - 2 * 3600, [c.ts for c in orch_gap._bufs["BTC"]["1h"]._buf])

                    phase_gap["poll"] = True
                    await orch_gap._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)
                    gap_ind = orch_gap._latest_indicators["BTC"]["1h"]

                    self.assertIn(t0 - 2 * 3600, [c.ts for c in orch_gap._bufs["BTC"]["1h"]._buf])
                    self.assertAlmostEqual(gap_ind["ema_slow"], ref_ind["ema_slow"], places=4)
                    self.assertAlmostEqual(gap_ind["atr"], ref_ind["atr"], places=4)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major2_cooldown_suppressed_signals_never_accumulate_in_retry_queue_over_1000_bars(self):
        """Major 2: Over 1000 bars with real console DiscordNotifier & default cooldown blocking 2nd signal per bar, retry queue stays empty (0) instead of leaking 1000 entries."""
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal

        async def _run():
            orch = IndicatorOrchestrator()
            # Real DiscordNotifier in console mode with default 15-min cooldown
            orch._notifier = DiscordNotifier("")

            base_ts = 1700000000
            for i in range(1000):
                ts_i = base_ts + i * 3600
                # Two signals on the same bar/stream -> 1st delivered, 2nd suppressed by stream cooldown!
                s1 = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="sig1", price=100.0, ts=ts_i)
                s2 = Signal(asset="BTC", timeframe="1h", signal_type="ATR_SPIKE", message="sig2", price=100.0, ts=ts_i)
                await orch._dispatch_signal_once(s1, ("BTC", "1h", s1.signal_type, ts_i))
                await orch._dispatch_signal_once(s2, ("BTC", "1h", s2.signal_type, ts_i))
                orch._prune_retry_queue_for_stream("BTC", "1h", ts_i)

            # Policy-suppressed signals MUST NOT accumulate in retry queue!
            self.assertEqual(len(orch._pending_retry_by_candle), 0)
            self.assertLessEqual(len(orch._notifier.alert_history), 200)

        orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
        orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
        CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
        CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
            "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
            "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
        )
        try:
            asyncio.run(_run())
        finally:
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
            if orig_wl is None:
                CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
            else:
                CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl


class TestRound17AuditFixes(unittest.TestCase):
    """Regression suite for Round 16 Audit findings (3 Majors)."""

    def test_major1_ohlcv_correction_on_same_timestamp_updates_buffer_and_snapshot_on_poll_and_reload(self):
        """Major 1: When source revises OHLCV (close 100 -> 150) on an existing timestamp, BOTH poll and hot-reload update buffer & indicator snapshot."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        hist = [Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(60)]
        revised = list(hist[:-1]) + [Candle(ts=t0, open=100.0, high=155.0, low=99.0, close=150.0)]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    # Path A: Live poll with revised close on same timestamp t0
                    orch1 = IndicatorOrchestrator()
                    orch1.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r17_m1a.db"))
                    state1 = {"rev": False}
                    async def _fetch1(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return (revised if state1["rev"] else hist)[-limit:]
                    orch1._fetch = _fetch1
                    orch1._effective_observed_ts = lambda cfg, now_ts=None: t0 + 60
                    await orch1._init_buffers()
                    self.assertAlmostEqual(orch1._latest_indicators["BTC"]["1h"]["close"], 100.0, places=2)

                    state1["rev"] = True
                    await orch1._process_asset_close("BTC", ["1h"], target_close_ts=t0)
                    self.assertAlmostEqual(orch1._bufs["BTC"]["1h"].latest.close, 150.0, places=2)
                    self.assertAlmostEqual(orch1._latest_indicators["BTC"]["1h"]["close"], 150.0, places=2)

                    # Path B: Hot-reload with revised close on same timestamp t0
                    orch2 = IndicatorOrchestrator()
                    orch2.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r17_m1b.db"))
                    state2 = {"rev": False}
                    async def _fetch2(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return (revised if state2["rev"] else hist)[-limit:]
                    orch2._fetch = _fetch2
                    orch2._effective_observed_ts = lambda cfg, now_ts=None: t0 + 60
                    await orch2._init_buffers()
                    self.assertAlmostEqual(orch2._latest_indicators["BTC"]["1h"]["close"], 100.0, places=2)

                    state2["rev"] = True
                    await orch2.reload_asset_buffers(["BTC"])
                    self.assertAlmostEqual(orch2._bufs["BTC"]["1h"].latest.close, 150.0, places=2)
                    self.assertAlmostEqual(orch2._latest_indicators["BTC"]["1h"]["close"], 150.0, places=2)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major2_gap_fill_clears_obsolete_conflict_signal_and_matches_full_history_decision(self):
        """Major 2: After merging a late-arriving bar that invalidates an obsolete BB_BREAKOUT_DOWN at T-1h, signal history & advice at T match full history (no stale WAIT)."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        # Build full 62-bar series where T-3h (non-4h bar) had close=130 (widening BB std so T-1h close=96.5 is NOT a BB_BREAKOUT_DOWN),
        # whereas without T-3h BB is super tight around 100 so T-1h falsely triggers BB_BREAKOUT_DOWN!
        full_1h = []
        for i in range(62):
            ts_i = t0 - (61 - i) * 3600
            if ts_i == t0 - 3 * 3600:
                full_1h.append(Candle(ts=ts_i, open=100.0, high=132.0, low=99.0, close=130.0))  # Widens BB close std
            elif ts_i == t0 - 3600:
                full_1h.append(Candle(ts=ts_i, open=100.0, high=100.5, low=96.0, close=96.5))  # Only breaks tight BB!
            elif ts_i == t0:
                full_1h.append(Candle(ts=ts_i, open=96.5, high=106.0, low=96.0, close=105.0))
            else:
                full_1h.append(Candle(ts=ts_i, open=100.0, high=100.2, low=99.8, close=100.0))

        full_4h = [Candle(ts=t0 - (60 - i) * 14400, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(61)]
        startup_1h_missing_t3 = [c for c in full_1h[:-1] if c.ts != t0 - 3 * 3600]

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h", "4h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    # Reference: full history from startup
                    o_ref = IndicatorOrchestrator()
                    o_ref.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r17_m2_ref.db"))
                    p_ref = {"poll": False}
                    async def _f_ref(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h": return (full_1h if p_ref["poll"] else full_1h[:-1])[-limit:]
                        return (full_4h if p_ref["poll"] else full_4h[:-1])[-limit:]
                    o_ref._fetch = _f_ref
                    o_ref._effective_observed_ts = lambda cfg, now_ts=None: (t0 + 60) if p_ref["poll"] else (t0 - 3500)
                    await o_ref._init_buffers()
                    p_ref["poll"] = True
                    res_ref = await o_ref._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)

                    # Gap-fill path: starts missing T-4h (so T-1h records spurious BB_BREAKOUT_DOWN), then T-4h arrives in poll window!
                    o_gap = IndicatorOrchestrator()
                    o_gap.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r17_m2_gap.db"))
                    p_gap = {"poll": False}
                    async def _f_gap(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        if tf == "1h": return (full_1h[-limit:] if p_gap["poll"] else startup_1h_missing_t3[-limit:])
                        return (full_4h if p_gap["poll"] else full_4h[:-1])[-limit:]
                    o_gap._fetch = _f_gap
                    o_gap._effective_observed_ts = lambda cfg, now_ts=None: (t0 + 60) if p_gap["poll"] else (t0 - 3500)
                    await o_gap._init_buffers()
                    # Confirm spurious BB_BREAKOUT_DOWN existed before gap fill
                    pre_sigs = [(s["signal_type"], s["ts"]) for s in o_gap._recent_signals_by_stream.get(("BTC", "1h"), [])]
                    self.assertTrue(any(st == "BB_BREAKOUT_DOWN" and ts == t0 - 3600 for st, ts in pre_sigs))

                    p_gap["poll"] = True
                    res_gap = await o_gap._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t0)

                    # After gap fill, obsolete BB_BREAKOUT_DOWN MUST be cleared and advice MUST match reference!
                    post_sigs_ref = [(s["signal_type"], s["ts"]) for s in o_ref._recent_signals_by_stream.get(("BTC", "1h"), [])]
                    post_sigs_gap = [(s["signal_type"], s["ts"]) for s in o_gap._recent_signals_by_stream.get(("BTC", "1h"), [])]
                    self.assertEqual(post_sigs_gap, post_sigs_ref)
                    self.assertEqual(res_gap["1h"].action, res_ref["1h"].action)
                    self.assertEqual(res_gap["1h"].confidence_score, res_ref["1h"].confidence_score)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major3_inflight_duplicate_never_blocks_retry_on_failure_and_prevents_double_send_on_success(self):
        """Major 3: Duplicate call while first HTTP send is in-flight does not double-send on success AND does not lock out retry if first send fails."""
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal

        async def _run():
            # Case A: First send is in-flight, duplicate arrives, first send FAILS -> replay MUST retry send (count == 2)!
            orch_fail = IndicatorOrchestrator()
            notifier_fail = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc")
            orch_fail._notifier = notifier_fail
            gate_fail = asyncio.Event()
            send_calls_fail = {"n": 0}

            async def _slow_fail_then_ok(msg):
                send_calls_fail["n"] += 1
                if send_calls_fail["n"] == 1:
                    await gate_fail.wait()
                    return False
                return True

            notifier_fail.send = _slow_fail_then_ok
            sig = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="test", price=100.0, ts=1700006400)
            key = ("BTC", "1h", "BB_BREAKOUT_UP", 1700006400)

            t1 = asyncio.create_task(orch_fail._dispatch_signal_once(sig, key))
            await asyncio.sleep(0)  # t1 is now awaiting gate_fail (in-flight)
            t2 = asyncio.create_task(orch_fail._dispatch_signal_once(sig, key))
            await t2  # Duplicate while t1 is in-flight MUST NOT lock key as delivered
            gate_fail.set()
            await t1
            self.assertEqual(send_calls_fail["n"], 1)
            self.assertNotIn(key, orch_fail._delivered_signal_keys)
            self.assertIn(("BTC", "1h", 1700006400), orch_fail._pending_retry_by_candle)

            # Replay after first failure -> retries send() and succeeds (count == 2)!
            await orch_fail._dispatch_signal_once(sig, key)
            self.assertEqual(send_calls_fail["n"], 2)
            self.assertIn(key, orch_fail._delivered_signal_keys)

            # Case B: First send is in-flight, duplicate arrives, first send SUCCEEDS -> replay does NOT double-send (count == 1)!
            orch_ok = IndicatorOrchestrator()
            notifier_ok = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc")
            orch_ok._notifier = notifier_ok
            gate_ok = asyncio.Event()
            send_calls_ok = {"n": 0}

            async def _slow_ok(msg):
                send_calls_ok["n"] += 1
                await gate_ok.wait()
                return True

            notifier_ok.send = _slow_ok
            t3 = asyncio.create_task(orch_ok._dispatch_signal_once(sig, key))
            await asyncio.sleep(0)
            t4 = asyncio.create_task(orch_ok._dispatch_signal_once(sig, key))
            await t4
            gate_ok.set()
            await t3
            await orch_ok._dispatch_signal_once(sig, key)
            self.assertEqual(send_calls_ok["n"], 1)
            self.assertIn(key, orch_ok._delivered_signal_keys)

        orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
        orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
        CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
        CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
            "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
            "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
        )
        try:
            asyncio.run(_run())
        finally:
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
            if orig_wl is None:
                CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
            else:
                CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl


class TestRound18AuditFixes(unittest.TestCase):
    """Regression suite for Round 17 Audit findings (2 Majors)."""

    def test_major1_poll_ohlcv_correction_republishes_advice_matching_hot_reload(self):
        """Major 1: Same-timestamp OHLCV correction via poll republishes advice (not stale cache) and matches hot-reload payload."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, CONFIG

        t0 = 1700006400
        hist = [
            Candle(ts=t0 - (59 - i) * 3600, open=100.0 + i * 0.5, high=101.0 + i * 0.5, low=99.5 + i * 0.5, close=100.5 + i * 0.5)
            for i in range(60)
        ]
        revised = list(hist[:-1]) + [Candle(ts=t0, open=129.5, high=130.0, low=90.0, close=95.0)]

        async def _make(tmp_dir, name):
            orch = IndicatorOrchestrator()
            orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, name))
            state = {"rev": False}

            async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                return (revised if state["rev"] else hist)[-limit:]

            orch._fetch = _fetch
            orch._effective_observed_ts = lambda cfg, now_ts=None: t0 + 60
            await orch._init_buffers()
            return orch, state

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = CONFIG["assets"]
                orig_sleep = asyncio.sleep
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}
                    async def _no_sleep(_): return None
                    asyncio.sleep = _no_sleep

                    o_poll, st_poll = await _make(tmp_dir, "r18_m1_poll.db")
                    before = o_poll._latest_advice["BTC"]["1h"]
                    st_poll["rev"] = True
                    await o_poll._process_asset_close("BTC", ["1h"], target_close_ts=t0)
                    after_poll = o_poll._latest_advice["BTC"]["1h"]
                    self.assertIsNot(after_poll, before)

                    o_reload, st_reload = await _make(tmp_dir, "r18_m1_reload.db")
                    st_reload["rev"] = True
                    await o_reload.reload_asset_buffers(["BTC"])
                    after_reload = o_reload._latest_advice["BTC"]["1h"]

                    self.assertEqual(after_poll.action, after_reload.action)
                    self.assertEqual(after_poll.confidence_score, after_reload.confidence_score)
                    self.assertEqual(after_poll.entry_type, after_reload.entry_type)
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_major2_429_over_budget_retried_after_retry_after_window_independent_of_checkpoint(self):
        """Major 2: HTTP 429 with retry_after=65 is NOT resent early and IS resent via poll flush after the window, regardless of checkpoint."""
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal

        class _Resp:
            def __init__(self, status, body, headers=None):
                self.status = status
                self._body = body
                self.headers = headers or {}
            async def json(self, content_type=None):
                return self._body
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False

        class _Sess:
            closed = False
            def __init__(self, responses):
                self._responses = list(responses)
                self.calls = 0
            def post(self, *args, **kwargs):
                self.calls += 1
                return self._responses.pop(0)

        async def _run():
            orch = IndicatorOrchestrator()
            notifier = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc")
            sess = _Sess([_Resp(429, {"retry_after": 65.0}), _Resp(204, {})])
            notifier._session = sess
            orch._notifier = notifier
            sig = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="x", price=100.0, ts=1700006400)
            key = ("BTC", "1h", "BB_BREAKOUT_UP", 1700006400)
            base = 1_800_000_000.0

            with patch("engine.time.time", return_value=base):
                await orch._dispatch_signal_once(sig, key)
            self.assertEqual(sess.calls, 1)
            self.assertIn(key, orch._deferred_retries)

            # Candle checkpoint advances (queue pruning) -> deferred retry must survive
            orch._prune_retry_queue_for_stream("BTC", "1h", 1700006400 + 3600)

            # Too early (30s < 65s): no resend
            with patch("engine.time.time", return_value=base + 30):
                orch._flush_deferred_retries()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            self.assertEqual(sess.calls, 1)

            # After window (70s >= 65s): resend succeeds and clears deferred entry
            with patch("engine.time.time", return_value=base + 70):
                orch._flush_deferred_retries()
                for _ in range(5):
                    await asyncio.sleep(0)
            self.assertEqual(sess.calls, 2)
            self.assertIn(key, orch._delivered_signal_keys)
            self.assertNotIn(key, orch._deferred_retries)

        orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
        orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
        CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
        CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
            "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
            "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
        )
        try:
            asyncio.run(_run())
        finally:
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
            if orig_wl is None:
                CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
            else:
                CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl


class TestRound19AuditFixes(unittest.TestCase):
    """Regression suite for Round 18 Audit findings (2 Majors + 1 Minor)."""

    @staticmethod
    def _make_mock_http_classes():
        class _Resp:
            def __init__(self, status, body, headers=None):
                self.status = status
                self._body = body
                self.headers = headers or {}

            async def json(self, content_type=None):
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Sess:
            closed = False

            def __init__(self, responses, clock_fn=None):
                self._responses = list(responses)
                self._clock_fn = clock_fn
                self.calls = 0
                self.call_times = []

            def post(self, *args, **kwargs):
                self.calls += 1
                if self._clock_fn is not None:
                    self.call_times.append(self._clock_fn())
                return self._responses.pop(0)

            async def close(self):
                self.closed = True

        return _Resp, _Sess

    @staticmethod
    def _build_1h_history(t0: int, count: int = 60):
        return [
            Candle(
                ts=t0 - (count - 1 - i) * 3600,
                open=100.0 + i * 0.2,
                high=101.0 + i * 0.2,
                low=99.5 + i * 0.2,
                close=100.5 + i * 0.2,
            )
            for i in range(count)
        ]

    def test_round19_major1a_candle_replay_after_tracker_failure_respects_retry_after(self):
        """Major 1a: Replay through _process_asset_close after tracker failure must NOT resend before retry_after due_ts."""
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal, CONFIG

        _Resp, _Sess = self._make_mock_http_classes()
        t0 = 1700006400
        t1 = t0 + 3600
        hist = self._build_1h_history(t0, 60)
        new_bar = Candle(ts=t1, open=112.0, high=115.0, low=111.0, close=114.0)

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
            orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            orig_sleep = asyncio.sleep
            base = 1_800_000_000.0
            now_box = [base]

            try:
                CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                    "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
                    "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
                )

                async def _fast_sleep(_):
                    await orig_sleep(0)

                asyncio.sleep = _fast_sleep

                orch = IndicatorOrchestrator()
                orch.outcome_tracker = None
                sess = _Sess([_Resp(429, {"retry_after": 65.0}), _Resp(204, {})], clock_fn=lambda: now_box[0])
                notifier = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc")
                notifier._session = sess
                orch._notifier = notifier

                feed = {"bars": hist, "obs": t0 + 60}

                async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                    return feed["bars"][-limit:]

                orch._fetch = _fetch
                orch._effective_observed_ts = lambda cfg, now_ts=None: feed["obs"]
                await orch._init_buffers()

                sig_t1 = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="alert-t1", price=114.0, ts=t1)
                orch._rules.evaluate = lambda ind: [Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="alert-t1", price=114.0, ts=t1)] if int(ind.get("ts", 0)) == t1 else []
                fail_track = {"flag": True}

                class _FlakyTracker:
                    _active_tracks = {}
                    _stream_write_failed = {}
                    _stream_create_status = {}
                    last_backfill_ok = True

                    def backfill_active_tracks(self, *args, **kwargs):
                        return None

                    def process_closed_candle(self, asset, timeframe, candle, latest_advice):
                        self._stream_write_failed[(asset, timeframe)] = fail_track["flag"]

                    def maybe_create_track(self, *args, **kwargs):
                        return None

                orch.outcome_tracker = _FlakyTracker()
                feed["bars"] = hist + [new_bar]
                feed["obs"] = t1 + 60
                now_box[0] = base

                with patch("engine.time.time", side_effect=lambda: now_box[0]):
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    for _ in range(5):
                        await orig_sleep(0)
                    self.assertEqual(sess.calls, 1)
                    self.assertLess(orch._last_processed_close_ts.get(("BTC", "1h"), 0), t1)

                    now_box[0] = base + 30.0
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    for _ in range(5):
                        await orig_sleep(0)
                    self.assertEqual(sess.calls, 1)

                    now_box[0] = base + 70.0
                    fail_track["flag"] = False
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    for _ in range(5):
                        await orig_sleep(0)
                    self.assertEqual(sess.calls, 2)
                    deliv_key = ("BTC", "1h", sig_t1.signal_type, t1)
                    self.assertIn(deliv_key, orch._delivered_signal_keys)
                    self.assertNotIn(deliv_key, orch._deferred_retries)
            finally:
                CONFIG["assets"] = orig_assets
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                if orig_wl is None:
                    CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                else:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl
                asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_round19_major1b_three_429_exhausted_send_preserves_final_retry_after(self):
        """Major 1b: Three consecutive 429 (retry_after=20 at t=0,20,40) exhausting send() retries blocks t=45 resend and resends at t>=60."""
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal, CONFIG

        _Resp, _Sess = self._make_mock_http_classes()
        t0 = 1700006400
        t1 = t0 + 3600
        hist = self._build_1h_history(t0, 60)
        new_bar = Candle(ts=t1, open=112.0, high=115.0, low=111.0, close=114.0)

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
            orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            orig_sleep = asyncio.sleep
            base = 1_800_000_000.0
            now_box = [base]

            try:
                CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                    "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
                    "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
                )

                async def _advancing_sleep(delay):
                    if delay and delay > 0:
                        now_box[0] += float(delay)
                    await orig_sleep(0)

                asyncio.sleep = _advancing_sleep

                orch = IndicatorOrchestrator()
                orch.outcome_tracker = None
                sess = _Sess(
                    [
                        _Resp(429, {"retry_after": 20.0}),
                        _Resp(429, {"retry_after": 20.0}),
                        _Resp(429, {"retry_after": 20.0}),
                        _Resp(204, {}),
                    ],
                    clock_fn=lambda: now_box[0],
                )
                notifier = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc")
                notifier._session = sess
                orch._notifier = notifier

                feed = {"bars": hist, "obs": t0 + 60}

                async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                    return feed["bars"][-limit:]

                orch._fetch = _fetch
                orch._effective_observed_ts = lambda cfg, now_ts=None: feed["obs"]
                await orch._init_buffers()
                orch._rules.evaluate = lambda ind: [Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="alert-429x3", price=114.0, ts=t1)] if int(ind.get("ts", 0)) == t1 else []
                feed["bars"] = hist + [new_bar]
                feed["obs"] = t1 + 60
                now_box[0] = base

                with patch("engine.time.time", side_effect=lambda: now_box[0]):
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    for _ in range(10):
                        await orig_sleep(0)
                    self.assertEqual(sess.calls, 3)
                    self.assertEqual(sess.call_times, [base, base + 20.0, base + 40.0])
                    deliv_key = ("BTC", "1h", "BB_BREAKOUT_UP", t1)
                    self.assertIn(deliv_key, orch._deferred_retries)
                    self.assertAlmostEqual(orch._deferred_retries[deliv_key][0], base + 60.0, places=3)

                    now_box[0] = base + 45.0
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    for _ in range(5):
                        await orig_sleep(0)
                    self.assertEqual(sess.calls, 3)

                    now_box[0] = base + 61.0
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                    for _ in range(5):
                        await orig_sleep(0)
                    self.assertEqual(sess.calls, 4)
                    self.assertIn(deliv_key, orch._delivered_signal_keys)
                    self.assertNotIn(deliv_key, orch._deferred_retries)
            finally:
                CONFIG["assets"] = orig_assets
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                if orig_wl is None:
                    CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                else:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl
                asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_round19_major2_run_retry_task_fires_at_due_ts_while_candle_schedulers_sleep(self):
        """Major 2: IndicatorOrchestrator.run() retry task wakes at retry_after=65s even while Saturday candle schedulers sleep ~3570s."""
        import heapq
        from datetime import datetime, timezone
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, Signal, CONFIG

        _Resp, _Sess = self._make_mock_http_classes()
        sat_now = float(int(datetime(2026, 11, 21, 12, 0, 35, tzinfo=timezone.utc).timestamp()))
        t0 = int(datetime(2026, 11, 20, 21, 0, 0, tzinfo=timezone.utc).timestamp())
        t1 = t0 + 3600
        hist = self._build_1h_history(t0, 60)
        new_bar = Candle(ts=t1, open=112.0, high=115.0, low=111.0, close=114.0)

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_webhook = CONFIG.get("discord_webhook_url", "")
            orig_flush_iv = CONFIG.get("state_flush_interval", 60)
            orig_disk_iv = CONFIG.get("disk_check_interval", 300)
            orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
            orig_startup_disp = CONFIG.get("DISCORD_STARTUP_ALERT_ENABLED", False)
            orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            orig_sleep = asyncio.sleep
            now_box = [sat_now]
            sleep_heap = []
            seq = [0]

            async def _virtual_sleep(delay):
                d = max(0.0, float(delay))
                if d == 0.0:
                    await orig_sleep(0)
                    return
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                seq[0] += 1
                heapq.heappush(sleep_heap, (now_box[0] + d, seq[0], fut))
                try:
                    await fut
                except asyncio.CancelledError:
                    if not fut.done():
                        fut.cancel()
                    raise

            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_state_file = CONFIG["state_file"]
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}
                    CONFIG["discord_webhook_url"] = "https://discord.com/api/webhooks/123456789/valid_token_abc"
                    CONFIG["state_file"] = os.path.join(tmp_dir, "state.json")
                    CONFIG["state_flush_interval"] = 5000
                    CONFIG["disk_check_interval"] = 5000
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                    CONFIG["DISCORD_STARTUP_ALERT_ENABLED"] = True
                    CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                        "ENGINE_STARTED", "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP",
                        "EMA_CROSS_DOWN", "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
                    )

                    asyncio.sleep = _virtual_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = None
                    sched_wait, _target, _due = orch._next_asset_schedule("BTC", now_ts=sat_now)
                    self.assertGreaterEqual(sched_wait, 3500.0)

                    sess = _Sess(
                        [_Resp(204, {}), _Resp(429, {"retry_after": 65.0}), _Resp(204, {})],
                        clock_fn=lambda: now_box[0],
                    )

                    async def _init_sess():
                        orch._session = sess

                    class _NoopDash:
                        async def start(self):
                            return None

                        async def stop(self):
                            return None

                    feed = {"bars": hist, "obs": t0 + 60}
                    poll_count = {"n": 0}

                    async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        poll_count["n"] += 1
                        return feed["bars"][-limit:]

                    orch._init_session = _init_sess
                    orch._fetch = _fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: feed["obs"]
                    orch._rules.evaluate = lambda ind: [Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="alert-bg", price=114.0, ts=t1)] if int(ind.get("ts", 0)) == t1 else []

                    with patch("engine.time.time", side_effect=lambda: now_box[0]), \
                         patch("engine.DashboardServer", lambda *a, **kw: _NoopDash()), \
                         patch("engine.aiohttp.ClientSession", lambda *a, **kw: sess):
                        run_task = asyncio.create_task(orch.run())
                        for _ in range(5):
                            await orig_sleep(0)
                        # Pump virtual sleep just past _init_buffers's 1s sleep so run() finishes startup
                        while sleep_heap and sleep_heap[0][0] <= sat_now + 5.0:
                            wake_ts, _s, fut = heapq.heappop(sleep_heap)
                            if fut.done() or fut.cancelled():
                                continue
                            now_box[0] = wake_ts
                            fut.set_result(None)
                            for _ in range(10):
                                await orig_sleep(0)
                        self.assertEqual(sess.calls, 1)
                        self.assertIsNotNone(orch._notifier)
                        orch._notifier._session = sess

                        feed["bars"] = hist + [new_bar]
                        feed["obs"] = t1 + 60
                        polls_before_wait = poll_count["n"]
                        await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                        for _ in range(10):
                            await orig_sleep(0)
                        self.assertEqual(sess.calls, 2)
                        deliv_key = ("BTC", "1h", "BB_BREAKOUT_UP", t1)
                        self.assertIn(deliv_key, orch._deferred_retries)

                        t_defer = now_box[0]
                        while sleep_heap and sleep_heap[0][0] <= t_defer + 70.0:
                            wake_ts, _s, fut = heapq.heappop(sleep_heap)
                            if fut.done() or fut.cancelled():
                                continue
                            now_box[0] = wake_ts
                            fut.set_result(None)
                            for _ in range(10):
                                await orig_sleep(0)

                        self.assertEqual(sess.calls, 3)
                        self.assertAlmostEqual(sess.call_times[-1], t_defer + 65.0, places=3)
                        self.assertEqual(poll_count["n"], polls_before_wait + 1)
                        self.assertIn(deliv_key, orch._delivered_signal_keys)
                        self.assertNotIn(deliv_key, orch._deferred_retries)

                        run_task.cancel()
                        await asyncio.gather(run_task, return_exceptions=True)
                finally:
                    CONFIG["assets"] = orig_assets
                    CONFIG["discord_webhook_url"] = orig_webhook
                    CONFIG["state_file"] = orig_state_file
                    CONFIG["state_flush_interval"] = orig_flush_iv
                    CONFIG["disk_check_interval"] = orig_disk_iv
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                    CONFIG["DISCORD_STARTUP_ALERT_ENABLED"] = orig_startup_disp
                    if orig_wl is None:
                        CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                    else:
                        CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())


class TestRound20AuditFixes(unittest.TestCase):
    """Regression suite for Round 19 Audit findings (3 Majors + 1 Minor)."""

    def test_round20_major1_exhausted_retry_never_replays_when_checkpoint_stuck(self):
        """Major 1: With checkpoint held back across 6 HTTP 429 (retry_after=65 at 0..325s), polls at 330s and 400s never emit a 7th POST."""
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal, CONFIG

        _Resp, _Sess = TestRound19AuditFixes._make_mock_http_classes()
        t0 = 1700006400
        t1 = t0 + 3600
        hist = TestRound19AuditFixes._build_1h_history(t0, 60)
        new_bar = Candle(ts=t1, open=112.0, high=115.0, low=111.0, close=114.0)

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
            orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            orig_sleep = asyncio.sleep
            base = 1_800_000_000.0
            now_box = [base]

            try:
                CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                    "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
                    "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
                )

                async def _fast_sleep(_):
                    await orig_sleep(0)

                asyncio.sleep = _fast_sleep

                orch = IndicatorOrchestrator()
                sess = _Sess([_Resp(429, {"retry_after": 65.0}) for _ in range(8)], clock_fn=lambda: now_box[0])
                notifier = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc")
                notifier._session = sess
                orch._notifier = notifier

                feed = {"bars": hist, "obs": t0 + 60}

                async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                    return feed["bars"][-limit:]

                orch._fetch = _fetch
                orch._effective_observed_ts = lambda cfg, now_ts=None: feed["obs"]
                await orch._init_buffers()

                orch._rules.evaluate = lambda ind: [Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="alert-cap", price=114.0, ts=t1)] if int(ind.get("ts", 0)) == t1 else []

                class _StuckTracker:
                    _active_tracks = {}
                    _stream_write_failed = {}
                    _stream_create_status = {}
                    last_backfill_ok = True

                    def backfill_active_tracks(self, *a, **kw):
                        return None

                    def process_closed_candle(self, asset, timeframe, candle, latest_advice):
                        self._stream_write_failed[(asset, timeframe)] = True

                    def maybe_create_track(self, *a, **kw):
                        return None

                orch.outcome_tracker = _StuckTracker()
                feed["bars"] = hist + [new_bar]
                feed["obs"] = t1 + 60
                deliv_key = ("BTC", "1h", "BB_BREAKOUT_UP", t1)

                with patch("engine.time.time", side_effect=lambda: now_box[0]):
                    for expected_calls, offset_s in enumerate([0.0, 65.0, 130.0, 195.0, 260.0, 325.0], start=1):
                        now_box[0] = base + offset_s
                        await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                        for _ in range(5):
                            await orig_sleep(0)
                        self.assertEqual(sess.calls, expected_calls)

                    self.assertIn(deliv_key, orch._exhausted_signal_keys)
                    self.assertNotIn(deliv_key, orch._deferred_retries)

                    # Checkpoint still unadvanced at 330s (inside 325+65=390) and 400s (after 390): MUST remain 6 POSTs!
                    for extra_offset in (330.0, 400.0):
                        now_box[0] = base + extra_offset
                        await orch._process_asset_close("BTC", ["1h"], target_close_ts=t1)
                        for _ in range(5):
                            await orig_sleep(0)
                        self.assertEqual(sess.calls, 6)
            finally:
                CONFIG["assets"] = orig_assets
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                if orig_wl is None:
                    CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                else:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl
                asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_round20_major2_nonblocking_staggered_assets_and_zero_spin_same_stream(self):
        """Major 2: Slow BTC HTTP (200ms) never blocks ETH due at 50ms; same-stream alerts do not busy-spin notifier while first POST is in-flight."""
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal

        async def _run():
            orig_sleep = asyncio.sleep
            base = 1_800_000_000.0
            now_box = [base]

            # Part A: Staggered cross-asset due times (BTC due now, HTTP takes 0.20s; ETH due at +0.05s)
            orch_a = IndicatorOrchestrator()
            notifier_a = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc", alert_cooldown_minutes=15)
            orch_a._notifier = notifier_a
            btc_started = asyncio.Event()
            btc_release = asyncio.Event()
            send_log = []

            async def _dispatch_a(sig):
                send_log.append((sig.asset, now_box[0]))
                if sig.asset == "BTC":
                    btc_started.set()
                    await btc_release.wait()
                notifier_a._record_outcome(sig, "delivered")
                return True

            notifier_a.dispatch_signal = _dispatch_a
            sig_btc = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="btc", price=100.0, ts=1700006400)
            sig_eth = Signal(asset="ETH", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="eth", price=100.0, ts=1700006400)
            orch_a._deferred_retries[("BTC", "1h", "BB_BREAKOUT_UP", 1700006400)] = (base, sig_btc, 1)
            orch_a._deferred_retries[("ETH", "1h", "BB_BREAKOUT_UP", 1700006400)] = (base + 0.05, sig_eth, 1)

            with patch("engine.time.time", side_effect=lambda: now_box[0]):
                loop_task = asyncio.create_task(orch_a._notifier_retry_loop())
                await btc_started.wait()
                # BTC HTTP is still blocked; after 60ms real wait (without releasing BTC!), ETH must already dispatch!
                now_box[0] = base + 0.06
                await orig_sleep(0.08)
                self.assertEqual([x[0] for x in send_log], ["BTC", "ETH"])
                btc_release.set()
                await orig_sleep(0.02)
                loop_task.cancel()
                await asyncio.gather(loop_task, return_exceptions=True)

            # Part B: Two alerts on the SAME (BTC, 1h) stream -> zero notifier calls/spins for 2nd alert while 1st hangs!
            now_box[0] = base
            orch_b = IndicatorOrchestrator()
            notifier_b = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc", alert_cooldown_minutes=15)
            orch_b._notifier = notifier_b
            calls_b = []
            hang_ev = asyncio.Event()
            first_entered = asyncio.Event()

            async def _dispatch_b(sig):
                calls_b.append(sig.signal_type)
                stream_k = (sig.asset, sig.timeframe)
                if len(calls_b) == 1:
                    notifier_b._inflight_streams.add(stream_k)
                    first_entered.set()
                    try:
                        await hang_ev.wait()
                        notifier_b._last_sent_by_stream[stream_k] = now_box[0]
                        notifier_b._record_outcome(sig, "delivered")
                        return True
                    finally:
                        notifier_b._inflight_streams.discard(stream_k)
                notifier_b._record_outcome(sig, "suppressed")
                return False

            notifier_b.dispatch_signal = _dispatch_b
            s1 = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="s1", price=100.0, ts=1700006400)
            s2 = Signal(asset="BTC", timeframe="1h", signal_type="ATR_SPIKE", message="s2", price=100.0, ts=1700006400)
            k1 = ("BTC", "1h", "BB_BREAKOUT_UP", 1700006400)
            k2 = ("BTC", "1h", "ATR_SPIKE", 1700006400)
            orch_b._deferred_retries[k1] = (base, s1, 1)
            orch_b._deferred_retries[k2] = (base, s2, 1)

            with patch("engine.time.time", side_effect=lambda: now_box[0]):
                loop_task_b = asyncio.create_task(orch_b._notifier_retry_loop())
                await first_entered.wait()
                # Pump 60 event loop turns while 1st request is hanging -> ZERO additional calls!
                for _ in range(60):
                    await orig_sleep(0)
                self.assertEqual(calls_b, ["BB_BREAKOUT_UP"])
                hang_ev.set()
                for _ in range(15):
                    await orig_sleep(0)
                # Once 1st completes, 2nd runs once, gets cooldown-suppressed, and queue drains cleanly
                self.assertEqual(calls_b, ["BB_BREAKOUT_UP", "ATR_SPIKE"])
                self.assertEqual(len(orch_b._deferred_retries), 0)
                loop_task_b.cancel()
                await asyncio.gather(loop_task_b, return_exceptions=True)

        orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
        orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
        CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
        CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
            "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
            "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
        )
        try:
            asyncio.run(_run())
        finally:
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
            if orig_wl is None:
                CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
            else:
                CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl

    def test_round20_major3_shared_webhook_429_blocks_other_asset_and_defers_until_due(self):
        """Major 3: HTTP 429 (X-RateLimit-Scope: shared, retry_after=65) on BTC prevents ETH POST at t=1 and defers ETH until t>=65."""
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal

        _Resp, _Sess = TestRound19AuditFixes._make_mock_http_classes()

        async def _run():
            orig_sleep = asyncio.sleep
            base = 1_800_000_000.0
            now_box = [base]

            orch = IndicatorOrchestrator()
            sess = _Sess(
                [
                    _Resp(429, {"retry_after": 65.0}, {"X-RateLimit-Scope": "shared"}),
                    _Resp(204, {}),
                    _Resp(204, {}),
                ],
                clock_fn=lambda: now_box[0],
            )
            notifier = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc", alert_cooldown_minutes=15)
            notifier._session = sess
            orch._notifier = notifier

            sig_btc = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="btc", price=100.0, ts=1700006400)
            sig_eth = Signal(asset="ETH", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="eth", price=200.0, ts=1700006400)
            k_btc = ("BTC", "1h", "BB_BREAKOUT_UP", 1700006400)
            k_eth = ("ETH", "1h", "BB_BREAKOUT_UP", 1700006400)

            with patch("engine.time.time", side_effect=lambda: now_box[0]):
                # t = 0: BTC hits shared 429 retry_after=65
                await orch._dispatch_signal_once(sig_btc, k_btc)
                self.assertEqual(sess.calls, 1)
                self.assertEqual(notifier.last_rate_limit_scope, "shared")
                self.assertIn(k_btc, orch._deferred_retries)

                # t = 1: ETH tries on the SAME webhook via schedule gate & direct dispatch -> ZERO HTTP POST, deferred until t=65!
                now_box[0] = base + 1.0
                self.assertIsNone(orch._schedule_signal_dispatch(sig_eth, k_eth))
                await orch._dispatch_signal_once(sig_eth, k_eth)
                self.assertEqual(sess.calls, 1)
                self.assertIn(k_eth, orch._deferred_retries)
                self.assertAlmostEqual(orch._deferred_retries[k_eth][0], base + 65.0, places=3)

                # t = 30: Flush does nothing before due
                now_box[0] = base + 30.0
                orch._flush_deferred_retries()
                for _ in range(5):
                    await orig_sleep(0)
                self.assertEqual(sess.calls, 1)

                # t = 66: Both BTC and ETH dispatch and succeed
                now_box[0] = base + 66.0
                tasks = orch._flush_deferred_retries()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                self.assertEqual(sess.calls, 3)
                self.assertIn(k_btc, orch._delivered_signal_keys)
                self.assertIn(k_eth, orch._delivered_signal_keys)
                self.assertEqual(len(orch._deferred_retries), 0)

        orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
        orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
        CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
        CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
            "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
            "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
        )
        try:
            asyncio.run(_run())
        finally:
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
            if orig_wl is None:
                CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
            else:
                CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl

    def test_round20_minor_disk_watchdog_uses_notifier_attribute(self):
        """Minor: DiskWatchdog stores dispatcher as _notifier and handles DiscordNotifier clean interface."""
        from engine import DiskWatchdog, DiscordNotifier

        dn = DiscordNotifier("")
        wd = DiskWatchdog(dn, 90, 60)
        self.assertIs(wd._notifier, dn)
        self.assertIn("DiscordNotifier", DiskWatchdog.__doc__)


class TestRound21AuditFixes(unittest.TestCase):
    """Regression suite for Round 20 Audit findings (2 Majors + 2 Minors)."""

    def test_round21_major1_late_204_never_clears_newer_429_rate_limit(self):
        """Major 1: Out-of-order 204 arriving after a 429 must NOT erase active rate-limit until it expires."""
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DiscordNotifier, Signal

        class _DelayedResp:
            def __init__(self, status, body, headers=None, gate=None):
                self.status = status
                self._body = body
                self.headers = headers or {}
                self._gate = gate

            async def json(self, content_type=None):
                return self._body

            async def __aenter__(self):
                if self._gate is not None:
                    await self._gate.wait()
                return self

            async def __aexit__(self, *args):
                return False

        class _Sess:
            closed = False

            def __init__(self, responses):
                self._responses = list(responses)
                self.calls = 0

            def post(self, *args, **kwargs):
                self.calls += 1
                return self._responses.pop(0)

        async def _run():
            now_box = [1000.0]
            gate_btc = asyncio.Event()
            orch = IndicatorOrchestrator()
            sess = _Sess([
                _DelayedResp(204, {}, gate=gate_btc),
                _DelayedResp(429, {"retry_after": 65.0}, {"X-RateLimit-Scope": "shared"}),
                _DelayedResp(204, {}),
            ])
            notifier = DiscordNotifier("https://discord.com/api/webhooks/123456789/valid_token_abc", alert_cooldown_minutes=15)
            notifier._session = sess
            orch._notifier = notifier

            s_btc = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="btc", price=100.0, ts=1700006400)
            s_eth = Signal(asset="ETH", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="eth", price=100.0, ts=1700006400)
            s_xau = Signal(asset="XAU", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="xau", price=2000.0, ts=1700006400)
            k_xau = ("XAU", "1h", "BB_BREAKOUT_UP", 1700006400)

            with patch("engine.time.time", side_effect=lambda: now_box[0]):
                t_btc = asyncio.create_task(notifier.dispatch_signal(s_btc))
                await asyncio.sleep(0)  # BTC POST in-flight waiting on gate_btc

                # t=1000: ETH receives 429 shared retry_after=65 -> sets until=1065
                ok_eth = await notifier.dispatch_signal(s_eth)
                self.assertFalse(ok_eth)
                self.assertAlmostEqual(notifier.get_rate_limit_until(), 1065.0, places=3)

                # t=1001: Late BTC 204 arrives -> MUST NOT clear active limit until=1065!
                now_box[0] = 1001.0
                gate_btc.set()
                self.assertTrue(await t_btc)
                self.assertAlmostEqual(notifier.get_rate_limit_until(), 1065.0, places=3)

                # XAU at t=1001 must NOT trigger a 3rd POST; gets deferred until 1065
                self.assertIsNone(orch._schedule_signal_dispatch(s_xau, k_xau))
                await orch._dispatch_signal_once(s_xau, k_xau)
                self.assertEqual(sess.calls, 2)
                self.assertIn(k_xau, orch._deferred_retries)
                self.assertAlmostEqual(orch._deferred_retries[k_xau][0], 1065.0, places=3)

                # t=1066: XAU dispatches and clears expired limit
                now_box[0] = 1066.0
                await orch._dispatch_signal_once(s_xau, k_xau)
                self.assertEqual(sess.calls, 3)
                self.assertIn(k_xau, orch._delivered_signal_keys)
                self.assertEqual(notifier.get_rate_limit_until(), 0.0)

        orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
        orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
        CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
        CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
            "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
            "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
        )
        try:
            asyncio.run(_run())
        finally:
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
            if orig_wl is None:
                CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
            else:
                CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl

    def test_round21_major2_hot_reload_during_inflight_post_scopes_429_to_original_url(self):
        """Major 2: Capturing target_url per POST prevents a 429 on old webhook A from blocking new webhook B, while still enforcing A's limit if switched back."""
        from unittest.mock import patch
        from engine import DiscordNotifier

        url_a = "https://discord.com/api/webhooks/111111111/token_a_valid"
        url_b = "https://discord.com/api/webhooks/222222222/token_b_valid"

        class _GateResp:
            def __init__(self, status, body, headers=None, gate=None):
                self.status = status
                self._body = body
                self.headers = headers or {}
                self._gate = gate

            async def json(self, content_type=None):
                return self._body

            async def __aenter__(self):
                if self._gate is not None:
                    await self._gate.wait()
                return self

            async def __aexit__(self, *args):
                return False

        class _Sess:
            closed = False

            def __init__(self, mapping):
                self._mapping = mapping
                self.calls = []

            def post(self, url, *args, **kwargs):
                self.calls.append(url)
                return self._mapping[url].pop(0)

        async def _run():
            now_box = [2000.0]
            gate_a = asyncio.Event()
            sess = _Sess({
                url_a: [_GateResp(429, {"retry_after": 65.0}, {"X-RateLimit-Scope": "shared"}, gate=gate_a)],
                url_b: [_GateResp(204, {})],
            })
            notifier = DiscordNotifier(url_a)
            notifier._session = sess

            with patch("engine.time.time", side_effect=lambda: now_box[0]):
                # Start POST to webhook A (in-flight)
                task_a = asyncio.create_task(notifier.send("hello A", retries=1))
                await asyncio.sleep(0)
                self.assertEqual(sess.calls, [url_a])

                # Hot-reload to webhook B while A is still in-flight, then finish A with 429(65s)
                notifier.update_config(url_b)
                gate_a.set()
                self.assertFalse(await task_a)

                # Rate limit must apply to A (2065.0), NOT to B (0.0)!
                self.assertEqual(notifier.get_rate_limit_until(), 0.0)
                self.assertAlmostEqual(notifier._rate_limit_until_by_url[url_a], 2065.0, places=3)

                # Sending to B at t=2001 succeeds immediately
                now_box[0] = 2001.0
                self.assertTrue(await notifier.send("hello B", retries=1))
                self.assertEqual(sess.calls, [url_a, url_b])

                # Switching config back to A at t=2002 still blocks A without making another POST!
                now_box[0] = 2002.0
                notifier.update_config(url_a)
                self.assertAlmostEqual(notifier.get_rate_limit_until(), 2065.0, places=3)
                self.assertFalse(await notifier.send("back to A", retries=1))
                self.assertEqual(sess.calls, [url_a, url_b])

        asyncio.run(_run())

    def test_round21_minor1_disk_watchdog_retries_after_notifier_failure(self):
        """Minor 1: DiskWatchdog keeps _alerted=False if notifier.send() returns False and retries on next check."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from engine import DiskWatchdog

        async def _run():
            orig_disk_disp = CONFIG.get("DISCORD_DISK_ALERT_ENABLED", False)
            orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            CONFIG["DISCORD_DISK_ALERT_ENABLED"] = True
            CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + ("DISK_ALERT",)
            calls = []
            outcomes = [False, True]

            class _FakeNotifier:
                async def send(self, msg):
                    calls.append(msg)
                    return outcomes.pop(0)

            wd = DiskWatchdog(_FakeNotifier(), threshold_pct=90, interval_seconds=1)
            sleeps = {"n": 0}

            async def _fake_sleep(_):
                sleeps["n"] += 1
                if sleeps["n"] >= 3:
                    raise asyncio.CancelledError()

            fake_stat = lambda _p: SimpleNamespace(f_blocks=100, f_frsize=1024**3, f_bfree=2)
            try:
                with patch("engine.asyncio.sleep", side_effect=_fake_sleep), \
                     patch("engine.os.statvfs", side_effect=fake_stat, create=True):
                    with self.assertRaises(asyncio.CancelledError):
                        await wd.run()

                self.assertEqual(len(calls), 2)
                self.assertTrue(wd._alerted)
            finally:
                CONFIG["DISCORD_DISK_ALERT_ENABLED"] = orig_disk_disp
                if orig_wl is None:
                    CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                else:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl

        asyncio.run(_run())

    def test_round21_minor2_disk_watchdog_get_type_hints_no_name_error(self):
        """Minor 2: typing.get_type_hints(DiskWatchdog.__init__) succeeds without NameError."""
        import typing
        from engine import DiskWatchdog

        hints = typing.get_type_hints(DiskWatchdog.__init__)
        self.assertIn("dispatcher", hints)


class TestRound22AuditFixes(unittest.TestCase):
    """Regression suite for Round 21 Audit findings (3 Majors)."""

    def test_round22_major1_duplicate_timestamp_candles_in_single_poll_keep_latest_for_buffer_and_sl(self):
        """Major 1: When one poll returns two candles sharing the same timestamp, last-wins deduplication updates both CircularBuffer and SL tracker immediately."""
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice, CONFIG

        t0 = 1700006400
        t1 = t0 + 3600
        hist = [
            Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=102.0, low=98.0, close=100.0)
            for i in range(60)
        ]
        # Same-timestamp duplicate in single poll: stale (no exit) first, revised (TP1 + BE SL) second
        dup_poll_bars = hist + [
            Candle(ts=t1, open=100.0, high=100.5, low=99.0, close=99.5),
            Candle(ts=t1, open=100.2, high=101.2, low=99.0, close=99.5),
        ]

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_sleep = asyncio.sleep
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}

                    async def _no_sleep(_):
                        return None

                    asyncio.sleep = _no_sleep

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r22_m1.db"))
                    feed = {"bars": hist, "obs": t0 + 60}

                    async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return feed["bars"][-limit:]

                    orch._fetch = _fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: feed["obs"]
                    await orch._init_buffers()

                    # Open active BUY track created at t0-3600 and filled at t0 (open at 100.0)
                    adv = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                        entry_price=100.0, take_profit_1=101.0,
                    )
                    orch.outcome_tracker.maybe_create_track("BTC", "1h", adv, candle_ts=t0 - 3600)
                    orch.outcome_tracker.process_closed_candle("BTC", "1h", Candle(ts=t0, open=100.0, high=100.5, low=99.0, close=100.0))
                    self.assertIn("BTC_1h", orch.outcome_tracker._active_tracks)

                    # Single poll delivers duplicate timestamp t1 -> must retain revised high=101.2/close=99.5 and close CLOSED_SL!
                    feed["bars"] = dup_poll_bars
                    feed["obs"] = t1 + 60
                    await orch._process("BTC", "1h")

                    buf = orch._bufs["BTC"]["1h"]
                    self.assertEqual(int(buf.latest.ts), t1)
                    self.assertAlmostEqual(buf.latest.high, 101.2, places=3)
                    self.assertNotIn("BTC_1h", orch.outcome_tracker._active_tracks)
                    import sqlite3 as _sqlite3
                    _conn = _sqlite3.connect(os.path.join(tmp_dir, "r22_m1.db"))
                    try:
                        rows = _conn.execute("SELECT status FROM signal_tracks").fetchall()
                    finally:
                        _conn.close()
                        if hasattr(orch.outcome_tracker, "_conn") and orch.outcome_tracker._conn is not None:
                            orch.outcome_tracker._conn.close()
                    self.assertEqual([r[0] for r in rows], ["closed_sl"])
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_round22_major2_hot_switch_webhook_clears_old_429_wait_for_queued_signals_and_wakes_retry_loop(self):
        """Major 2: Queued retry from webhook A's 429 (65s) dispatches immediately at t=1001 once POST /api/config switches to webhook B, preserving attempts & base errors."""
        from aiohttp.test_utils import TestServer, TestClient
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DashboardServer, DiscordNotifier, Signal, CONFIG

        url_a = "https://discord.com/api/webhooks/111111111111/webhook_a_secret"
        url_b = "https://discord.com/api/webhooks/222222222222/webhook_b_secret"

        class _Resp:
            def __init__(self, status, body, headers=None):
                self.status = status
                self._body = body
                self.headers = headers or {}

            async def json(self, content_type=None):
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Sess:
            closed = False

            def __init__(self, mapping):
                self._mapping = mapping
                self.posted = []

            def post(self, url, *args, **kwargs):
                self.posted.append(url)
                return self._mapping[url].pop(0)

        async def _run():
            orig_cfg_url = CONFIG.get("discord_webhook_url", "")
            orig_rule_disp = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
            orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
            CONFIG["DISCORD_ALERT_WHITELIST"] = tuple(orig_wl or ()) + (
                "BB_BREAKOUT_UP", "BB_BREAKOUT_DOWN", "EMA_CROSS_UP", "EMA_CROSS_DOWN",
                "RSI_OVERBOUGHT", "RSI_OVERSOLD", "ATR_SPIKE",
            )
            orig_sleep = asyncio.sleep
            now_box = [1000.0]
            admin_tok = "test_admin_secret_token_r22_abcdef"

            sess = _Sess({
                url_a: [_Resp(429, {"retry_after": 65.0}, {"X-RateLimit-Scope": "shared"})],
                url_b: [_Resp(204, {}), _Resp(204, {})],
            })

            orch = IndicatorOrchestrator()
            notifier = DiscordNotifier(url_a, alert_cooldown_minutes=15)
            notifier._session = sess
            orch._notifier = notifier
            CONFIG["discord_webhook_url"] = url_a

            s_queued = Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="queued-msg", price=100.0, ts=1700006400)
            s_new = Signal(asset="ETH", timeframe="1h", signal_type="ATR_SPIKE", message="new-msg", price=200.0, ts=1700006400)
            k_queued = ("BTC", "1h", "BB_BREAKOUT_UP", 1700006400)
            k_new = ("ETH", "1h", "ATR_SPIKE", 1700006400)

            try:
                with patch("engine.time.time", side_effect=lambda: now_box[0]), \
                     patch.dict(os.environ, {"ADMIN_TOKEN": admin_tok}), \
                     patch("engine._update_dotenv", return_value=None):
                    # t=1000: webhook A returns 429 retry_after=65 -> queued in _deferred_retries with attempts=1
                    await orch._dispatch_signal_once(s_queued, k_queued)
                    self.assertEqual(sess.posted, [url_a])
                    self.assertIn(k_queued, orch._deferred_retries)
                    self.assertEqual(orch._deferred_retries[k_queued][2], 1)

                    loop_task = asyncio.create_task(orch._notifier_retry_loop())
                    await orig_sleep(0)

                    # t=1001: hot-switch webhook A -> B via POST /api/config; retry loop wakes and dispatches queued signal immediately!
                    now_box[0] = 1001.0
                    srv = DashboardServer(orch, host="127.0.0.1", port=0)
                    async with TestServer(srv._app) as ts:
                        async with TestClient(ts) as client:
                            resp = await client.post(
                                "/api/config",
                                json={"discord_webhook_url": url_b},
                                headers={"Authorization": f"Bearer {admin_tok}"},
                            )
                            self.assertEqual(resp.status, 200)

                    for _ in range(10):
                        await orig_sleep(0)

                    # Send a new signal to B as well -> both queued and new delivered to B at t=1001 without waiting 65s!
                    await orch._dispatch_signal_once(s_new, k_new)
                    for _ in range(5):
                        await orig_sleep(0)

                    self.assertEqual(sess.posted, [url_a, url_b, url_b])
                    self.assertIn(k_queued, orch._delivered_signal_keys)
                    self.assertIn(k_new, orch._delivered_signal_keys)
                    self.assertEqual(len(orch._deferred_retries), 0)

                    loop_task.cancel()
                    await asyncio.gather(loop_task, return_exceptions=True)

                    # Also verify non-429 base_due & attempts remain intact on webhook switch
                    with patch("engine.time.time", return_value=1001.0):
                        orch2 = IndicatorOrchestrator()
                        orch2._notifier = DiscordNotifier(url_a)
                        s_mix = Signal(asset="SOL", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="mix", price=50.0, ts=1700006400)
                        k_mix = ("SOL", "1h", "BB_BREAKOUT_UP", 1700006400)
                        orch2._defer_failed_signal(k_mix, s_mix, 12.0, rate_limit_url=None)       # attempts=1, base_due=1013
                        orch2._defer_failed_signal(k_mix, s_mix, 65.0, rate_limit_url=url_a)      # attempts=2, url_A due=1066
                        orch2._notifier.update_config(url_b)
                        # After switch to B: 65s wait of A is dropped, 12s base_due and attempts=2 are preserved!
                        self.assertEqual(orch2._deferred_retries[k_mix][2], 2)
                        self.assertAlmostEqual(orch2._deferred_retries[k_mix][0], 1013.0, places=3)
            finally:
                CONFIG["discord_webhook_url"] = orig_cfg_url
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule_disp
                if orig_wl is None:
                    CONFIG.pop("DISCORD_ALERT_WHITELIST", None)
                else:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = orig_wl

        asyncio.run(_run())

    def test_round22_major3_dotenv_write_failure_redacts_new_token_in_stdout_and_error_log(self):
        """Major 3: _update_dotenv failure redacts brand-new webhook token from both printed warning and logger.error."""
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from engine import _update_dotenv

        buf = io.StringIO()
        new_tok = "brand_new_unregistered_token_xyz987"
        with patch("engine.os.replace", side_effect=PermissionError(f"denied writing {new_tok}")):
            with redirect_stdout(buf):
                with self.assertRaises(PermissionError):
                    _update_dotenv({"DISCORD_WEBHOOK_URL": f"https://discord.com/api/webhooks/333333/{new_tok}"}, filepath=os.path.join(tempfile.gettempdir(), "dummy_r22.env"))
        self.assertNotIn(new_tok, buf.getvalue())
        self.assertIn("****", buf.getvalue())


class TestRound23AuditFixes(unittest.TestCase):
    """Regression suite for Round 22 Audit findings (3 Majors)."""

    def test_round23_major1_xau_4h_weekend_boundary_bar_closes_sl_on_poll_and_restart(self):
        """Major 1: XAU 4h candle opening Fri 20:00 UTC (close Sat 00:00 UTC) overlaps trading session, hits SL=95 on poll AND on cold restart backfill."""
        import datetime as _dt
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TwelveDataFetcher, TradeAdvice, CONFIG, _is_xau_weekend_closed_close_ts

        # Anchor: Friday 2026-11-20 20:00 UTC (bar Fri 16:00..20:00); boundary bar Fri 20:00..Sat 00:00; reopen Sun 20:00..Mon 00:00
        fri_1600_open = int(_dt.datetime(2026, 11, 20, 12, 0, tzinfo=_dt.timezone.utc).timestamp())
        fri_2000_close = int(_dt.datetime(2026, 11, 20, 20, 0, tzinfo=_dt.timezone.utc).timestamp())
        sat_0000_close = int(_dt.datetime(2026, 11, 21, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        mon_0000_close = int(_dt.datetime(2026, 11, 23, 0, 0, tzinfo=_dt.timezone.utc).timestamp())
        sat_0400_close = sat_0000_close + 4 * 3600

        self.assertFalse(_is_xau_weekend_closed_close_ts(sat_0000_close, tf_sec=14400))
        self.assertTrue(_is_xau_weekend_closed_close_ts(sat_0400_close, tf_sec=14400))
        self.assertFalse(_is_xau_weekend_closed_close_ts(mon_0000_close, tf_sec=14400))
        # Meanwhile 1h opening Fri 23:00 -> Sat 00:00 is fully inside weekend closure
        self.assertTrue(_is_xau_weekend_closed_close_ts(sat_0000_close, tf_sec=3600))

        # Mock TwelveDataFetcher._is_synthetic_weekend_candle allows flat or non-flat boundary bar
        self.assertFalse(TwelveDataFetcher._is_synthetic_weekend_candle("XAU/USD", fri_2000_close, 100.0, 100.0, 100.0, 100.0, 0.0, tf_sec=14400))
        self.assertTrue(TwelveDataFetcher._is_synthetic_weekend_candle("XAU/USD", sat_0000_close, 100.0, 100.0, 100.0, 100.0, 0.0, tf_sec=14400))

        # Build contiguous XAU 4h history ending at Fri 20:00 UTC
        hist = []
        ts_cur = fri_2000_close
        for i in range(60):
            # Step backward skipping full weekend closures for 4h
            hist.append(Candle(ts=ts_cur, open=100.0, high=102.0, low=98.0, close=100.0, open_ts_utc=ts_cur - 14400))
            prev = ts_cur - 14400
            while _is_xau_weekend_closed_close_ts(prev, tf_sec=14400):
                prev -= 14400
            ts_cur = prev
        hist.reverse()

        boundary_bar = Candle(ts=sat_0000_close, open=100.2, high=101.2, low=99.0, close=99.5, open_ts_utc=fri_2000_close)
        mon_bar = Candle(ts=mon_0000_close, open=99.5, high=106.0, low=99.0, close=105.0, open_ts_utc=mon_0000_close - 14400)

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_sleep = asyncio.sleep
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    CONFIG["assets"] = {"XAU": {**orig_assets["XAU"], "timeframes": ["4h"]}}

                    async def _no_sleep(_):
                        return None

                    asyncio.sleep = _no_sleep

                    # Verify schedule picks Sat 00:00 UTC + 20s when observed on Fri 20:05 UTC
                    orch_sched = IndicatorOrchestrator()
                    orch_sched.outcome_tracker = None
                    _w, next_close, _due = orch_sched._next_asset_schedule("XAU", now_ts=float(fri_2000_close + 300))
                    self.assertEqual(next_close, sat_0000_close)

                    # Part A: Live poll at Sat 00:01 UTC -> ingests Fri 20:00..Sat 00:00 (low=94) and closes SL=95!
                    db_a = os.path.join(tmp_dir, "r23_poll.db")
                    orch_a = IndicatorOrchestrator()
                    orch_a.outcome_tracker = SignalOutcomeTracker(db_path=db_a)
                    feed_a = {"bars": hist, "obs": fri_2000_close + 60}

                    async def _fetch_a(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return feed_a["bars"][-limit:]

                    orch_a._fetch = _fetch_a
                    orch_a._effective_observed_ts = lambda cfg, now_ts=None: feed_a["obs"]
                    await orch_a._init_buffers()

                    adv = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                        entry_price=100.0, take_profit_1=101.0,
                    )
                    orch_a.outcome_tracker.maybe_create_track("XAU", "4h", adv, candle_ts=fri_2000_close - 14400)
                    orch_a.outcome_tracker.process_closed_candle("XAU", "4h", Candle(ts=fri_2000_close, open=100.0, high=100.5, low=99.0, close=100.0))
                    self.assertIn("XAU_4h", orch_a.outcome_tracker._active_tracks)

                    feed_a["bars"] = hist + [boundary_bar, mon_bar]
                    feed_a["obs"] = mon_0000_close + 60
                    await orch_a._process("XAU", "4h")

                    self.assertNotIn("XAU_4h", orch_a.outcome_tracker._active_tracks)
                    self.assertEqual(orch_a._last_processed_close_ts[("XAU", "4h")], mon_0000_close)
                    conn_a = _sqlite3.connect(db_a)
                    try:
                        st_a = [r[0] for r in conn_a.execute("SELECT status FROM signal_tracks").fetchall()]
                    finally:
                        conn_a.close()
                    self.assertEqual(st_a, ["closed_sl"])

                    # Part B: Cold restart backfill at Mon 00:01 UTC -> open track at Fri 20:00 backfills through boundary_bar and closes CLOSED_SL before mon_bar!
                    db_b = os.path.join(tmp_dir, "r23_restart.db")
                    tr_seed = SignalOutcomeTracker(db_path=db_b)
                    tr_seed.maybe_create_track("XAU", "4h", adv, candle_ts=fri_2000_close - 14400)
                    tr_seed.process_closed_candle("XAU", "4h", Candle(ts=fri_2000_close, open=100.0, high=100.5, low=99.0, close=100.0))

                    orch_b = IndicatorOrchestrator()
                    orch_b.outcome_tracker = SignalOutcomeTracker(db_path=db_b)
                    self.assertIn("XAU_4h", orch_b.outcome_tracker._active_tracks)

                    async def _fetch_b(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return (hist + [boundary_bar, mon_bar])[-limit:]

                    orch_b._fetch = _fetch_b
                    orch_b._effective_observed_ts = lambda cfg, now_ts=None: mon_0000_close + 60
                    await orch_b._init_buffers()

                    self.assertNotIn("XAU_4h", orch_b.outcome_tracker._active_tracks)
                    conn_b = _sqlite3.connect(db_b)
                    try:
                        st_b = [r[0] for r in conn_b.execute("SELECT status FROM signal_tracks").fetchall()]
                    finally:
                        conn_b.close()
                    self.assertEqual(st_b, ["closed_sl"])
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_round23_major2_hot_switch_wakes_inflight_send_sleeping_on_short_429(self):
        """Major 2: Switching A -> B via POST /api/config at t=1001 wakes send() sleeping on A's 45s 429 and sends immediately to B, while A retains its limit."""
        from aiohttp.test_utils import TestServer, TestClient
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DashboardServer, DiscordNotifier, CONFIG

        url_a = "https://discord.com/api/webhooks/111111111111/webhook_a_short429"
        url_b = "https://discord.com/api/webhooks/222222222222/webhook_b_short429"

        class _Resp:
            def __init__(self, status, body, headers=None):
                self.status = status
                self._body = body
                self.headers = headers or {}

            async def json(self, content_type=None):
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Sess:
            closed = False

            def __init__(self, mapping, clock_fn):
                self._mapping = mapping
                self._clock_fn = clock_fn
                self.posted = []

            def post(self, url, *args, **kwargs):
                self.posted.append((url, self._clock_fn()))
                return self._mapping[url].pop(0)

        async def _run():
            orig_cfg_url = CONFIG.get("discord_webhook_url", "")
            orig_sleep = asyncio.sleep
            now_box = [1000.0]
            admin_tok = "test_admin_secret_token_r23_abcdef"
            sleeping_started = asyncio.Event()

            async def _long_sleep(delay):
                if float(delay) >= 40.0:
                    sleeping_started.set()
                    await orig_sleep(30.0)  # Would stall 30s unless woken immediately by URL change!
                else:
                    await orig_sleep(0)

            sess = _Sess(
                {
                    url_a: [_Resp(429, {"retry_after": 45.0}, {"X-RateLimit-Scope": "shared"})],
                    url_b: [_Resp(204, {})],
                },
                clock_fn=lambda: now_box[0],
            )
            orch = IndicatorOrchestrator()
            notifier = DiscordNotifier(url_a)
            notifier._session = sess
            orch._notifier = notifier
            CONFIG["discord_webhook_url"] = url_a

            try:
                with patch("engine.time.time", side_effect=lambda: now_box[0]), \
                     patch("engine.asyncio.sleep", side_effect=_long_sleep), \
                     patch.dict(os.environ, {"ADMIN_TOKEN": admin_tok}), \
                     patch("engine._update_dotenv", return_value=None):
                    # t=1000: send() hits A (429 retry_after=45s <= 60s budget) and enters sleep wait
                    send_task = asyncio.create_task(notifier.send("alert while sleeping", retries=3))
                    await asyncio.wait_for(sleeping_started.wait(), timeout=2.0)

                    # t=1001: hot-switch A -> B via POST /api/config -> wakes send_task immediately and delivers to B!
                    now_box[0] = 1001.0
                    srv = DashboardServer(orch, host="127.0.0.1", port=0)
                    async with TestServer(srv._app) as ts:
                        async with TestClient(ts) as client:
                            resp = await client.post(
                                "/api/config",
                                json={"discord_webhook_url": url_b},
                                headers={"Authorization": f"Bearer {admin_tok}"},
                            )
                            self.assertEqual(resp.status, 200)

                    ok = await asyncio.wait_for(send_task, timeout=2.0)
                    self.assertTrue(ok)
                    self.assertEqual(sess.posted, [(url_a, 1000.0), (url_b, 1001.0)])

                    # A must STILL enforce its 45s rate limit (until=1045.0) if switched back at t=1002
                    now_box[0] = 1002.0
                    notifier.update_config(url_a)
                    self.assertAlmostEqual(notifier.get_rate_limit_until(), 1045.0, places=3)
                    self.assertFalse(await notifier.send("back to A", retries=1))
                    self.assertEqual(len(sess.posted), 2)
            finally:
                CONFIG["discord_webhook_url"] = orig_cfg_url

        asyncio.run(_run())

    def test_round23_major3_redacts_valid_webhook_token_prefixed_with_YOUR_across_stdout_log_and_http(self):
        """Major 3: Valid Discord webhook token prefixed with YOUR_/your_ is redacted across _update_dotenv stdout, ERROR logs, and HTTP 500 JSON."""
        import io
        from contextlib import redirect_stdout
        from aiohttp.test_utils import TestServer, TestClient
        from unittest.mock import patch
        from engine import IndicatorOrchestrator, DashboardServer, DiscordNotifier, CONFIG, _update_dotenv

        tok_prefixed = "YOUR_valid_secret_token_abc123"
        new_url = f"https://discord.com/api/webhooks/333333333333/{tok_prefixed}"
        old_url = "https://discord.com/api/webhooks/111111111111/old_valid_token_999"

        # 1. _update_dotenv stdout must redact YOUR_ token
        stdout_buf = io.StringIO()
        with patch("engine.os.replace", side_effect=PermissionError(f"cannot write {tok_prefixed}")):
            with redirect_stdout(stdout_buf):
                with self.assertRaises(PermissionError):
                    _update_dotenv({"DISCORD_WEBHOOK_URL": new_url}, filepath=os.path.join(tempfile.gettempdir(), "dummy_r23.env"))
        self.assertNotIn(tok_prefixed, stdout_buf.getvalue())
        self.assertIn("****", stdout_buf.getvalue())

        # 2. POST /api/config ERROR log & HTTP 500 JSON must redact YOUR_ token
        async def _run():
            orch = IndicatorOrchestrator()
            orch._notifier = DiscordNotifier(old_url)
            orig_cfg_url = CONFIG.get("discord_webhook_url")
            CONFIG["discord_webhook_url"] = old_url
            admin_tok = "test_admin_secret_token_r23_logchk"
            try:
                with patch.dict(os.environ, {"ADMIN_TOKEN": admin_tok}):
                    srv = DashboardServer(orch, host="127.0.0.1", port=0)
                    async with TestServer(srv._app) as ts:
                        async with TestClient(ts) as client:
                            with patch("engine._update_dotenv", side_effect=PermissionError(f"Access denied for {tok_prefixed}")):
                                with self.assertLogs("indicator", level="ERROR") as log_cap:
                                    resp = await client.post(
                                        "/api/config",
                                        json={"discord_webhook_url": new_url},
                                        headers={"Authorization": f"Bearer {admin_tok}"},
                                    )
                                body = await resp.json()
                                self.assertEqual(resp.status, 500)
                                self.assertNotIn(tok_prefixed, str(body))
                                for line in log_cap.output:
                                    self.assertNotIn(tok_prefixed, line)
            finally:
                CONFIG["discord_webhook_url"] = orig_cfg_url

        asyncio.run(_run())


class TestRound24AuditFixes(unittest.TestCase):
    """Regression suite for Round 23 Audit findings (2 Majors + 2 Minors)."""

    def test_round24_major1_startup_backfill_sqlite_error_then_poll_missing_sl_candle_recovers_from_buffer(self):
        """Major 1: Startup SQLite write failure at T+2h (SL hit) keeps checkpoint at T+1h; next poll returning [T+1h, T+3h, T+4h] merges T+2h from buffer and closes SL."""
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice, CONFIG

        t_base = 1700006400
        hist_base = [
            Candle(ts=t_base - (59 - i) * 3600, open=100.0, high=102.0, low=98.0, close=100.0)
            for i in range(60)
        ]
        # Track opened at T = t_base
        c_p1 = Candle(ts=t_base + 3600, open=100.0, high=100.5, low=99.0, close=100.0)   # fill @ 100
        c_p2 = Candle(ts=t_base + 7200, open=100.2, high=101.2, low=99.0, close=99.5)    # TP1 + BE SL hit!
        c_p3 = Candle(ts=t_base + 10800, open=99.5, high=100.5, low=99.0, close=100.0)
        c_p4 = Candle(ts=t_base + 14400, open=100.0, high=100.5, low=99.5, close=100.2)

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_sleep = asyncio.sleep
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}

                    async def _no_sleep(_):
                        return None

                    asyncio.sleep = _no_sleep

                    db_path = os.path.join(tmp_dir, "r24_m1.db")
                    adv = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                        entry_price=100.0, stop_loss=95.0, take_profit_1=105.0, take_profit_2=108.0,
                        tp_levels=[{"price": 105.0, "pct": 0.5, "label": "TP1"}, {"price": 108.0, "pct": 0.5, "label": "TP2"}],
                    )
                    seed_tr = SignalOutcomeTracker(db_path=db_path)
                    seed_tr.maybe_create_track("BTC", "1h", adv, candle_ts=t_base)

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
                    self.assertIn("BTC_1h", orch.outcome_tracker._active_tracks)

                    # Fail SQLite write once specifically when backfill reaches T+2h (c_p2)
                    orig_finish = orch.outcome_tracker._finish_track
                    fail_once = {"flag": True}

                    def _flaky_finish(track):
                        if fail_once["flag"] and int(track.closed_at_ts or 0) == t_base + 7200:
                            fail_once["flag"] = False
                            return False
                        return orig_finish(track)

                    orch.outcome_tracker._finish_track = _flaky_finish

                    feed = {"bars": hist_base + [c_p1, c_p2, c_p3], "obs": t_base + 10860}

                    async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return feed["bars"][-limit:]

                    orch._fetch = _fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: feed["obs"]
                    await orch._init_buffers()

                    # Startup filled at T+1h, failed at T+2h -> track still open at T+1h, buffer has up to T+3h, _last_processed_close_ts unset
                    self.assertIn("BTC_1h", orch.outcome_tracker._active_tracks)
                    self.assertEqual(int(orch.outcome_tracker._active_tracks["BTC_1h"].last_evaluated_candle_ts), t_base + 3600)
                    self.assertEqual(int(orch._bufs["BTC"]["1h"].latest.ts), t_base + 10800)
                    self.assertNotIn(("BTC", "1h"), orch._last_processed_close_ts)

                    # Next poll omits T+2h ([..., T+1h, T+3h, T+4h]); T+2h IS in buffer -> must merge and close SL!
                    feed["bars"] = hist_base + [c_p1, c_p3, c_p4]
                    feed["obs"] = t_base + 14460
                    await orch._process("BTC", "1h")

                    self.assertNotIn("BTC_1h", orch.outcome_tracker._active_tracks)
                    conn = _sqlite3.connect(db_path)
                    try:
                        rows = conn.execute("SELECT status, closed_at_ts FROM signal_tracks").fetchall()
                    finally:
                        conn.close()
                    self.assertEqual(rows, [("closed_sl", t_base + 7200)])
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_round24_major2_q1_four_rows_including_live_decide_match_exact_metrics(self):
        """Major 2: Compute Q1 comparison rows (including live_default_40_35_25 via decide()) on identical X5-DCA fixture."""
        from engine import compare_tp_sl_geometries

        candles_q1 = [
            Candle(ts=1700000000, open=100.0, high=100.5, low=99.5, close=100.0),
            Candle(ts=1700003600, open=100.0, high=100.5, low=99.5, close=100.0),
            Candle(ts=1700007200, open=100.2, high=101.2, low=99.0, close=99.5),
            Candle(ts=1700010800, open=101.0, high=101.5, low=100.5, close=101.0),
            Candle(ts=1700014400, open=101.0, high=101.5, low=100.5, close=101.0),
            Candle(ts=1700018000, open=101.0, high=104.0, low=100.5, close=103.5),
        ]
        entries_q1 = [
            {"candle_index": 0, "direction": "BUY", "entry_type": "now", "planned_entry": 100.0, "atr": 2.0},
            {"candle_index": 3, "direction": "BUY", "entry_type": "now", "planned_entry": 101.0, "atr": 2.0},
        ]
        geoms = [
            {"name": "baseline_1.5_2.0_3.0", "sl_atr": 1.5, "tp1_atr": 2.0, "tp2_atr": 3.0, "tp1_close_pct": 0.5, "tp2_close_pct": 0.5},
            {"name": "tight_1.5_1.5_2.5",    "sl_atr": 1.5, "tp1_atr": 1.5, "tp2_atr": 2.5, "tp1_close_pct": 0.5, "tp2_close_pct": 0.5},
            {"name": "wide_2.0_2.5_4.0",     "sl_atr": 2.0, "tp1_atr": 2.5, "tp2_atr": 4.0, "tp1_close_pct": 0.5, "tp2_close_pct": 0.5},
            {"name": "live_default_40_35_25", "mode": "live_decide"},
        ]
        res = compare_tp_sl_geometries(candles_q1, entries_q1, geometries=geoms)
        self.assertEqual({res[g["name"]]["evaluated_sample_count"] for g in geoms}, {2})

        live = res["live_default_40_35_25"]
        self.assertEqual(live["closed_count"], 2)
        self.assertEqual(live["raw_sample_count"], 2)
        self.assertEqual(live["paired_clean_sample_count"], 2)
        self.assertEqual(live["ambiguous_count"], 0)
        self.assertEqual(live["raw_win_rate"], 100.0)
        self.assertGreater(live["raw_expectancy_r"], 0.0)

    def test_round24_minor1_cooldown_and_dedup_start_from_delivery_success_ts(self):
        """Minor 1: Cooldown/dedup and alert_history timestamp start from actual completion ts after retries, not attempt-start ts."""
        from unittest.mock import patch
        from engine import DiscordNotifier, Signal

        class _Resp:
            def __init__(self, status, body):
                self.status = status
                self._body = body
                self.headers = {}

            async def json(self, content_type=None):
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Sess:
            closed = False

            def __init__(self, resps):
                self._resps = list(resps)
                self.calls = 0

            def post(self, *a, **kw):
                self.calls += 1
                return self._resps.pop(0)

        async def _run():
            orig_sleep = asyncio.sleep
            now_box = [1000.0]

            async def _adv_sleep(delay):
                now_box[0] += float(delay)
                await orig_sleep(0)

            sess = _Sess([_Resp(429, {"retry_after": 45.0}), _Resp(204, {}), _Resp(204, {})])
            notifier = DiscordNotifier(
                "https://discord.com/api/webhooks/123456789/valid_token_abc",
                alert_cooldown_minutes=1.0,  # 60s
                dedup_window_seconds=60.0,
            )
            notifier._session = sess

            s1 = Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="s1", price=100.0, ts=1700006400)
            s2 = Signal(asset="BTC", timeframe="1h", signal_type="ATR_SPIKE", message="s2", price=100.0, ts=1700006400)

            _orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
            _orig_rule = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED")
            CONFIG["DISCORD_ALERT_WHITELIST"] = ("EMA_CROSS_UP", "ATR_SPIKE")
            CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
            try:
                with patch("engine.time.time", side_effect=lambda: now_box[0]), \
                     patch("engine.asyncio.sleep", side_effect=_adv_sleep):
                    # Starts at 1000, sleeps 45s on 429, succeeds at 1045 -> cooldown/dedup/history ts must be 1045!
                    self.assertTrue(await notifier.dispatch_signal(s1))
                    self.assertEqual(notifier.alert_history[0]["ts"], 1045)

                    # At t=1061 (only 16s after delivery at 1045 < 60s cooldown): MUST suppress s2!
                    now_box[0] = 1061.0
                    self.assertFalse(await notifier.dispatch_signal(s2))
                    self.assertEqual(notifier.get_last_outcome(s2), "suppressed")
                    self.assertEqual(sess.calls, 2)

                    # At t=1106 (61s after 1045): s2 sends cleanly
                    now_box[0] = 1106.0
                    self.assertTrue(await notifier.dispatch_signal(s2))
                    self.assertEqual(sess.calls, 3)
            finally:
                CONFIG["DISCORD_ALERT_WHITELIST"] = _orig_wl
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = _orig_rule

        asyncio.run(_run())

    def test_round24_minor2_url_switch_and_cancel_in_same_turn_propagates_cancellation(self):
        """Minor 2: Switching webhook URL and cancelling send_task in the same turn cancels cleanly without POSTing to new URL."""
        from unittest.mock import patch
        from engine import DiscordNotifier

        url_a = "https://discord.com/api/webhooks/111111111111/webhook_a_cancel"
        url_b = "https://discord.com/api/webhooks/222222222222/webhook_b_cancel"

        class _Resp:
            def __init__(self, status, body):
                self.status = status
                self._body = body
                self.headers = {}

            async def json(self, content_type=None):
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Sess:
            closed = False

            def __init__(self):
                self.posted = []

            def post(self, url, *a, **kw):
                self.posted.append(url)
                return _Resp(429, {"retry_after": 45.0})

        async def _run():
            orig_sleep = asyncio.sleep
            entered_sleep = asyncio.Event()

            async def _slow_sleep(_delay):
                entered_sleep.set()
                await orig_sleep(30.0)

            sess = _Sess()
            notifier = DiscordNotifier(url_a)
            notifier._session = sess

            with patch("engine.asyncio.sleep", side_effect=_slow_sleep):
                send_task = asyncio.create_task(notifier.send("hello", retries=3))
                await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)

                # Same turn: switch URL A -> B AND cancel send_task (simulating shutdown mid-reload)
                notifier.update_config(url_b)
                send_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await send_task

                self.assertEqual(sess.posted, [url_a])

        asyncio.run(_run())


class TestRound25AuditFixes(unittest.TestCase):
    """Regression suite for Round 24 Audit findings (2 Majors + Minor 1)."""

    def test_round25_major1_351_bars_beyond_buffer_recovers_sl_at_bar2_after_startup_sqlite_error(self):
        """Major 1: With >300 bars (351 bars) after signal, transient SQLite write error at bar #2 during startup recovers on next poll and closes SL at bar #2."""
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice, CONFIG

        t0 = 1700000000
        # 59 warmup bars <= t0, plus 351 bars after t0; bar #2 hits SL=95 (low=94)
        hist = [Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0) for i in range(60)]
        post_bars = []
        for idx in range(1, 352):
            ts_i = t0 + idx * 3600
            if idx == 1:
                post_bars.append(Candle(ts=ts_i, open=100.0, high=100.5, low=99.0, close=100.2))
            elif idx == 2:
                post_bars.append(Candle(ts=ts_i, open=100.2, high=101.2, low=99.0, close=99.5))
            else:
                post_bars.append(Candle(ts=ts_i, open=100.0, high=100.5, low=99.0, close=100.0))
        all_bars = hist + post_bars

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_sleep = asyncio.sleep
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "timeframes": ["1h"]}}

                    async def _no_sleep(_):
                        return None

                    asyncio.sleep = _no_sleep

                    db_path = os.path.join(tmp_dir, "r25_m1.db")
                    adv = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                        entry_price=100.0, stop_loss=95.0, take_profit_1=110.0, take_profit_2=115.0,
                        tp_levels=[{"price": 110.0, "pct": 0.5, "label": "TP1"}, {"price": 115.0, "pct": 0.5, "label": "TP2"}],
                    )
                    seed_tr = SignalOutcomeTracker(db_path=db_path)
                    seed_tr.maybe_create_track("BTC", "1h", adv, candle_ts=t0)

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
                    orig_finish = orch.outcome_tracker._finish_track
                    fail_once = {"flag": True}

                    def _flaky_finish(track):
                        if fail_once["flag"] and int(track.closed_at_ts or 0) == t0 + 2 * 3600:
                            fail_once["flag"] = False
                            return False
                        return orig_finish(track)

                    orch.outcome_tracker._finish_track = _flaky_finish

                    async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        if start_ts_utc is not None:
                            return [c for c in all_bars if int(c.ts) >= int(start_ts_utc)]
                        return all_bars[-limit:]

                    orch._fetch = _fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t0 + 351 * 3600 + 60
                    await orch._init_buffers()

                    # Buffer keeps last 300 bars (oldest is bar #52), track stopped at bar #1, _last_processed_close_ts unset
                    self.assertIn("BTC_1h", orch.outcome_tracker._active_tracks)
                    self.assertGreater(int(orch._bufs["BTC"]["1h"]._buf[0].ts), t0 + 2 * 3600)
                    self.assertEqual(int(orch.outcome_tracker._active_tracks["BTC_1h"].last_evaluated_candle_ts), t0 + 3600)

                    # Next poll MUST evaluate bars #2..#351 sequentially without halting on missing indicators for #2..#51
                    res = await orch._process_asset_close("BTC", ["1h"], target_close_ts=t0 + 351 * 3600)
                    self.assertTrue(bool(res))
                    self.assertNotIn("BTC_1h", orch.outcome_tracker._active_tracks)
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t0 + 351 * 3600)

                    conn = _sqlite3.connect(db_path)
                    try:
                        rows = conn.execute("SELECT status, closed_at_ts FROM signal_tracks").fetchall()
                    finally:
                        conn.close()
                    self.assertEqual(rows, [("closed_sl", t0 + 2 * 3600)])
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_round25_major2_xau_reload_empty_fetch_does_not_skip_bar2_sl_with_351_bars(self):
        """Major 2: Empty fetch during reload_asset_buffers(['XAU']) keeps checkpoint intact and avoids buffer-only backfill skipping bar #2 SL."""
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice, CONFIG, _is_xau_weekend_closed_close_ts

        # Build 60 warmup + 351 XAU 1h session-valid candles ending on a weekday
        t_start = 1700006400  # 2023-11-15 00:00 UTC
        xau_bars = []
        cur = t_start
        while len(xau_bars) < 411:
            if not _is_xau_weekend_closed_close_ts(cur, tf_sec=3600):
                idx_post = len(xau_bars) - 59
                if idx_post == 2:
                    xau_bars.append(Candle(ts=cur, open=100.2, high=101.2, low=99.0, close=99.5))
                elif idx_post >= 1:
                    xau_bars.append(Candle(ts=cur, open=100.0, high=100.5, low=99.0, close=100.2))
                else:
                    xau_bars.append(Candle(ts=cur, open=100.0, high=100.5, low=99.0, close=100.0))
            cur += 3600

        t_signal = int(xau_bars[59].ts)
        t_bar2 = int(xau_bars[61].ts)
        t_last = int(xau_bars[-1].ts)

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_sleep = asyncio.sleep
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    CONFIG["assets"] = {"XAU": {**orig_assets["XAU"], "timeframes": ["1h"]}}

                    async def _no_sleep(_):
                        return None

                    asyncio.sleep = _no_sleep

                    db_path = os.path.join(tmp_dir, "r25_m2.db")
                    adv = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                        entry_price=100.0, stop_loss=95.0, take_profit_1=110.0, take_profit_2=115.0,
                        tp_levels=[{"price": 110.0, "pct": 0.5, "label": "TP1"}, {"price": 115.0, "pct": 0.5, "label": "TP2"}],
                    )
                    seed_tr = SignalOutcomeTracker(db_path=db_path)
                    seed_tr.maybe_create_track("XAU", "1h", adv, candle_ts=t_signal)

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
                    orig_finish = orch.outcome_tracker._finish_track
                    fail_once = {"flag": True}

                    def _flaky_finish(track):
                        if fail_once["flag"] and int(track.closed_at_ts or 0) == t_bar2:
                            fail_once["flag"] = False
                            return False
                        return orig_finish(track)

                    orch.outcome_tracker._finish_track = _flaky_finish

                    fetch_mode = {"empty": False}

                    async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        if fetch_mode["empty"]:
                            return []
                        if start_ts_utc is not None:
                            return [c for c in xau_bars if int(c.ts) >= int(start_ts_utc)]
                        return xau_bars[-limit:]

                    orch._fetch = _fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t_last + 60
                    await orch._init_buffers()

                    self.assertIn("XAU_1h", orch.outcome_tracker._active_tracks)
                    self.assertNotIn(("XAU", "1h"), orch._last_processed_close_ts)

                    # Reload while source temporarily returns [] -> must keep checkpoint unset and NOT close expired via buffer fallback!
                    fetch_mode["empty"] = True
                    await orch.reload_asset_buffers(["XAU"])
                    self.assertIn("XAU_1h", orch.outcome_tracker._active_tracks)
                    self.assertNotIn(("XAU", "1h"), orch._last_processed_close_ts)

                    # Source recovers -> subsequent reload closes SL at bar #2!
                    fetch_mode["empty"] = False
                    await orch.reload_asset_buffers(["XAU"])
                    self.assertNotIn("XAU_1h", orch.outcome_tracker._active_tracks)
                    self.assertEqual(orch._last_processed_close_ts[("XAU", "1h")], t_last)

                    conn = _sqlite3.connect(db_path)
                    try:
                        rows = conn.execute("SELECT status, closed_at_ts FROM signal_tracks").fetchall()
                    finally:
                        conn.close()
                    self.assertEqual(rows, [("closed_sl", t_bar2)])
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())

    def test_round25_minor1_live_decide_rejects_pullback_fixture_to_enforce_identical_entry_model(self):
        """Minor 1: live_decide comparison rejects wait_pullback fixtures so all rows use an identical entry model."""
        from engine import compare_tp_sl_geometries

        candles = [
            Candle(ts=1700000000 + i * 3600, open=100.0, high=101.0, low=99.0, close=100.0)
            for i in range(6)
        ]
        pullback_entries = [
            {"candle_index": 0, "direction": "BUY", "entry_type": "wait_pullback", "planned_entry": 95.0, "atr": 2.0},
        ]
        with self.assertRaises(ValueError):
            compare_tp_sl_geometries(
                candles,
                pullback_entries,
                geometries=[{"name": "live_default_40_35_25", "mode": "live_decide"}],
            )


class TestRound26AuditFixes(unittest.TestCase):
    """Regression suite for Round 25 Audit finding (1 Major)."""

    def test_round26_major_partial_reload_then_empty_poll_then_recovery_closes_bar3_sl(self):
        """Partial history up to bar #2 during reload advances checkpoint only to #2 (not #351), waits across empty poll, then closes bar #3 SL upon recovery."""
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice, CONFIG, _is_xau_weekend_closed_close_ts

        # Build 60 warmup + 351 XAU 1h session-valid candles; bar #2 hits SL temporarily (DB fail), bar #3 ALSO hits SL=95 (low=94)
        t_start = 1700006400
        xau_bars = []
        cur = t_start
        while len(xau_bars) < 411:
            if not _is_xau_weekend_closed_close_ts(cur, tf_sec=3600):
                idx_post = len(xau_bars) - 59
                if idx_post == 2:
                    # Bar #2 has SQLite write failure at init, hits TP1+BE SL
                    xau_bars.append(Candle(ts=cur, open=100.2, high=101.2, low=99.0, close=99.5))
                elif idx_post == 3:
                    # Bar #3 hits TP1+BE SL in recovery
                    xau_bars.append(Candle(ts=cur, open=100.2, high=101.2, low=99.0, close=99.5))
                elif idx_post >= 1:
                    xau_bars.append(Candle(ts=cur, open=100.0, high=100.5, low=99.0, close=100.2))
                else:
                    xau_bars.append(Candle(ts=cur, open=100.0, high=100.5, low=99.0, close=100.0))
            cur += 3600

        t_signal = int(xau_bars[59].ts)
        t_bar2 = int(xau_bars[61].ts)
        t_bar3 = int(xau_bars[62].ts)
        t_last = int(xau_bars[-1].ts)
        # Make bar #2 NOT close in recovery (stays OPEN < TP1=101.0)
        bars_recovery = list(xau_bars)
        bars_recovery[61] = Candle(ts=t_bar2, open=100.2, high=100.5, low=99.0, close=99.5)

        async def _run():
            orig_assets = CONFIG["assets"]
            orig_sleep = asyncio.sleep
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    CONFIG["assets"] = {"XAU": {**orig_assets["XAU"], "timeframes": ["1h"]}}

                    async def _no_sleep(_):
                        return None

                    asyncio.sleep = _no_sleep

                    db_path = os.path.join(tmp_dir, "r26_m1.db")
                    adv = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                        entry_price=100.0, stop_loss=95.0, take_profit_1=110.0, take_profit_2=115.0,
                        tp_levels=[{"price": 110.0, "pct": 0.5, "label": "TP1"}, {"price": 115.0, "pct": 0.5, "label": "TP2"}],
                    )
                    seed_tr = SignalOutcomeTracker(db_path=db_path)
                    seed_tr.maybe_create_track("XAU", "1h", adv, candle_ts=t_signal)

                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path=db_path)
                    orig_finish = orch.outcome_tracker._finish_track
                    fail_once = {"flag": True}

                    def _flaky_finish(track):
                        if fail_once["flag"] and int(track.closed_at_ts or 0) == t_bar2:
                            fail_once["flag"] = False
                            return False
                        return orig_finish(track)

                    orch.outcome_tracker._finish_track = _flaky_finish

                    # Mode 1 ("init"): full history -> init fills bar #1, fails SQLite at bar #2 (low=94), buffer has #52..#351
                    mode = {"val": "init"}

                    async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        if mode["val"] == "init":
                            return xau_bars if start_ts_utc is not None else xau_bars[-limit:]
                        if mode["val"] == "partial_to_bar2":
                            # Partial history stops at bar #2 (non-SL bar #2 in recovery) -> processed up to #2!
                            return [c for c in bars_recovery if int(c.ts) <= t_bar2]
                        if mode["val"] == "empty":
                            return []
                        # Full recovery -> includes bar #3..#351
                        return [c for c in bars_recovery if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]

                    orch._fetch = _fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t_last + 60
                    await orch._init_buffers()

                    self.assertIn("XAU_1h", orch.outcome_tracker._active_tracks)
                    self.assertEqual(int(orch.outcome_tracker._active_tracks["XAU_1h"].last_evaluated_candle_ts), t_signal + 3600)

                    # Step 2: Partial reload up to bar #2 -> processes bar #2 (stays open), checkpoint MUST stop at t_bar2 (NOT t_last #351!)
                    mode["val"] = "partial_to_bar2"
                    await orch.reload_asset_buffers(["XAU"])
                    self.assertEqual(orch._last_processed_close_ts.get(("XAU", "1h")), t_bar2)
                    self.assertIn("XAU_1h", orch.outcome_tracker._active_tracks)

                    # Step 3: Empty poll -> must NOT advance past gap or expire at bar #122!
                    mode["val"] = "empty"
                    await orch._process("XAU", "1h")
                    self.assertEqual(orch._last_processed_close_ts.get(("XAU", "1h")), t_bar2)
                    self.assertIn("XAU_1h", orch.outcome_tracker._active_tracks)

                    # Step 4: Full recovery -> processes bar #3 (low=94 <= SL=95) and closes closed_sl at exact t_bar3!
                    mode["val"] = "full"
                    await orch._process("XAU", "1h")
                    self.assertNotIn("XAU_1h", orch.outcome_tracker._active_tracks)
                    self.assertEqual(orch._last_processed_close_ts.get(("XAU", "1h")), t_last)

                    conn = _sqlite3.connect(db_path)
                    try:
                        rows = conn.execute("SELECT status, closed_at_ts FROM signal_tracks").fetchall()
                    finally:
                        conn.close()
                    self.assertEqual(rows, [("closed_sl", t_bar3)])
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())


class TestRound27AuditFixes(unittest.TestCase):
    def test_round27_major1_open_track_closes_sl_on_1h_when_4h_delayed_across_reload_poll_and_restart(self):
        """Major 1: Already-open XAU 1h track evaluates SL at settled 1700020800 consistently across reload, poll, and restart even when 4h is delayed."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import CircularBuffer, IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice, CONFIG

        t_signal = 1700006400   # 2023-11-15 00:00 UTC (1h + 4h shared)
        t_eval_done = 1700017200  # 2023-11-15 03:00 UTC (already evaluated)
        t_sl = 1700020800       # 2023-11-15 04:00 UTC (1h + 4h shared; 1h hits SL=95, 4h delayed)
        obs_ts = t_sl + 60

        bars_1h = [
            Candle(
                ts=t_signal - i * 3600,
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0,
                volume=100.0,
            )
            for i in range(60, 0, -1)
        ]
        # t_signal..t_eval_done (non-TP/SL bars) + t_sl (TP1 + BE SL hit)
        for ts_step in [t_signal, 1700010000, 1700013600, t_eval_done]:
            bars_1h.append(
                Candle(ts=ts_step, open=100.0, high=100.5, low=99.0, close=100.0, volume=100.0)
            )
        bars_1h.append(
            Candle(ts=t_sl, open=100.2, high=101.2, low=99.0, close=99.5, volume=100.0)
        )

        bars_4h_base = [
            Candle(
                ts=t_signal - i * 14400,
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0,
                volume=400.0,
            )
            for i in range(60, 0, -1)
        ]
        bars_4h_base.append(Candle(ts=t_signal, open=100.0, high=101.0, low=99.0, close=100.0, volume=400.0))

        def _seed_open_track(db_path: str) -> SignalOutcomeTracker:
            tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
            adv = TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=100.0,
                stop_loss=95.0,
                take_profit_1=105.0,
                take_profit_2=110.0,
            )
            tr = tracker.maybe_create_track("XAU", "1h", adv, candle_ts=t_signal)
            self.assertIsNotNone(tr)
            for c in [b for b in bars_1h if t_signal < int(b.ts) <= t_eval_done]:
                tracker.process_closed_candle("XAU", "1h", c)
            active = tracker._active_tracks.get("XAU_1h")
            self.assertIsNotNone(active)
            self.assertEqual(active.status, TrackStatus.OPEN.value)
            self.assertEqual(int(active.last_evaluated_candle_ts), t_eval_done)
            return tracker

        def _run_mode(mode: str):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_sleep = asyncio.sleep
                bars_4h = list(bars_4h_base)
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = f"{tmp_dir}/tracker.db"
                        tracker = _seed_open_track(db_path)

                        async def _no_sleep(*_args, **_kwargs):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "XAU": {
                                "enabled": True,
                                "source": "twelvedata",
                                "symbol": "XAU/USD",
                                "timeframes": ["1h", "4h"],
                                "poll_interval": 300,
                            }
                        }
                        orch = IndicatorOrchestrator()
                        orch.outcome_tracker = tracker
                        include_4h_t_sl = {"val": False}

                        async def _fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            if tf == "1h":
                                return [c for c in bars_1h if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]
                            return [
                                c
                                for c in bars_4h
                                if (include_4h_t_sl["val"] or int(c.ts) < t_sl)
                                and (start_ts_utc is None or int(c.ts) >= int(start_ts_utc))
                            ]

                        orch._fetch = _fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: obs_ts

                        if mode == "restart":
                            await orch._init_buffers()
                        elif mode in ("reload", "poll"):
                            orch._bufs["XAU"] = {
                                "1h": CircularBuffer(CONFIG["buffer_size"], "XAU", "1h"),
                                "4h": CircularBuffer(CONFIG["buffer_size"], "XAU", "4h"),
                            }
                            for c in [b for b in bars_1h if int(b.ts) <= t_eval_done]:
                                orch._push_if_not_older(orch._bufs["XAU"]["1h"], c)
                            for c in bars_4h:
                                orch._push_if_not_older(orch._bufs["XAU"]["4h"], c)
                            orch._last_processed_close_ts[("XAU", "1h")] = t_eval_done
                            orch._last_processed_close_ts[("XAU", "4h")] = t_signal
                            if mode == "reload":
                                await orch.reload_asset_buffers(["XAU"])
                            else:
                                await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_sl)

                        cp_after_delay = orch._last_processed_close_ts.get(("XAU", "1h"))
                        conn = _sqlite3.connect(db_path)
                        try:
                            row = conn.execute(
                                "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks"
                            ).fetchone()
                        finally:
                            conn.close()

                        # When 4h arrives later in poll mode, MTF checkpoint catches up to t_sl without double-touching closed track
                        cp_after_sync = None
                        if mode == "poll":
                            bars_4h.append(Candle(ts=t_sl, open=100.0, high=101.0, low=94.0, close=94.5, volume=400.0))
                            include_4h_t_sl["val"] = True
                            await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_sl)
                            cp_after_sync = orch._last_processed_close_ts.get(("XAU", "1h"))

                        return row, cp_after_delay, cp_after_sync
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

            return asyncio.run(_inner())

        row_restart, cp_restart, _ = _run_mode("restart")
        row_reload, cp_reload, _ = _run_mode("reload")
        row_poll, cp_poll, cp_poll_sync = _run_mode("poll")

        expected_row = ("closed_sl", 100.0, t_sl, t_sl)
        self.assertEqual(row_restart, expected_row)
        self.assertEqual(row_reload, expected_row)
        self.assertEqual(row_poll, expected_row)

        # Decision checkpoint stays before unpaired t_sl until 4h arrives
        self.assertEqual(cp_restart, t_eval_done)
        self.assertEqual(cp_reload, t_eval_done)
        self.assertEqual(cp_poll, t_eval_done)
        self.assertEqual(cp_poll_sync, t_sl)

    def test_round27_major2_limit_order_fill_precedes_close_advice_invalidation(self):
        """Major 2: BUY/SELL limit orders filled at open/intrabar are not cancelled by close-bar invalidated advice, matching restart backfill."""
        import sqlite3 as _sqlite3
        from engine import SignalOutcomeTracker, TrackStatus, TradeAdvice, CONFIG

        t0 = 1700000000
        t1 = t0 + 3600

        with tempfile.TemporaryDirectory() as tmp_dir:
            # 1) BUY limit filled at open (open=99 <= 100) and SL hit (low=94 <= 95), close advice is invalidated
            db_buy = f"{tmp_dir}/buy.db"
            tr_buy = SignalOutcomeTracker(db_buy, dict(CONFIG))
            adv_buy = TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="wait_pullback",
                entry_price=100.0,
                stop_loss=95.0,
                take_profit_1=110.0,
                take_profit_2=120.0,
                tp_levels=[
                    {"tier": "tp1", "price": 110.0, "pct": 0.40},
                    {"tier": "tp2", "price": 115.0, "pct": 0.35},
                    {"tier": "tp3", "price": 120.0, "pct": 0.25},
                ],
                validity={"status": "fresh", "reason": None},
            )
            tr_buy.maybe_create_track("BTC", "1h", adv_buy, candle_ts=t0)
            close_inv_adv = TradeAdvice(
                action="BUY",
                confidence="Thấp",
                confidence_score=1,
                entry_type="wait_pullback",
                entry_price=100.0,
                stop_loss=95.0,
                take_profit_1=110.0,
                take_profit_2=120.0,
                validity={"status": "invalidated", "reason": "close below SL"},
            )
            c_buy = Candle(ts=t1, open=99.0, high=99.5, low=94.0, close=94.5, volume=100.0)
            res_buy = tr_buy.process_closed_candle("BTC", "1h", c_buy, latest_advice=close_inv_adv)
            self.assertIsNotNone(res_buy)
            self.assertEqual(res_buy.status, TrackStatus.OPEN.value)
            self.assertEqual(res_buy.actual_entry, 99.0)

            # Compare with backfill after restart (latest_advice=None) -> identical outcome
            db_buy_bf = f"{tmp_dir}/buy_bf.db"
            tr_buy_bf = SignalOutcomeTracker(db_buy_bf, dict(CONFIG))
            tr_buy_bf.maybe_create_track("BTC", "1h", adv_buy, candle_ts=t0)
            tr_buy_bf.backfill_active_tracks("BTC", "1h", [c_buy])
            c1 = _sqlite3.connect(db_buy)
            c2 = _sqlite3.connect(db_buy_bf)
            try:
                r1 = c1.execute("SELECT status, actual_entry, closed_at_ts, realized_r FROM signal_tracks").fetchone()
                r2 = c2.execute("SELECT status, actual_entry, closed_at_ts, realized_r FROM signal_tracks").fetchone()
            finally:
                c1.close()
                c2.close()
            self.assertEqual(r1, r2)

            # 2) SELL limit filled at open (open=101 >= 100); close advice is invalidated, entry-bar suppression holds OPEN
            db_sell = f"{tmp_dir}/sell.db"
            tr_sell = SignalOutcomeTracker(db_sell, dict(CONFIG))
            adv_sell = TradeAdvice(
                action="SELL",
                confidence="Cao",
                confidence_score=4,
                entry_type="wait_pullback",
                entry_price=100.0,
                stop_loss=None,
                take_profit_1=99.0,
                validity={"status": "fresh", "reason": None},
            )
            tr_sell.maybe_create_track("ETH", "1h", adv_sell, candle_ts=t0)
            c_sell = Candle(ts=t1, open=101.0, high=106.0, low=100.5, close=105.5, volume=100.0)
            res_sell = tr_sell.process_closed_candle("ETH", "1h", c_sell, latest_advice=close_inv_adv)
            self.assertIsNotNone(res_sell)
            self.assertEqual(res_sell.status, TrackStatus.OPEN.value)
            self.assertEqual(res_sell.actual_entry, 101.0)

            # 3) BUY limit NOT filled (low=101 > 100) + close advice invalidated -> still cancelled as INVALIDATED with actual_entry=None
            db_unfilled = f"{tmp_dir}/unfilled.db"
            tr_unf = SignalOutcomeTracker(db_unfilled, dict(CONFIG))
            tr_unf.maybe_create_track("SOL", "1h", adv_buy, candle_ts=t0)
            c_unf = Candle(ts=t1, open=103.0, high=104.0, low=101.0, close=102.0, volume=100.0)
            res_unf = tr_unf.process_closed_candle("SOL", "1h", c_unf, latest_advice=close_inv_adv)
            self.assertIsNotNone(res_unf)
            self.assertEqual(res_unf.status, TrackStatus.INVALIDATED.value)
            self.assertIsNone(res_unf.actual_entry)


class TestRound28AuditFixes(unittest.TestCase):
    def test_round28_major_pending_market_and_limit_orders_match_across_poll_reload_restart_and_4h_sync(self):
        """Major: PENDING_ENTRY (both 'now' market and 'wait_pullback' limit) fill & SL identically across poll, reload, restart when 4h is delayed, and advance cleanly when 4h arrives."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import CircularBuffer, IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice, CONFIG

        t_signal = 1700017200  # 2023-11-15 03:00 UTC (1h created signal bar)
        t_next = 1700020800    # 2023-11-15 04:00 UTC (1h + 4h shared; 1h settled open=99 low=94 close=94.5, 4h delayed)
        obs_ts = t_next + 60
        t0_4h = 1700006400     # 2023-11-15 00:00 UTC

        bars_1h = [
            Candle(
                ts=t_signal - i * 3600,
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0,
                volume=100.0,
            )
            for i in range(60, 0, -1)
        ]
        bars_1h.append(Candle(ts=t_signal, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0))
        bars_1h.append(Candle(ts=t_next, open=99.0, high=99.5, low=94.0, close=94.5, volume=100.0))

        bars_4h_base = [
            Candle(
                ts=t0_4h - i * 14400,
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0,
                volume=400.0,
            )
            for i in range(60, 0, -1)
        ]
        bars_4h_base.append(Candle(ts=t0_4h, open=100.0, high=101.0, low=99.0, close=100.0, volume=400.0))

        def _run_case(entry_type: str, mode: str):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_sleep = asyncio.sleep
                bars_4h = list(bars_4h_base)
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = f"{tmp_dir}/tracker.db"
                        tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                        adv = TradeAdvice(
                            action="BUY",
                            confidence="Cao",
                            confidence_score=4,
                            entry_type=entry_type,
                            entry_price=100.0,
                            stop_loss=95.0,
                            take_profit_1=105.0,
                            take_profit_2=110.0,
                        )
                        tr = tracker.maybe_create_track("XAU", "1h", adv, candle_ts=t_signal)
                        self.assertIsNotNone(tr)
                        self.assertEqual(tr.status, TrackStatus.PENDING_ENTRY.value)

                        async def _no_sleep(*_args, **_kwargs):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "XAU": {
                                "enabled": True,
                                "source": "twelvedata",
                                "symbol": "XAU/USD",
                                "timeframes": ["1h", "4h"],
                                "poll_interval": 300,
                            }
                        }
                        orch = IndicatorOrchestrator()
                        orch.outcome_tracker = tracker
                        include_4h_t_next = {"val": False}

                        async def _fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            if tf == "1h":
                                return [c for c in bars_1h if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]
                            return [
                                c
                                for c in bars_4h
                                if (include_4h_t_next["val"] or int(c.ts) < t_next)
                                and (start_ts_utc is None or int(c.ts) >= int(start_ts_utc))
                            ]

                        orch._fetch = _fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: obs_ts

                        if mode == "restart":
                            await orch._init_buffers()
                        else:
                            orch._bufs["XAU"] = {
                                "1h": CircularBuffer(CONFIG["buffer_size"], "XAU", "1h"),
                                "4h": CircularBuffer(CONFIG["buffer_size"], "XAU", "4h"),
                            }
                            for c in [b for b in bars_1h if int(b.ts) <= t_signal]:
                                orch._push_if_not_older(orch._bufs["XAU"]["1h"], c)
                            for c in bars_4h:
                                orch._push_if_not_older(orch._bufs["XAU"]["4h"], c)
                            orch._last_processed_close_ts[("XAU", "1h")] = t_signal
                            orch._last_processed_close_ts[("XAU", "4h")] = t0_4h
                            if mode == "reload":
                                await orch.reload_asset_buffers(["XAU"])
                            else:
                                await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_next)

                        cp_delay_1h = orch._last_processed_close_ts.get(("XAU", "1h"))
                        conn = _sqlite3.connect(db_path)
                        try:
                            row_delay = conn.execute(
                                "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks"
                            ).fetchone()
                        finally:
                            conn.close()

                        # Now 4h arrives on the next poll at t_next -> MTF checkpoint advances to t_next; track result stays untouched
                        bars_4h.append(Candle(ts=t_next, open=99.0, high=99.5, low=94.0, close=94.5, volume=400.0))
                        include_4h_t_next["val"] = True
                        await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_next)
                        cp_sync_1h = orch._last_processed_close_ts.get(("XAU", "1h"))
                        cp_sync_4h = orch._last_processed_close_ts.get(("XAU", "4h"))
                        conn = _sqlite3.connect(db_path)
                        try:
                            row_sync = conn.execute(
                                "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks WHERE signal_candle_ts=?",
                                (t_signal,),
                            ).fetchone()
                        finally:
                            conn.close()

                        return row_delay, row_sync, cp_delay_1h, cp_sync_1h, cp_sync_4h
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

            return asyncio.run(_inner())

        expected_row = ("open", 99.0, t_next, None)
        for et in ("now", "wait_pullback"):
            for md in ("poll", "reload", "restart"):
                row_delay, row_sync, cp_delay_1h, cp_sync_1h, cp_sync_4h = _run_case(et, md)
                self.assertEqual(row_delay, expected_row, f"Mismatch before 4h arrival for ({et}, {md})")
                self.assertEqual(row_sync, expected_row, f"Mismatch after 4h arrival for ({et}, {md})")
                self.assertEqual(cp_delay_1h, t_signal, f"Decision checkpoint moved prematurely for ({et}, {md})")
                self.assertEqual(cp_sync_1h, t_next, f"1h checkpoint did not sync after 4h arrival for ({et}, {md})")
                self.assertEqual(cp_sync_4h, t_next, f"4h checkpoint did not sync after 4h arrival for ({et}, {md})")

    def test_round28_major_unfilled_pending_limit_expiry_and_delayed_4h_invalidation_consistent_across_flows(self):
        """Major: Unfilled BUY limit evaluates pending bars / expiry identically across poll, reload, restart, and applies delayed 4h invalidated advice without double-counting."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import CircularBuffer, IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice, CONFIG

        t_signal = 1700017200  # 2023-11-15 03:00 UTC
        t_next = 1700020800    # 2023-11-15 04:00 UTC (1h + 4h shared; unfilled low=101 > 100)
        obs_ts = t_next + 60
        t0_4h = 1700006400

        bars_1h = [
            Candle(ts=t_signal - i * 3600, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0)
            for i in range(60, 0, -1)
        ]
        bars_1h.append(Candle(ts=t_signal, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0))
        bars_1h.append(Candle(ts=t_next, open=103.0, high=104.0, low=101.0, close=102.0, volume=100.0))

        bars_4h_base = [
            Candle(ts=t0_4h - i * 14400, open=100.0, high=101.0, low=99.0, close=100.0, volume=400.0)
            for i in range(60, 0, -1)
        ]
        bars_4h_base.append(Candle(ts=t0_4h, open=100.0, high=101.0, low=99.0, close=100.0, volume=400.0))

        def _run_mode(mode: str, pending_limit: int, delayed_invalidated: bool):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_pending = _copy.deepcopy(CONFIG["TRACK_PENDING_EXPIRY_CANDLES"])
                orig_sleep = asyncio.sleep
                bars_4h = list(bars_4h_base)
                try:
                    CONFIG["TRACK_PENDING_EXPIRY_CANDLES"] = {"1h": pending_limit, "4h": 5}
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = f"{tmp_dir}/tracker.db"
                        tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                        adv = TradeAdvice(
                            action="BUY",
                            confidence="Cao",
                            confidence_score=4,
                            entry_type="wait_pullback",
                            entry_price=100.0,
                            stop_loss=95.0,
                            take_profit_1=105.0,
                            take_profit_2=110.0,
                        )
                        tracker.maybe_create_track("XAU", "1h", adv, candle_ts=t_signal)

                        async def _no_sleep(*_args, **_kwargs):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "XAU": {
                                "enabled": True,
                                "source": "twelvedata",
                                "symbol": "XAU/USD",
                                "timeframes": ["1h", "4h"],
                                "poll_interval": 300,
                            }
                        }
                        orch = IndicatorOrchestrator()
                        orch.outcome_tracker = tracker
                        include_4h_t_next = {"val": False}

                        async def _fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            if tf == "1h":
                                return [c for c in bars_1h if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]
                            return [
                                c
                                for c in bars_4h
                                if (include_4h_t_next["val"] or int(c.ts) < t_next)
                                and (start_ts_utc is None or int(c.ts) >= int(start_ts_utc))
                            ]

                        orch._fetch = _fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: obs_ts

                        if delayed_invalidated:
                            orig_compute = orch._compute_advice_for_asset

                            def _compute_with_inv(a, tf, ind, decision_ts_utc=None):
                                if a == "XAU" and tf == "1h" and decision_ts_utc == t_next:
                                    inv_adv = TradeAdvice(
                                        action="BUY",
                                        confidence="Thấp",
                                        confidence_score=1,
                                        entry_type="wait_pullback",
                                        entry_price=100.0,
                                        stop_loss=95.0,
                                        take_profit_1=105.0,
                                        validity={"status": "invalidated", "reason": "delayed 4h mismatch"},
                                    )
                                    orch._latest_advice.setdefault(a, {})[tf] = inv_adv
                                    return inv_adv
                                return orig_compute(a, tf, ind, decision_ts_utc=decision_ts_utc)

                            orch._compute_advice_for_asset = _compute_with_inv

                        if mode == "restart":
                            await orch._init_buffers()
                        else:
                            orch._bufs["XAU"] = {
                                "1h": CircularBuffer(CONFIG["buffer_size"], "XAU", "1h"),
                                "4h": CircularBuffer(CONFIG["buffer_size"], "XAU", "4h"),
                            }
                            for c in [b for b in bars_1h if int(b.ts) <= t_signal]:
                                orch._push_if_not_older(orch._bufs["XAU"]["1h"], c)
                            for c in bars_4h:
                                orch._push_if_not_older(orch._bufs["XAU"]["4h"], c)
                            orch._last_processed_close_ts[("XAU", "1h")] = t_signal
                            orch._last_processed_close_ts[("XAU", "4h")] = t0_4h
                            if mode == "reload":
                                await orch.reload_asset_buffers(["XAU"])
                            else:
                                await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_next)

                        conn = _sqlite3.connect(db_path)
                        try:
                            row_before = conn.execute(
                                "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks WHERE signal_candle_ts=?",
                                (t_signal,),
                            ).fetchone()
                        finally:
                            conn.close()

                        bars_4h.append(Candle(ts=t_next, open=103.0, high=104.0, low=101.0, close=102.0, volume=400.0))
                        include_4h_t_next["val"] = True
                        await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_next)

                        conn = _sqlite3.connect(db_path)
                        try:
                            row_after = conn.execute(
                                "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks WHERE signal_candle_ts=?",
                                (t_signal,),
                            ).fetchone()
                        finally:
                            conn.close()
                        pending_elapsed = (
                            orch.outcome_tracker._active_tracks["XAU_1h"].pending_bars_elapsed
                            if "XAU_1h" in orch.outcome_tracker._active_tracks
                            else None
                        )
                        return row_before, row_after, pending_elapsed
                finally:
                    CONFIG["assets"] = orig_assets
                    CONFIG["TRACK_PENDING_EXPIRY_CANDLES"] = orig_pending
                    asyncio.sleep = orig_sleep

            return asyncio.run(_inner())

        # Case A: pending_limit=1 -> holds pending_entry while 4h is delayed so late MTF advice can evaluate first, then expires when 4h arrives
        for md in ("poll", "reload", "restart"):
            row_before, row_after, _ = _run_mode(md, pending_limit=1, delayed_invalidated=False)
            self.assertEqual(row_before, ("pending_entry", None, t_signal, None), f"Premature advance before 4h for {md}")
            self.assertEqual(row_after, ("expired", None, t_next, t_next), f"Post-4h expiry mismatch for {md}")

        # Case B: pending_limit=5, non-invalidated -> holds before 4h, advances cleanly to pending_bars_elapsed=1 when 4h arrives
        for md in ("poll", "reload", "restart"):
            row_before, row_after, pending_elapsed = _run_mode(md, pending_limit=5, delayed_invalidated=False)
            self.assertEqual(row_before, ("pending_entry", None, t_signal, None))
            self.assertEqual(row_after, ("pending_entry", None, t_next, None))
            self.assertEqual(pending_elapsed, 1)

        # Case C: pending_limit=5, 4h arrives with invalidated MTF advice at t_next -> invalidated consistently across all 3 flows!
        for md in ("poll", "reload", "restart"):
            row_before, row_after, _ = _run_mode(md, pending_limit=5, delayed_invalidated=True)
            self.assertEqual(row_before, ("pending_entry", None, t_signal, None))
            self.assertEqual(row_after, ("invalidated", None, t_next, t_next))


class TestRound29AuditFixes(unittest.TestCase):
    def test_round29_major1_limit_order_defers_unfilled_unsynced_bar_so_late_4h_after_multiple_1h_cancels_before_fill_or_expires(self):
        """Major 1: Unfilled BUY limit at unsynced 04:00 defers across poll/reload/restart even after 05:00..06:00 settle; late 4h cancels INVALIDATED or EXPIRED at 04:00 instead of falsely filling 05:00."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import CircularBuffer, IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice, CONFIG

        t0_4h = 1700006400     # 00:00 UTC
        t_signal = 1700017200  # 03:00 UTC
        t_0400 = 1700020800    # 04:00 UTC (shared 1h+4h; 1h low=101 > 100 unfilled)
        t_0500 = 1700024400    # 05:00 UTC (1h open=99, low=94 — would fill & SL if not cancelled at 04:00!)
        t_0600 = 1700028000    # 06:00 UTC (additional settled 1h bar)
        obs_ts = t_0600 + 60

        bars_1h_base = [
            Candle(ts=t_signal - i * 3600, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0)
            for i in range(60, 0, -1)
        ] + [
            Candle(ts=t_signal, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0),
            Candle(ts=t_0400, open=102.0, high=104.0, low=101.0, close=103.0, volume=100.0),
            Candle(ts=t_0500, open=99.0, high=99.5, low=94.0, close=94.5, volume=100.0),
            Candle(ts=t_0600, open=95.0, high=96.0, low=94.0, close=95.5, volume=100.0),
        ]
        bars_4h_base = [
            Candle(ts=t0_4h - i * 14400, open=100.0, high=101.0, low=99.0, close=100.0, volume=400.0)
            for i in range(60, 0, -1)
        ] + [
            Candle(ts=t0_4h, open=100.0, high=101.0, low=99.0, close=100.0, volume=400.0),
        ]

        def _run_scenario(mode: str, invalidate_at_0400: bool, pending_limit: int, on_time_4h: bool):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_pending = _copy.deepcopy(CONFIG["TRACK_PENDING_EXPIRY_CANDLES"])
                orig_sleep = asyncio.sleep
                bars_4h = list(bars_4h_base)
                if on_time_4h:
                    bars_4h.append(Candle(ts=t_0400, open=102.0, high=104.0, low=101.0, close=103.0, volume=400.0))
                try:
                    CONFIG["TRACK_PENDING_EXPIRY_CANDLES"] = {"1h": pending_limit, "4h": 5}
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = f"{tmp_dir}/r29_m1.db"
                        tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                        adv = TradeAdvice(
                            action="BUY",
                            confidence="Cao",
                            confidence_score=4,
                            entry_type="wait_pullback",
                            entry_price=100.0,
                            stop_loss=95.0,
                            take_profit_1=105.0,
                            take_profit_2=110.0,
                        )
                        tracker.maybe_create_track("XAU", "1h", adv, candle_ts=t_signal)

                        async def _no_sleep(*_args, **_kwargs):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "XAU": {
                                "enabled": True,
                                "source": "twelvedata",
                                "symbol": "XAU/USD",
                                "timeframes": ["1h", "4h"],
                                "poll_interval": 300,
                            }
                        }
                        orch = IndicatorOrchestrator()
                        orch.outcome_tracker = tracker

                        if on_time_4h:
                            bars_1h = [c for c in bars_1h_base if int(c.ts) <= t_0500]
                            eff_obs = t_0500 + 60
                        else:
                            bars_1h = list(bars_1h_base)
                            eff_obs = obs_ts

                        async def _fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            src = bars_1h if tf == "1h" else bars_4h
                            return [c for c in src if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]

                        orch._fetch = _fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: eff_obs

                        orig_compute = orch._compute_advice_for_asset

                        def _custom_advice(a, tf, ind, decision_ts_utc=None):
                            if a == "XAU" and tf == "1h" and decision_ts_utc == t_0400:
                                status = "invalidated" if invalidate_at_0400 else "fresh"
                                res_adv = TradeAdvice(
                                    action="BUY" if not invalidate_at_0400 else "WAIT",
                                    confidence="Cao" if not invalidate_at_0400 else "Thấp",
                                    confidence_score=4 if not invalidate_at_0400 else 1,
                                    entry_type="wait_pullback",
                                    entry_price=100.0,
                                    stop_loss=95.0,
                                    take_profit_1=105.0,
                                    validity={"status": status, "reason": "test_0400"},
                                )
                                orch._latest_advice.setdefault(a, {})[tf] = res_adv
                                return res_adv
                            return orig_compute(a, tf, ind, decision_ts_utc=decision_ts_utc)

                        orch._compute_advice_for_asset = _custom_advice

                        if mode == "restart":
                            await orch._init_buffers()
                        else:
                            orch._bufs["XAU"] = {
                                "1h": CircularBuffer(CONFIG["buffer_size"], "XAU", "1h"),
                                "4h": CircularBuffer(CONFIG["buffer_size"], "XAU", "4h"),
                            }
                            for c in [b for b in bars_1h if int(b.ts) <= t_signal]:
                                orch._push_if_not_older(orch._bufs["XAU"]["1h"], c)
                            for c in bars_4h_base:
                                orch._push_if_not_older(orch._bufs["XAU"]["4h"], c)
                            orch._last_processed_close_ts[("XAU", "1h")] = t_signal
                            orch._last_processed_close_ts[("XAU", "4h")] = t0_4h
                            if mode == "reload":
                                await orch.reload_asset_buffers(["XAU"])
                            else:
                                await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_0400)

                        conn = _sqlite3.connect(db_path)
                        try:
                            row_step1 = conn.execute(
                                "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks WHERE signal_candle_ts=?",
                                (t_signal,),
                            ).fetchone()
                        finally:
                            conn.close()

                        row_step2 = row_step1
                        if not on_time_4h:
                            bars_4h.append(Candle(ts=t_0400, open=102.0, high=104.0, low=101.0, close=103.0, volume=400.0))
                            await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_0400)
                            conn = _sqlite3.connect(db_path)
                            try:
                                row_step2 = conn.execute(
                                    "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks WHERE signal_candle_ts=?",
                                    (t_signal,),
                                ).fetchone()
                            finally:
                                conn.close()
                        return row_step1, row_step2
                finally:
                    CONFIG["assets"] = orig_assets
                    CONFIG["TRACK_PENDING_EXPIRY_CANDLES"] = orig_pending
                    asyncio.sleep = orig_sleep

            return asyncio.run(_inner())

        # Baseline on-time 4h with invalidated advice at 04:00 -> invalidated at 04:00, actual_entry=None
        _, on_time_inv = _run_scenario("poll", invalidate_at_0400=True, pending_limit=5, on_time_4h=True)
        self.assertEqual(on_time_inv, ("invalidated", None, t_0400, t_0400))

        # Delayed 4h (arriving AFTER 04:00, 05:00, 06:00 settled) -> MUST match on-time result across poll, reload, restart!
        for md in ("poll", "reload", "restart"):
            before_inv, after_inv = _run_scenario(md, invalidate_at_0400=True, pending_limit=5, on_time_4h=False)
            self.assertEqual(before_inv, ("pending_entry", None, t_signal, None), f"Premature advance in {md}")
            self.assertEqual(after_inv, on_time_inv, f"Delayed 4h invalidated mismatch in {md}")

        # Pending expiry threshold reached at 04:00 (pending_limit=1, valid advice at 04:00) -> expires at 04:00 across all flows!
        _, on_time_exp = _run_scenario("poll", invalidate_at_0400=False, pending_limit=1, on_time_4h=True)
        self.assertEqual(on_time_exp, ("expired", None, t_0400, t_0400))
        for md in ("poll", "reload", "restart"):
            before_exp, after_exp = _run_scenario(md, invalidate_at_0400=False, pending_limit=1, on_time_4h=False)
            self.assertEqual(before_exp, ("pending_entry", None, t_signal, None))
            self.assertEqual(after_exp, on_time_exp, f"Delayed 4h expiry mismatch in {md}")

        # Non-invalidated with pending_limit=5 -> fills at 05:00 and holds OPEN across 06:00 (no premature SL before TP1/Liq) across all flows!
        for md in ("poll", "reload", "restart"):
            _, after_fill = _run_scenario(md, invalidate_at_0400=False, pending_limit=5, on_time_4h=False)
            self.assertEqual(after_fill, ("open", 99.0, t_0600, None), f"Delayed 4h valid fill mismatch in {md}")

    def test_round29_major2_reload_and_restart_replay_synced_bars_and_create_intermediate_tracks_like_poll(self):
        """Major 2: Using real ConfluenceDecisionEngine.decide(), reload and restart replay synced bars chronologically, creating intermediate tracks identically to poll with 0 historical webhook alerts."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import (
            CircularBuffer,
            IndicatorOrchestrator,
            SignalOutcomeTracker,
            TradeAdvice,
            CONFIG,
            _compute_indicators_with_zone,
        )

        t0_4h = 1700006400     # 00:00 UTC
        t_signal = 1700017200  # 03:00 UTC
        t_0400 = 1700020800    # 04:00 UTC (shared 1h+4h; closes pre-existing T1 AND emits real BUY signal T2!)
        t_0500 = 1700024400    # 05:00 UTC (1h synced with 4h 04:00; evaluates T2!)
        obs_ts = t_0500 + 60

        # Smooth uptrend up to 03:00, then strong bullish candle at 04:00 with low wick hitting T1's SL
        bars_1h = []
        for idx in range(60):
            ts_i = t_signal - (60 - idx) * 3600
            px = 120.0 + idx * 0.4
            bars_1h.append(Candle(ts=ts_i, open=px - 0.2, high=px + 0.5, low=px - 0.5, close=px, volume=100.0))
        bars_1h.append(Candle(ts=t_signal, open=143.8, high=144.5, low=143.5, close=144.2, volume=100.0))
        # At 04:00: low=135.0 closes T1 (SL=138.0), close=152.0 creates strong bullish EMA+MACD+RSI signal!
        bars_1h.append(Candle(ts=t_0400, open=144.2, high=153.0, low=135.0, close=152.0, volume=500.0))
        # At 05:00: pullback + bounce hits entry_zone & volatile range
        bars_1h.append(Candle(ts=t_0500, open=152.0, high=158.0, low=140.0, close=156.0, volume=500.0))

        bars_4h = []
        for idx in range(60):
            ts_i = t0_4h - (60 - idx) * 14400
            px = 120.0 + idx * 0.4
            bars_4h.append(Candle(ts=ts_i, open=px - 0.2, high=px + 0.5, low=px - 0.5, close=px, volume=400.0))
        bars_4h.append(Candle(ts=t0_4h, open=143.6, high=144.5, low=143.2, close=144.0, volume=400.0))
        bars_4h.append(Candle(ts=t_0400, open=144.0, high=153.0, low=143.5, close=152.0, volume=800.0))

        class _SpyNotifier:
            _webhook_url = "https://discord.com/api/webhooks/123456789/abc_valid_token"
            _cooldown_seconds = 0.0

            def __init__(self):
                self.sent = []

            async def dispatch_signal(self, sig):
                self.sent.append(sig)
                return True

        def _run_mode(mode: str):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_sleep = asyncio.sleep
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = f"{tmp_dir}/r29_m2.db"
                        tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                        # Pre-existing T1 created at t_signal-3600 (filled at t_signal, closes TP3 at t_0400 high=153.0!)
                        adv_t1 = TradeAdvice(
                            action="BUY",
                            confidence="Cao",
                            confidence_score=4,
                            entry_type="now",
                            entry_price=144.2,
                            stop_loss=None,
                            take_profit_1=145.6,
                        )
                        tracker.maybe_create_track("XAU", "1h", adv_t1, candle_ts=t_signal - 3600)
                        tracker.process_closed_candle("XAU", "1h", Candle(ts=t_signal, open=144.2, high=144.5, low=143.5, close=144.2, volume=100.0))

                        async def _no_sleep(*_args, **_kwargs):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "XAU": {
                                "enabled": True,
                                "source": "twelvedata",
                                "symbol": "XAU/USD",
                                "timeframes": ["1h", "4h"],
                                "poll_interval": 300,
                            }
                        }
                        orch = IndicatorOrchestrator()
                        orch.outcome_tracker = tracker
                        spy = _SpyNotifier()
                        orch._notifier = spy

                        async def _fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            src = bars_1h if tf == "1h" else bars_4h
                            return [c for c in src if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]

                        orch._fetch = _fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: obs_ts

                        if mode == "restart":
                            await orch._init_buffers()
                        else:
                            orch._bufs["XAU"] = {
                                "1h": CircularBuffer(CONFIG["buffer_size"], "XAU", "1h"),
                                "4h": CircularBuffer(CONFIG["buffer_size"], "XAU", "4h"),
                            }
                            for c in [b for b in bars_1h if int(b.ts) <= t_signal]:
                                orch._push_if_not_older(orch._bufs["XAU"]["1h"], c)
                            for c in [b for b in bars_4h if int(b.ts) <= t0_4h]:
                                orch._push_if_not_older(orch._bufs["XAU"]["4h"], c)
                            orch._last_processed_close_ts[("XAU", "1h")] = t_signal
                            orch._last_processed_close_ts[("XAU", "4h")] = t0_4h
                            for tfn in ("1h", "4h"):
                                ind_init = _compute_indicators_with_zone(orch._bufs["XAU"][tfn])
                                if ind_init:
                                    orch._latest_indicators.setdefault("XAU", {})[tfn] = ind_init
                                orch._seed_rules_from_buffer("XAU", tfn, orch._bufs["XAU"][tfn])
                            if mode == "reload":
                                await orch.reload_asset_buffers(["XAU"])
                            else:
                                await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_0400)

                        # Startup/reload MUST emit ZERO historical alerts
                        await asyncio.sleep(0)
                        if mode in ("restart", "reload"):
                            self.assertEqual(spy.sent, [], f"Historical alerts emitted during {mode}")

                        conn = _sqlite3.connect(db_path)
                        try:
                            rows = conn.execute(
                                "SELECT timeframe, signal_candle_ts, status, actual_entry, closed_at_ts FROM signal_tracks WHERE asset='XAU' ORDER BY signal_candle_ts ASC, timeframe ASC"
                            ).fetchall()
                        finally:
                            conn.close()
                        metrics = orch.outcome_tracker.get_metrics("XAU", "ALL", "ALL")
                        cp_1h = orch._last_processed_close_ts.get(("XAU", "1h"))
                        return rows, metrics["closed_count"], metrics["ambiguous_count"], cp_1h
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

            return asyncio.run(_inner())

        rows_poll, closed_poll, ambig_poll, cp_poll = _run_mode("poll")
        rows_reload, closed_reload, ambig_reload, cp_reload = _run_mode("reload")
        rows_restart, closed_restart, ambig_restart, cp_restart = _run_mode("restart")

        # Confirm intermediate track T2 was actually created at t_0400 (4h prioritized before 1h [R3])
        self.assertGreaterEqual(len(rows_poll), 2)
        self.assertEqual(rows_poll[0], ("1h", t_signal - 3600, "closed_tp3", 144.2, t_0400))
        self.assertIn(t_0400, [r[1] for r in rows_poll], "Expected intermediate track at t_0400 in poll")

        # Poll, reload, and restart MUST match identically!
        self.assertEqual(rows_reload, rows_poll)
        self.assertEqual(rows_restart, rows_poll)
        self.assertEqual(closed_reload, closed_poll)
        self.assertEqual(closed_restart, closed_poll)
        self.assertEqual(ambig_reload, ambig_poll)
        self.assertEqual(ambig_restart, ambig_poll)
        self.assertEqual(cp_reload, t_0500)
        self.assertEqual(cp_restart, t_0500)
        self.assertEqual(cp_poll, t_0500)


class TestRound30AuditFixes(unittest.TestCase):
    def test_round30_major1_empty_4h_on_startup_and_reload_holds_before_first_unpaired_shared_close_and_recovers_identically(self):
        """Major 1: When 4h returns [] with multiple shared closes in 1h history (up to 09:00 UTC), 1h holds checkpoint at <=03:00, defers unfilled limit at 04:00, and catches up identically on 4h recovery."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice, CONFIG

        t0_4h = 1700006400     # 00:00 UTC
        t_0300 = 1700017200    # 03:00 UTC
        t_0400 = 1700020800    # 04:00 UTC (shared 1h+4h)
        t_0500 = 1700024400    # 05:00 UTC
        t_0800 = 1700035200    # 08:00 UTC (shared 1h+4h)
        t_0900 = 1700038800    # 09:00 UTC

        # --- Sub-case A: Unfilled BUY limit invalidated at 04:00 when 4h recovers (1h runs up to 09:00 UTC) ---
        bars_1h_a = [
            Candle(ts=t_0300 - i * 3600, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0)
            for i in range(60, 0, -1)
        ] + [
            Candle(ts=t_0300, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0),
            Candle(ts=t_0400, open=102.0, high=104.0, low=101.0, close=103.0, volume=100.0),
            Candle(ts=t_0500, open=99.0, high=99.5, low=94.0, close=94.5, volume=100.0),
            Candle(ts=t_0400 + 2 * 3600, open=95.0, high=96.0, low=94.0, close=95.5, volume=100.0),
            Candle(ts=t_0400 + 3 * 3600, open=95.5, high=96.5, low=94.5, close=96.0, volume=100.0),
            Candle(ts=t_0800, open=96.0, high=97.0, low=95.0, close=96.5, volume=100.0),
            Candle(ts=t_0900, open=96.5, high=97.5, low=95.5, close=97.0, volume=100.0),
        ]
        bars_4h_a = [
            Candle(ts=t0_4h - i * 14400, open=100.0, high=101.0, low=99.0, close=100.0, volume=400.0)
            for i in range(60, 0, -1)
        ] + [
            Candle(ts=t0_4h, open=100.0, high=101.0, low=99.0, close=100.0, volume=400.0),
            Candle(ts=t_0400, open=102.0, high=104.0, low=101.0, close=103.0, volume=400.0),
            Candle(ts=t_0800, open=96.0, high=97.0, low=95.0, close=96.5, volume=400.0),
        ]

        def _run_sub_a(start_with_empty_4h: bool):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_sleep = asyncio.sleep
                state_4h = {"ready": not start_with_empty_4h}
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = f"{tmp_dir}/r30_a.db"
                        tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                        adv = TradeAdvice(
                            action="BUY", confidence="Cao", confidence_score=4,
                            entry_type="wait_pullback", entry_price=100.0, stop_loss=95.0,
                            take_profit_1=105.0, take_profit_2=110.0,
                        )
                        tracker.maybe_create_track("XAU", "1h", adv, candle_ts=t_0300)

                        async def _no_sleep(*_args, **_kwargs):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "XAU": {"enabled": True, "source": "twelvedata", "symbol": "XAU/USD", "timeframes": ["1h", "4h"], "poll_interval": 300}
                        }
                        orch = IndicatorOrchestrator()
                        orch.outcome_tracker = tracker

                        async def _fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            if tf == "1h":
                                return [c for c in bars_1h_a if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]
                            return [c for c in bars_4h_a if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)] if state_4h["ready"] else []

                        orch._fetch = _fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: t_0900 + 60
                        orig_compute = orch._compute_advice_for_asset

                        def _custom_advice(a, tf, ind, decision_ts_utc=None):
                            if a == "XAU" and tf == "1h" and decision_ts_utc == t_0400:
                                res_adv = TradeAdvice(
                                    action="WAIT", confidence="Thấp", confidence_score=1,
                                    entry_type="wait_pullback", entry_price=100.0, stop_loss=95.0,
                                    take_profit_1=105.0, validity={"status": "invalidated", "reason": "04:00 inv"},
                                )
                                orch._latest_advice.setdefault(a, {})[tf] = res_adv
                                return res_adv
                            return orig_compute(a, tf, ind, decision_ts_utc=decision_ts_utc)

                        orch._compute_advice_for_asset = _custom_advice
                        await orch._init_buffers()
                        cp_init = orch._last_processed_close_ts.get(("XAU", "1h"))

                        conn = _sqlite3.connect(db_path)
                        try:
                            row_init = conn.execute(
                                "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks WHERE signal_candle_ts=?",
                                (t_0300,),
                            ).fetchone()
                        finally:
                            conn.close()

                        if start_with_empty_4h:
                            state_4h["ready"] = True
                            await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_0400)
                        conn = _sqlite3.connect(db_path)
                        try:
                            row_final = conn.execute(
                                "SELECT status, actual_entry, last_evaluated_candle_ts, closed_at_ts FROM signal_tracks WHERE signal_candle_ts=?",
                                (t_0300,),
                            ).fetchone()
                        finally:
                            conn.close()
                        return cp_init, row_init, row_final
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

            return asyncio.run(_inner())

        _, _, row_full = _run_sub_a(start_with_empty_4h=False)
        cp_empty, row_empty, row_recovered = _run_sub_a(start_with_empty_4h=True)
        self.assertEqual(row_full, ("invalidated", None, t_0400, t_0400))
        self.assertLessEqual(cp_empty, t_0300)
        self.assertEqual(row_empty, ("pending_entry", None, t_0300, None))
        self.assertEqual(row_recovered, row_full)

        # --- Sub-case B: Real ConfluenceDecisionEngine.decide() with history to 08:00 UTC and 4h=[] at startup ---
        bars_1h_b = []
        for idx in range(60):
            ts_i = t_0300 - (60 - idx) * 3600
            px = 120.0 + idx * 0.4
            bars_1h_b.append(Candle(ts=ts_i, open=px - 0.2, high=px + 0.5, low=px - 0.5, close=px, volume=100.0))
        bars_1h_b.extend([
            Candle(ts=t_0300, open=143.8, high=144.5, low=143.5, close=144.2, volume=100.0),
            Candle(ts=t_0400, open=144.2, high=153.0, low=135.0, close=152.0, volume=500.0),
            Candle(ts=t_0500, open=152.0, high=158.0, low=140.0, close=156.0, volume=500.0),
            Candle(ts=t_0400 + 2 * 3600, open=156.0, high=157.0, low=155.0, close=156.5, volume=200.0),
            Candle(ts=t_0400 + 3 * 3600, open=156.5, high=157.5, low=155.5, close=157.0, volume=200.0),
            Candle(ts=t_0800, open=157.0, high=158.0, low=156.0, close=157.5, volume=200.0),
        ])
        bars_4h_b = []
        for idx in range(60):
            ts_i = t0_4h - (60 - idx) * 14400
            px = 120.0 + idx * 0.4
            bars_4h_b.append(Candle(ts=ts_i, open=px - 0.2, high=px + 0.5, low=px - 0.5, close=px, volume=400.0))
        bars_4h_b.extend([
            Candle(ts=t0_4h, open=143.6, high=144.5, low=143.2, close=144.0, volume=400.0),
            Candle(ts=t_0400, open=144.0, high=153.0, low=143.5, close=152.0, volume=800.0),
            Candle(ts=t_0800, open=152.0, high=158.0, low=151.0, close=157.5, volume=600.0),
        ])

        def _run_sub_b(start_with_empty_4h: bool):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_sleep = asyncio.sleep
                state_4h = {"ready": not start_with_empty_4h}
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = f"{tmp_dir}/r30_b.db"
                        tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                        adv_t1 = TradeAdvice(
                            action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                            entry_price=144.2, stop_loss=None, take_profit_1=145.6,
                        )
                        tracker.maybe_create_track("XAU", "1h", adv_t1, candle_ts=t_0300 - 3600)
                        tracker.process_closed_candle("XAU", "1h", Candle(ts=t_0300, open=144.2, high=144.5, low=143.5, close=144.2, volume=100.0))

                        async def _no_sleep(*_args, **_kwargs):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "XAU": {"enabled": True, "source": "twelvedata", "symbol": "XAU/USD", "timeframes": ["1h", "4h"], "poll_interval": 300}
                        }
                        orch = IndicatorOrchestrator()
                        orch.outcome_tracker = tracker

                        async def _fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            if tf == "1h":
                                return [c for c in bars_1h_b if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]
                            return [c for c in bars_4h_b if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)] if state_4h["ready"] else []

                        orch._fetch = _fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: t_0800 + 60
                        await orch._init_buffers()
                        cp_init = orch._last_processed_close_ts.get(("XAU", "1h"))

                        if start_with_empty_4h:
                            state_4h["ready"] = True
                            await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_0800)

                        conn = _sqlite3.connect(db_path)
                        try:
                            rows = conn.execute(
                                "SELECT timeframe, signal_candle_ts, status, actual_entry, closed_at_ts FROM signal_tracks WHERE asset='XAU' ORDER BY signal_candle_ts ASC, timeframe ASC"
                            ).fetchall()
                        finally:
                            conn.close()
                        return cp_init, rows, orch._last_processed_close_ts.get(("XAU", "1h"))
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

            return asyncio.run(_inner())

        _, rows_full_b, cp_full_b = _run_sub_b(start_with_empty_4h=False)
        cp_empty_b, rows_rec_b, cp_rec_b = _run_sub_b(start_with_empty_4h=True)
        self.assertLessEqual(cp_empty_b, t_0300)
        self.assertIn(t_0400, [r[1] for r in rows_full_b])
        self.assertEqual(rows_rec_b, rows_full_b)
        self.assertEqual(cp_rec_b, t_0800)
        self.assertEqual(cp_full_b, t_0800)

    def test_round30_major2_cold_restart_with_only_closed_tracks_paginates_past_300_bars_with_warmup_and_catches_missed_track(self):
        """Major 2: Cold restart with only a CLOSED track at T and a 310-bar outage paginates >300 bars with pre-T warmup, catches track at T+5, and blocks checkpoint advance if gap after T exists."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TrackStatus, TradeAdvice, CONFIG

        t_closed = 1700006400
        t_sig = t_closed + 5 * 3600
        t_end = t_closed + 310 * 3600
        obs_ts = t_end + 60

        # 130 warmup bars before t_closed + 310 bars after t_closed (= 441 total bars > 300-bar page cap!)
        all_bars = [
            Candle(ts=t_closed - i * 3600, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0)
            for i in range(130, 0, -1)
        ]
        for idx in range(0, 311):
            ts_i = t_closed + idx * 3600
            if idx == 0:
                all_bars.append(Candle(ts=ts_i, open=100.2, high=101.2, low=99.0, close=99.5, volume=200.0))
            elif idx == 7:
                all_bars.append(Candle(ts=ts_i, open=100.2, high=101.2, low=99.0, close=99.5, volume=200.0))
            else:
                all_bars.append(Candle(ts=ts_i, open=100.0, high=100.5, low=99.0, close=100.0, volume=100.0))

        def _seed_closed_track(db_path: str):
            tr = SignalOutcomeTracker(db_path, dict(CONFIG))
            adv = TradeAdvice(
                action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                entry_price=100.0, stop_loss=None, take_profit_1=101.0,
            )
            tr.maybe_create_track("BTC", "1h", adv, candle_ts=t_closed - 2 * 3600)
            tr.process_closed_candle("BTC", "1h", Candle(ts=t_closed - 3600, open=100.0, high=100.5, low=99.0, close=100.0, volume=100.0))
            tr.process_closed_candle("BTC", "1h", Candle(ts=t_closed, open=100.2, high=101.2, low=99.0, close=99.5, volume=100.0))
            self.assertNotIn("BTC_1h", tr._active_tracks)

        async def _run(omit_post_closed_gap: bool):
            orig_assets = _copy.deepcopy(CONFIG["assets"])
            orig_sleep = asyncio.sleep
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    db_path = f"{tmp_dir}/r30_m2.db"
                    _seed_closed_track(db_path)

                    async def _no_sleep(*_args, **_kwargs):
                        return None

                    asyncio.sleep = _no_sleep
                    CONFIG["assets"] = {
                        "BTC": {"enabled": True, "source": "binance", "symbol": "BTCUSDT", "timeframes": ["1h"], "poll_interval": 60}
                    }
                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                    fetch_calls = []

                    async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        fetch_calls.append((limit, start_ts_utc))
                        src = [c for c in all_bars if not (omit_post_closed_gap and t_closed < int(c.ts) <= t_closed + 10 * 3600)]
                        if start_ts_utc is not None:
                            return [c for c in src if int(c.ts) >= int(start_ts_utc)][:min(limit, 300)]
                        return src[-min(limit, 300):]

                    orch._fetch = _fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: obs_ts
                    orig_compute = orch._compute_advice_for_asset

                    def _emit_at_t5(a, tf, ind, decision_ts_utc=None):
                        if a == "BTC" and tf == "1h" and decision_ts_utc == t_sig and ind is not None:
                            adv = TradeAdvice(
                                action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                                entry_price=100.0, stop_loss=95.0, take_profit_1=105.0, take_profit_2=110.0,
                            )
                            orch._latest_advice.setdefault(a, {})[tf] = adv
                            return adv
                        return orig_compute(a, tf, ind, decision_ts_utc=decision_ts_utc)

                    orch._compute_advice_for_asset = _emit_at_t5
                    await orch._init_buffers()

                    conn = _sqlite3.connect(db_path)
                    try:
                        rows = conn.execute(
                            "SELECT signal_candle_ts, status, closed_at_ts FROM signal_tracks WHERE asset='BTC' AND timeframe='1h' ORDER BY signal_candle_ts ASC"
                        ).fetchall()
                    finally:
                        conn.close()
                    return fetch_calls, rows, orch._last_processed_close_ts.get(("BTC", "1h"))
            finally:
                CONFIG["assets"] = orig_assets
                asyncio.sleep = orig_sleep

        calls_ok, rows_ok, cp_ok = asyncio.run(_run(omit_post_closed_gap=False))
        self.assertGreater(len(calls_ok), 1, f"Expected paginated fetch calls, got {calls_ok}")
        self.assertIsNotNone(calls_ok[0][1])
        self.assertLess(calls_ok[0][1], t_closed)
        self.assertEqual(rows_ok, [(t_closed - 2 * 3600, "closed_sl", t_closed), (t_sig, "closed_sl", t_closed + 7 * 3600)])
        self.assertEqual(cp_ok, t_end)

        # If [T+1 .. T+10] is missing after closed track T, checkpoint MUST NOT advance to T+310!
        _, rows_gap, cp_gap = asyncio.run(_run(omit_post_closed_gap=True))
        self.assertEqual(len(rows_gap), 1)
        self.assertNotEqual(cp_gap, t_end)


class TestRound31AuditFixes(unittest.TestCase):
    def test_round31_major1_late_starting_4h_window_holds_earlier_shared_close_0400_and_recovers_tracks_on_poll(self):
        """Major 1: When 4h startup returns only late bar [08:00] missing 04:00, 1h halts before 04:00 instead of checkpointing 08:00, and recovers identical tracks once 4h supplies full history."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice, CONFIG

        t0_4h = 1700006400     # 00:00 UTC
        t_0300 = 1700017200    # 03:00 UTC
        t_0400 = 1700020800    # 04:00 UTC
        t_0500 = 1700024400    # 05:00 UTC
        t_0800 = 1700035200    # 08:00 UTC

        bars_1h = []
        for idx in range(60):
            ts_i = t_0300 - (60 - idx) * 3600
            px = 120.0 + idx * 0.4
            bars_1h.append(Candle(ts=ts_i, open=px - 0.2, high=px + 0.5, low=px - 0.5, close=px, volume=100.0))
        bars_1h.extend([
            Candle(ts=t_0300, open=143.8, high=144.5, low=143.5, close=144.2, volume=100.0),
            Candle(ts=t_0400, open=144.2, high=153.0, low=135.0, close=152.0, volume=500.0),
            Candle(ts=t_0500, open=152.0, high=158.0, low=140.0, close=156.0, volume=500.0),
            Candle(ts=t_0400 + 2 * 3600, open=156.0, high=157.0, low=155.0, close=156.5, volume=200.0),
            Candle(ts=t_0400 + 3 * 3600, open=156.5, high=157.5, low=155.5, close=157.0, volume=200.0),
            Candle(ts=t_0800, open=157.0, high=158.0, low=156.0, close=157.5, volume=200.0),
        ])
        bars_4h = []
        for idx in range(60):
            ts_i = t0_4h - (60 - idx) * 14400
            px = 120.0 + idx * 0.4
            bars_4h.append(Candle(ts=ts_i, open=px - 0.2, high=px + 0.5, low=px - 0.5, close=px, volume=400.0))
        bars_4h.extend([
            Candle(ts=t0_4h, open=143.6, high=144.5, low=143.2, close=144.0, volume=400.0),
            Candle(ts=t_0400, open=144.0, high=153.0, low=143.5, close=152.0, volume=800.0),
            Candle(ts=t_0800, open=152.0, high=158.0, low=151.0, close=157.5, volume=600.0),
        ])

        def _run_case(late_4h_only_0800_at_init: bool):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_sleep = asyncio.sleep
                full_4h = {"val": not late_4h_only_0800_at_init}
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = f"{tmp_dir}/r31_m1.db"
                        tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                        adv_t1 = TradeAdvice(
                            action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                            entry_price=144.2, stop_loss=None, take_profit_1=145.6,
                        )
                        tracker.maybe_create_track("XAU", "1h", adv_t1, candle_ts=t_0300 - 3600)
                        tracker.process_closed_candle("XAU", "1h", Candle(ts=t_0300, open=144.2, high=144.5, low=143.5, close=144.2, volume=100.0))

                        async def _no_sleep(*_args, **_kwargs):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "XAU": {"enabled": True, "source": "twelvedata", "symbol": "XAU/USD", "timeframes": ["1h", "4h"], "poll_interval": 300}
                        }
                        orch = IndicatorOrchestrator()
                        orch.outcome_tracker = tracker

                        async def _fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            if tf == "1h":
                                return [c for c in bars_1h if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]
                            if not full_4h["val"]:
                                return [Candle(ts=t_0800, open=152.0, high=158.0, low=151.0, close=157.5, volume=600.0)]
                            return [c for c in bars_4h if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]

                        orch._fetch = _fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: t_0800 + 60
                        await orch._init_buffers()
                        cp_init = orch._last_processed_close_ts.get(("XAU", "1h"))

                        if late_4h_only_0800_at_init:
                            self.assertLessEqual(cp_init or 0, t_0300)
                            self.assertNotIn(("XAU", "4h"), orch._last_processed_close_ts)
                            full_4h["val"] = True
                            await orch._process_asset_close("XAU", ["1h", "4h"], target_close_ts=t_0800)

                        conn = _sqlite3.connect(db_path)
                        try:
                            rows = conn.execute(
                                "SELECT timeframe, signal_candle_ts, status, actual_entry, closed_at_ts FROM signal_tracks WHERE asset='XAU' ORDER BY signal_candle_ts ASC, timeframe ASC"
                            ).fetchall()
                        finally:
                            conn.close()
                        return rows, orch._last_processed_close_ts.get(("XAU", "1h")), orch._last_processed_close_ts.get(("XAU", "4h"))
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

            return asyncio.run(_inner())

        rows_full, cp_1h_full, cp_4h_full = _run_case(late_4h_only_0800_at_init=False)
        rows_rec, cp_1h_rec, cp_4h_rec = _run_case(late_4h_only_0800_at_init=True)
        self.assertIn(t_0400, [r[1] for r in rows_full])
        self.assertEqual(rows_rec, rows_full)
        self.assertEqual(cp_1h_rec, t_0800)
        self.assertEqual(cp_4h_rec, t_0800)
        self.assertEqual(cp_1h_full, t_0800)
        self.assertEqual(cp_4h_full, t_0800)

    def test_round31_major2_poll_recovery_after_empty_startup_buffer_with_closed_track_replays_from_sqlite_checkpoint(self):
        """Major 2: When startup leaves empty buffer due to missing [T+1..T+10] after closed track T, recovery poll restores checkpoint T (not 0), replays sequentially, and catches track T+5 -> SL T+6."""
        import copy as _copy
        import sqlite3 as _sqlite3
        from engine import IndicatorOrchestrator, SignalOutcomeTracker, TradeAdvice, CONFIG

        t_closed = 1700006400
        t_sig = t_closed + 5 * 3600
        t_end = t_closed + 310 * 3600
        obs_ts = t_end + 60

        all_bars = [
            Candle(ts=t_closed - i * 3600, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0)
            for i in range(130, 0, -1)
        ]
        for idx in range(0, 311):
            ts_i = t_closed + idx * 3600
            if idx == 0:
                all_bars.append(Candle(ts=ts_i, open=100.2, high=101.2, low=99.0, close=99.5, volume=200.0))
            elif idx == 7:
                all_bars.append(Candle(ts=ts_i, open=100.2, high=101.2, low=99.0, close=99.5, volume=200.0))
            else:
                all_bars.append(Candle(ts=ts_i, open=100.0, high=100.5, low=99.0, close=100.0, volume=100.0))

        async def _run():
            orig_assets = _copy.deepcopy(CONFIG["assets"])
            orig_sleep = asyncio.sleep
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = f"{tmp_dir}/r31_m2.db"
                seed = SignalOutcomeTracker(db_path, dict(CONFIG))
                adv = TradeAdvice(
                    action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                    entry_price=100.0, stop_loss=None, take_profit_1=101.0,
                )
                seed.maybe_create_track("BTC", "1h", adv, candle_ts=t_closed - 2 * 3600)
                seed.process_closed_candle("BTC", "1h", Candle(ts=t_closed - 3600, open=100.0, high=100.5, low=99.0, close=100.0, volume=100.0))
                seed.process_closed_candle("BTC", "1h", Candle(ts=t_closed, open=100.2, high=101.2, low=99.0, close=99.5, volume=100.0))

                try:
                    async def _no_sleep(*_args, **_kwargs):
                        return None

                    asyncio.sleep = _no_sleep
                    CONFIG["assets"] = {
                        "BTC": {"enabled": True, "source": "binance", "symbol": "BTCUSDT", "timeframes": ["1h"], "poll_interval": 60}
                    }
                    orch = IndicatorOrchestrator()
                    orch.outcome_tracker = SignalOutcomeTracker(db_path, dict(CONFIG))
                    mode = {"gap": True}

                    async def _fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        if mode["gap"]:
                            # Startup outage only returns T+11..T+310 -> contiguous filter leaves startup buffer empty!
                            src = [c for c in all_bars if int(c.ts) >= t_closed + 11 * 3600]
                        else:
                            src = all_bars
                        if start_ts_utc is not None:
                            return [c for c in src if int(c.ts) >= int(start_ts_utc)][:min(limit, 300)]
                        return src[-min(limit, 300):]

                    orch._fetch = _fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: obs_ts
                    orig_compute = orch._compute_advice_for_asset

                    def _emit_at_t5(a, tf, ind, decision_ts_utc=None):
                        if a == "BTC" and tf == "1h" and decision_ts_utc == t_sig and ind is not None:
                            adv_t5 = TradeAdvice(
                                action="BUY", confidence="Cao", confidence_score=4, entry_type="now",
                                entry_price=100.0, stop_loss=95.0, take_profit_1=105.0, take_profit_2=110.0,
                            )
                            orch._latest_advice.setdefault(a, {})[tf] = adv_t5
                            return adv_t5
                        return orig_compute(a, tf, ind, decision_ts_utc=decision_ts_utc)

                    orch._compute_advice_for_asset = _emit_at_t5

                    # Step 1: Startup with gap [T+1..T+10] -> buffer remains empty, checkpoint stays unset
                    await orch._init_buffers()
                    self.assertEqual(len(orch._bufs["BTC"]["1h"]), 0)
                    self.assertNotIn(("BTC", "1h"), orch._last_processed_close_ts)
                    self.assertEqual(orch._effective_stream_checkpoint("BTC", "1h", orch._bufs["BTC"]["1h"]), t_closed)

                    # Step 2: Recovery poll at T+310 with full history -> replays sequentially from T, creates & closes T+5 track!
                    mode["gap"] = False
                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t_end)
                    self.assertEqual(orch._last_processed_close_ts.get(("BTC", "1h")), t_end)

                    conn = _sqlite3.connect(db_path)
                    try:
                        rows = conn.execute(
                            "SELECT signal_candle_ts, status, closed_at_ts FROM signal_tracks WHERE asset='BTC' AND timeframe='1h' ORDER BY signal_candle_ts ASC"
                        ).fetchall()
                    finally:
                        conn.close()
                    self.assertEqual(rows, [(t_closed - 2 * 3600, "closed_sl", t_closed), (t_sig, "closed_sl", t_closed + 7 * 3600)])
                finally:
                    CONFIG["assets"] = orig_assets
                    asyncio.sleep = orig_sleep

        asyncio.run(_run())


class TestX5DCAEngineIntegration(unittest.TestCase):
    """Comprehensive suite verifying [R1]..[R6] X5-DCA + TP1 Breakeven SL Core Engine & SQLite Tracker."""

    def test_r6_1_advice_no_fixed_atr_sl_has_x5dca_levels_and_liq_invalidation(self):
        """[R1][R2] decide() drops 1.5x ATR SL, outputs X5-DCA reference levels, and check_advice_validity invalidates on liq proxy."""
        from engine import ConfluenceDecisionEngine, build_advice_payload, check_advice_validity, CONFIG

        ce = ConfluenceDecisionEngine(CONFIG)
        snap_buy = {
            "ts": 1700006400, "close": 100.0, "ema_fast": 102.0, "ema_slow": 98.0,
            "rsi": 62.0, "atr": 2.0, "bb_upper": 105.0, "bb_mid": 100.0, "bb_lower": 95.0,
        }
        adv_b = ce.decide(
            "BTC", "1h", snap_buy, recent_signals=[], recent_candles=[],
            other_tf_snapshot={"ema_fast": 102.0, "ema_slow": 98.0, "atr": 2.0},
        )
        self.assertEqual(adv_b.action, "BUY")
        self.assertIsNone(adv_b.stop_loss)
        self.assertEqual(adv_b.sl_margin_loss_pct, 0.0)
        self.assertAlmostEqual(adv_b.dca_trigger_price, 84.0, places=4)
        self.assertAlmostEqual(adv_b.liquidation_proxy_price, 80.5, places=4)
        self.assertEqual([round(x["price"], 4) for x in adv_b.tp_levels], [101.0, 101.5, 102.0])
        self.assertEqual([x["close_pct"] for x in adv_b.tp_levels], [40, 35, 25])
        self.assertIn("Breakeven SL", adv_b.sl_rule)

        payload = build_advice_payload(adv_b)
        self.assertTrue(payload["is_official_recommendation"])
        self.assertAlmostEqual(payload["dca_trigger_price"], 84.0, places=4)
        self.assertAlmostEqual(payload["liquidation_proxy_price"], 80.5, places=4)

        # At 86.0 (> liq proxy 80.5) -> NOT invalidated; at 80.5 (<= liq proxy) -> INVALIDATED
        v_safe = check_advice_validity(adv_b, current_price=86.0, atr=2.0, cfg=CONFIG)
        self.assertNotEqual(v_safe["status"], "invalidated")
        v_liq = check_advice_validity(adv_b, current_price=80.5, atr=2.0, cfg=CONFIG)
        self.assertEqual(v_liq["status"], "invalidated")

    def test_r6_2_open_gating_max_positions_dup_funds_and_entry_bar_suppression(self):
        """[R3] MAX_ACTIVE_POSITIONS=5, concurrent same-(asset,direction) lock, free_cash check, and entry-bar suppression."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "gate.db"))
            # Open 5 positions across 5 different streams (initial equity=100, margin=15 + fee=0.0375 each -> 5 uses ~75.1875)
            assets = ["BTC", "ETH", "XAU", "OIL", "SOL"]
            for a in assets:
                adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
                tracker.maybe_create_track(a, "1h", adv, candle_ts=1000)
                # Entry bar drops deep below liq=80.5 -> entry-bar suppression keeps OPEN!
                res = tracker.process_closed_candle(a, "1h", Candle(ts=4600, open=100.0, high=105.0, low=70.0, close=100.0))
                self.assertEqual(res.status, TrackStatus.OPEN.value)
                self.assertEqual(res.dca_count, 0)

            expected_free_cash = 100.0
            expected_eq = 100.0
            for _ in range(5):
                m_i = expected_eq * 0.15
                fee_i = m_i * 5.0 * 0.0005
                expected_free_cash -= (m_i + fee_i)
                expected_eq -= fee_i
            self.assertAlmostEqual(tracker.free_cash, expected_free_cash, places=6)

            # 6th asset blocked at eligibility gate [R2] (0 DB rows added); defense-in-depth rejects seeded track without emitting ORDER_EXPIRED [R4]
            adv6 = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            self.assertIsNone(tracker.maybe_create_track("XAG", "1h", adv6, candle_ts=1000))
            self.assertNotIn("XAG_1h", tracker._active_tracks)
            _seed_legacy_pending_track(tracker, "XAG", "1h", adv6, candle_ts=1000)
            r6 = tracker.process_closed_candle("XAG", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            self.assertEqual(r6.status, TrackStatus.EXPIRED.value)
            self.assertIsNone(r6.actual_entry)
            self.assertIn("REJECTED_SLOT_LIMIT", r6.result_note)
            self.assertEqual(tracker.consume_lifecycle_events(), [])

            # Same (BTC, BUY) on 4h timeframe blocked at gate [R1]; seeded legacy fallback rejected by open_position() without ORDER_EXPIRED [R4]
            tracker2 = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "dup.db"))
            adv_btc = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker2.maybe_create_track("BTC", "1h", adv_btc, candle_ts=1000)
            tracker2.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            self.assertIsNone(tracker2.maybe_create_track("BTC", "4h", adv_btc, candle_ts=1000))
            _seed_legacy_pending_track(tracker2, "BTC", "4h", adv_btc, candle_ts=1000)
            r_dup = tracker2.process_closed_candle("BTC", "4h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            self.assertEqual(r_dup.status, TrackStatus.EXPIRED.value)
            self.assertIsNone(r_dup.actual_entry)
            self.assertIn("REJECTED_CONCURRENT_SAME_ASSET", r_dup.result_note)
            self.assertEqual(tracker2.consume_lifecycle_events(), [])

            # Insufficient free_cash blocked at gate [R2] under compounding (1 open pos margin=15 + free_cash=2 -> eq=17, req_cash≈2.556 > 2.0)
            tracker2.free_cash = 2.0
            self.assertIsNone(tracker2.maybe_create_track("ETH", "1h", adv_btc, candle_ts=1000))
            _seed_legacy_pending_track(tracker2, "ETH", "1h", adv_btc, candle_ts=1000)
            r_cash = tracker2.process_closed_candle("ETH", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            self.assertEqual(r_cash.status, TrackStatus.EXPIRED.value)
            self.assertIsNone(r_cash.actual_entry)
            self.assertIn("REJECTED_INSUFFICIENT_FUNDS", r_cash.result_note)
            self.assertEqual(tracker2.consume_lifecycle_events(), [])
            m = tracker2.get_metrics()
            self.assertEqual(m["closed_count"], 0)
            self.assertEqual(m["pending_expired_count"], 2)

    def test_r6_paper_compounding_sizing_growth_drawdown_upl_and_zero_lookahead(self):
        """[R3] Paper X5-DCA uses compounding total_equity (zero-lookahead) across eligibility and entry fill."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            # 1) Growth: equity = 150 -> margin = 22.5, notional = 112.5, DCA = 28.125
            t_up = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "up.db"))
            t_up.free_cash = 150.0
            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            t_up.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            # Zero-lookahead: candle opens at 100, closes at 130 -> sizing MUST stay based on equity=150 (22.5)
            r_up = t_up.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=131.0, low=99.0, close=130.0))
            self.assertEqual(r_up.status, TrackStatus.OPEN.value)
            self.assertAlmostEqual(r_up.initial_margin, 22.5, places=6)
            self.assertAlmostEqual(r_up.initial_notional, 112.5, places=6)
            # Trigger DCA1 on bar 2 -> DCA notional MUST be 25% of 112.5 = 28.125 (margin=5.625)
            r_dca = t_up.process_closed_candle("BTC", "1h", Candle(ts=8200, open=90.0, high=90.0, low=80.0, close=80.5))
            self.assertEqual(r_dca.dca_count, 1)
            self.assertAlmostEqual(r_dca.total_dca_margin_added, 28.125 / 5.0, places=5)

            # 2) Drawdown: equity = 70 -> margin = 10.5
            t_dn = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "dn.db"))
            t_dn.free_cash = 70.0
            t_dn.maybe_create_track("ETH", "1h", adv, candle_ts=1000)
            r_dn = t_dn.process_closed_candle("ETH", "1h", Candle(ts=4600, open=100.0, high=101.0, low=99.0, close=100.0))
            self.assertAlmostEqual(r_dn.initial_margin, 10.5, places=6)

            # 3) Open position with positive uPL + zero-lookahead on next entry
            t_upl = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "upl.db"))
            t_upl.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            r_btc = t_upl.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=101.0, low=99.0, close=100.0))
            # Move BTC mark to 110 via bar 2 -> qty=0.75, uPL = +7.5 (but TP3 hit closes? Use SELL? No, 100->100.5 keeps open!)
            # Actually TP1 is +1% = 101.0, so use 100.8 (+0.8% -> uPL = +0.6, still OPEN)
            t_upl.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.2, high=100.9, low=100.0, close=100.8))
            expected_eq_upl = t_upl.free_cash + r_btc.margin_balance + r_btc.qty * (100.8 - 100.0)
            self.assertAlmostEqual(t_upl._compute_current_paper_equity(), expected_eq_upl, places=6)
            self.assertAlmostEqual(t_upl._compute_entry_margin(), expected_eq_upl * 0.15, places=6)
            t_upl.maybe_create_track("ETH", "1h", adv, candle_ts=8200)
            # Entry bar for ETH closes at 140 (must NOT leak into equity calc for ETH entry sizing)
            r_eth = t_upl.process_closed_candle("ETH", "1h", Candle(ts=11800, open=100.0, high=145.0, low=99.5, close=140.0))
            self.assertAlmostEqual(r_eth.initial_margin, expected_eq_upl * 0.15, places=6)

            # 4) Non-positive equity rejected safely
            t_zero = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "zero.db"))
            t_zero.free_cash = 0.0
            self.assertIsNone(t_zero.maybe_create_track("BTC", "1h", adv, candle_ts=1000))
            _seed_legacy_pending_track(t_zero, "BTC", "1h", adv, candle_ts=1000)
            r_zero = t_zero.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=101.0, low=99.0, close=100.0))
            self.assertEqual(r_zero.status, TrackStatus.EXPIRED.value)
            self.assertIn("REJECTED_INSUFFICIENT_FUNDS", r_zero.result_note)

            # 5) X5DCA_COMPOUNDING_ENABLED=False reverts to fixed baseline 15.0
            cfg_fixed = dict(CONFIG)
            cfg_fixed["X5DCA_COMPOUNDING_ENABLED"] = False
            t_fix = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "fix.db"), config=cfg_fixed)
            t_fix.free_cash = 200.0
            t_fix.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            r_fix = t_fix.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=101.0, low=99.0, close=100.0))
            self.assertAlmostEqual(r_fix.initial_margin, 15.0, places=6)

            # 6) Major 5: Cross-asset zero-lookahead at same ts_step + Minor 1: typing.get_type_hints resolves cleanly
            import typing
            typing.get_type_hints(SignalOutcomeTracker._compute_current_paper_equity)
            typing.get_type_hints(SignalOutcomeTracker._compute_entry_margin)
            eth_margins = []
            for btc_close in (90.0, 100.0, 110.0):
                t_xa = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, f"xa_{int(btc_close)}.db"))
                t_xa.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
                t_xa.maybe_create_track("ETH", "1h", adv, candle_ts=1000)
                step_marks = dict(t_xa._latest_mark_prices)
                r_b = t_xa.process_closed_candle(
                    "BTC", "1h", Candle(ts=4600, open=100.0, high=115.0, low=85.0, close=btc_close),
                    entry_marks_override=step_marks,
                )
                step_marks["BTC"] = float(r_b.actual_entry)
                r_e = t_xa.process_closed_candle(
                    "ETH", "1h", Candle(ts=4600, open=100.0, high=102.0, low=98.0, close=100.0),
                    entry_marks_override=step_marks,
                )
                eth_margins.append(round(r_e.initial_margin, 6))
            self.assertEqual(eth_margins, [14.994375, 14.994375, 14.994375])

    def test_r6_3_dca_trigger_slippage_max_one_per_candle_hysteresis_and_funds_check(self):
        """[R3] DCA trigger -80% margin, +0.02% slippage, max 1/bar, hysteresis lock/reset, and insufficient cash rejection."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "dca.db"))
            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            tracker.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))

            # Bar 1: drops to low=80.5 (triggers DCA @ 84.0 -> fill @ 84.0168), closes at 80.5 (loss >= 80% -> hysteresis stays locked)
            r1 = tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=90.0, high=90.0, low=80.5, close=80.5))
            self.assertEqual(r1.dca_count, 1)
            self.assertFalse(r1.dca_trigger_reset)
            expected_qty = 0.75 + (18.75 / (84.0 * 1.0002))
            expected_avg = 93.75 / expected_qty
            self.assertAlmostEqual(r1.qty, expected_qty, places=6)
            self.assertAlmostEqual(r1.avg_entry, expected_avg, places=6)
            self.assertAlmostEqual(r1.margin_balance, 18.75, places=6)

            # Bar 2: stays depressed at low=79.0 -> DCA blocked by hysteresis lock
            r2 = tracker.process_closed_candle("BTC", "1h", Candle(ts=11800, open=80.5, high=81.0, low=79.0, close=79.5))
            self.assertEqual(r2.dca_count, 1)
            self.assertFalse(r2.dca_trigger_reset)

            # Bar 3: bounces to close=92.0 (loss < 80% margin, high < TP1=avg*1.01) -> hysteresis resets True
            r3 = tracker.process_closed_candle("BTC", "1h", Candle(ts=15400, open=80.0, high=93.0, low=79.5, close=92.0))
            self.assertEqual(r3.dca_count, 1)
            self.assertTrue(r3.dca_trigger_reset)

            # Bar 4: insufficient free_cash prevents 2nd DCA and locks hysteresis without deducting cash
            tracker.free_cash = 1.0
            r4 = tracker.process_closed_candle("BTC", "1h", Candle(ts=19000, open=85.0, high=85.0, low=79.0, close=79.5))
            self.assertEqual(r4.dca_count, 1)
            self.assertFalse(r4.dca_trigger_reset)
            self.assertAlmostEqual(tracker.free_cash, 1.0, places=6)

    def test_r6_4_tp1_breakeven_sl_uses_post_dca_avg_blocks_dca_and_closes_sl(self):
        """[R3] TP1 sets BE SL = pre_tp_avg (shifted by DCA), permanently blocks DCA, and pullback closes CLOSED_SL."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "be_dca.db"))
            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            tracker.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            tracker.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))

            # Execute DCA #1 -> new avg ~ 96.3347
            r_dca = tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=90.0, high=90.5, low=83.0, close=90.0))
            self.assertEqual(r_dca.dca_count, 1)
            post_dca_avg = r_dca.avg_entry
            tp1_target = post_dca_avg * 1.01
            tp2_target = post_dca_avg * 1.015

            # Hit TP1 (< TP2) -> sl_active=True, sl_price == post_dca_avg, dca_trigger_price cleared
            r_tp1 = tracker.process_closed_candle(
                "BTC", "1h",
                Candle(ts=11800, open=post_dca_avg, high=(tp1_target + tp2_target) / 2.0, low=post_dca_avg - 0.1, close=tp1_target),
            )
            self.assertEqual(r_tp1.status, TrackStatus.PARTIAL_TP1.value)
            self.assertTrue(r_tp1.sl_active)
            self.assertAlmostEqual(r_tp1.sl_price, post_dca_avg, places=6)
            self.assertIsNone(r_tp1.dca_trigger_price)

            # Deep crash bar -> must close CLOSED_SL at BE SL without triggering DCA #2
            r_sl = tracker.process_closed_candle("BTC", "1h", Candle(ts=15400, open=tp1_target, high=tp1_target, low=75.0, close=76.0))
            self.assertEqual(r_sl.status, TrackStatus.CLOSED_SL.value)
            self.assertEqual(r_sl.dca_count, 1)
            m = tracker.get_metrics()
            self.assertEqual(m["tp1_breakeven_sl_count"], 1)
            self.assertEqual(m["dca_triggered_trades"], 1)

    def test_r6_5_liquidation_surplus_refund_and_gap_insurance_deficit(self):
        """[R3] Liquidation refunds surplus margin without double counting, and records insurance_deficit on gap deficit."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Case A: Intrabar touch at liquidation proxy leaves surplus margin_refund -> free_cash == 100 + net_pnl_usdt
            t_sur = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "liq_sur.db"))
            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            t_sur.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            t_sur.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            # low=77.4 triggers DCA@84 then hits post-DCA liquidation proxy (~77.55) with surplus margin_refund
            r_sur = t_sur.process_closed_candle("BTC", "1h", Candle(ts=8200, open=90.0, high=90.5, low=77.4, close=78.0))
            self.assertEqual(r_sur.status, TrackStatus.LIQUIDATED.value)
            self.assertEqual(r_sur.margin_balance, 0.0)
            self.assertGreater(r_sur.margin_refund, 0.0)
            self.assertAlmostEqual(t_sur.free_cash, 100.0 + r_sur.net_pnl_usdt, places=6)

            # Case B: Severe gap down below bankruptcy (open=70.0) -> margin exhausted, insurance_deficit > 0, free_cash >= 0
            t_def = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "liq_def.db"))
            t_def.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            t_def.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            r_def = t_def.process_closed_candle("BTC", "1h", Candle(ts=8200, open=70.0, high=71.0, low=69.0, close=70.0))
            self.assertEqual(r_def.status, TrackStatus.LIQUIDATED.value)
            self.assertEqual(r_def.margin_refund, 0.0)
            self.assertGreater(r_def.insurance_deficit, 0.0)
            self.assertAlmostEqual(t_def.free_cash, 100.0 + r_def.net_pnl_usdt, places=6)
            m = t_def.get_metrics()
            self.assertEqual(m["liquidated_count"], 1)
            self.assertEqual(m["closed_count"], 1)

    def test_r6_6_no_72_bar_1h_or_18_bar_4h_open_expiry_while_pending_5_bar_remains(self):
        """[R3] Open positions stay OPEN beyond 72 bars (1h) / 18 bars (4h); unfilled PENDING_ENTRY expires after 5 bars."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "no_exp.db"))
            for asset, tf, step, n_bars in (("BTC", "1h", 3600, 80), ("XAU", "4h", 14400, 25)):
                adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
                tracker.maybe_create_track(asset, tf, adv, candle_ts=1000)
                tracker.process_closed_candle(asset, tf, Candle(ts=1000 + step, open=100.0, high=100.5, low=99.5, close=100.0))
                for i in range(2, n_bars + 2):
                    res = tracker.process_closed_candle(asset, tf, Candle(ts=1000 + i * step, open=100.0, high=100.5, low=99.5, close=100.0))
                    self.assertEqual(res.status, TrackStatus.OPEN.value)

            # Unfilled wait_pullback expires after 5 bars
            adv_lim = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="wait_pullback", entry_zone=90.0, take_profit_1=91.0)
            tracker.maybe_create_track("ETH", "1h", adv_lim, candle_ts=1000)
            for i in range(1, 6):
                r_p = tracker.process_closed_candle("ETH", "1h", Candle(ts=1000 + i * 3600, open=100.0, high=101.0, low=99.0, close=100.0))
            self.assertEqual(r_p.status, TrackStatus.EXPIRED.value)
            self.assertIsNone(r_p.actual_entry)

    def test_r6_7_migration_reset_idempotent_cold_restart_rollback_and_backfill_accounting(self):
        """[R4][R5] One-time reset migration wipes legacy rows once, preserves X5-DCA state across cold restart, and rolls back free_cash on DB error."""
        import sqlite3 as _sqlite3
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "mig_v2.db")
            # Seed legacy DB (stop_loss REAL NOT NULL, old track row, no x5dca_v2_migration_done)
            conn = _sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL,
                    asset TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                    confidence TEXT NOT NULL, confidence_score INTEGER NOT NULL, status TEXT NOT NULL,
                    entry_type TEXT NOT NULL, planned_entry REAL NOT NULL, actual_entry REAL,
                    stop_loss REAL NOT NULL, tp1 REAL, tp2 REAL, tp3 REAL,
                    realized_r REAL DEFAULT 0, realized_margin_pnl_pct REAL DEFAULT 0,
                    entry_filled_at_ts INTEGER, closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL,
                    result_note TEXT, payload_json TEXT NOT NULL
                )
            """)
            conn.execute(
                "INSERT INTO signal_tracks VALUES ('old_legacy', 1700000000, 'BTC', '1h', 'BUY', 'Cao', 4, 'closed_sl', 'now', 100, 100, 95, 105, NULL, NULL, -1.0, -5.0, 1700003600, 1700007200, 0, '', '{}')"
            )
            conn.commit()
            conn.close()

            # Startup #1: wipes old_legacy, sets free_cash=100.0, sets x5dca_v2_migration_done
            t1 = SignalOutcomeTracker(db_path=db_path)
            self.assertAlmostEqual(t1.free_cash, 100.0, places=6)
            with t1._get_connection() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM signal_tracks").fetchone()[0], 0)
                self.assertIsNotNone(c.execute("SELECT value FROM tracker_meta WHERE key='x5dca_v2_migration_done'").fetchone())

            # Create X5-DCA track, fill it, and execute DCA #1
            adv = TradeAdvice(action="BUY", confidence="Cao", confidence_score=4, entry_type="now", entry_price=100.0, take_profit_1=101.0)
            t1.maybe_create_track("BTC", "1h", adv, candle_ts=1700000000)
            t1.process_closed_candle("BTC", "1h", Candle(ts=1700003600, open=100.0, high=100.5, low=99.5, close=100.0))
            r_dca = t1.process_closed_candle("BTC", "1h", Candle(ts=1700007200, open=90.0, high=90.5, low=83.0, close=90.0))
            cash_after_dca = float(t1.free_cash)
            avg_after_dca = float(r_dca.avg_entry)
            del t1

            # Startup #2 (cold restart): migration is idempotent -> preserves new active track & free_cash!
            t2 = SignalOutcomeTracker(db_path=db_path)
            self.assertAlmostEqual(t2.free_cash, cash_after_dca, places=8)
            self.assertIn("BTC_1h", t2._active_tracks)
            loaded = t2._active_tracks["BTC_1h"]
            self.assertEqual(loaded.dca_count, 1)
            self.assertAlmostEqual(loaded.avg_entry, avg_after_dca, places=8)

            # SQLite error on bar closing TP3 must roll back BOTH track status and t2.free_cash
            orig_save = t2._save_track
            t2._save_track = lambda *a, **kw: False
            res_err = t2.process_closed_candle("BTC", "1h", Candle(ts=1700010800, open=97.0, high=avg_after_dca * 1.03, low=96.0, close=avg_after_dca * 1.025))
            self.assertIsNone(res_err)
            self.assertAlmostEqual(t2.free_cash, cash_after_dca, places=8)
            self.assertIn("BTC_1h", t2._active_tracks)
            self.assertEqual(t2._active_tracks["BTC_1h"].last_evaluated_candle_ts, 1700007200)

            # Recover via backfill -> closes CLOSED_TP3 and preserves equity invariant
            t2._save_track = orig_save
            t2.backfill_active_tracks("BTC", "1h", [Candle(ts=1700010800, open=97.0, high=avg_after_dca * 1.03, low=96.0, close=avg_after_dca * 1.025)])
            self.assertNotIn("BTC_1h", t2._active_tracks)
            m = t2.get_metrics()
            self.assertEqual(m["closed_count"], 1)
            self.assertAlmostEqual(m["free_cash"], 100.0 + m["net_pnl_usdt"], places=3)
            self.assertAlmostEqual(m["total_equity"], m["free_cash"], places=4)

    def test_r6_8_blocker1_and_blocker2_atomic_migration_rollback_and_fail_closed_init(self):
        """[Blocker 1][Blocker 2] Failed migration rolls back DROP TABLE; unhealthy init refuses to overwrite free_cash."""
        import sqlite3 as _sqlite3
        from engine import make_advice
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Blocker 1: Fault during migration after DROP TABLE -> old signal_tracks row MUST survive rollback
            db1 = os.path.join(tmp_dir, "mig_abort.db")
            conn = _sqlite3.connect(db1)
            conn.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL,
                    asset TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                    confidence TEXT NOT NULL, confidence_score INTEGER NOT NULL, status TEXT NOT NULL,
                    entry_type TEXT NOT NULL, planned_entry REAL NOT NULL, actual_entry REAL,
                    stop_loss REAL NOT NULL, tp1 REAL, tp2 REAL, tp3 REAL,
                    realized_r REAL DEFAULT 0, realized_margin_pnl_pct REAL DEFAULT 0,
                    entry_filled_at_ts INTEGER, closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL,
                    result_note TEXT, payload_json TEXT NOT NULL
                )
            """)
            conn.execute(
                "INSERT INTO signal_tracks VALUES ('keep_me', 1700000000, 'BTC', '1h', 'BUY', 'Cao', 4, 'closed_sl', 'now', 100, 100, 95, 105, NULL, NULL, -1.0, -5.0, 1700003600, 1700007200, 0, '', '{}')"
            )
            conn.commit()
            # Trigger blocks writing x5dca_free_cash during v2 migration
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tracker_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            conn.execute("""
                CREATE TRIGGER abort_free_cash BEFORE INSERT ON tracker_meta
                WHEN NEW.key = 'x5dca_free_cash'
                BEGIN
                    SELECT RAISE(ABORT, 'injected_migration_write_error');
                END;
            """)
            conn.commit()
            conn.close()

            t_abort = SignalOutcomeTracker(db_path=db1)
            self.assertFalse(t_abort._init_ok)
            c_check = _sqlite3.connect(db1)
            self.assertEqual(c_check.execute("SELECT COUNT(*) FROM signal_tracks WHERE track_id='keep_me'").fetchone()[0], 1)
            self.assertIsNone(c_check.execute("SELECT value FROM tracker_meta WHERE key='x5dca_v2_migration_done'").fetchone())
            c_check.execute("DROP TRIGGER abort_free_cash")
            c_check.commit()
            c_check.close()
            # Recovery retries migration cleanly
            t_ok = SignalOutcomeTracker(db_path=db1)
            self.assertTrue(t_ok._init_ok)
            self.assertAlmostEqual(t_ok.free_cash, 100.0, places=6)

            # Blocker 2: Restart where _init_db fails -> sideways bar MUST NOT overwrite committed 84.9625 with 100.0
            db2 = os.path.join(tmp_dir, "restart_fail.db")
            t_live = SignalOutcomeTracker(db_path=db2)
            adv = make_advice("BUY", "Cao", entry_price=100.0)
            t_live.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
            t_live.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
            self.assertAlmostEqual(t_live.free_cash, 84.9625, places=6)

            orig_init_db = SignalOutcomeTracker._init_db
            try:
                SignalOutcomeTracker._init_db = lambda self_: False
                t_broken = SignalOutcomeTracker(db_path=db2)
                self.assertFalse(t_broken._init_ok)
                res = t_broken.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=100.5, low=99.5, close=100.0))
                self.assertIsNone(res)
                self.assertTrue(t_broken._last_write_failed)
                c_db2 = _sqlite3.connect(db2)
                saved_cash = float(c_db2.execute("SELECT value FROM tracker_meta WHERE key='x5dca_free_cash'").fetchone()[0])
                c_db2.close()
                self.assertAlmostEqual(saved_cash, 84.9625, places=6)
            finally:
                SignalOutcomeTracker._init_db = orig_init_db

            # Once _init_db recovers, calling process_closed_candle auto-heals _init_ok & processes from 84.9625
            res_healed = t_broken.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=100.5, low=99.5, close=100.0))
            self.assertIsNotNone(res_healed)
            self.assertAlmostEqual(t_broken.free_cash, 84.9625, places=6)

    def test_r6_9_blocker3_zero_or_nonfinite_open_no_crash_and_preserves_checkpoint(self):
        """[Blocker 3] Zero/NaN candle OHLC never raises ZeroDivisionError and preserves RAM & SQLite checkpoints."""
        import sqlite3 as _sqlite3
        from engine import make_advice
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "zero_open.db")
            tracker = SignalOutcomeTracker(db_path=db_path)
            adv = make_advice("BUY", "Cao", entry_price=100.0)
            tr = tracker.maybe_create_track("BTC", "1h", adv, candle_ts=3600)
            self.assertEqual(tr.last_evaluated_candle_ts, 3600)

            res_bad = tracker.process_closed_candle("BTC", "1h", Candle(ts=7200, open=0.0, high=101.0, low=99.0, close=100.0))
            self.assertIsNone(res_bad)
            self.assertTrue(tracker._last_write_failed)
            self.assertAlmostEqual(tracker.free_cash, 100.0, places=6)
            self.assertEqual(tracker._active_tracks["BTC_1h"].last_evaluated_candle_ts, 3600)
            self.assertEqual(tracker._active_tracks["BTC_1h"].status, TrackStatus.PENDING_ENTRY.value)

            conn = _sqlite3.connect(db_path)
            row_cp = conn.execute("SELECT last_evaluated_candle_ts, status FROM signal_tracks WHERE asset='BTC'").fetchone()
            conn.close()
            self.assertEqual(row_cp, (3600, TrackStatus.PENDING_ENTRY.value))

            # Retry with valid candle at ts=7200 succeeds cleanly
            res_ok = tracker.process_closed_candle("BTC", "1h", Candle(ts=7200, open=100.0, high=100.5, low=99.5, close=100.0))
            self.assertEqual(res_ok.status, TrackStatus.OPEN.value)
            self.assertAlmostEqual(tracker.free_cash, 84.9625, places=6)

    def test_r6_10_major1_portfolio_chronological_replay_matches_live_slots_and_cash(self):
        """[Major 1] Multi-asset portfolio replay processes timestamps chronologically across assets so 5-slot cap matches live."""
        from engine import make_advice
        with tempfile.TemporaryDirectory() as tmp_dir:
            def _run_portfolio(mode: str):
                db_path = os.path.join(tmp_dir, f"{mode}.db")
                tracker = SignalOutcomeTracker(db_path=db_path)
                # Pre-fill 3 slots (ETH, SOL, BNB) at t=1000..2000; BTC fills slot 4 -> closes TP3 at t=4000; XAU tries slot 5 at t=3000 while only 4-cap below
                # Set cap = 4 slots across portfolio so holding 3 + BTC = full 4 slots at t=3000, freed at t=4000
                tracker._sim_cfg.MAX_ACTIVE_POSITIONS = 4
                for a in ("ETH", "SOL", "BNB"):
                    tracker.maybe_create_track(a, "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                    tracker.process_closed_candle(a, "1h", Candle(ts=1000 + 3600, open=100.0, high=100.2, low=99.8, close=100.0))

                tracker.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                self.assertIsNone(tracker.maybe_create_track("XAU", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000))
                _seed_legacy_pending_track(tracker, "XAU", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)

                if mode == "live":
                    # t=4600: BTC fills slot 4; t=8200: XAU fails 4-slot cap -> EXPIRED; t=11800: BTC hits TP3
                    tracker.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
                    tracker.process_closed_candle("XAU", "1h", Candle(ts=8200, open=100.0, high=100.2, low=99.8, close=100.0))
                    tracker.process_closed_candle("BTC", "1h", Candle(ts=11800, open=100.0, high=103.0, low=99.8, close=102.5))
                else:
                    # Chronological portfolio events sorted by timestamp identically to _replay_synced_and_backfill_portfolio
                    events = [
                        (4600, "BTC", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0)),
                        (8200, "XAU", Candle(ts=8200, open=100.0, high=100.2, low=99.8, close=100.0)),
                        (11800, "BTC", Candle(ts=11800, open=100.0, high=103.0, low=99.8, close=102.5)),
                    ]
                    for _, asset, bar in sorted(events, key=lambda x: x[0]):
                        tracker.process_closed_candle(asset, "1h", bar)
                with tracker._get_connection() as conn:
                    rows = conn.execute("SELECT asset, status FROM signal_tracks ORDER BY asset").fetchall()
                    return [(r[0], r[1]) for r in rows], round(tracker.free_cash, 8)

            live_rows, live_cash = _run_portfolio("live")
            replay_rows, replay_cash = _run_portfolio("replay")
            self.assertEqual(replay_rows, live_rows)
            self.assertEqual(replay_cash, live_cash)
            self.assertIn(("XAU", TrackStatus.EXPIRED.value), replay_rows)

            # Also test IndicatorOrchestrator._replay_synced_and_backfill_portfolio interleaves BTC before XAU across assets
            orch = IndicatorOrchestrator(outcome_tracker=SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "orch_port.db")))
            orch.outcome_tracker._sim_cfg.MAX_ACTIVE_POSITIONS = 2
            orch._last_processed_close_ts[("BTC", "1h")] = 1000
            orch._last_processed_close_ts[("XAU", "1h")] = 1000
            orch.outcome_tracker.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
            orch.outcome_tracker.maybe_create_track("ETH", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
            orch.outcome_tracker.process_closed_candle("ETH", "1h", Candle(ts=2000, open=100.0, high=100.2, low=99.8, close=100.0))
            self.assertIsNone(orch.outcome_tracker.maybe_create_track("XAU", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000))
            _seed_legacy_pending_track(orch.outcome_tracker, "XAU", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)

            base_bars = [Candle(ts=1000 - (59 - i) * 3600, open=100.0, high=100.5, low=99.5, close=100.0) for i in range(60)]
            btc_sync = base_bars + [
                Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0),
                Candle(ts=11800, open=100.0, high=103.0, low=99.8, close=102.5),
            ]
            xau_sync = base_bars + [
                Candle(ts=8200, open=100.0, high=100.2, low=99.8, close=100.0),
            ]
            orch._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h")}
            orch._bufs["XAU"] = {"1h": CircularBuffer(300, "XAU", "1h")}
            orch._compute_advice_for_asset = lambda *a, **kw: None
            orch._replay_synced_and_backfill_portfolio([
                ("BTC", ["1h"], {"1h": btc_sync}, {"1h": btc_sync}, {"1h": 1000}),
                ("XAU", ["1h"], {"1h": xau_sync}, {"1h": xau_sync}, {"1h": 1000}),
            ])
            with orch.outcome_tracker._get_connection() as conn:
                st_map = {r[0]: r[1] for r in conn.execute("SELECT asset, status FROM signal_tracks").fetchall()}
            self.assertEqual(st_map["BTC"], TrackStatus.CLOSED_TP3.value)
            self.assertEqual(st_map["XAU"], TrackStatus.EXPIRED.value)

    def test_r6_11_major2_3_5_mark_prices_in_snapshot_performance_filter_invariance_and_open_realized_pnl(self):
        """[Major 2][Major 3][Major 5] APIs inject mark_prices, filtered wallet stays portfolio-wide, open TP1 PnL enters net_pnl_usdt."""
        import asyncio
        import json
        from unittest.mock import MagicMock
        from engine import DashboardServer, make_advice

        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "marks.db"))
            tracker.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
            tracker.maybe_create_track("XAU", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
            tracker.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            tracker.process_closed_candle("XAU", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            # Compounding expectations: BTC margin=15.0, XAU margin=(100-0.0375)*0.15=14.994375
            m1 = 15.0
            fee1 = m1 * 5.0 * 0.0005
            m2 = (100.0 - fee1) * 0.15
            fee2 = m2 * 5.0 * 0.0005
            expected_locked = m1 + m2
            expected_eq_100 = 100.0 - (fee1 + fee2)
            # BTC closes at 90 (-7.5 unrealized PnL)
            expected_eq_90 = expected_eq_100 - (m1 * 5.0 / 100.0) * 10.0
            tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=100.2, low=89.5, close=90.0))

            s_default = tracker.get_summary()
            self.assertAlmostEqual(s_default["total_equity"], expected_eq_90, places=4)
            # Filter by BTC must keep portfolio-wide wallet equity and locked_margin
            m_btc = tracker.get_metrics(asset="BTC")
            self.assertAlmostEqual(m_btc["locked_margin"], expected_locked, places=4)
            self.assertAlmostEqual(m_btc["total_equity"], expected_eq_90, places=4)

            # Live mark price cache invalidation when BTC moves to 95
            tracker.process_closed_candle("BTC", "1h", Candle(ts=11800, open=90.0, high=95.5, low=90.0, close=95.0))
            s_moved = tracker.get_summary()
            self.assertGreater(s_moved["total_equity"], s_default["total_equity"])

            # Dashboard /api/snapshot & /api/performance pass orchestrator buffer mark prices cleanly
            orch = IndicatorOrchestrator(outcome_tracker=tracker)
            orch._bufs["BTC"] = {"1h": CircularBuffer(10, "BTC", "1h")}
            orch._bufs["BTC"]["1h"].push(Candle(ts=15400, open=95.0, high=100.2, low=95.0, close=100.0))
            srv = DashboardServer(orch, "127.0.0.1", 0)
            req = MagicMock()
            req.query = {"asset": "BTC", "tf": "ALL", "confidence": "ALL", "limit": "20"}

            async def _check_eps():
                snap_resp = await srv.handle_snapshot(req)
                perf_resp = await srv.handle_performance(req)
                return json.loads(snap_resp.text), json.loads(perf_resp.text)

            snap_data, perf_data = asyncio.run(_check_eps())
            self.assertAlmostEqual(snap_data["tracker_summary"]["total_equity"], expected_eq_100, places=4)
            self.assertAlmostEqual(perf_data["metrics"]["total_equity"], expected_eq_100, places=4)

            # Open track hitting TP1 contributes realized ledger PnL to net_pnl_usdt
            t_open = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "open_pnl.db"))
            t_open.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
            t_open.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            r_tp1 = t_open.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=101.2, low=99.8, close=101.0))
            m_open = t_open.get_metrics()
            self.assertEqual(m_open["closed_count"], 0)
            self.assertAlmostEqual(m_open["net_pnl_usdt"], round(r_tp1.net_pnl_usdt, 4), places=4)
            self.assertGreater(m_open["net_pnl_usdt"], 0.25)

    def test_r6_12_major4_6_7_8_9_10_tp_ladder_avg_entry_history_dca_reject_note_validity_atr0_and_q1_distinct(self):
        """[Major 4,6,7,8,9,10] Covers distinct tp1/tp2/tp3, post-DCA closed history, DCA reject note, atr=0 liquidation validity, and Q1 geometry distinction."""
        from engine import build_advice_payload, check_advice_validity, compare_tp_sl_geometries, make_advice

        # Major 6: decide(), make_advice(), and build_advice_payload() produce distinct TP1/TP2/TP3
        adv_m = make_advice("BUY", "Cao", entry_price=100.0)
        p_m = build_advice_payload(adv_m)
        self.assertEqual(p_m["tp1_price"], 101.0)
        self.assertEqual(p_m["tp2_price"], 101.5)
        self.assertEqual(p_m["tp3_price"], 102.0)

        cde = ConfluenceDecisionEngine(CONFIG)
        candles = [Candle(ts=1700000000 + i * 3600, open=100.0, high=100.5, low=99.5, close=100.0) for i in range(60)]
        snap = {
            "asset": "BTC", "timeframe": "1h", "ts": 1700216000, "close": 100.0,
            "ema_fast": 102.0, "ema_slow": 98.0, "rsi": 62.0, "atr": 1.0, "atr_ma": 1.0,
            "bb_upper": 104.0, "bb_lower": 96.0, "recent_candles": candles,
        }
        adv_d = cde.decide("BTC", "1h", snap, other_tf_snapshot={"ema_fast": 102.0, "ema_slow": 98.0, "atr": 1.0}, recent_signals=[])
        p_d = build_advice_payload(adv_d)
        self.assertEqual(p_d["tp1_price"], 101.0)
        self.assertEqual(p_d["tp2_price"], 101.5)
        self.assertEqual(p_d["tp3_price"], 102.0)

        # Major 9: check_advice_validity detects liquidation breach even when atr <= 0
        val_zero_atr = check_advice_validity(adv_d, current_price=80.0, atr=0.0)
        self.assertEqual(val_zero_atr["status"], AdviceValidityStatus.INVALIDATED.value)

        with tempfile.TemporaryDirectory() as tmp_dir:
            # Major 7: Same-bar DCA + TP3 closes position while preserving post-DCA avg_entry & tp_levels
            t_same = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "same_dca_tp3.db"))
            t_same.maybe_create_track("BTC", "1h", adv_m, candle_ts=1000)
            t_same.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            r_closed = t_same.process_closed_candle("BTC", "1h", Candle(ts=8200, open=90.0, high=101.0, low=83.0, close=100.0))
            self.assertEqual(r_closed.status, TrackStatus.CLOSED_TP3.value)
            self.assertEqual(r_closed.dca_count, 1)
            expected_qty = 0.75 + (18.75 / (84.0 * 1.0002))
            expected_avg = 93.75 / expected_qty
            self.assertAlmostEqual(r_closed.avg_entry, expected_avg, places=6)
            self.assertAlmostEqual(r_closed.tp_levels[0]["price"], round(expected_avg * 1.01, 4), places=4)

            # Major 8: Insufficient free_cash for DCA appends explicit rejection reason to result_note
            t_rej = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "dca_rej.db"))
            t_rej.maybe_create_track("BTC", "1h", adv_m, candle_ts=1000)
            t_rej.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            t_rej.free_cash = 1.0
            r_rej = t_rej.process_closed_candle("BTC", "1h", Candle(ts=8200, open=85.0, high=85.0, low=83.0, close=83.5))
            self.assertIn("DCA_REJECTED_INSUFFICIENT_FUNDS", r_rej.result_note)

        # Major 10: compare_tp_sl_geometries distinguishes different TP/SL geometries instead of collapsing to 1 ladder
        q_candles = [
            Candle(ts=1700000000, open=100.0, high=100.5, low=99.5, close=100.0),
            Candle(ts=1700003600, open=100.0, high=100.5, low=99.5, close=100.0),
            Candle(ts=1700007200, open=100.0, high=103.0, low=99.5, close=102.0),
        ]
        q_entries = [{"candle_index": 0, "direction": "BUY", "entry_type": "now", "planned_entry": 100.0, "atr": 1.0}]
        q_res = compare_tp_sl_geometries(
            q_candles,
            q_entries,
            geometries=[
                {"name": "g_1_2", "sl_atr": 1.0, "tp1_atr": 1.0, "tp2_atr": 2.0, "tp1_close_pct": 0.5, "tp2_close_pct": 0.5},
                {"name": "g_10_20", "sl_atr": 1.0, "tp1_atr": 10.0, "tp2_atr": 20.0, "tp1_close_pct": 0.5, "tp2_close_pct": 0.5},
            ],
        )
        self.assertEqual(q_res["g_1_2"]["closed_count"], 1)
        self.assertEqual(q_res["g_10_20"]["closed_count"], 0)
        self.assertEqual(q_res["g_10_20"]["fixture_expired_count"], 1)

    def test_r6_13_round2_audit_regressions_isolation_readonly_live_replay_parity_and_tp_precision(self):
        """[Round 2 Audit Blockers 1-2 & Majors 1-6] Covers sandbox isolation, read-only startup recovery, live/replay parity, mark ts priority, empty/corrupt JSON fail-closed, TP exact precision parity, and Q1 pending expiry."""
        import json
        import sqlite3 as _sqlite3
        from unittest.mock import MagicMock
        from engine import compare_tp_sl_geometries, make_advice

        # Blocker 1: Test suite sandbox prevents touching external workspace DB
        self.assertIn("indicator_test_sandbox_", CONFIG["TRACKER_DB_PATH"])
        with tempfile.TemporaryDirectory() as tmp_dir:
            ext_db = os.path.join(tmp_dir, "external_prod.db")
            ext_c = _sqlite3.connect(ext_db)
            ext_c.execute("""
                CREATE TABLE signal_tracks (
                    track_id TEXT PRIMARY KEY, created_at_ts INTEGER NOT NULL, asset TEXT NOT NULL,
                    timeframe TEXT NOT NULL, direction TEXT NOT NULL, confidence TEXT NOT NULL,
                    confidence_score INTEGER NOT NULL, status TEXT NOT NULL, entry_type TEXT NOT NULL,
                    planned_entry REAL NOT NULL, actual_entry REAL, stop_loss REAL NOT NULL,
                    tp1 REAL, tp2 REAL, tp3 REAL, realized_r REAL DEFAULT 0,
                    realized_margin_pnl_pct REAL DEFAULT 0, entry_filled_at_ts INTEGER,
                    closed_at_ts INTEGER, expiry_at_ts INTEGER NOT NULL, result_note TEXT, payload_json TEXT NOT NULL
                )
            """)
            ext_c.execute(
                "INSERT INTO signal_tracks VALUES ('prod1', 1700000000, 'BTC', '1h', 'BUY', 'Cao', 4, 'open', 'now', 100, 100, 95, 101, NULL, NULL, 0, 0, 1700003600, NULL, 0, '', '{}')"
            )
            ext_c.commit()
            ext_c.close()
            _ = IndicatorOrchestrator()
            ext_chk = _sqlite3.connect(ext_db)
            self.assertEqual(ext_chk.execute("SELECT COUNT(*) FROM signal_tracks WHERE track_id='prod1'").fetchone()[0], 1)
            ext_chk.close()

            # Blocker 2: Orchestrator construction under temporary read-only DB does NOT crash & auto-heals once writable
            ro_db = os.path.join(tmp_dir, "ro_orch.db")
            t_seed = SignalOutcomeTracker(db_path=ro_db)
            t_seed.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
            t_seed.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            del t_seed

            orig_conn_fn = SignalOutcomeTracker._get_connection

            @staticmethod
            def _ro_conn(self_t, isolation_level=""):
                conn = _sqlite3.connect(self_t.db_path, timeout=10.0, isolation_level=isolation_level)
                conn.row_factory = _sqlite3.Row
                conn.execute("PRAGMA query_only = ON;")
                return conn

            import contextlib as _ctx
            try:
                SignalOutcomeTracker._get_connection = lambda self_t, isolation_level="": _ctx.closing(_ro_conn(self_t, isolation_level))
                orch_ro = IndicatorOrchestrator(tracker_db_path=ro_db)
                self.assertFalse(orch_ro.outcome_tracker._init_ok)
                self.assertIsNone(orch_ro.outcome_tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=100.2, low=99.8, close=100.0)))
            finally:
                SignalOutcomeTracker._get_connection = orig_conn_fn

            healed = orch_ro.outcome_tracker.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=100.2, low=99.8, close=100.0))
            self.assertIsNotNone(healed)
            self.assertTrue(orch_ro.outcome_tracker._init_ok)
            self.assertAlmostEqual(orch_ro.outcome_tracker.free_cash, 84.9625, places=4)

            # Major 1 Scenario A: Same shared close timestamp (1h pending BUY + 4h open BUY hits TP3) matches live & replay
            def _run_shared_close(mode: str):
                db_m1 = os.path.join(tmp_dir, f"m1_{mode}.db")
                tr_m1 = SignalOutcomeTracker(db_path=db_m1)
                orch_m1 = IndicatorOrchestrator(outcome_tracker=tr_m1)
                tr_m1.maybe_create_track("BTC", "4h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=10800)
                tr_m1.process_closed_candle("BTC", "4h", Candle(ts=14400, open=100.0, high=100.2, low=99.8, close=100.0))
                _seed_legacy_pending_track(tr_m1, "BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=25200)

                t288 = 28800
                bar_4h = Candle(ts=t288, open=100.0, high=103.0, low=99.8, close=102.5)
                bar_1h = Candle(ts=t288, open=100.0, high=103.0, low=99.8, close=102.5)
                base_1h = [Candle(ts=t288 - i * 3600, open=100.0, high=100.4, low=99.6, close=100.0) for i in range(60, 0, -1)]
                base_4h = [Candle(ts=t288 - i * 14400, open=100.0, high=100.4, low=99.6, close=100.0) for i in range(60, 0, -1)]
                orch_m1._bufs["BTC"] = {
                    "1h": CircularBuffer(300, "BTC", "1h"),
                    "4h": CircularBuffer(300, "BTC", "4h"),
                }
                for bc in base_1h:
                    orch_m1._bufs["BTC"]["1h"].push(bc)
                for bc in base_4h:
                    orch_m1._bufs["BTC"]["4h"].push(bc)
                orch_m1._last_processed_close_ts[("BTC", "1h")] = 25200
                orch_m1._last_processed_close_ts[("BTC", "4h")] = 14400
                orch_m1._compute_advice_for_asset = lambda *a, **kw: None
                if mode == "replay":
                    raw_s = {"1h": base_1h + [bar_1h], "4h": base_4h + [bar_4h]}
                    orch_m1._replay_synced_and_backfill_asset("BTC", ["1h", "4h"], raw_s, raw_s, {"1h": 25200, "4h": 14400})
                else:
                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return [bar_1h] if tf == "1h" else [bar_4h]
                    orch_m1._fetch = _mock_fetch
                    orch_m1._effective_observed_ts = lambda cfg, now_ts=None: t288
                    asyncio.run(orch_m1._process_asset_close("BTC", ["1h", "4h"], target_close_ts=t288))
                with tr_m1._get_connection() as cc:
                    st1h = cc.execute("SELECT status FROM signal_tracks WHERE asset='BTC' AND timeframe='1h'").fetchone()[0]
                return st1h, round(tr_m1.free_cash, 8)

            self.assertEqual(_run_shared_close("live"), _run_shared_close("replay"))
            self.assertEqual(_run_shared_close("live"), (TrackStatus.OPEN.value, 85.98417531))

            # Major 1 Scenario B: Unsynced XAU tail bar at T runs chronologically BEFORE synced BTC close at T+3600
            def _run_unsynced_vs_sync():
                db_us = os.path.join(tmp_dir, "unsync_tail.db")
                tr_us = SignalOutcomeTracker(db_path=db_us)
                orch_us = IndicatorOrchestrator(outcome_tracker=tr_us)
                # Hold 4 open slots (ETH, SOL, OIL, DOGE) + BTC = 5 slots at T=4600; BTC closes at T=8200
                tr_us._sim_cfg.MAX_ACTIVE_POSITIONS = 5
                for idx_a, a in enumerate(("ETH", "SOL", "OIL", "DOGE")):
                    tr_us.maybe_create_track(a, "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                    tr_us.process_closed_candle(a, "1h", Candle(ts=1000 + 3600, open=100.0, high=100.2, low=99.8, close=100.0))
                tr_us.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                tr_us.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
                # XAU pending limit at 100 triggers at T=4600 while XAU 4h is empty (unsynced tail!), BTC closes TP3 at T=8200
                _seed_legacy_pending_track(tr_us, "XAU", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                orch_us._last_processed_close_ts[("BTC", "1h")] = 4600
                orch_us._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h")}
                orch_us._bufs["XAU"] = {"1h": CircularBuffer(300, "XAU", "1h"), "4h": CircularBuffer(300, "XAU", "4h")}
                b_pre = [Candle(ts=4600 - i * 3600, open=100.0, high=100.2, low=99.8, close=100.0) for i in range(60, -1, -1)]
                for bc in b_pre:
                    orch_us._bufs["BTC"]["1h"].push(bc)
                xau_raw = [Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0)]
                orch_us._bufs["XAU"]["1h"].push(xau_raw[0])
                btc_sync = b_pre + [Candle(ts=8200, open=100.0, high=103.0, low=99.8, close=102.5)]
                orch_us._compute_advice_for_asset = lambda *a, **kw: None
                orch_us._replay_synced_and_backfill_portfolio([
                    ("BTC", ["1h"], {"1h": btc_sync}, {"1h": btc_sync}, {"1h": 4600}),
                    ("XAU", ["1h", "4h"], {"1h": xau_raw, "4h": []}, {"1h": xau_raw, "4h": []}, {"1h": 1000, "4h": 0}),
                ])
                with tr_us._get_connection() as cc:
                    st_xau = cc.execute("SELECT status FROM signal_tracks WHERE asset='XAU'").fetchone()[0]
                return st_xau, round(tr_us.free_cash, 8)

            self.assertEqual(_run_unsynced_vs_sync(), (TrackStatus.EXPIRED.value, 40.89833897))

            # Major 2: Older buffer mark (ts=4600 @ 100) NEVER overwrites newer tracker mark (ts=8200 @ 90)
            tr_mk = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "mk_prio.db"))
            tr_mk.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
            tr_mk.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            tr_mk.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=100.2, low=89.5, close=90.0))
            orch_mk = IndicatorOrchestrator(outcome_tracker=tr_mk)
            orch_mk._bufs["BTC"] = {"1h": CircularBuffer(10, "BTC", "1h")}
            orch_mk._bufs["BTC"]["1h"].push(Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            srv_mk = DashboardServer(orch_mk, "127.0.0.1", 0)
            req_mk = MagicMock()
            req_mk.query = {"asset": "ALL", "tf": "ALL", "confidence": "ALL", "limit": "20"}

            async def _get_mk():
                r1 = await srv_mk.handle_snapshot(req_mk)
                r2 = await srv_mk.handle_performance(req_mk)
                return json.loads(r1.text), json.loads(r2.text)

            s_d, p_d = asyncio.run(_get_mk())
            self.assertAlmostEqual(s_d["tracker_summary"]["total_equity"], 92.4625, places=4)
            self.assertAlmostEqual(p_d["metrics"]["total_equity"], 92.4625, places=4)

            # Major 4: Empty/sparse JSON recovers from SQL cols; malformed non-JSON refuses partial _init_ok
            db_m4 = os.path.join(tmp_dir, "m4_corrupt.db")
            t_m4 = SignalOutcomeTracker(db_path=db_m4)
            t_m4.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
            t_m4.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            del t_m4
            c4 = _sqlite3.connect(db_m4)
            c4.execute("UPDATE signal_tracks SET payload_json = '{}' WHERE asset='BTC'")
            c4.commit()
            c4.close()
            t_m4_ok = SignalOutcomeTracker(db_path=db_m4)
            self.assertTrue(t_m4_ok._init_ok)
            self.assertIn("BTC_1h", t_m4_ok._active_tracks)

            c4b = _sqlite3.connect(db_m4)
            c4b.execute("UPDATE signal_tracks SET payload_json = '{bad_json' WHERE asset='BTC'")
            c4b.commit()
            c4b.close()
            t_m4_bad = SignalOutcomeTracker(db_path=db_m4)
            self.assertFalse(t_m4_bad._init_ok)

            # Major 5: Published TP1 on BUY@100.1234 (101.1246) triggers exact execution at high=101.1246
            tr_tp = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "tp_exact.db"))
            adv_exact = make_advice("BUY", "Cao", entry_price=100.1234)
            pub_tp1 = adv_exact.tp_levels[0]["price"]
            self.assertEqual(pub_tp1, 101.1246)
            tr_tp.maybe_create_track("BTC", "1h", adv_exact, candle_ts=1000)
            tr_tp.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.1234, high=100.2, low=100.0, close=100.1234))
            r_tp_exact = tr_tp.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.2, high=pub_tp1, low=100.1, close=pub_tp1))
            self.assertEqual(r_tp_exact.status, TrackStatus.PARTIAL_TP1.value)
            self.assertTrue(r_tp_exact.tp_hit_flags[0])

            # Major 6: compare_tp_sl_geometries fixed_atr only counts pending_expired_count after 5 unfilled bars
            c_0 = [Candle(ts=1700000000, open=100.0, high=100.5, low=99.5, close=100.0)]
            c_1 = c_0 + [Candle(ts=1700003600, open=100.0, high=100.5, low=99.5, close=100.0)]
            c_5 = c_0 + [Candle(ts=1700000000 + i * 3600, open=100.0, high=100.5, low=99.5, close=100.0) for i in range(1, 6)]
            lim_entry = [{"candle_index": 0, "direction": "BUY", "entry_type": "wait_pullback", "planned_entry": 90.0, "atr": 1.0}]
            g_one = [{"name": "base", "sl_atr": 1.0, "tp1_atr": 1.0, "tp2_atr": 2.0}]
            self.assertEqual(compare_tp_sl_geometries(c_0, lim_entry, geometries=g_one)["base"]["pending_expired_count"], 0)
            self.assertEqual(compare_tp_sl_geometries(c_1, lim_entry, geometries=g_one)["base"]["pending_expired_count"], 0)
            self.assertEqual(compare_tp_sl_geometries(c_5, lim_entry, geometries=g_one)["base"]["pending_expired_count"], 1)

    def test_r6_14_round3_audit_regressions_cross_asset_live_replay_parity_and_partial_tp1_empty_payload(self):
        """[Round 3 Audit Majors 1 & 2] Swapped live/replay co-closing BTC+ETH order preserves 5-slot parity; partial_tp1 with '{}' payload preserves TP1 flag."""
        import sqlite3 as _sqlite3
        from engine import make_advice

        with tempfile.TemporaryDirectory() as tmp_dir:
            # Major 1: 5 active slots (ETH + SOL + OIL + DOGE + XAU) filled; BTC pending BUY & ETH open BUY close at same ts=10800
            def _run_case(mode: str, swapped: bool):
                db_p = os.path.join(tmp_dir, f"c_{mode}_{swapped}.db")
                tr = SignalOutcomeTracker(db_path=db_p)
                tr._sim_cfg.MAX_ACTIVE_POSITIONS = 5
                orch = IndicatorOrchestrator(outcome_tracker=tr)
                for a in ("ETH", "SOL", "OIL", "DOGE", "XAU"):
                    tr.maybe_create_track(a, "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=0)
                    tr.process_closed_candle(a, "1h", Candle(ts=3600, open=100.0, high=100.2, low=99.8, close=100.0))
                tr.process_closed_candle("ETH", "1h", Candle(ts=7200, open=100.0, high=100.2, low=99.8, close=100.0))
                self.assertIsNone(tr.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=7200))
                _seed_legacy_pending_track(tr, "BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=7200)

                base_bars = [Candle(ts=10800 - i * 3600, open=100.0, high=100.2, low=99.8, close=100.0) for i in range(60, 0, -1)]
                btc_bar = Candle(ts=10800, open=100.0, high=100.2, low=99.8, close=100.0)
                eth_bar = Candle(ts=10800, open=100.0, high=103.0, low=99.8, close=102.5)
                orch._bufs["BTC"] = {"1h": CircularBuffer(300, "BTC", "1h")}
                orch._bufs["ETH"] = {"1h": CircularBuffer(300, "ETH", "1h")}
                for bc in base_bars:
                    orch._bufs["BTC"]["1h"].push(bc)
                    orch._bufs["ETH"]["1h"].push(bc)
                orch._last_processed_close_ts[("BTC", "1h")] = 7200
                orch._last_processed_close_ts[("ETH", "1h")] = 7200
                orch._compute_advice_for_asset = lambda *a, **kw: None

                if mode == "live":
                    due_map = {"ETH": ["1h"], "BTC": ["1h"]} if swapped else {"BTC": ["1h"], "ETH": ["1h"]}
                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return [btc_bar] if asset == "BTC" else [eth_bar]
                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: 10800
                    asyncio.run(orch._process_portfolio_close(due_map, target_close_ts=10800))
                else:
                    specs = [
                        ("ETH", ["1h"], {"1h": base_bars + [eth_bar]}, {"1h": base_bars + [eth_bar]}, {"1h": 7200}),
                        ("BTC", ["1h"], {"1h": base_bars + [btc_bar]}, {"1h": base_bars + [btc_bar]}, {"1h": 7200}),
                    ]
                    if not swapped:
                        specs = list(reversed(specs))
                    orch._replay_synced_and_backfill_portfolio(specs)

                with tr._get_connection() as cc:
                    st_btc = cc.execute("SELECT status FROM signal_tracks WHERE asset='BTC'").fetchone()[0]
                    st_eth = cc.execute("SELECT status FROM signal_tracks WHERE asset='ETH'").fetchone()[0]
                return st_btc, st_eth, round(tr.free_cash, 8)

            res_live_a = _run_case("live", False)
            res_live_b = _run_case("live", True)
            res_rep_a = _run_case("replay", False)
            res_rep_b = _run_case("replay", True)
            self.assertEqual(res_live_a, (TrackStatus.OPEN.value, TrackStatus.CLOSED_TP3.value, 25.91307991))
            self.assertEqual(res_live_b, res_live_a)
            self.assertEqual(res_rep_a, res_live_a)
            self.assertEqual(res_rep_b, res_live_a)

            # Major 2: Empty '{}' payload_json on partial_tp1 track restores tp_hit_flags=[True, False, False] and never double-closes TP1
            def _run_tp1_restart(wipe_payload: bool):
                db_p = os.path.join(tmp_dir, f"tp1_{wipe_payload}.db")
                t1 = SignalOutcomeTracker(db_path=db_p)
                t1.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                t1.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
                r_tp1 = t1.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=101.2, low=99.8, close=101.1))
                self.assertEqual(r_tp1.status, TrackStatus.PARTIAL_TP1.value)
                self.assertAlmostEqual(r_tp1.qty, 0.45, places=6)
                del t1
                if wipe_payload:
                    c = _sqlite3.connect(db_p)
                    c.execute("UPDATE signal_tracks SET payload_json = '{}' WHERE asset='BTC'")
                    c.commit()
                    c.close()
                t2 = SignalOutcomeTracker(db_path=db_p)
                self.assertTrue(t2._init_ok)
                r_retest = t2.process_closed_candle("BTC", "1h", Candle(ts=11800, open=101.0, high=101.1, low=100.6, close=101.0))
                return r_retest.status, round(r_retest.qty, 6), round(t2.free_cash, 6)

            intact_res = _run_tp1_restart(False)
            wiped_res = _run_tp1_restart(True)
            self.assertEqual(intact_res, (TrackStatus.PARTIAL_TP1.value, 0.45, 91.25644))
            self.assertEqual(wiped_res, intact_res)

    def test_r6_15_open_bar_snapshot_zero_lookahead_without_manual_marks(self):
        """[R4] Open-bar equity snapshot prevents close/TP/pre-bar-mark leakage across direct, backfill, live, and deferred paths."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            adv = TradeAdvice(
                action="BUY",
                confidence="Cao",
                confidence_score=4,
                entry_type="now",
                entry_price=100.0,
                take_profit_1=101.0,
            )

            # 1) Direct tracker + unsynced backfill at same ts (BTC close 90/100/110 MUST NOT change ETH margin)
            bf_margins = []
            for btc_close in (90.0, 100.0, 110.0):
                t = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, f"bf_{int(btc_close)}.db"))
                t.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
                t.maybe_create_track("ETH", "1h", adv, candle_ts=1000)
                t.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=115.0, low=90.0, close=btc_close))
                t.backfill_active_tracks("ETH", "1h", [Candle(ts=4600, open=100.0, high=102.0, low=98.0, close=100.0)])
                r_e = t._active_tracks["ETH_1h"]
                bf_margins.append(round(r_e.initial_margin, 6))
            self.assertEqual(bf_margins, [14.994375, 14.994375, 14.994375])

            # 2) Pre-existing BTC mark (90/100/110) before both BTC & ETH fill 'now' at 100 MUST NOT leak into ETH margin
            pm_margins = []
            for pre_mark in (90.0, 100.0, 110.0):
                t = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, f"pm_{int(pre_mark)}.db"))
                t.process_closed_candle("BTC", "1h", Candle(ts=1000, open=pre_mark, high=pre_mark, low=pre_mark, close=pre_mark))
                t.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
                t.maybe_create_track("ETH", "1h", adv, candle_ts=1000)
                t.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=102.0, low=98.0, close=100.0))
                t.process_closed_candle("ETH", "1h", Candle(ts=4600, open=100.0, high=102.0, low=98.0, close=100.0))
                pm_margins.append(round(t._active_tracks["ETH_1h"].initial_margin, 6))
            self.assertEqual(pm_margins, [14.994375, 14.994375, 14.994375])

            # 3) Pre-existing OPEN BTC hitting TP (high=104.0 vs 100.8) and varying close (90/100/100.8) at ts=8200
            # MUST NOT change ETH entry margin at open of ts=8200 (both direct and deferred flush!)
            tp_margins = []
            for btc_high, btc_close in ((100.8, 90.0), (100.8, 100.0), (100.8, 100.8), (104.0, 100.0)):
                t = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, f"tp_{int(btc_high*10)}_{int(btc_close*10)}.db"))
                t.maybe_create_track("BTC", "1h", adv, candle_ts=1000)
                t.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.5, low=99.5, close=100.0))
                t.maybe_create_track("ETH", "1h", adv, candle_ts=4600)
                # Open BTC evaluated first at ts=8200
                t.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=btc_high, low=90.0, close=btc_close))
                # ETH filled at open of ts=8200 (simulating Pass 3b or deferred flush after Pass 3a)
                r_eth = t.process_closed_candle("ETH", "1h", Candle(ts=8200, open=100.0, high=101.0, low=99.0, close=100.0))
                tp_margins.append(round(r_eth.initial_margin, 6))
            self.assertEqual(tp_margins, [14.994375, 14.994375, 14.994375, 14.994375])


class TestX5DcaUiAndDiscordAlerts(unittest.TestCase):
    """[R1]..[R3] Verification for X5-DCA Dashboard UI, /api/snapshot, and Discord lifecycle alerts."""

    def test_snapshot_contains_x5dca_fields_and_active_tracks(self):
        import json as _json
        from engine import make_advice

        class MockReq:
            query = {}

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "ui_snap.db")
            orch = IndicatorOrchestrator(tracker_db_path=db_path)
            tr = orch.outcome_tracker

            adv_buy = make_advice("BUY", "Cao", entry_price=100.0)
            orch._latest_advice["BTC"] = {"1h": adv_buy}
            orch._latest_indicators["BTC"] = {"1h": {"close": 100.5, "atr": 1.0, "ema_fast": 99.8, "ts": 8200}}
            orch._bufs.setdefault("BTC", {})["1h"] = CircularBuffer(50, "BTC", "1h")
            orch._bufs["BTC"]["1h"].push(Candle(ts=8200, open=100.0, high=101.2, low=99.5, close=100.5))

            tr.maybe_create_track("BTC", "1h", adv_buy, candle_ts=1000)
            tr.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            tr.process_closed_candle("BTC", "1h", Candle(ts=8200, open=100.0, high=101.2, low=99.5, close=100.5))

            srv = DashboardServer(orch, "127.0.0.1", 8080)
            resp = asyncio.run(srv.handle_snapshot(MockReq()))
            self.assertEqual(resp.status, 200)
            payload = _json.loads(resp.text)

            summary = payload.get("tracker_summary")
            self.assertIsNotNone(summary)
            for key in ("total_equity", "free_cash", "net_pnl_usdt", "avg_roi_margin_pct", "liquidated_count", "pending_expired_count"):
                self.assertIn(key, summary)

            active_tracks = payload.get("active_tracks")
            self.assertIsInstance(active_tracks, list)
            self.assertEqual(len(active_tracks), 1)
            at = active_tracks[0]
            for key in ("dca_count", "avg_entry", "sl_active", "sl_price", "dca_trigger_price", "liquidation_proxy_price"):
                self.assertIn(key, at)
            self.assertTrue(at["sl_active"])
            self.assertIsNotNone(at["sl_price"])

            adv_json = payload["advice"]["BTC"]["1h"]
            self.assertIsNone(adv_json.get("stop_loss"))
            self.assertIsNotNone(adv_json.get("dca_trigger_price"))
            self.assertIsNotNone(adv_json.get("liquidation_proxy_price"))
            self.assertIn("TP1", adv_json.get("sl_rule", ""))
            self.assertEqual(len(adv_json.get("tp_levels", [])), 3)

    def test_render_dashboard_html_x5dca_labels_and_no_legacy_sl(self):
        from engine import HTML_DASHBOARD, render_dashboard_html

        html = render_dashboard_html()
        self.assertEqual(html, HTML_DASHBOARD)
        srv = DashboardServer(orchestrator=None, host="127.0.0.1", port=8080)
        resp = asyncio.run(srv.handle_index(None))
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.text, html)

        expected_snippets = (
            "Ngưỡng DCA (-80% Margin)",
            "Thanh Lý Proxy (-97.5%)",
            "Chưa đặt SL cứng trước TP1 · Tự động dời SL về giá vốn bình quân khi chốt TP1",
            "Total Equity (USDT)",
            "Free Cash (USDT)",
            "Net PnL (USDT)",
            "Avg ROI Margin (%)",
            "Liquidated Count",
            "Pending Expired",
            "Avg Entry",
            "SL Hòa Vốn",
            "dca_trigger_price",
            "liquidation_proxy_price",
            "dca_count",
            "sl_active",
            "sl_price",
        )
        for s in expected_snippets:
            self.assertIn(s, html)

        self.assertNotIn("R:R 1:1 bảo toàn vốn", html)
        self.assertNotIn("Nếu dính SL: mất", html)
        self.assertNotIn("🛑 Cắt Lỗ (SL)", html)
        self.assertNotIn("targetTf", html)

    def test_discord_format_advice_alert_and_embed_redaction(self):
        from engine import DiscordNotifier, make_advice

        leaked_url = "https://discord.com/api/webhooks/999888777/SecretAdviceToken_XYZ99"
        adv = make_advice("BUY", "Cao", entry_price=100.0, sl_rule=f"Breakeven sau TP1 ({leaked_url})")
        text = DiscordNotifier.format_advice_alert("BTC", "1h", adv)

        self.assertIn("MỞ LỆNH | BTC 1h | BUY", text)
        self.assertIn("Entry: $100.0000", text)
        self.assertIn("TP1 $101.0000", text)
        self.assertIn("TP2 $101.5000", text)
        self.assertIn("TP3 $102.0000", text)
        self.assertNotIn("DCA Trigger", text)
        self.assertNotIn("Liq Proxy", text)
        self.assertNotIn("SL Rule", text)
        self.assertNotIn("1.5 × ATR", text)
        self.assertNotIn("SecretAdviceToken_XYZ99", text)

        redacted_url = DiscordNotifier.format_advice_alert("BTC", "1h", {"action": "SELL", "entry_price": 100.0, "tp_levels": [{"label": f"TP1 {leaked_url}", "price": 99.0}]})
        self.assertNotIn("SecretAdviceToken_XYZ99", redacted_url)

    def test_discord_lifecycle_events_end_to_end_mocked_dispatch_and_429_redaction(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, make_advice, redact

        received: list[dict] = []
        attempts = {"dca": 0}

        async def _run():
            async def webhook_handler(request: web.Request) -> web.Response:
                body = await request.json()
                attempts["dca"] += 1
                if attempts["dca"] == 1:
                    return web.json_response({"retry_after": 0.02}, status=429)
                received.append(body)
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/555/SuperSecretX5Token_999", webhook_handler)
            server = TestServer(app)
            await server.start_server()
            webhook_url = f"http://127.0.0.1:{server.port}/api/webhooks/555/SuperSecretX5Token_999"

            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    db_path = os.path.join(tmp_dir, "lc_dispatch.db")
                    orch = IndicatorOrchestrator(tracker_db_path=db_path)
                    notifier = DiscordNotifier(
                        webhook_url,
                        alert_cooldown_minutes=15,
                        dedup_window_seconds=300,
                        allow_loopback_for_test=True,
                    )
                    orch._notifier = notifier
                    tr = orch.outcome_tracker

                    # Khớp lệnh PENDING_ENTRY -> OPEN phải giữ im lặng (không gửi Discord)
                    tr.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                    tr.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
                    self.assertEqual(orch._consume_tracker_lifecycle_events(), [])

                    # 1) DCA_FILLED (có % lệnh và TP mới)
                    tr.process_closed_candle("BTC", "1h", Candle(ts=8200, open=95.0, high=96.0, low=83.5, close=85.0))
                    ev_dca = orch._consume_tracker_lifecycle_events()
                    self.assertEqual([e["event_type"] for e in ev_dca], ["DCA_FILLED"])
                    orch._dispatch_tracker_lifecycle_events(ev_dca, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    # 2) BREAKEVEN_SL_ACTIVATED (chỉ báo Entry, SL, TP còn lại)
                    tr.process_closed_candle("BTC", "1h", Candle(ts=11800, open=86.0, high=97.5, low=85.5, close=97.4))
                    ev_be = orch._consume_tracker_lifecycle_events()
                    self.assertEqual([e["event_type"] for e in ev_be], ["BREAKEVEN_SL_ACTIVATED"])
                    orch._dispatch_tracker_lifecycle_events(ev_be, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    # 3) ORDER_EXPIRED (lệnh chờ pullback hết hạn 5 nến -> gửi Discord)
                    adv_pullback = make_advice("SELL", "Cao", entry_price=200.0)
                    adv_pullback.entry_type = "wait_pullback"
                    adv_pullback.entry_zone = 200.0
                    adv_pullback.entry_price = None
                    tr.maybe_create_track("XAU", "1h", adv_pullback, candle_ts=2000)
                    for step_i in range(1, 6):
                        tr.process_closed_candle("XAU", "1h", Candle(ts=2000 + step_i * 3600, open=190.0, high=191.0, low=189.0, close=190.0))
                    ev_exp = orch._consume_tracker_lifecycle_events()
                    self.assertEqual([e["event_type"] for e in ev_exp], ["ORDER_EXPIRED"])
                    orch._dispatch_tracker_lifecycle_events(ev_exp, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    # 4) LIQUIDATED trên ETH 1h -> KHÔNG được gửi lên Discord (whitelist chặn)
                    tr.maybe_create_track("ETH", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=2000)
                    tr.process_closed_candle("ETH", "1h", Candle(ts=5600, open=100.0, high=100.1, low=99.9, close=100.0))
                    tr.process_closed_candle("ETH", "1h", Candle(ts=9200, open=79.0, high=79.5, low=78.0, close=78.5))
                    ev_liq = orch._consume_tracker_lifecycle_events()
                    self.assertEqual([e["event_type"] for e in ev_liq], ["LIQUIDATED"])
                    orch._dispatch_tracker_lifecycle_events(ev_liq, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    await notifier.close()
                finally:
                    await server.close()

        asyncio.run(_run())

        self.assertEqual(attempts["dca"], 4)  # 1st DCA failed 429 + retry 204, BE 204, ORDER_EXPIRED 204; LIQUIDATED & OPEN sent 0
        self.assertEqual(len(received), 3)
        c0, c1, c2 = received[0]["content"], received[1]["content"], received[2]["content"]

        # Kiểm tra không gửi embeds ở bất kỳ payload nào
        for item in received:
            self.assertNotIn("embeds", item)
            self.assertNotIn("SuperSecretX5Token_999", item["content"])
            for unwanted in ("Margin Balance", "DCA Trigger", "Liq Proxy", "forfeited_margin", "margin_refund", "SL Rule"):
                self.assertNotIn(unwanted, item["content"])

        self.assertIn("DCA #1 | BTC 1h | BUY", c0)
        self.assertIn("Entry: $96.3347", c0)
        self.assertIn("Mức DCA: $84.0168 (+25% lệnh)", c0)
        self.assertIn("TP mới:", c0)
        self.assertIn("TP1 $97.2980", c0)

        self.assertIn("ĐẶT SL | BTC 1h | BUY", c1)
        self.assertIn("Entry: $96.3347", c1)
        self.assertIn("SL: $96.3347", c1)
        self.assertIn("TP: TP2 $97.7797 | TP3 $98.2614", c1)

        self.assertIn("HẾT HẠN | XAU 1h | SELL", c2)
        self.assertIn("Entry: $200.0000", c2)

        self.assertNotIn("SuperSecretX5Token_999", redact("https://discord.com/api/webhooks/555/SuperSecretX5Token_999"))

    def test_round2_audit_fixes_regression(self):
        """Regression coverage for Round 1 Major 1..7 fixes."""
        from unittest.mock import patch
        from engine import DiscordNotifier, HTML_DASHBOARD, make_advice

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                # 1) Major 4: Same-bar DCA + TP1 reports pre-TP1 DCA margin_balance (18.75, NOT 11.25)
                db4 = os.path.join(tmp_dir, "r2_m4.db")
                tr4 = SignalOutcomeTracker(db_path=db4)
                tr4.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                tr4.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
                tr4.process_closed_candle("BTC", "1h", Candle(ts=8200, open=95.0, high=97.5, low=83.5, close=97.4))
                evs4 = tr4.consume_lifecycle_events()
                self.assertEqual([e["event_type"] for e in evs4], ["DCA_FILLED", "BREAKEVEN_SL_ACTIVATED"])
                self.assertAlmostEqual(evs4[0]["margin_balance"], 18.75, places=4)
                self.assertAlmostEqual(evs4[0]["avg_entry"], evs4[1]["sl_price"], places=3)

                # 2) Major 3: Two DCA_FILLED events on distinct candles (8200 vs 11800) within 1s both deliver; replay of 8200 suppressed
                dn = DiscordNotifier(
                    "https://discord.com/api/webhooks/123456/valid_token_test_abc",
                    alert_cooldown_minutes=15,
                    dedup_window_seconds=300,
                )
                async def _ok_send(text: str, retries: int = 3, embed=None) -> bool:
                    return True
                dn.send = _ok_send
                s_8200 = Signal(asset="BTC", timeframe="1h", signal_type="DCA_FILLED", message="dca1", price=84.0, ts=8200)
                s_11800 = Signal(asset="BTC", timeframe="1h", signal_type="DCA_FILLED", message="dca2", price=70.0, ts=11800)
                self.assertTrue(await dn.dispatch_signal(s_8200, now_ts=1000.0))
                self.assertTrue(await dn.dispatch_signal(s_11800, now_ts=1001.0))
                self.assertFalse(await dn.dispatch_signal(s_8200, now_ts=1002.0))
                self.assertEqual(dn.get_last_outcome(s_11800), "delivered")

                # 3) Major 1: Unsynced live 1h bar while 4h is missing dispatches allowed DCA_FILLED (and suppresses LIQUIDATED on Discord)
                orig_assets = dict(CONFIG["assets"])
                try:
                    CONFIG["assets"] = {
                        "BTC": {**orig_assets["BTC"], "enabled": True, "timeframes": ["1h", "4h"]}
                    }
                    orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "r2_m1.db"))
                    sent_lc: list[tuple[str, int]] = []

                    class _SpyNotifier:
                        _cooldown_seconds = 900.0
                        async def dispatch_signal(self, sig):
                            sent_lc.append((sig.signal_type, int(sig.ts)))
                            return True
                        def get_last_outcome(self, sig):
                            return "delivered"

                    orch._notifier = _SpyNotifier()
                    t0 = 1700006400  # divisible by 14400 (co-close with 4h)
                    t_open = t0 + 3600
                    t_dca_bar = t0 + 7200  # non-4h bar -> 1h closes while 4h is missing at co-close t0+14400 later
                    t_co = t0 + 14400

                    bars_1h = [
                        Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0)
                        for i in range(60)
                    ]
                    bars_4h = [
                        Candle(ts=t0 - (59 - i) * 14400, open=100.0, high=101.0, low=99.0, close=100.0)
                        for i in range(60)
                    ]
                    for tf_name, src_bars in (("1h", bars_1h), ("4h", bars_4h)):
                        b = CircularBuffer(300, "BTC", tf_name)
                        for bar in src_bars:
                            b.push(bar)
                        orch._bufs.setdefault("BTC", {})[tf_name] = b
                        orch._last_processed_close_ts[("BTC", tf_name)] = t0
                        orch._startup_history_cutoff_ts[("BTC", tf_name)] = t0
                        orch._seed_rules_from_buffer("BTC", tf_name, b)

                    orch.outcome_tracker.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=t0)
                    # Add live fill bar + DCA bar + co-close bar on 1h while 4h lacks t_co (triggers halt before t_co & unsynced backfill)
                    bars_1h_live = bars_1h + [
                        Candle(ts=t_open, open=100.0, high=100.2, low=99.8, close=100.0),
                        Candle(ts=t_dca_bar, open=95.0, high=96.0, low=83.5, close=85.0),
                        Candle(ts=t_co, open=85.0, high=86.0, low=84.5, close=85.5),
                    ]
                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return bars_1h_live if tf == "1h" else bars_4h
                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t_co + 60
                    orch._compute_advice_for_asset = lambda *a, **kw: None
                    orch._rules.evaluate = lambda *a, **kw: []

                    await orch._process_asset_close("BTC", ["1h"], target_close_ts=t_co)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))
                    self.assertIn(("DCA_FILLED", t_dca_bar), sent_lc)

                    # 4) Major 2: _pending_advice_inserts recovery calls dispatch_advice_alert once with original candle_ts (on fresh stream XAU)
                    CONFIG["assets"] = {
                        "XAU": {**orig_assets["XAU"], "enabled": True, "timeframes": ["1h"]},
                    }
                    b_xau = CircularBuffer(300, "XAU", "1h")
                    for bar in bars_1h:
                        b_xau.push(bar)
                    orch._bufs["XAU"] = {"1h": b_xau}
                    orch._last_processed_close_ts[("XAU", "1h")] = t_co + 3600
                    orch._startup_history_cutoff_ts[("XAU", "1h")] = t0
                    orch._pending_advice_inserts[("XAU", "1h")] = (t_co + 3600, make_advice("BUY", "Cao", entry_price=105.0))
                    with patch.object(orch, "dispatch_advice_alert", wraps=orch.dispatch_advice_alert) as spy_adv:
                        orch._effective_observed_ts = lambda cfg, now_ts=None: t_co + 3600
                        await orch._process_asset_close("XAU", ["1h"], target_close_ts=None)
                        await asyncio.gather(*list(orch._active_dispatch_tasks))
                        self.assertEqual(spy_adv.call_count, 1)
                        self.assertEqual(spy_adv.call_args.args[3], t_co + 3600)
                finally:
                    CONFIG["assets"] = orig_assets

                # 5) Major 5/6/7: Dashboard JS safeguards present in HTML_DASHBOARD
                self.assertIn("renderAccountWalletSummary", HTML_DASHBOARD)
                self.assertIn("renderFilteredPerfWalletKpis", HTML_DASHBOARD)
                self.assertIn("perfFetchSeq", HTML_DASHBOARD)
                self.assertIn("Dự kiến:", HTML_DASHBOARD)
                self.assertIn("X5_LIFECYCLE_MARKERS", HTML_DASHBOARD)
                self.assertIn("Khuyến nghị BUY", HTML_DASHBOARD)

        asyncio.run(_run())

    def test_round3_audit_fixes_regression(self):
        """Regression tests for Round 2 Major 1 (partial backfill write fail) & Major 2 (out-of-order /api/performance)."""
        import re as _re
        import shutil as _shutil
        import subprocess as _sub
        from unittest.mock import patch
        from engine import HTML_DASHBOARD, make_advice

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_assets = dict(CONFIG["assets"])
                try:
                    CONFIG["assets"] = {
                        "XAU": {**orig_assets["XAU"], "enabled": True, "timeframes": ["1h"]}
                    }
                    orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "r3_m1.db"))
                    sent_events: list[tuple[str, int]] = []

                    class _SpyNotifier:
                        _cooldown_seconds = 900.0
                        async def dispatch_signal(self, sig):
                            sent_events.append((sig.signal_type, int(sig.ts)))
                            return True
                        def get_last_outcome(self, sig):
                            return "delivered"

                    orch._notifier = _SpyNotifier()
                    t0 = 1700006400
                    t_open = t0 + 3600
                    t_dca = t0 + 7200
                    t_fail = t0 + 10800

                    bars_hist = [
                        Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0)
                        for i in range(60)
                    ]
                    buf = CircularBuffer(300, "XAU", "1h")
                    for b in bars_hist:
                        buf.push(b)
                    orch._bufs["XAU"] = {"1h": buf}
                    orch._last_processed_close_ts[("XAU", "1h")] = t_fail
                    orch._startup_history_cutoff_ts[("XAU", "1h")] = t0
                    orch._seed_rules_from_buffer("XAU", "1h", buf)

                    tr = orch.outcome_tracker
                    tr.maybe_create_track("XAU", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=t0)
                    tr.process_closed_candle("XAU", "1h", Candle(ts=t_open, open=100.0, high=100.2, low=99.8, close=100.0))
                    tr.consume_lifecycle_events()

                    # Two older bars in backfill batch: first commits DCA_FILLED at t_dca, second fails SQLite write at t_fail
                    batch = bars_hist + [
                        Candle(ts=t_open, open=100.0, high=100.2, low=99.8, close=100.0),
                        Candle(ts=t_dca, open=95.0, high=96.0, low=83.5, close=85.0),
                        Candle(ts=t_fail, open=85.0, high=86.0, low=84.5, close=85.5),
                    ]
                    async def _mock_fetch(asset, cfg, tf, limit=300, observed_at_utc=None, start_ts_utc=None):
                        return batch
                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t_fail + 60
                    orch._compute_advice_for_asset = lambda *a, **kw: None
                    orch._rules.evaluate = lambda *a, **kw: []

                    orig_save = tr._save_track
                    def _fail_on_t_fail(track_obj):
                        if int(getattr(track_obj, "last_evaluated_candle_ts", 0) or 0) == t_fail:
                            return False
                        return orig_save(track_obj)

                    with patch.object(tr, "_save_track", side_effect=_fail_on_t_fail):
                        await orch._process_asset_close("XAU", ["1h"], target_close_ts=None)
                        await asyncio.gather(*list(orch._active_dispatch_tasks))

                    # DCA_FILLED committed at t_dca MUST still dispatch once, even though t_fail failed later in same batch
                    self.assertEqual(sent_events.count(("DCA_FILLED", t_dca)), 1)

                    # Second poll recovers t_fail and MUST NOT duplicate DCA_FILLED for t_dca
                    await orch._process_asset_close("XAU", ["1h"], target_close_ts=None)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))
                    self.assertEqual(sent_events.count(("DCA_FILLED", t_dca)), 1)
                    self.assertEqual(int(tr._active_tracks["XAU_1h"].dca_count), 1)
                finally:
                    CONFIG["assets"] = orig_assets

        asyncio.run(_run())

        node_bin = _shutil.which("node")
        if node_bin:
            scripts = _re.findall(r"<script>([\s\S]*?)</script>", HTML_DASHBOARD)
            js_code = scripts[-1]
            preamble = r"""
const __els = {};
const __mk = (id) => __els[id] || (__els[id] = { id, textContent: '', innerHTML: '', className: '', style: {}, attributes: {}, setAttribute(k,v){this.attributes[k]=v;}, getAttribute(k){return this.attributes[k]||null;}, classList: { toggle(){} } });
const __resolvers = {};
globalThis.document = { getElementById: __mk, querySelectorAll: () => [], createElement: () => __mk('_' + Math.random()) };
globalThis.window = { addEventListener(){} };
globalThis.fetch = (url) => new Promise((resolve) => { __resolvers[url] = resolve; });
"""
            epilogue = r"""
const __outOfOrderTest = async () => {
  setPerfFilter('asset', 'BTC');
  setPerfFilter('asset', 'ETH');
  __resolvers['/api/performance?asset=ETH&tf=ALL&confidence=ALL&limit=50']({ ok: true, json: async () => ({ last_updated: 'eth', metrics: { total_equity: 100, locked_margin: 0, unrealized_pnl: 0, free_cash: 100, net_pnl_usdt: 0, avg_roi_margin_pct: 0, liquidated_count: 0, pending_expired_count: 0, closed_count: 0, expectancy_r: 0, max_drawdown_r: 0, win_rate_pct: 0, win_count: 0, loss_count: 0, entry_fill_rate_pct: 0, profit_factor: null, equity_curve_r: [] }, recent_tracks: [] }) });
  await new Promise(r => setTimeout(r, 10));
  __resolvers['/api/performance?asset=BTC&tf=ALL&confidence=ALL&limit=50']({ ok: true, json: async () => ({ last_updated: 'btc', metrics: { total_equity: 90, locked_margin: 0, unrealized_pnl: 0, free_cash: 90, net_pnl_usdt: -20, avg_roi_margin_pct: -50, liquidated_count: 2, pending_expired_count: 3, closed_count: 2, expectancy_r: -1, max_drawdown_r: 2, win_rate_pct: 0, win_count: 0, loss_count: 2, entry_fill_rate_pct: 100, profit_factor: 0, equity_curve_r: [] }, recent_tracks: [] }) });
  await new Promise(r => setTimeout(r, 10));
  if (__els.kpiLiquidatedCount.textContent !== '0') {
    throw new Error('Stale BTC response overwrote ETH: ' + __els.kpiLiquidatedCount.textContent);
  }
  console.log('OUT_OF_ORDER_OK');
};
__outOfOrderTest().catch((e) => { console.error(e); process.exit(1); });
"""
            harness = preamble + "\n" + js_code + "\n" + epilogue
            proc = _sub.run(
                [node_bin, "-"],
                input=harness,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"Node test failed: {proc.stderr}\n{proc.stdout}")
            self.assertIn("OUT_OF_ORDER_OK", proc.stdout)

    def test_discord_lifecycle_dedup_rollback_and_startup_suppression(self):
        from unittest.mock import patch
        from engine import DiscordNotifier, make_advice

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "lc_guard.db")
                orch = IndicatorOrchestrator(tracker_db_path=db_path)
                notifier = DiscordNotifier(
                    "https://discord.com/api/webhooks/123456/valid_token_test_abc",
                    alert_cooldown_minutes=15,
                    dedup_window_seconds=300,
                )
                sent_msgs: list[str] = []

                async def _mock_send(text: str, retries: int = 3, embed=None) -> bool:
                    sent_msgs.append(text)
                    return True

                notifier.send = _mock_send
                orch._notifier = notifier

                # 1) Same (asset, tf, event_type, candle_ts) deduped; indicator stream does NOT block lifecycle event
                sig_rule = Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="Rule", price=100.0, ts=5000)
                sig_dca = Signal(asset="BTC", timeframe="1h", signal_type="DCA_FILLED", message="DCA1", price=84.0, ts=5000)
                _orig_wl = CONFIG.get("DISCORD_ALERT_WHITELIST")
                _orig_rule = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED")
                CONFIG["DISCORD_ALERT_WHITELIST"] = ("EMA_CROSS_UP", "DCA_FILLED")
                CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                try:
                    self.assertTrue(await notifier.dispatch_signal(sig_rule, now_ts=1000.0))
                    self.assertTrue(await notifier.dispatch_signal(sig_dca, now_ts=1001.0))
                    self.assertFalse(await notifier.dispatch_signal(sig_dca, now_ts=1002.0))
                finally:
                    CONFIG["DISCORD_ALERT_WHITELIST"] = _orig_wl
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = _orig_rule
                self.assertEqual(len(sent_msgs), 2)

                # 2) DB rollback clears lifecycle events (no phantom Discord alert)
                tr = orch.outcome_tracker
                tr.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                tr.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
                with patch.object(tr, "_save_track", return_value=False):
                    res_fail = tr.process_closed_candle("BTC", "1h", Candle(ts=8200, open=99.5, high=99.6, low=83.5, close=85.0))
                    self.assertIsNone(res_fail)
                self.assertEqual(tr.consume_lifecycle_events(), [])

                # 3) Startup / historical dispatch_alerts=False suppresses lifecycle dispatch
                self.assertEqual(
                    orch._dispatch_tracker_lifecycle_events(
                        [{"event_type": "DCA_FILLED", "asset": "BTC", "timeframe": "1h", "direction": "BUY", "candle_ts": 8200, "price": 84.0}],
                        dispatch_alerts=False,
                    ),
                    [],
                )

        asyncio.run(_run())


class TestMinimalDiscordAlerts(unittest.TestCase):
    """[R1]..[R3] Verification for minimal 4-event Discord whitelist & noise suppression."""

    def test_default_noise_suppression_rules_disk_startup_liquidated(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from engine import DiskWatchdog, DiscordNotifier, Signal, make_advice

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, "minimal_noise.db")
                orch = IndicatorOrchestrator(tracker_db_path=db_path)
                sent_signals: list[str] = []

                class _SpyNotifier:
                    is_enabled = True
                    _cooldown_seconds = 900.0
                    async def dispatch_signal(self, sig):
                        sent_signals.append(sig.signal_type)
                        return True
                    async def send(self, text: str, retries: int = 3, embed=None):
                        sent_signals.append("RAW_SEND")
                        return True
                    def get_last_outcome(self, sig):
                        return "delivered"

                orch._notifier = _SpyNotifier()
                # 1) Rule signals still append to _recent_signals for Web UI, but send ZERO Discord alerts
                orch._rules.evaluate = lambda ind: [
                    Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="gc", price=100.0, ts=5000),
                    Signal(asset="BTC", timeframe="1h", signal_type="RSI_OVERBOUGHT", message="ob", price=100.0, ts=5000),
                ]
                sigs = orch._evaluate_rules_for_candle("BTC", "1h", {"asset": "BTC", "timeframe": "1h", "close": 100.0}, 5000, dispatch_alerts=True)
                await asyncio.sleep(0)
                self.assertEqual(len(sigs), 2)
                self.assertEqual(len(orch._recent_signals), 2)
                self.assertEqual(sent_signals, [])

                # 2) DiskWatchdog logs critical without sending Discord by default
                wd = DiskWatchdog(orch._notifier, threshold_pct=90, interval_seconds=1)
                sleeps = {"n": 0}
                async def _fake_sleep(_):
                    sleeps["n"] += 1
                    if sleeps["n"] >= 2:
                        raise asyncio.CancelledError()
                fake_stat = lambda _p: SimpleNamespace(f_blocks=100, f_frsize=1024**3, f_bfree=2)
                with patch("engine.asyncio.sleep", side_effect=_fake_sleep), \
                     patch("engine.os.statvfs", side_effect=fake_stat, create=True):
                    with self.assertRaises(asyncio.CancelledError):
                        await wd.run()
                self.assertEqual(sent_signals, [])

                # 3) Advice open BUY + SELL dispatches minimal text (no embed)
                adv_buy = make_advice("BUY", "Cao", entry_price=100.0)
                sig_adv = orch.dispatch_advice_alert("BTC", "1h", adv_buy, 6000, dispatch_alerts=True)
                await asyncio.gather(*list(orch._active_dispatch_tasks))
                self.assertIsNotNone(sig_adv)
                self.assertIsNone(sig_adv.embed)
                self.assertEqual(sent_signals, ["ADVICE_BUY"])

                # 4) INVALIDATED pending entry triggers ORDER_EXPIRED + rollback clears event
                tr = orch.outcome_tracker
                adv_xau_pb = make_advice("BUY", "Cao", entry_price=99.0)
                adv_xau_pb.entry_type = "wait_pullback"
                adv_xau_pb.entry_zone = 99.0
                adv_xau_pb.entry_price = None
                tr.maybe_create_track("XAU", "1h", adv_xau_pb, candle_ts=7000)
                inv_adv = make_advice("BUY", "Cao", entry_price=99.0)
                inv_adv.validity = {"status": AdviceValidityStatus.INVALIDATED.value}
                with patch.object(tr, "_save_track", return_value=False):
                    self.assertIsNone(tr.process_closed_candle("XAU", "1h", Candle(ts=10600, open=101.0, high=102.0, low=100.0, close=101.0), latest_advice=inv_adv))
                self.assertEqual(tr.consume_lifecycle_events(), [])

                res_inv = tr.process_closed_candle("XAU", "1h", Candle(ts=10600, open=101.0, high=102.0, low=100.0, close=101.0), latest_advice=inv_adv)
                self.assertEqual(res_inv.status, TrackStatus.INVALIDATED.value)
                evs_inv = tr.consume_lifecycle_events()
                self.assertEqual([e["event_type"] for e in evs_inv], ["ORDER_EXPIRED"])
                txt_inv = DiscordNotifier.format_lifecycle_event(evs_inv[0])
                self.assertEqual(txt_inv, "⌛ HẾT HẠN | XAU 1h | BUY\nEntry: $99.0000")

                # 5) BREAKEVEN_SL_ACTIVATED without remaining TPs hides TP line cleanly
                txt_sl_no_tp = DiscordNotifier.format_lifecycle_event({
                    "event_type": "BREAKEVEN_SL_ACTIVATED",
                    "asset": "ETH",
                    "timeframe": "4h",
                    "direction": "SELL",
                    "avg_entry": 2500.0,
                    "sl_price": 2500.0,
                    "tp_levels": [],
                })
                self.assertEqual(txt_sl_no_tp, "🛡️ ĐẶT SL | ETH 4h | SELL\nEntry: $2,500.0000\nSL: $2,500.0000")
                self.assertNotIn("TP:", txt_sl_no_tp)

        asyncio.run(_run())

    def test_minimal_discord_http_testserver_full_coverage_and_redaction(self):
        """[R1]..[R3] End-to-end TestServer coverage: ADVICE_BUY/SELL, DCA_FILLED, BREAKEVEN_SL_ACTIVATED, ORDER_EXPIRED (INVALIDATED), rendered-field redact(), and 0 POSTs for noise under defaults."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, DiskWatchdog, Signal, make_advice

        received: list[dict] = []

        async def _run():
            async def webhook_handler(request: web.Request) -> web.Response:
                received.append(await request.json())
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/555/SuperSecretX5Token_999", webhook_handler)
            server = TestServer(app)
            await server.start_server()
            webhook_url = f"http://127.0.0.1:{server.port}/api/webhooks/555/SuperSecretX5Token_999"

            orig_assets = dict(CONFIG["assets"])
            orig_webhook = CONFIG.get("discord_webhook_url", "")
            orig_flush_iv = CONFIG.get("state_flush_interval", 60)
            orig_disk_iv = CONFIG.get("disk_check_interval", 300)
            with tempfile.TemporaryDirectory() as tmp_dir:
                orig_state_file = CONFIG["state_file"]
                notifier = None
                try:
                    CONFIG["assets"] = {"BTC": {**orig_assets["BTC"], "enabled": True, "timeframes": ["1h"]}}
                    CONFIG["discord_webhook_url"] = webhook_url
                    CONFIG["state_file"] = os.path.join(tmp_dir, "run_noise.db")
                    CONFIG["state_flush_interval"] = 5000
                    CONFIG["disk_check_interval"] = 5000

                    # 0) IndicatorOrchestrator.run() under default config emits 0 startup POSTs to TestServer
                    class _NoopDash:
                        def __init__(self, *a, **kw):
                            pass
                        async def start(self):
                            return None
                        async def stop(self):
                            return None

                    async def _abort_loop(self):
                        raise asyncio.CancelledError()

                    orig_dn = DiscordNotifier
                    def _test_dn(url, **kw):
                        kw["allow_loopback_for_test"] = True
                        return orig_dn(url, **kw)

                    orch_run = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "run_chk.db"))
                    orch_run._init_buffers = lambda: asyncio.sleep(0)
                    with patch("engine.DashboardServer", _NoopDash), \
                         patch("engine.DiscordNotifier", _test_dn), \
                         patch.object(IndicatorOrchestrator, "_portfolio_scheduler_loop", _abort_loop), \
                         patch.object(IndicatorOrchestrator, "_notifier_retry_loop", _abort_loop), \
                         patch.object(IndicatorOrchestrator, "_flush_loop", _abort_loop):
                        try:
                            await orch_run.run()
                        except asyncio.CancelledError:
                            pass
                    self.assertEqual(len(received), 0)

                    # Setup TestServer orchestrator
                    orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "full_http.db"))
                    notifier = DiscordNotifier(
                        webhook_url,
                        alert_cooldown_minutes=15,
                        dedup_window_seconds=300,
                        allow_loopback_for_test=True,
                    )
                    orch._notifier = notifier
                    tr = orch.outcome_tracker

                    # 1) ADVICE_BUY (Cao) + ADVICE_SELL (Trung bình with rendered webhook secret in tp_levels)
                    adv_buy = make_advice("BUY", "Cao", entry_price=100.0)
                    orch.dispatch_advice_alert("BTC", "1h", adv_buy, 1000, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    adv_sell = make_advice("SELL", "Trung bình", entry_price=200.0)
                    adv_sell.tp_levels = [
                        {"label": "TP1", "price": 198.0},
                        {"label": "TP2", "price": 196.0},
                    ]
                    orch.dispatch_advice_alert("ETH", f"1h {webhook_url}", adv_sell, 2000, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    # 2) PENDING_ENTRY -> OPEN silent (0 POSTs)
                    tr.maybe_create_track("BTC", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=1000)
                    tr.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
                    ev_open = orch._consume_tracker_lifecycle_events()
                    self.assertEqual(ev_open, [])
                    count_before_noise = len(received)

                    # 3) DCA_FILLED + rendered secret redaction over TestServer
                    dca_ev = {
                        "event_type": "DCA_FILLED",
                        "asset": "BTC",
                        "timeframe": f"1h {webhook_url}",
                        "direction": "BUY",
                        "dca_step": 1,
                        "dca_pct": 25.0,
                        "price": 84.0168,
                        "avg_entry": 96.3347,
                        "tp_levels": [{"label": "TP1", "price": 97.2980}],
                        "candle_ts": 8200,
                    }
                    orch._dispatch_tracker_lifecycle_events([dca_ev], dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    # 4) BREAKEVEN_SL_ACTIVATED over TestServer
                    be_ev = {
                        "event_type": "BREAKEVEN_SL_ACTIVATED",
                        "asset": "BTC",
                        "timeframe": "1h",
                        "direction": "BUY",
                        "avg_entry": 96.3347,
                        "sl_price": 96.3347,
                        "price": 97.5,
                        "tp_levels": [{"label": "TP2", "price": 97.7797}],
                        "candle_ts": 11800,
                    }
                    orch._dispatch_tracker_lifecycle_events([be_ev], dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    # 5) ORDER_EXPIRED via INVALIDATED over TestServer
                    adv_pb = make_advice("BUY", "Cao", entry_price=99.0)
                    adv_pb.entry_type = "wait_pullback"
                    adv_pb.entry_zone = 99.0
                    adv_pb.entry_price = None
                    tr.maybe_create_track("XAU", "1h", adv_pb, candle_ts=7000)
                    inv_adv = make_advice("BUY", "Cao", entry_price=99.0)
                    inv_adv.validity = {"status": AdviceValidityStatus.INVALIDATED.value}
                    tr.process_closed_candle("XAU", "1h", Candle(ts=10600, open=101.0, high=102.0, low=100.0, close=101.0), latest_advice=inv_adv)
                    ev_inv = orch._consume_tracker_lifecycle_events()
                    self.assertEqual([e["event_type"] for e in ev_inv], ["ORDER_EXPIRED"])
                    orch._dispatch_tracker_lifecycle_events(ev_inv, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    # 6) Noise under default config -> 0 additional POSTs (RuleEngine BB_BREAKOUT_UP/ATR_SPIKE + DiskWatchdog + LIQUIDATED)
                    count_after_allowed = len(received)
                    self.assertEqual(count_before_noise, 2)
                    self.assertEqual(count_after_allowed, 5)

                    orch._rules.evaluate = lambda ind: [
                        Signal(asset="BTC", timeframe="1h", signal_type="BB_BREAKOUT_UP", message="bb", price=100.0, ts=5000),
                        Signal(asset="BTC", timeframe="1h", signal_type="ATR_SPIKE", message="atr", price=100.0, ts=5000),
                    ]
                    orch._evaluate_rules_for_candle("BTC", "1h", {"asset": "BTC", "timeframe": "1h", "close": 100.0}, 5000, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    wd = DiskWatchdog(notifier, threshold_pct=90, interval_seconds=1)
                    sleeps = {"n": 0}
                    async def _fake_sleep(_):
                        sleeps["n"] += 1
                        if sleeps["n"] >= 2:
                            raise asyncio.CancelledError()
                    fake_stat = lambda _p: SimpleNamespace(f_blocks=100, f_frsize=1024**3, f_bfree=2)
                    with patch("engine.asyncio.sleep", side_effect=_fake_sleep), \
                         patch("engine.os.statvfs", side_effect=fake_stat, create=True):
                        with self.assertRaises(asyncio.CancelledError):
                            await wd.run()

                    tr.maybe_create_track("ETH", "1h", make_advice("BUY", "Cao", entry_price=100.0), candle_ts=2000)
                    tr.process_closed_candle("ETH", "1h", Candle(ts=5600, open=100.0, high=100.1, low=99.9, close=100.0))
                    tr.process_closed_candle("ETH", "1h", Candle(ts=9200, open=79.0, high=79.5, low=78.0, close=78.5))
                    ev_liq = orch._consume_tracker_lifecycle_events()
                    self.assertEqual([e["event_type"] for e in ev_liq], ["LIQUIDATED"])
                    orch._dispatch_tracker_lifecycle_events(ev_liq, dispatch_alerts=True)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    self.assertEqual(len(received), 5)
                finally:
                    CONFIG["assets"] = orig_assets
                    CONFIG["discord_webhook_url"] = orig_webhook
                    CONFIG["state_file"] = orig_state_file
                    CONFIG["state_flush_interval"] = orig_flush_iv
                    CONFIG["disk_check_interval"] = orig_disk_iv
                    if notifier is not None:
                        await notifier.close()
                    await server.close()

        asyncio.run(_run())

        self.assertEqual(len(received), 5)
        for item in received:
            self.assertEqual(set(item.keys()), {"content"})
            self.assertNotIn("SuperSecretX5Token_999", item["content"])

        c_buy, c_sell, c_dca, c_be, c_exp = [r["content"] for r in received]
        self.assertIn("MỞ LỆNH | BTC 1h | BUY", c_buy)
        self.assertNotIn("Cao", c_buy)
        self.assertIn("MỞ LỆNH | ETH 1h", c_sell)
        self.assertIn("| SELL", c_sell)
        self.assertIn("****", c_sell)
        self.assertNotIn("Trung bình", c_sell)
        self.assertIn("DCA #1 | BTC 1h", c_dca)
        self.assertIn("| BUY", c_dca)
        self.assertIn("(+25% lệnh)", c_dca)
        self.assertIn("****", c_dca)
        self.assertIn("ĐẶT SL | BTC 1h | BUY", c_be)
        self.assertIn("HẾT HẠN | XAU 1h | BUY", c_exp)

    def test_major1_whitelist_enforced_even_when_feature_flags_enabled(self):
        """[R1] Enabling DISCORD_RULE_SIGNALS_ENABLED / DISK / STARTUP while leaving DISCORD_ALERT_WHITELIST unchanged MUST still block non-whitelisted signals."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, DiskWatchdog, Signal, _is_discord_signal_allowed

        received: list[dict] = []

        async def _run():
            async def webhook_handler(request: web.Request) -> web.Response:
                received.append(await request.json())
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/555/SuperSecretWhitelistToken", webhook_handler)
            server = TestServer(app)
            await server.start_server()
            webhook_url = f"http://127.0.0.1:{server.port}/api/webhooks/555/SuperSecretWhitelistToken"

            orig_rule = CONFIG.get("DISCORD_RULE_SIGNALS_ENABLED", False)
            orig_disk = CONFIG.get("DISCORD_DISK_ALERT_ENABLED", False)
            orig_start = CONFIG.get("DISCORD_STARTUP_ALERT_ENABLED", False)
            notifier = None
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = True
                    CONFIG["DISCORD_DISK_ALERT_ENABLED"] = True
                    CONFIG["DISCORD_STARTUP_ALERT_ENABLED"] = True

                    self.assertFalse(_is_discord_signal_allowed("ENGINE_STARTED", flag_key="DISCORD_STARTUP_ALERT_ENABLED"))
                    self.assertFalse(_is_discord_signal_allowed("DISK_ALERT", flag_key="DISCORD_DISK_ALERT_ENABLED"))
                    self.assertFalse(_is_discord_signal_allowed("EMA_CROSS_UP", flag_key="DISCORD_RULE_SIGNALS_ENABLED"))

                    orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m1_wl.db"))
                    notifier = DiscordNotifier(webhook_url, allow_loopback_for_test=True)
                    orch._notifier = notifier

                    sig_rule = Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="gc", price=100.0, ts=5000)
                    orch._rules.evaluate = lambda ind: [sig_rule]
                    orch._evaluate_rules_for_candle("BTC", "1h", {"asset": "BTC", "timeframe": "1h", "close": 100.0}, 5000, dispatch_alerts=True)
                    self.assertIsNone(orch._schedule_signal_dispatch(sig_rule, ("BTC", "1h", "EMA_CROSS_UP", 5000)))
                    await orch._dispatch_signal_once(sig_rule, ("BTC", "1h", "EMA_CROSS_UP", 5000))
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    wd = DiskWatchdog(notifier, threshold_pct=90, interval_seconds=1)
                    sleeps = {"n": 0}
                    async def _fake_sleep(_):
                        sleeps["n"] += 1
                        if sleeps["n"] >= 2:
                            raise asyncio.CancelledError()
                    fake_stat = lambda _p: SimpleNamespace(f_blocks=100, f_frsize=1024**3, f_bfree=2)
                    with patch("engine.asyncio.sleep", side_effect=_fake_sleep), \
                         patch("engine.os.statvfs", side_effect=fake_stat, create=True):
                        with self.assertRaises(asyncio.CancelledError):
                            await wd.run()

                    self.assertEqual(len(received), 0)
                finally:
                    CONFIG["DISCORD_RULE_SIGNALS_ENABLED"] = orig_rule
                    CONFIG["DISCORD_DISK_ALERT_ENABLED"] = orig_disk
                    CONFIG["DISCORD_STARTUP_ALERT_ENABLED"] = orig_start
                    if notifier is not None:
                        await notifier.close()
                    await server.close()

        asyncio.run(_run())

    def test_major2_dashboard_signals_feed_preserves_confidence_badges(self):
        """[REGRESSION] Signal retains structured confidence for Dashboard signalsFeedBox JS while Discord advice text stays minimal."""
        import json as _json
        import re as _re
        import shutil as _shutil
        import subprocess as _subprocess
        from engine import HTML_DASHBOARD, make_advice

        with tempfile.TemporaryDirectory() as tmp_dir:
            orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m2_conf.db"))
            adv_buy = make_advice("BUY", "Cao", entry_price=100.0)
            adv_buy.confidence_score = 88
            adv_sell = make_advice("SELL", "Trung bình", entry_price=200.0)
            adv_sell.confidence_score = 64

            s_buy = orch.dispatch_advice_alert("BTC", "1h", adv_buy, 1000, dispatch_alerts=True)
            s_sell = orch.dispatch_advice_alert("ETH", "4h", adv_sell, 2000, dispatch_alerts=True)
            self.assertIsNotNone(s_buy)
            self.assertIsNotNone(s_sell)
            self.assertEqual(s_buy.confidence, "Cao")
            self.assertEqual(s_sell.confidence, "Trung bình")
            self.assertNotIn("Cao", s_buy.message)
            self.assertNotIn("Trung bình", s_sell.message)

            recent = list(orch._recent_signals)
            self.assertEqual(recent[0]["confidence"], "Trung bình")
            self.assertEqual(recent[1]["confidence"], "Cao")

            node_bin = _shutil.which("node")
            if node_bin:
                scripts = _re.findall(r"<script>([\s\S]*?)</script>", HTML_DASHBOARD)
                js_code = scripts[-1]
                payload_json = _json.dumps({
                    "indicators": {},
                    "signals": recent,
                    "advices": {},
                    "tracker_summary": {},
                })
                preamble = r"""
const __els = {};
const __mk = (id) => __els[id] || (__els[id] = { id, textContent: '', innerHTML: '', className: '', style: {}, attributes: {}, setAttribute(k,v){this.attributes[k]=v;}, getAttribute(k){return this.attributes[k]||null;}, classList: { toggle(){} } });
globalThis.document = { getElementById: __mk, querySelectorAll: () => [], createElement: () => __mk('_' + Math.random()) };
globalThis.window = { addEventListener(){} };
globalThis.fetch = async (url) => ({ ok: true, json: async () => (url === '/api/snapshot' ? __SNAP__ : {}) });
""".replace("__SNAP__", payload_json)
                epilogue = r"""
(async () => {
  await updateDashboard();
  const html = String(__els.signalsFeedBox.innerHTML || '');
  if (!html.includes('ĐỘ TIN CẬY: CAO') || !html.includes('ĐỘ TIN CẬY: TRUNG BÌNH')) {
    throw new Error('Missing confidence badge in signalsFeedBox: ' + html);
  }
  console.log('CONFIDENCE_BADGES_OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
                js_test_path = os.path.join(tmp_dir, "test_conf_badges.js")
                with open(js_test_path, "w", encoding="utf-8") as _f_js:
                    _f_js.write(preamble + "\n" + js_code + "\n" + epilogue)
                proc = _subprocess.run(
                    [node_bin, js_test_path],
                    capture_output=True,
                    text=True,
                    check=True,
                    encoding="utf-8",
                )
                self.assertIn("CONFIDENCE_BADGES_OK", proc.stdout)

    def test_major3_telegram_fallback_unaffected_by_discord_suppression(self):
        """[REGRESSION] Telegram fallback in Orchestrator (_notifier=None) and DiskWatchdog works even when Discord flags are False."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from engine import DiskWatchdog, Signal, TelegramDispatcher

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m3_tg.db"))
                tg_calls: list[str] = []

                class _SpyTg(TelegramDispatcher):
                    def __init__(self):
                        super().__init__("YOUR_BOT_TOKEN", "YOUR_CHAT_ID")
                    async def dispatch_signal(self, sig):
                        tg_calls.append(sig.signal_type)
                        return True
                    async def send(self, text: str, retries: int = 3):
                        tg_calls.append("DISK_SENT")
                        return True

                spy_tg = _SpyTg()
                orch._notifier = None
                orch._tg = spy_tg

                orch._rules.evaluate = lambda ind: [
                    Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="gc", price=100.0, ts=5000),
                ]
                orch._evaluate_rules_for_candle("BTC", "1h", {"asset": "BTC", "timeframe": "1h", "close": 100.0}, 5000, dispatch_alerts=True)
                await asyncio.gather(*list(orch._active_dispatch_tasks))

                wd = DiskWatchdog(spy_tg, threshold_pct=90, interval_seconds=1)
                sleeps = {"n": 0}
                async def _fake_sleep(_):
                    sleeps["n"] += 1
                    if sleeps["n"] >= 2:
                        raise asyncio.CancelledError()
                fake_stat = lambda _p: SimpleNamespace(f_blocks=100, f_frsize=1024**3, f_bfree=2)
                with patch("engine.asyncio.sleep", side_effect=_fake_sleep), \
                     patch("engine.os.statvfs", side_effect=fake_stat, create=True):
                    with self.assertRaises(asyncio.CancelledError):
                        await wd.run()

                self.assertEqual(tg_calls, ["EMA_CROSS_UP", "DISK_SENT"])

        asyncio.run(_run())

    def test_round3_major1_direct_discord_notifier_blocks_rule_and_non_whitelist_with_testserver(self):
        """[R1] Direct DiscordNotifier.dispatch_signal() enforces whitelist/flags and emits 0 HTTP POSTs for suppressed types."""
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, Signal

        async def _run():
            received: list[dict] = []

            async def _webhook_handler(request):
                received.append(await request.json())
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/333/r3_direct_tok", _webhook_handler)
            server = TestServer(app)
            await server.start_server()
            webhook_url = f"http://{server.host}:{server.port}/api/webhooks/333/r3_direct_tok"
            notifier = DiscordNotifier(webhook_url, allow_loopback_for_test=True)
            try:
                sig_rule = Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="rule", price=100.0, ts=6000)
                sig_liq = Signal(asset="BTC", timeframe="1h", signal_type="LIQUIDATED", message="liq", price=78.9605, ts=6000)
                sig_dca = Signal(asset="BTC", timeframe="1h", signal_type="DCA_FILLED", message="dca", price=84.0, ts=6000)

                self.assertFalse(await notifier.dispatch_signal(sig_rule, now_ts=1000.0))
                self.assertEqual(notifier.get_last_outcome(sig_rule), "suppressed")
                self.assertFalse(await notifier.dispatch_signal(sig_liq, now_ts=1001.0))
                self.assertEqual(notifier.get_last_outcome(sig_liq), "suppressed")
                self.assertEqual(len(received), 0)

                self.assertTrue(await notifier.dispatch_signal(sig_dca, now_ts=1002.0))
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0]["content"], "dca")
            finally:
                await notifier.close()
                await server.close()

        asyncio.run(_run())

    def test_round3_major2_telegram_channel_preserves_detailed_liquidation_and_advice(self):
        """[REGRESSION] Telegram channel keeps full liquidation & X5-DCA risk fields while Discord remains minimal."""
        from engine import Signal, TelegramDispatcher, make_advice

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "r3_m2_tg.db"))
                sent_texts: list[str] = []

                class _CaptureTg(TelegramDispatcher):
                    def __init__(self):
                        super().__init__("YOUR_BOT_TOKEN", "YOUR_CHAT_ID")
                    async def send(self, text: str, retries: int = 3):
                        sent_texts.append(text)
                        return True
                    async def dispatch_signal(self, sig: Signal):
                        await self.send(sig.message)
                        return True

                orch._notifier = None
                orch._tg = _CaptureTg()

                adv = make_advice("BUY", "Cao", entry_price=100.0)
                orch.dispatch_advice_alert("BTC", "1h", adv, 7000, dispatch_alerts=True)
                orch._dispatch_tracker_lifecycle_events([{
                    "event_type": "LIQUIDATED",
                    "asset": "BTC",
                    "timeframe": "1h",
                    "direction": "LONG",
                    "price": 78.9605,
                    "liquidation_price": 78.9605,
                    "forfeited_margin": 12.34,
                    "margin_refund": 0.05,
                    "candle_ts": 7100,
                }], dispatch_alerts=True)
                await asyncio.gather(*list(orch._active_dispatch_tasks))

                self.assertEqual(len(sent_texts), 2)
                self.assertIn("[X5-DCA ADVICE] BTC 1h", sent_texts[0])
                self.assertIn("DCA Trigger (-80% margin)", sent_texts[0])
                self.assertIn("Liq Proxy (-97.5% margin)", sent_texts[0])
                self.assertIn("[LIQUIDATED] BTC 1h (LONG)", sent_texts[1])
                self.assertIn("Liquidation Price", sent_texts[1])
                self.assertIn("78.9605", sent_texts[1])
                self.assertIn("forfeited_margin=`$12.3400`", sent_texts[1])
                self.assertIn("margin_refund=`$0.0500`", sent_texts[1])

        asyncio.run(_run())

    def test_round3_major3_local_signal_detected_logs_preserved_when_suppressed_or_empty_webhook(self):
        """[R1] Local `[SIGNAL DETECTED]` logs remain emitted for EMA_CROSS_UP & LIQUIDATED even with 0 Discord POSTs."""
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, Signal, logger

        async def _run():
            received: list[dict] = []

            async def _webhook_handler(request):
                received.append(await request.json())
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/444/r3_log_tok", _webhook_handler)
            server = TestServer(app)
            await server.start_server()
            webhook_url = f"http://{server.host}:{server.port}/api/webhooks/444/r3_log_tok"
            notifier_live = DiscordNotifier(webhook_url, allow_loopback_for_test=True)
            notifier_empty = DiscordNotifier("")
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    # Case A: Web/Console mode (empty webhook)
                    orch_empty = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m3_empty.db"))
                    orch_empty._notifier = notifier_empty
                    orch_empty._rules.evaluate = lambda ind: [
                        Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="gc", price=100.0, ts=8000),
                    ]
                    with self.assertLogs(logger, level="INFO") as cm_empty:
                        orch_empty._evaluate_rules_for_candle("BTC", "1h", {"asset": "BTC", "timeframe": "1h", "close": 100.0}, 8000, dispatch_alerts=True)
                        orch_empty._dispatch_tracker_lifecycle_events([{
                            "event_type": "LIQUIDATED",
                            "asset": "BTC",
                            "timeframe": "1h",
                            "direction": "LONG",
                            "price": 78.9605,
                            "liquidation_price": 78.9605,
                            "forfeited_margin": 10.0,
                            "margin_refund": 0.0,
                            "candle_ts": 8000,
                        }], dispatch_alerts=True)
                        await asyncio.gather(*list(orch_empty._active_dispatch_tasks))
                    joined_empty = "\n".join(cm_empty.output)
                    self.assertIn("[SIGNAL DETECTED] [BTC 1h] EMA_CROSS_UP @ 100.0000", joined_empty)
                    self.assertIn("[SIGNAL DETECTED] [BTC 1h] LIQUIDATED @ 78.9605", joined_empty)

                    # Case B: Discord webhook enabled -> 0 POSTs for blocked types AND local [SIGNAL DETECTED] still logged
                    orch_live = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m3_live.db"))
                    orch_live._notifier = notifier_live
                    orch_live._rules.evaluate = lambda ind: [
                        Signal(asset="BTC", timeframe="1h", signal_type="EMA_CROSS_UP", message="gc", price=100.0, ts=9000),
                    ]
                    with self.assertLogs(logger, level="INFO") as cm_live:
                        orch_live._evaluate_rules_for_candle("BTC", "1h", {"asset": "BTC", "timeframe": "1h", "close": 100.0}, 9000, dispatch_alerts=True)
                        orch_live._dispatch_tracker_lifecycle_events([{
                            "event_type": "LIQUIDATED",
                            "asset": "BTC",
                            "timeframe": "1h",
                            "direction": "LONG",
                            "price": 78.9605,
                            "liquidation_price": 78.9605,
                            "forfeited_margin": 10.0,
                            "margin_refund": 0.0,
                            "candle_ts": 9000,
                        }], dispatch_alerts=True)
                        await asyncio.gather(*list(orch_live._active_dispatch_tasks))
                    joined_live = "\n".join(cm_live.output)
                    self.assertIn("[SIGNAL DETECTED] [BTC 1h] EMA_CROSS_UP @ 100.0000", joined_live)
                    self.assertIn("[SIGNAL DETECTED] [BTC 1h] LIQUIDATED @ 78.9605", joined_live)
                    self.assertEqual(len(received), 0)
            finally:
                await notifier_live.close()
                await notifier_empty.close()
                await server.close()

        asyncio.run(_run())


class TestYahooFinanceCommodities(unittest.TestCase):
    """[R1]..[R4] Verification for YahooFinanceFetcher, XAG/WTI/BRENT config, weekend schedule & UI."""

    def test_interval_map_excludes_15m(self):
        from engine import YahooFinanceFetcher
        self.assertNotIn("15m", YahooFinanceFetcher.INTERVAL_MAP)
        self.assertNotIn("15min", YahooFinanceFetcher.INTERVAL_MAP)
        self.assertEqual(YahooFinanceFetcher.INTERVAL_MAP["1h"], "60m")
        self.assertEqual(YahooFinanceFetcher.INTERVAL_MAP["4h"], "60m")

        async def _run():
            yf = YahooFinanceFetcher(None, min_gap=0.0)
            self.assertEqual(await yf.fetch_candles("SI=F", "15m", limit=10), [])

        asyncio.run(_run())

    def test_1h_parsing_filtering_and_4h_resampling_via_testserver(self):
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import YahooFinanceFetcher

        # Monday 2026-11-23 12:00 UTC -> aligned 4h bucket [12:00..16:00)
        t12 = 1795435200
        # Saturday 2026-11-21 10:00 UTC -> closed weekend bar
        sat_10 = t12 - 2 * 86400 - 2 * 3600
        # Observed at 18:00:20 UTC -> 12:00..17:00 closed 1h bars, 18:00 unclosed; only 12:00..16:00 4h bucket closed
        obs_ts = t12 + 6 * 3600 + 20

        payload = {
            "chart": {
                "result": [{
                    "timestamp": [
                        sat_10,               # weekend flat -> MUST drop
                        t12,                  # 12:00 -> valid
                        t12 + 3600,           # 13:00 -> valid
                        t12 + 2 * 3600 + 1800,  # 14:30 (:30 aligned) -> MUST drop
                        t12 + 2 * 3600,       # 14:00 -> valid
                        t12 + 3 * 3600,       # 15:00 -> valid (completes 12:00..16:00 4h bucket)
                        t12 + 4 * 3600,       # 16:00 -> null OHLC -> MUST drop
                        t12 + 5 * 3600,       # 17:00 -> closed 1h (incomplete 16:00..20:00 4h bucket)
                        t12 + 6 * 3600,       # 18:00 -> close 19:00 > obs_ts -> unclosed -> MUST drop
                    ],
                    "indicators": {
                        "quote": [{
                            "open":   [42.0, 43.0, 43.5, 99.0, 44.0, 44.5, None, 45.0, 46.0],
                            "high":   [42.0, 43.8, 44.2, 99.5, 44.9, 45.2, None, 45.8, 46.5],
                            "low":    [42.0, 42.9, 43.1, 98.5, 43.7, 44.1, None, 44.8, 45.9],
                            "close":  [42.0, 43.5, 44.0, 99.0, 44.5, 45.1, None, 45.6, 46.2],
                            "volume": [0.0,  100,  150,  999,  200,  250,  10,   300,  400],
                        }]
                    },
                }],
                "error": None,
            }
        }

        seen_reqs: list[tuple[str, dict]] = []

        async def handler(request: web.Request) -> web.Response:
            seen_reqs.append((request.path, dict(request.query)))
            return web.json_response(payload)

        async def _run():
            app = web.Application()
            app.router.add_get("/v8/finance/chart/{symbol}", handler)
            server = TestServer(app)
            await server.start_server()
            base_url = f"http://127.0.0.1:{server.port}"
            async with aiohttp.ClientSession() as sess:
                try:
                    yf = YahooFinanceFetcher(sess, min_gap=0.0, base_urls=(base_url,))
                    c1h = await yf.fetch_candles("SI=F", "1h", limit=10, observed_at_utc=obs_ts)
                    c4h = await yf.fetch_candles("SI=F", "4h", limit=10, observed_at_utc=obs_ts)
                finally:
                    await server.close()
            return c1h, c4h

        c1h, c4h = asyncio.run(_run())
        self.assertEqual(len(c1h), 5)  # 12:00, 13:00, 14:00, 15:00, 17:00 (open_ts)
        self.assertEqual([c.open_ts_utc for c in c1h], [t12, t12 + 3600, t12 + 7200, t12 + 10800, t12 + 18000])
        self.assertEqual([c.close_ts_utc for c in c1h], [t + 3600 for t in [t12, t12 + 3600, t12 + 7200, t12 + 10800, t12 + 18000]])

        self.assertEqual(len(c4h), 1)
        b4 = c4h[0]
        self.assertEqual(b4.open_ts_utc, t12)
        self.assertEqual(b4.close_ts_utc, t12 + 14400)
        self.assertEqual(b4.ts, t12 + 14400)
        self.assertAlmostEqual(b4.open, 43.0)
        self.assertAlmostEqual(b4.high, 45.2)
        self.assertAlmostEqual(b4.low, 42.9)
        self.assertAlmostEqual(b4.close, 45.1)
        self.assertAlmostEqual(b4.volume, 700.0)
        self.assertEqual(seen_reqs[1][1]["range"], "60d")

    def test_host_fallback_on_429_and_lock_serialization(self):
        import time as _time
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import YahooFinanceFetcher

        t12 = 1795435200
        obs_ts = t12 + 7200
        ok_payload = {
            "chart": {
                "result": [{
                    "timestamp": [t12],
                    "indicators": {"quote": [{"open": [80.0], "high": [81.0], "low": [79.5], "close": [80.8], "volume": [500]}]},
                }],
                "error": None,
            }
        }

        for fail_status in (429, 500):
            call_order: list[str] = []
            enter_times: list[float] = []

            async def h1_handler(_request: web.Request, _st=fail_status) -> web.Response:
                call_order.append("h1")
                return web.json_response({"chart": {"error": {"code": f"HTTP_{_st}"}}}, status=_st)

            async def h2_handler(_request: web.Request) -> web.Response:
                call_order.append("h2")
                enter_times.append(_time.monotonic())
                return web.json_response(ok_payload)

            async def _run():
                app1 = web.Application()
                app1.router.add_get("/v8/finance/chart/{symbol}", h1_handler)
                app2 = web.Application()
                app2.router.add_get("/v8/finance/chart/{symbol}", h2_handler)
                s1, s2 = TestServer(app1), TestServer(app2)
                await s1.start_server()
                await s2.start_server()
                async with aiohttp.ClientSession() as sess:
                    try:
                        yf = YahooFinanceFetcher(
                            sess,
                            min_gap=0.05,
                            base_urls=(f"http://127.0.0.1:{s1.port}", f"http://127.0.0.1:{s2.port}"),
                        )
                        r1, r2 = await asyncio.gather(
                            yf.fetch_candles("CL=F", "1h", limit=5, observed_at_utc=obs_ts),
                            yf.fetch_candles("BZ=F", "1h", limit=5, observed_at_utc=obs_ts),
                        )
                    finally:
                        await s1.close()
                        await s2.close()
                return r1, r2

            r1, r2 = asyncio.run(_run())
            self.assertEqual(len(r1), 1, f"status={fail_status}")
            self.assertEqual(len(r2), 1, f"status={fail_status}")
            self.assertEqual(call_order, ["h1", "h2", "h1", "h2"])
            self.assertGreaterEqual(enter_times[1] - enter_times[0], 0.04)

    def test_blocker_non_finite_timestamp_and_major4_strict_volume_validation(self):
        from unittest.mock import patch
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DashboardServer, IndicatorOrchestrator, YahooFinanceFetcher

        # Tuesday 2026-11-24 12:00 UTC -> active session hours
        t0 = 1795521600
        t1, t2, t3, t4 = t0, t0 + 3600, t0 + 7200, t0 + 10800
        obs_ts = t4 + 7200
        raw_body = (
            '{"chart":{"result":[{"timestamp":[1e309,'
            f"{t1},{t2},{t3},{t4}"
            '],"indicators":{"quote":[{"open":[40.0,41.0,42.0,43.0,44.0],'
            '"high":[40.5,41.5,42.5,43.5,44.5],'
            '"low":[39.5,40.5,41.5,42.5,43.5],'
            '"close":[40.2,41.2,42.2,43.2,44.2],'
            '"volume":[100,null,-7,0,150]}]}}],"error":null}}'
        )

        async def handler(_request: web.Request) -> web.Response:
            return web.Response(text=raw_body, content_type="application/json")

        async def _run():
            app = web.Application()
            app.router.add_get("/v8/finance/chart/{symbol}", handler)
            server = TestServer(app)
            await server.start_server()
            base_url = f"http://127.0.0.1:{server.port}"
            try:
                async with aiohttp.ClientSession() as sess:
                    yf = YahooFinanceFetcher(sess, min_gap=0.0, base_urls=(base_url,))
                    bars = await yf.fetch_candles("SI=F", "1h", limit=10, observed_at_utc=obs_ts)
                self.assertEqual([b.open_ts_utc for b in bars], [t3, t4])
                self.assertEqual(bars[0].volume, 0.0)
                self.assertEqual(bars[1].volume, 150.0)

                # Startup run() with inf timestamp in Yahoo TestServer must not crash and must reach scheduler
                with tempfile.TemporaryDirectory() as tmp_dir:
                    orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "yh_startup.db"))
                    scheduler_entered = {"ok": False}

                    class _NoopDash:
                        def __init__(self, *a, **kw):
                            pass
                        async def start(self):
                            return None
                        async def stop(self):
                            return None

                    async def _fake_sched(self):
                        scheduler_entered["ok"] = True
                        raise asyncio.CancelledError()

                    async def _abort_loop(self):
                        raise asyncio.CancelledError()

                    orig_yf = YahooFinanceFetcher
                    def _test_yf(sess, **kw):
                        return orig_yf(sess, min_gap=0.0, base_urls=(base_url,))

                    async def _mock_non_yahoo(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                        if cfg.get("source") == "yahoo":
                            return await orch._yahoo.fetch_candles(cfg["symbol"], tf, limit=limit, observed_at_utc=observed_at_utc, start_ts_utc=start_ts_utc)
                        return []

                    orig_state = CONFIG["state_file"]
                    CONFIG["state_file"] = os.path.join(tmp_dir, "yh_start_state.json")
                    try:
                        with patch("engine.DashboardServer", _NoopDash), \
                             patch("engine.YahooFinanceFetcher", _test_yf), \
                             patch.object(IndicatorOrchestrator, "_portfolio_scheduler_loop", _fake_sched), \
                             patch.object(IndicatorOrchestrator, "_notifier_retry_loop", _abort_loop), \
                             patch.object(IndicatorOrchestrator, "_flush_loop", _abort_loop), \
                             patch.object(IndicatorOrchestrator, "_effective_observed_ts", lambda _self, cfg, now_ts=None: obs_ts):
                            orig_fetch = IndicatorOrchestrator._fetch
                            async def _routed_fetch(self_o, asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                                if cfg.get("source") == "yahoo":
                                    return await orig_fetch(self_o, asset, cfg, tf, limit=limit, observed_at_utc=observed_at_utc, start_ts_utc=start_ts_utc)
                                return []
                            with patch.object(IndicatorOrchestrator, "_fetch", _routed_fetch):
                                try:
                                    await orch.run()
                                except asyncio.CancelledError:
                                    pass
                        self.assertTrue(scheduler_entered["ok"])
                        self.assertEqual(len(orch._bufs["XAG"]["1h"]), 2)
                    finally:
                        CONFIG["state_file"] = orig_state
            finally:
                await server.close()

        asyncio.run(_run())

    def test_major3_4h_backfill_mid_bucket_start_ts_matches_full_ohlcv(self):
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import YahooFinanceFetcher

        # Monday 2026-11-23 12:00 UTC (aligned 4h open)
        t12 = 1795435200
        obs_ts = t12 + 8 * 3600 + 20
        all_rows = [
            (t12 + 0 * 3600, 100.0, 102.0, 99.0, 101.0, 10.0),
            (t12 + 1 * 3600, 101.0, 103.0, 100.0, 102.0, 20.0),
            (t12 + 2 * 3600, 102.0, 105.0, 101.0, 104.0, 30.0),
            (t12 + 3 * 3600, 104.0, 104.5, 101.5, 103.0, 40.0),
            (t12 + 4 * 3600, 103.0, 106.0, 102.0, 105.0, 50.0),
            (t12 + 5 * 3600, 105.0, 107.0, 104.0, 106.0, 60.0),
            (t12 + 6 * 3600, 106.0, 108.0, 105.0, 107.0, 70.0),
            (t12 + 7 * 3600, 107.0, 109.0, 106.0, 108.0, 80.0),
        ]
        seen_p1: list[Optional[str]] = []

        async def handler(request: web.Request) -> web.Response:
            p1_raw = request.query.get("period1")
            seen_p1.append(p1_raw)
            p1 = int(p1_raw) if p1_raw is not None else 0
            rows = [r for r in all_rows if r[0] >= p1]
            return web.json_response({
                "chart": {
                    "result": [{
                        "timestamp": [r[0] for r in rows],
                        "indicators": {
                            "quote": [{
                                "open": [r[1] for r in rows],
                                "high": [r[2] for r in rows],
                                "low": [r[3] for r in rows],
                                "close": [r[4] for r in rows],
                                "volume": [r[5] for r in rows],
                            }]
                        },
                    }],
                    "error": None,
                }
            })

        async def _run():
            app = web.Application()
            app.router.add_get("/v8/finance/chart/{symbol}", handler)
            server = TestServer(app)
            await server.start_server()
            async with aiohttp.ClientSession() as sess:
                try:
                    yf = YahooFinanceFetcher(sess, min_gap=0.0, base_urls=(f"http://127.0.0.1:{server.port}",))
                    c_full = await yf.fetch_candles("SI=F", "4h", limit=10, observed_at_utc=obs_ts)
                    # Backfill starting mid-bucket at 13:00 UTC inside [12:00..16:00)
                    c_mid = await yf.fetch_candles("SI=F", "4h", limit=10, observed_at_utc=obs_ts, start_ts_utc=t12 + 3600)
                finally:
                    await server.close()
            return c_full, c_mid

        c_full, c_mid = asyncio.run(_run())
        self.assertEqual(seen_p1[1], str(t12))
        self.assertEqual(len(c_full), 2)
        self.assertEqual(len(c_mid), 2)
        self.assertEqual(c_mid[0].ts, c_full[0].ts)
        self.assertAlmostEqual(c_mid[0].open, 100.0)
        self.assertAlmostEqual(c_mid[0].volume, 100.0)
        self.assertEqual(
            (c_mid[0].open, c_mid[0].high, c_mid[0].low, c_mid[0].close, c_mid[0].volume),
            (c_full[0].open, c_full[0].high, c_full[0].low, c_full[0].close, c_full[0].volume),
        )

    def test_major1_cme_weekend_co_closing_tfs_and_saturday_0000_utc_sync(self):
        from engine import IndicatorOrchestrator

        # Saturday 2026-11-28 00:00:00 UTC:
        # 4h bar [20:00..00:00) overlaps Fri active hours -> valid; 1h bar [23:00..00:00) is closed on CME!
        sat_0000 = 1795824000
        thu_2000 = sat_0000 - 28 * 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m1_sat.db"))
                for a in ("XAU", "XAG", "WTI", "BRENT"):
                    self.assertEqual(
                        orch._expected_co_closing_tfs(a, sat_0000, active_tfs={"1h", "4h"}),
                        ["4h"],
                    )

                # Startup/trim & poll at Saturday 00:00 UTC keep 4h bar [20:00..00:00) intact even without 1h bar at 00:00
                bars_1h = [Candle(ts=sat_0000 - i * 3600, open=40.0, high=41.0, low=39.0, close=40.5) for i in range(1, 5)][::-1]
                bars_4h = [
                    Candle(ts=sat_0000 - 4 * 3600, open=40.0, high=41.0, low=39.0, close=40.2),
                    Candle(ts=sat_0000, open=40.2, high=41.5, low=39.8, close=41.0),
                ]
                synced = orch._trim_unpaired_shared_tail("WTI", {"1h": bars_1h, "4h": bars_4h})
                self.assertEqual(synced["4h"][-1].ts, sat_0000)

                # Live poll on WTI 4h at Saturday 00:00 UTC (while 1h is already weekend-closed) advances 4h without blocking
                buf_1h = CircularBuffer(300, "WTI", "1h")
                buf_4h = CircularBuffer(300, "WTI", "4h")
                for i in range(1, 60):
                    ts_b = thu_2000 - (60 - i) * 3600
                    buf_1h.push(Candle(ts=ts_b, open=80.0, high=81.0, low=79.0, close=80.0))
                for b in bars_1h:
                    buf_1h.push(b)
                for j in range(1, 60):
                    buf_4h.push(Candle(ts=sat_0000 - j * 14400, open=80.0, high=81.0, low=79.0, close=80.0))
                orch._bufs["WTI"] = {"1h": buf_1h, "4h": buf_4h}
                orch._last_processed_close_ts[("WTI", "1h")] = sat_0000 - 3600
                orch._last_processed_close_ts[("WTI", "4h")] = sat_0000 - 14400

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    return bars_4h if tf == "4h" else bars_1h

                orch._fetch = _mock_fetch
                orch._effective_observed_ts = lambda cfg, now_ts=None: sat_0000 + 30
                await orch._process_portfolio_close({"WTI": ["4h"]}, target_close_ts=sat_0000)
                self.assertEqual(orch._last_processed_close_ts[("WTI", "4h")], sat_0000)
                self.assertNotIn("WTI", orch._pending_simultaneous_batches)

        asyncio.run(_run())

    def test_major2_slow_yahoo_fetch_never_blocks_btc_and_prevents_duplicate_late_writes(self):
        from engine import IndicatorOrchestrator

        t0 = 1795435200
        t1 = t0 + 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m2_nonblock.db"))
                orch._portfolio_yahoo_grace_seconds = 0.02
                buf_btc = CircularBuffer(300, "BTC", "1h")
                buf_wti = CircularBuffer(300, "WTI", "1h")
                for i in range(60):
                    ts_i = t0 - (59 - i) * 3600
                    buf_btc.push(Candle(ts=ts_i, open=90000.0, high=90100.0, low=89900.0, close=90050.0))
                    buf_wti.push(Candle(ts=ts_i, open=80.0, high=81.0, low=79.0, close=80.5))
                orch._bufs["BTC"] = {"1h": buf_btc}
                orch._bufs["WTI"] = {"1h": buf_wti}
                orch._last_processed_close_ts[("BTC", "1h")] = t0
                orch._last_processed_close_ts[("WTI", "1h")] = t0
                orch._startup_history_cutoff_ts[("BTC", "1h")] = t0
                orch._startup_history_cutoff_ts[("WTI", "1h")] = t0

                btc_bar = Candle(ts=t1, open=90050.0, high=90200.0, low=90000.0, close=90150.0)
                wti_bar = Candle(ts=t1, open=80.5, high=81.2, low=80.1, close=81.0)
                wti_gate = asyncio.Event()
                wti_calls = {"n": 0}

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if asset == "BTC":
                        return [btc_bar]
                    if asset == "WTI":
                        wti_calls["n"] += 1
                        await wti_gate.wait()
                        return [wti_bar]
                    return []

                orch._fetch = _mock_fetch
                orch._effective_observed_ts = lambda cfg, now_ts=None: t1 + 30

                # While WTI is blocked on wti_gate, BTC advances checkpoint & buffer without waiting
                await orch._process_portfolio_close({"BTC": ["1h"], "WTI": ["1h"]}, target_close_ts=t1)
                self.assertEqual(orch._bufs["BTC"]["1h"].latest.ts, t1)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t1)
                self.assertEqual(orch._bufs["WTI"]["1h"].latest.ts, t0)
                self.assertIn("WTI", orch._inflight_yahoo_assets)

                # Release WTI late -> background completion updates WTI once without duplicate writes
                wti_gate.set()
                await asyncio.gather(*list(orch._background_yahoo_tasks))
                self.assertEqual(orch._bufs["WTI"]["1h"].latest.ts, t1)
                self.assertEqual(orch._last_processed_close_ts[("WTI", "1h")], t1)
                self.assertNotIn("WTI", orch._inflight_yahoo_assets)

                # Late duplicate replay of t1 MUST NOT push duplicate bars
                pre_len = len(orch._bufs["WTI"]["1h"])
                await orch._process_portfolio_close(
                    {"WTI": ["1h"]},
                    target_close_ts=t1,
                    _prefetched={"WTI": {"1h": [wti_bar]}},
                )
                self.assertEqual(len(orch._bufs["WTI"]["1h"]), pre_len)

        asyncio.run(_run())

    def test_orchestrator_yahoo_routing_settle_weekend_skip_and_reload(self):
        import datetime as _dt
        from unittest.mock import patch
        from aiohttp.test_utils import TestServer, TestClient
        from engine import DashboardServer, IndicatorOrchestrator, YahooFinanceFetcher

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "yh_orch.db"))
                await orch._init_session()
                try:
                    self.assertIsInstance(orch._yahoo, YahooFinanceFetcher)

                    seen: list[tuple[str, str]] = []
                    async def _mock_yh_fetch(symbol, interval, limit=300, observed_at_utc=None, start_ts_utc=None):
                        seen.append((symbol, interval))
                        return [Candle(ts=1795438800, open=1.0, high=2.0, low=0.9, close=1.5, open_ts_utc=1795435200)]

                    orch._yahoo.fetch_candles = _mock_yh_fetch
                    for asset_name, expected_sym in (("XAG", "SI=F"), ("WTI", "CL=F"), ("BRENT", "BZ=F")):
                        res = await orch._fetch(asset_name, CONFIG["assets"][asset_name], "1h", limit=5, observed_at_utc=1795438825)
                        self.assertEqual(len(res), 1)
                        self.assertIn((expected_sym, "1h"), seen)

                    # Settle offset = yahoo_poll_offset_seconds (20s)
                    self.assertEqual(orch._effective_observed_ts(CONFIG["assets"]["WTI"], now_ts=1795438810), 1795438790)

                    # Weekend closure skip: Saturday 2026-11-28 12:00 UTC -> next close >= Sunday 22:00 UTC (23:00 UTC 1h bar)
                    sat_noon = 1795867200
                    for a in ("XAG", "WTI", "BRENT"):
                        _w, next_close, _due = orch._next_asset_schedule(a, now_ts=float(sat_noon))
                        dt_close = _dt.datetime.fromtimestamp(next_close, _dt.timezone.utc)
                        self.assertEqual(dt_close.weekday(), 6)  # Sunday open bar 22:00..23:00 UTC -> close at 23:00 UTC
                        self.assertGreaterEqual(dt_close.hour, 23)

                    # /api/config key reload refreshes enabled twelvedata assets (["XAU"], NOT "OIL")
                    reload_calls: list[list[str]] = []
                    async def _fake_reload(asset_names):
                        reload_calls.append(list(asset_names))
                    orch.reload_asset_buffers = _fake_reload
                    orig_td_key = CONFIG.get("twelvedata_api_key", "")
                    orig_env_path = CONFIG.get("DOTENV_PATH")
                    CONFIG["DOTENV_PATH"] = os.path.join(tmp_dir, ".env.test")
                    dash = DashboardServer(orch, "127.0.0.1", 0)
                    server = TestServer(dash._app)
                    client = TestClient(server)
                    await client.start_server()
                    try:
                        with patch.dict(os.environ, {"ADMIN_TOKEN": "tok_yahoo_cfg_test"}):
                            resp = await client.post(
                                "/api/config",
                                json={"twelvedata_api_key": "td_key_xau_only_123456"},
                                headers={"Authorization": "Bearer tok_yahoo_cfg_test"},
                            )
                            self.assertEqual(resp.status, 200)
                        await asyncio.sleep(0)
                        self.assertEqual(reload_calls, [["XAU"]])
                    finally:
                        CONFIG["twelvedata_api_key"] = orig_td_key
                        if orig_env_path is None:
                            CONFIG.pop("DOTENV_PATH", None)
                        else:
                            CONFIG["DOTENV_PATH"] = orig_env_path
                        await client.close()
                finally:
                    if orch._session and not orch._session.closed:
                        await orch._session.close()

        asyncio.run(_run())

    def test_confluence_engine_decide_xag_wti_brent(self):
        engine = ConfluenceDecisionEngine(CONFIG)
        for asset, px in (("XAG", 43.5), ("WTI", 83.0), ("BRENT", 90.5)):
            for tf in ("1h", "4h"):
                snap = {
                    "ts": 1795438800,
                    "asset": asset,
                    "timeframe": tf,
                    "close": px,
                    "ema_fast": px * 1.01,
                    "ema_slow": px * 0.99,
                    "rsi": 55.0,
                    "atr": px * 0.015,
                    "bb_upper": px * 1.03,
                    "bb_mid": px,
                    "bb_lower": px * 0.97,
                }
                advice = engine.decide(asset, tf, snap, recent_signals=[], recent_candles=None)
                self.assertIn(advice.action, ("BUY", "SELL", "WAIT"))
                self.assertTrue(advice.swing_mode)

    def test_b1_malformed_scalar_timestamp_and_non_dict_payload_never_crashes_startup(self):
        """[B1] Malformed scalar timestamp / non-list container HTTP 200 never crashes Yahoo parser or startup run()."""
        from unittest.mock import patch
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import IndicatorOrchestrator, YahooFinanceFetcher

        bad_payloads = [
            {"chart": {"result": [{"timestamp": 1795435200, "indicators": {"quote": [{"open": [40.0], "high": [41.0], "low": [39.0], "close": [40.5], "volume": [100]}]}}], "error": None}},
            {"chart": {"result": [{"timestamp": [1795435200], "indicators": {"quote": {"open": [40.0]}}}], "error": None}},
            ["not-a-dict"],
        ]
        idx_box = {"i": 0}

        async def handler(_request: web.Request) -> web.Response:
            p = bad_payloads[min(idx_box["i"], len(bad_payloads) - 1)]
            return web.json_response(p)

        async def _run():
            app = web.Application()
            app.router.add_get("/v8/finance/chart/{symbol}", handler)
            server = TestServer(app)
            await server.start_server()
            base_url = f"http://127.0.0.1:{server.port}"
            try:
                async with aiohttp.ClientSession() as sess:
                    yf = YahooFinanceFetcher(sess, min_gap=0.0, base_urls=(base_url,))
                    for i in range(len(bad_payloads)):
                        idx_box["i"] = i
                        self.assertEqual(await yf.fetch_candles("SI=F", "1h", limit=5, observed_at_utc=1795442400), [])

                idx_box["i"] = 0
                with tempfile.TemporaryDirectory() as tmp_dir:
                    orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "b1_startup.db"))
                    sched_started = {"ok": False}

                    class _NoopDash:
                        def __init__(self, *a, **kw):
                            pass
                        async def start(self):
                            return None
                        async def stop(self):
                            return None

                    async def _fake_sched(self):
                        sched_started["ok"] = True
                        raise asyncio.CancelledError()

                    async def _abort_loop(self):
                        raise asyncio.CancelledError()

                    orig_yf = YahooFinanceFetcher
                    def _test_yf(sess, **kw):
                        return orig_yf(sess, min_gap=0.0, base_urls=(base_url,))

                    orig_state = CONFIG["state_file"]
                    CONFIG["state_file"] = os.path.join(tmp_dir, "b1_state.json")
                    try:
                        orig_fetch = IndicatorOrchestrator._fetch
                        async def _routed_fetch(self_o, asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                            if cfg.get("source") == "yahoo":
                                return await orig_fetch(self_o, asset, cfg, tf, limit=limit, observed_at_utc=observed_at_utc, start_ts_utc=start_ts_utc)
                            return []

                        with patch("engine.DashboardServer", _NoopDash), \
                             patch("engine.YahooFinanceFetcher", _test_yf), \
                             patch.object(IndicatorOrchestrator, "_portfolio_scheduler_loop", _fake_sched), \
                             patch.object(IndicatorOrchestrator, "_notifier_retry_loop", _abort_loop), \
                             patch.object(IndicatorOrchestrator, "_flush_loop", _abort_loop), \
                             patch.object(IndicatorOrchestrator, "_fetch", _routed_fetch):
                            try:
                                await orch.run()
                            except asyncio.CancelledError:
                                pass
                        self.assertTrue(sched_started["ok"])
                    finally:
                        CONFIG["state_file"] = orig_state
            finally:
                await server.close()

        asyncio.run(_run())

    def test_m1_yahoo_startup_warmup_and_pending_retry_never_block_healthy_scheduler(self):
        """[M1] Hanging Yahoo startup warmup and pending Yahoo retries never block BTC/ETH/XAU scheduler."""
        from unittest.mock import patch
        from engine import IndicatorOrchestrator

        t0 = 1795435200
        t1 = t0 + 3600

        async def _run():
            # Part A: Startup _init_buffers enters _portfolio_scheduler_loop while WTI is blocked on Event
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m1_init.db"))
                orch._startup_yahoo_grace_seconds = 0.02
                wti_gate = asyncio.Event()
                sched_entered = {"ok": False}

                class _NoopDash:
                    def __init__(self, *a, **kw):
                        pass
                    async def start(self):
                        return None
                    async def stop(self):
                        return None

                async def _mock_fetch(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                    if asset == "WTI":
                        await wti_gate.wait()
                    if asset == "BTC":
                        return [Candle(ts=t0 - i * 3600, open=90000.0, high=90100.0, low=89900.0, close=90050.0) for i in range(60)][::-1]
                    return []

                async def _fake_sched(self_o):
                    sched_entered["ok"] = True
                    # While scheduler starts running, WTI warmup gate has NOT even been released yet
                    self.assertFalse(wti_gate.is_set())
                    wti_gate.set()
                    raise asyncio.CancelledError()

                async def _abort_loop(self_o):
                    raise asyncio.CancelledError()

                orig_state = CONFIG["state_file"]
                CONFIG["state_file"] = os.path.join(tmp_dir, "m1_init_state.json")
                try:
                    orch._fetch = _mock_fetch
                    with patch("engine.DashboardServer", _NoopDash), \
                         patch.object(IndicatorOrchestrator, "_portfolio_scheduler_loop", _fake_sched), \
                         patch.object(IndicatorOrchestrator, "_notifier_retry_loop", _abort_loop), \
                         patch.object(IndicatorOrchestrator, "_flush_loop", _abort_loop):
                        try:
                            await orch.run()
                        except asyncio.CancelledError:
                            pass
                    self.assertTrue(sched_entered["ok"])
                finally:
                    CONFIG["state_file"] = orig_state

            # Part B: Pending WTI batch in _pending_simultaneous_batches never delays BTC scheduled close
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch2 = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m1_pend.db"))
                orch2._pending_batch_retry_seconds = 0.05
                orch2._portfolio_yahoo_grace_seconds = 0.02
                wti_pend_gate = asyncio.Event()
                btc_buf = CircularBuffer(300, "BTC", "1h")
                for i in range(60):
                    btc_buf.push(Candle(ts=t0 - (59 - i) * 3600, open=90000.0, high=90100.0, low=89900.0, close=90050.0))
                orch2._bufs["BTC"] = {"1h": btc_buf}
                orch2._last_processed_close_ts[("BTC", "1h")] = t0
                orch2._pending_simultaneous_batches["WTI"] = (t0, ["1h", "4h"], 1, 9999999999.0)

                btc_polled = asyncio.Event()
                async def _mock_fetch2(asset, cfg, tf, limit=2, observed_at_utc=None, start_ts_utc=None):
                    if asset == "WTI":
                        await wti_pend_gate.wait()
                        return []
                    if asset == "BTC":
                        btc_polled.set()
                        return [Candle(ts=t1, open=90050.0, high=90200.0, low=90000.0, close=90150.0)]
                    return []

                orch2._fetch = _mock_fetch2
                orch2._next_asset_schedule = lambda a, now_ts=None: (0.01, t1, ["1h"])
                orch2._effective_observed_ts = lambda cfg, now_ts=None: t1 + 30
                orig_assets = dict(CONFIG["assets"])
                try:
                    CONFIG["assets"] = {
                        "BTC": {**orig_assets["BTC"], "enabled": True, "timeframes": ["1h"]},
                        "WTI": {**orig_assets["WTI"], "enabled": True, "timeframes": ["1h", "4h"]},
                    }
                    sched_task = asyncio.create_task(orch2._portfolio_scheduler_loop())
                    try:
                        await asyncio.wait_for(btc_polled.wait(), timeout=1.0)
                        await asyncio.sleep(0.08)
                        self.assertFalse(wti_pend_gate.is_set())
                        self.assertEqual(orch2._last_processed_close_ts[("BTC", "1h")], t1)
                    finally:
                        wti_pend_gate.set()
                        sched_task.cancel()
                        for bt in list(orch2._background_yahoo_tasks):
                            bt.cancel()
                        await asyncio.gather(sched_task, *list(orch2._background_yahoo_tasks), return_exceptions=True)
                finally:
                    CONFIG["assets"] = orig_assets

        asyncio.run(_run())

    def test_m2_late_yahoo_preserves_sqlite_exits_before_entries_and_free_cash(self):
        """[M2] Whether WTI arrives on time or late at shared t1, WTI TP3 exit frees slot #5 before BTC pending BUY fills."""
        import sqlite3
        from engine import IndicatorOrchestrator

        t0 = 1795435200
        t1 = t0 + 3600

        async def _run_scenario(late_wti: bool) -> tuple[dict[str, str], float]:
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, f"m2_{'late' if late_wti else 'ontime'}.db")
                orch = IndicatorOrchestrator(tracker_db_path=db_path)
                orch._portfolio_yahoo_grace_seconds = 0.02
                tr = orch.outcome_tracker

                # Fill 5 active slots: ETH, XAU, SOL, BRENT, WTI (free_cash = 100 - 5*15.0375 = 24.8125)
                for a, tp1_px in (("ETH", 3100.0), ("XAU", 2700.0), ("SOL", 200.0), ("BRENT", 95.0), ("WTI", 82.0)):
                    adv_open = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4,
                        entry_type="now", entry_price=80.0 if a == "WTI" else tp1_px * 0.9,
                        take_profit_1=tp1_px,
                        tp_levels=[
                            {"label": "TP1", "price": 80.5 if a == "WTI" else tp1_px},
                            {"label": "TP2", "price": 81.0 if a == "WTI" else tp1_px * 1.02},
                            {"label": "TP3", "price": 81.5 if a == "WTI" else tp1_px * 1.04},
                        ],
                    )
                    tr.maybe_create_track(a, "1h", adv_open, candle_ts=t0 - 3600)
                    tr.process_closed_candle(a, "1h", Candle(ts=t0, open=adv_open.entry_price, high=adv_open.entry_price * 1.001, low=adv_open.entry_price * 0.999, close=adv_open.entry_price))
                    tr.consume_lifecycle_events()

                # Add pending BUY on BTC ready to fill at t1 if a slot frees up
                btc_adv = TradeAdvice(
                    action="BUY", confidence="Cao", confidence_score=4,
                    entry_type="wait_pullback", entry_zone=90000.0,
                    take_profit_1=90900.0,
                    tp_levels=[{"label": "TP1", "price": 90900.0}, {"label": "TP2", "price": 91350.0}, {"label": "TP3", "price": 91800.0}],
                )
                _seed_legacy_pending_track(tr, "BTC", "1h", btc_adv, candle_ts=t0)
                self.assertEqual(len(tr._active_tracks), 6)

                buf_btc = CircularBuffer(300, "BTC", "1h")
                buf_wti = CircularBuffer(300, "WTI", "1h")
                for i in range(60):
                    ts_i = t0 - (59 - i) * 3600
                    buf_btc.push(Candle(ts=ts_i, open=90100.0, high=90200.0, low=90050.0, close=90100.0))
                    buf_wti.push(Candle(ts=ts_i, open=80.0, high=80.2, low=79.8, close=80.0))
                orch._bufs["BTC"] = {"1h": buf_btc}
                orch._bufs["WTI"] = {"1h": buf_wti}
                orch._last_processed_close_ts[("BTC", "1h")] = t0
                orch._last_processed_close_ts[("WTI", "1h")] = t0
                orch._startup_history_cutoff_ts[("BTC", "1h")] = t0
                orch._startup_history_cutoff_ts[("WTI", "1h")] = t0

                btc_bar = Candle(ts=t1, open=90050.0, high=90100.0, low=89950.0, close=90080.0)
                wti_bar = Candle(ts=t1, open=80.1, high=82.0, low=80.0, close=81.8)  # hits WTI TP3=81.5!
                wti_gate = asyncio.Event()
                if not late_wti:
                    wti_gate.set()

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if asset == "BTC":
                        return [btc_bar]
                    if asset == "WTI":
                        await wti_gate.wait()
                        return [wti_bar]
                    return []

                orch._fetch = _mock_fetch
                orch._effective_observed_ts = lambda cfg, now_ts=None: t1 + 30
                orch._compute_advice_for_asset = lambda *a, **kw: None
                orch._rules.evaluate = lambda *a, **kw: []

                await orch._process_portfolio_close({"BTC": ["1h"], "WTI": ["1h"]}, target_close_ts=t1)
                if late_wti:
                    # BTC buffer/checkpoint already advanced while WTI wait gate is still un-set
                    self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t1)
                    wti_gate.set()
                    if orch._background_yahoo_tasks:
                        await asyncio.gather(*list(orch._background_yahoo_tasks))

                conn = sqlite3.connect(db_path)
                try:
                    rows = dict(conn.execute("SELECT asset, status FROM signal_tracks").fetchall())
                finally:
                    conn.close()
                return rows, float(tr.free_cash)

        rows_ontime, cash_ontime = asyncio.run(_run_scenario(late_wti=False))
        rows_late, cash_late = asyncio.run(_run_scenario(late_wti=True))

        self.assertEqual(rows_ontime["WTI"], TrackStatus.CLOSED_TP3.value)
        self.assertEqual(rows_ontime["BTC"], TrackStatus.OPEN.value)
        self.assertEqual(rows_late, rows_ontime)
        self.assertAlmostEqual(cash_late, cash_ontime, places=6)

        async def _run_warmup_scenario(late_wti: bool) -> tuple[dict[str, str], float]:
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = os.path.join(tmp_dir, f"m2_warmup_{'late' if late_wti else 'ontime'}.db")
                orch = IndicatorOrchestrator(tracker_db_path=db_path)
                orch._startup_yahoo_grace_seconds = 0.02
                tr = orch.outcome_tracker

                for a, tp1_px in (("ETH", 3100.0), ("XAU", 2700.0), ("SOL", 200.0), ("BRENT", 95.0), ("WTI", 82.0)):
                    adv_open = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4,
                        entry_type="now", entry_price=80.0 if a == "WTI" else tp1_px * 0.9,
                        take_profit_1=tp1_px,
                        tp_levels=[
                            {"label": "TP1", "price": 80.5 if a == "WTI" else tp1_px},
                            {"label": "TP2", "price": 81.0 if a == "WTI" else tp1_px * 1.02},
                            {"label": "TP3", "price": 81.5 if a == "WTI" else tp1_px * 1.04},
                        ],
                    )
                    tr.maybe_create_track(a, "1h", adv_open, candle_ts=t0 - 3600)
                    tr.process_closed_candle(a, "1h", Candle(ts=t0, open=adv_open.entry_price, high=adv_open.entry_price * 1.001, low=adv_open.entry_price * 0.999, close=adv_open.entry_price))
                    tr.consume_lifecycle_events()

                btc_adv = TradeAdvice(
                    action="BUY", confidence="Cao", confidence_score=4,
                    entry_type="wait_pullback", entry_zone=90000.0,
                    take_profit_1=90900.0,
                    tp_levels=[{"label": "TP1", "price": 90900.0}, {"label": "TP2", "price": 91350.0}, {"label": "TP3", "price": 91800.0}],
                )
                _seed_legacy_pending_track(tr, "BTC", "1h", btc_adv, candle_ts=t0)

                btc_hist = [Candle(ts=t0 - (59 - i) * 3600, open=90100.0, high=90200.0, low=90050.0, close=90100.0) for i in range(60)]
                wti_hist = [Candle(ts=t0 - (59 - i) * 3600, open=80.0, high=80.2, low=79.8, close=80.0) for i in range(60)]
                btc_bar = Candle(ts=t1, open=90050.0, high=90100.0, low=89950.0, close=90080.0)
                wti_bar = Candle(ts=t1, open=80.1, high=82.0, low=80.0, close=81.8)
                wti_gate = asyncio.Event()
                if not late_wti:
                    wti_gate.set()

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if asset == "BTC":
                        return btc_hist + [btc_bar]
                    if asset == "WTI":
                        await wti_gate.wait()
                        return wti_hist + [wti_bar]
                    return []

                orig_assets = dict(CONFIG["assets"])
                try:
                    CONFIG["assets"] = {
                        "BTC": {**orig_assets["BTC"], "enabled": True, "timeframes": ["1h"]},
                        "WTI": {**orig_assets["WTI"], "enabled": True, "timeframes": ["1h"]},
                    }
                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t1 + 30
                    orch._compute_advice_for_asset = lambda *a, **kw: None
                    orch._rules.evaluate = lambda *a, **kw: []

                    await orch._init_buffers()
                    if late_wti:
                        self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t1)
                        self.assertIn("WTI", orch._inflight_yahoo_assets)
                        wti_gate.set()
                        if orch._background_yahoo_tasks:
                            await asyncio.gather(*list(orch._background_yahoo_tasks))
                finally:
                    CONFIG["assets"] = orig_assets

                conn = sqlite3.connect(db_path)
                try:
                    rows = dict(conn.execute("SELECT asset, status FROM signal_tracks").fetchall())
                finally:
                    conn.close()
                return rows, float(tr.free_cash)

        w_rows_ontime, w_cash_ontime = asyncio.run(_run_warmup_scenario(late_wti=False))
        w_rows_late, w_cash_late = asyncio.run(_run_warmup_scenario(late_wti=True))

        self.assertEqual(w_rows_ontime["WTI"], TrackStatus.CLOSED_TP3.value)
        self.assertEqual(w_rows_ontime["BTC"], TrackStatus.OPEN.value)
        self.assertEqual(w_rows_late, w_rows_ontime)
        self.assertAlmostEqual(w_cash_late, w_cash_ontime, places=6)

    def test_m3_late_yahoo_missing_4h_pending_retry_wakes_and_resolves_before_ttl(self):
        """[M3] When _portfolio_scheduler_loop sleeps long after BTC, late WTI missing 4h spawns auto-retry resolving within seconds."""
        from engine import IndicatorOrchestrator, TF_SECONDS

        t0 = 1795435200
        t_shared = t0 + 14400

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m3_retry.db"))
                orch._portfolio_yahoo_grace_seconds = 0.02
                orch._pending_batch_retry_seconds = 0.05
                orch._pending_batch_ttl_seconds = 300.0
                orch.outcome_tracker = None

                for a in ("BTC", "WTI"):
                    orch._bufs[a] = {}
                    for tf in ("1h", "4h"):
                        b = CircularBuffer(300, a, tf)
                        step = TF_SECONDS[tf]
                        for i in range(60):
                            b.push(Candle(ts=t0 - (59 - i) * step, open=100.0, high=101.0, low=99.0, close=100.0))
                        orch._bufs[a][tf] = b
                        orch._last_processed_close_ts[(a, tf)] = t0

                # Pre-populate BTC & WTI 1h bars between t0 and t_shared
                wti_1h_bars = [Candle(ts=t0 + k * 3600, open=100.0, high=101.0, low=99.0, close=100.5) for k in range(1, 5)]
                btc_1h_bars = [Candle(ts=t0 + k * 3600, open=90000.0, high=90100.0, low=89900.0, close=90050.0) for k in range(1, 5)]
                wti_4h_bar = Candle(ts=t_shared, open=100.0, high=102.0, low=99.0, close=101.0)
                btc_4h_bar = Candle(ts=t_shared, open=90000.0, high=90200.0, low=89900.0, close=90150.0)

                wti_4h_attempts = {"n": 0}
                wti_gate = asyncio.Event()
                wti_done = asyncio.Event()

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if asset == "BTC":
                        return btc_1h_bars if tf == "1h" else [btc_4h_bar]
                    if asset == "WTI":
                        await wti_gate.wait()
                        if tf == "1h":
                            return wti_1h_bars
                        wti_4h_attempts["n"] += 1
                        if wti_4h_attempts["n"] == 1:
                            return []  # 1st attempt misses 4h bar -> enters _pending_simultaneous_batches["WTI"]
                        wti_done.set()
                        return [wti_4h_bar]
                    return []

                sched_calls = {"n": 0}
                def _next_sched(asset, now_ts=None):
                    sched_calls["n"] += 1
                    # 1st cycle fires immediately at t_shared; 2nd cycle would sleep 3600s!
                    if sched_calls["n"] <= 2:
                        return (0.01, t_shared, ["1h", "4h"])
                    return (3600.0, t_shared + 3600, ["1h"])

                orch._fetch = _mock_fetch
                orch._next_asset_schedule = _next_sched
                orch._effective_observed_ts = lambda cfg, now_ts=None: t_shared + 30
                orig_assets = dict(CONFIG["assets"])
                try:
                    CONFIG["assets"] = {
                        "BTC": {**orig_assets["BTC"], "enabled": True, "timeframes": ["1h", "4h"]},
                        "WTI": {**orig_assets["WTI"], "enabled": True, "timeframes": ["1h", "4h"]},
                    }
                    sched_task = asyncio.create_task(orch._portfolio_scheduler_loop())
                    try:
                        await asyncio.sleep(0.08)
                        # BTC finished while WTI still waited; scheduler now moves to sleep 3600s
                        self.assertEqual(orch._last_processed_close_ts[("BTC", "4h")], t_shared)
                        wti_gate.set()
                        await asyncio.wait_for(wti_done.wait(), timeout=2.0)
                        await asyncio.sleep(0.08)
                        self.assertEqual(orch._last_processed_close_ts[("WTI", "4h")], t_shared)
                        self.assertNotIn("WTI", orch._pending_simultaneous_batches)
                    finally:
                        sched_task.cancel()
                        for bt in list(orch._background_yahoo_tasks):
                            bt.cancel()
                        await asyncio.gather(sched_task, *list(orch._background_yahoo_tasks), return_exceptions=True)
                finally:
                    CONFIG["assets"] = orig_assets

        asyncio.run(_run())

    def test_m4_sync_fetch_exception_cleans_up_inflight_yahoo_assets(self):
        """[M4] Exception in non-Yahoo fetch cancels unowned Yahoo tasks and clears _inflight_yahoo_assets so future polls resume."""
        from engine import IndicatorOrchestrator

        t0 = 1795435200
        t1 = t0 + 3600

        async def _run():
            with tempfile.TemporaryDirectory() as tmp_dir:
                orch = IndicatorOrchestrator(tracker_db_path=os.path.join(tmp_dir, "m4_cleanup.db"))
                orch._portfolio_yahoo_grace_seconds = 0.05
                for a in ("BTC", "WTI"):
                    b = CircularBuffer(300, a, "1h")
                    for i in range(60):
                        b.push(Candle(ts=t0 - (59 - i) * 3600, open=100.0, high=101.0, low=99.0, close=100.0))
                    orch._bufs[a] = {"1h": b}
                    orch._last_processed_close_ts[(a, "1h")] = t0

                fail_once = {"v": True}
                wti_calls = {"n": 0}

                async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                    if asset == "BTC" and fail_once["v"]:
                        fail_once["v"] = False
                        raise RuntimeError("transient sync fetch error")
                    if asset == "WTI":
                        wti_calls["n"] += 1
                        await asyncio.sleep(0.01)
                        return [Candle(ts=t1, open=80.0, high=81.0, low=79.0, close=80.5)]
                    return [Candle(ts=t1, open=90000.0, high=90100.0, low=89900.0, close=90050.0)]

                orch._fetch = _mock_fetch
                orch._effective_observed_ts = lambda cfg, now_ts=None: t1 + 30

                with self.assertRaises(RuntimeError):
                    await orch._process_portfolio_close({"BTC": ["1h"], "WTI": ["1h"]}, target_close_ts=t1)
                self.assertNotIn("WTI", orch._inflight_yahoo_assets)

                # Next poll recovers cleanly for BOTH BTC and WTI
                await orch._process_portfolio_close({"BTC": ["1h"], "WTI": ["1h"]}, target_close_ts=t1)
                self.assertEqual(orch._last_processed_close_ts[("BTC", "1h")], t1)
                self.assertEqual(orch._last_processed_close_ts[("WTI", "1h")], t1)
                self.assertGreaterEqual(wti_calls["n"], 2)

        asyncio.run(_run())

    def test_m5_58d_backfill_cutoff_uses_raw_start_ts_utc(self):
        """[M5] 4h backfill cutoff uses original start_ts_utc (57d 23h -> period1/period2 aligned to bucket start; 58d 1h -> range=60d)."""
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import YahooFinanceFetcher

        # Monday 2026-11-23 12:00 UTC + 3h = 15:00 UTC (mid-bucket 12:00..16:00)
        t_anchor = 1795435200
        obs_ts = t_anchor + 3 * 3600
        seen_queries: list[dict[str, str]] = []

        async def handler(request: web.Request) -> web.Response:
            seen_queries.append(dict(request.query))
            return web.json_response({"chart": {"result": [{"timestamp": [], "indicators": {"quote": [{"open": [], "high": [], "low": [], "close": [], "volume": []}]}}], "error": None}})

        async def _run():
            app = web.Application()
            app.router.add_get("/v8/finance/chart/{symbol}", handler)
            server = TestServer(app)
            await server.start_server()
            async with aiohttp.ClientSession() as sess:
                try:
                    yf = YahooFinanceFetcher(sess, min_gap=0.0, base_urls=(f"http://127.0.0.1:{server.port}",))
                    # 57d 23h before obs_ts -> aligned bucket start is 58d 2h ago, yet raw age <= 58d -> period1/period2
                    start_inside = obs_ts - (57 * 86400 + 23 * 3600)
                    await yf.fetch_candles("SI=F", "4h", limit=50, observed_at_utc=obs_ts, start_ts_utc=start_inside)
                    # 58d 1h before obs_ts -> raw age > 58d -> range=60d
                    start_outside = obs_ts - (58 * 86400 + 3600)
                    await yf.fetch_candles("SI=F", "4h", limit=50, observed_at_utc=obs_ts, start_ts_utc=start_outside)
                finally:
                    await server.close()

        asyncio.run(_run())
        self.assertEqual(len(seen_queries), 2)
        q_inside, q_outside = seen_queries
        self.assertIn("period1", q_inside)
        self.assertIn("period2", q_inside)
        self.assertNotIn("range", q_inside)
        expected_aligned_p1 = ((obs_ts - (57 * 86400 + 23 * 3600) - 1) // 14400) * 14400
        self.assertEqual(q_inside["period1"], str(expected_aligned_p1))
        self.assertEqual(q_outside.get("range"), "60d")
        self.assertNotIn("period1", q_outside)


class TestPortfolioConflictAndSlotPrecheck(unittest.TestCase):
    """[R1]..[R5] Cross-timeframe same-asset gate, slot/cash pre-check, 4h priority, and no false ORDER_EXPIRED."""

    def test_r1_cross_timeframe_same_asset_direction_blocked_open_and_pending(self):
        """[R1] Active (OPEN or PENDING_ENTRY) same-(asset, direction) blocks sibling timeframe; opposite direction is allowed."""
        import sqlite3
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, make_advice

        async def _run():
            received: list[dict] = []

            async def _hook(request):
                received.append(await request.json())
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/555/r1_gate_tok", _hook)
            server = TestServer(app)
            await server.start_server()
            webhook_url = f"http://{server.host}:{server.port}/api/webhooks/555/r1_gate_tok"
            notifier = DiscordNotifier(webhook_url, allow_loopback_for_test=True)
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    db_path = os.path.join(tmp_dir, "r1_open.db")
                    orch = IndicatorOrchestrator(tracker_db_path=db_path)
                    orch._notifier = notifier
                    tr = orch.outcome_tracker
                    orch._startup_history_cutoff_ts[("ETH", "1h")] = 0
                    orch._startup_history_cutoff_ts[("ETH", "4h")] = 0

                    adv_sell = make_advice("SELL", "Cao", entry_price=1660.0)
                    adv_buy = make_advice("BUY", "Cao", entry_price=1660.0)

                    # 1) Create ETH 4h SELL -> fill to OPEN
                    self.assertTrue(orch._create_track_and_dispatch_advice("ETH", "4h", adv_sell, candle_ts=1000))
                    tr.process_closed_candle("ETH", "4h", Candle(ts=15400, open=1660.0, high=1662.0, low=1658.0, close=1660.0))
                    self.assertEqual(tr._active_tracks["ETH_4h"].status, TrackStatus.OPEN.value)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))
                    self.assertEqual(len(received), 1)

                    # 2) Sibling ETH 1h SELL MUST be skipped at gate (0 DB rows, 0 Discord alerts)
                    self.assertIsNone(tr.maybe_create_track("ETH", "1h", adv_sell, candle_ts=15400))
                    self.assertTrue(orch._create_track_and_dispatch_advice("ETH", "1h", adv_sell, candle_ts=15400))
                    self.assertEqual(tr._stream_create_status[("ETH", "1h")], "skipped")
                    self.assertNotIn("ETH_1h", tr._active_tracks)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))
                    self.assertEqual(len(received), 1)

                    # 3) Opposite direction ETH 1h BUY IS permitted while ETH 4h SELL is OPEN
                    tr_opp = tr.maybe_create_track("ETH", "1h", adv_buy, candle_ts=15400)
                    self.assertIsNotNone(tr_opp)
                    self.assertEqual(tr_opp.direction, "BUY")

                    conn = sqlite3.connect(db_path)
                    try:
                        cnt = conn.execute("SELECT COUNT(*) FROM signal_tracks WHERE asset='ETH'").fetchone()[0]
                    finally:
                        conn.close()
                    self.assertEqual(cnt, 2)

                    # 4) SQLite defense-in-depth blocks even if in-memory _active_tracks cache is missing ETH_4h
                    db_fallback = os.path.join(tmp_dir, "r1_sql.db")
                    tr_sql = SignalOutcomeTracker(db_path=db_fallback)
                    self.assertIsNotNone(tr_sql.maybe_create_track("ETH", "4h", adv_sell, candle_ts=1000))
                    # Cross-timeframe pending blocks too (ETH 4h PENDING_ENTRY blocks ETH 1h)
                    self.assertIsNone(tr_sql.maybe_create_track("ETH", "1h", adv_sell, candle_ts=1000))
                    tr_sql._active_tracks.pop("ETH_4h", None)
                    self.assertIsNone(tr_sql.maybe_create_track("ETH", "1h", adv_sell, candle_ts=4600))
            finally:
                await notifier.close()
                await server.close()

        asyncio.run(_run())

    def test_r2_slot_and_reserved_cash_precheck(self):
        """[R2] Reserved PENDING_ENTRY + OPEN tracks enforce MAX_ACTIVE_POSITIONS=5 and unreserved free_cash before creation."""
        from engine import make_advice

        with tempfile.TemporaryDirectory() as tmp_dir:
            tr = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r2_slots.db"))
            adv = make_advice("BUY", "Cao", entry_price=100.0)

            # 3 OPEN + 2 PENDING_ENTRY = 5 reserved slots
            for a in ("BTC", "ETH", "XAU"):
                self.assertIsNotNone(tr.maybe_create_track(a, "1h", adv, candle_ts=1000))
                tr.process_closed_candle(a, "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            for a in ("SOL", "WTI"):
                self.assertIsNotNone(tr.maybe_create_track(a, "1h", adv, candle_ts=4600))

            self.assertEqual(len(tr._active_tracks), 5)
            # 6th asset rejected cleanly at gate
            self.assertIsNone(tr.maybe_create_track("BRENT", "1h", adv, candle_ts=4600))
            self.assertEqual(tr._stream_create_status[("BRENT", "1h")], "skipped")

            # Reserved free_cash check under compounding: open BTC (margin=15.0), set free_cash=4.0 (eq=19.0 -> req_cash≈2.857)
            tr2 = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r2_cash.db"))
            self.assertIsNotNone(tr2.maybe_create_track("BTC", "1h", adv, candle_ts=1000))
            tr2.process_closed_candle("BTC", "1h", Candle(ts=4600, open=100.0, high=100.2, low=99.8, close=100.0))
            tr2.free_cash = 4.0
            self.assertIsNotNone(tr2.maybe_create_track("ETH", "1h", adv, candle_ts=4600))
            self.assertIsNone(tr2.maybe_create_track("XAU", "1h", adv, candle_ts=4600))

            # Once free_cash covers 2 reserved entries (eq=21.0 -> req_cash≈3.158, 6.0 - 3.158 = 2.842... use 7.0 -> eq=22.0, req≈3.308, 2*req≈6.617 <= 7.0)
            tr2.free_cash = 7.0
            self.assertIsNotNone(tr2.maybe_create_track("XAU", "1h", adv, candle_ts=4600))

    def test_r3_prioritizes_4h_over_1h_at_shared_close_live_and_replay(self):
        """[R3] Shared 4h+1h close runs 4h before 1h in live & replay while preserving TIMEFRAME_ORDER semantics."""
        import sqlite3
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, TIMEFRAME_ORDER, make_advice

        self.assertEqual(TIMEFRAME_ORDER, {"1h": 1, "4h": 2})
        self.assertIn("4 giờ (dài hạn hơn)", ConfluenceDecisionEngine(CONFIG)._get_relative_tf_label("1h", "4h"))
        self.assertIn("1 giờ (ngắn hạn hơn)", ConfluenceDecisionEngine(CONFIG)._get_relative_tf_label("4h", "1h"))

        async def _run_live():
            received: list[dict] = []

            async def _hook(request):
                received.append(await request.json())
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/666/r3_prio_tok", _hook)
            server = TestServer(app)
            await server.start_server()
            notifier = DiscordNotifier(f"http://{server.host}:{server.port}/api/webhooks/666/r3_prio_tok", allow_loopback_for_test=True)
            orig_assets = dict(CONFIG["assets"])
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    db_path = os.path.join(tmp_dir, "r3_live.db")
                    orch = IndicatorOrchestrator(tracker_db_path=db_path)
                    orch._notifier = notifier
                    CONFIG["assets"] = {
                        "ETH": {**orig_assets["ETH"], "enabled": True, "timeframes": ["1h", "4h"]},
                    }
                    t_shared = 1795449600  # 2026-11-23 16:00:00 UTC (shared 1h & 4h close)
                    hist_1h = [Candle(ts=t_shared - (60 - i) * 3600, open=1700.0, high=1702.0, low=1698.0, close=1700.0) for i in range(60)]
                    hist_4h = [Candle(ts=t_shared - (60 - i) * 14400, open=1700.0, high=1702.0, low=1698.0, close=1700.0) for i in range(60)]
                    orch._bufs["ETH"] = {
                        "1h": CircularBuffer(300, "ETH", "1h"),
                        "4h": CircularBuffer(300, "ETH", "4h"),
                    }
                    for c in hist_1h:
                        orch._bufs["ETH"]["1h"].push(c)
                    for c in hist_4h:
                        orch._bufs["ETH"]["4h"].push(c)
                    orch._last_processed_close_ts[("ETH", "1h")] = t_shared - 3600
                    orch._last_processed_close_ts[("ETH", "4h")] = t_shared - 14400
                    orch._startup_history_cutoff_ts[("ETH", "1h")] = t_shared - 3600
                    orch._startup_history_cutoff_ts[("ETH", "4h")] = t_shared - 14400

                    bar_1h = Candle(ts=t_shared, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
                    bar_4h = Candle(ts=t_shared, open=1700.0, high=1702.0, low=1698.0, close=1699.0)

                    async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        return [bar_1h] if tf == "1h" else [bar_4h]

                    orch._fetch = _mock_fetch
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t_shared + 30
                    orch._rules.evaluate = lambda *a, **kw: []
                    orch._compute_advice_for_asset = lambda asset, tf, ind, decision_ts_utc=None: make_advice("SELL", "Cao", entry_price=1699.0)

                    # Intentionally pass 1h before 4h in due_tfs to ensure 4h priority still wins
                    await orch._process_portfolio_close({"ETH": ["1h", "4h"]}, target_close_ts=t_shared)
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    conn = sqlite3.connect(db_path)
                    try:
                        rows = conn.execute("SELECT timeframe, direction, status FROM signal_tracks WHERE asset='ETH'").fetchall()
                    finally:
                        conn.close()
                    self.assertEqual(rows, [("4h", "SELL", TrackStatus.PENDING_ENTRY.value)])
                    self.assertEqual(len(received), 1)
                    self.assertIn("ETH 4h | SELL", received[0]["content"])
            finally:
                CONFIG["assets"] = orig_assets
                await notifier.close()
                await server.close()

        asyncio.run(_run_live())

        # Verify replay path (_replay_synced_and_backfill_portfolio) also prioritizes 4h before 1h
        with tempfile.TemporaryDirectory() as tmp_dir2:
            db_rep = os.path.join(tmp_dir2, "r3_rep.db")
            orch_rep = IndicatorOrchestrator(tracker_db_path=db_rep)
            t_shared = 1795449600
            hist_1h = [Candle(ts=t_shared - (60 - i) * 3600, open=1700.0, high=1702.0, low=1698.0, close=1700.0) for i in range(60)]
            hist_4h = [Candle(ts=t_shared - (60 - i) * 14400, open=1700.0, high=1702.0, low=1698.0, close=1700.0) for i in range(60)]
            orch_rep._bufs["ETH"] = {
                "1h": CircularBuffer(300, "ETH", "1h"),
                "4h": CircularBuffer(300, "ETH", "4h"),
            }
            for c in hist_1h:
                orch_rep._bufs["ETH"]["1h"].push(c)
            for c in hist_4h:
                orch_rep._bufs["ETH"]["4h"].push(c)
            bar_1h = Candle(ts=t_shared, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
            bar_4h = Candle(ts=t_shared, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
            orch_rep._rules.evaluate = lambda *a, **kw: []
            orch_rep._compute_advice_for_asset = lambda asset, tf, ind, decision_ts_utc=None: make_advice("SELL", "Cao", entry_price=1699.0)
            orch_rep._replay_synced_and_backfill_asset(
                "ETH",
                ["1h", "4h"],
                {"1h": hist_1h + [bar_1h], "4h": hist_4h + [bar_4h]},
                {"1h": hist_1h + [bar_1h], "4h": hist_4h + [bar_4h]},
                {"1h": t_shared - 3600, "4h": t_shared - 14400},
            )
            conn_rep = sqlite3.connect(db_rep)
            try:
                rep_rows = conn_rep.execute("SELECT timeframe, direction FROM signal_tracks WHERE asset='ETH'").fetchall()
            finally:
                conn_rep.close()
            self.assertEqual(rep_rows, [("4h", "SELL")])

    def test_r4_defensive_open_position_rejection_never_emits_order_expired_while_natural_expiry_does(self):
        """[R4][R5] Defensive sim.open_position() rejection closes EXPIRED without ORDER_EXPIRED Discord alert via both tracker & _execute_pass3b_entry; natural expiry/INVALIDATED still emit."""
        import sqlite3
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from engine import DiscordNotifier, make_advice

        async def _run():
            received: list[dict] = []

            async def _hook(request):
                received.append(await request.json())
                return web.Response(status=204)

            app = web.Application()
            app.router.add_post("/api/webhooks/777/r4_exp_tok", _hook)
            server = TestServer(app)
            await server.start_server()
            notifier = DiscordNotifier(f"http://{server.host}:{server.port}/api/webhooks/777/r4_exp_tok", allow_loopback_for_test=True)
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    # Case A1: Tracker-level verification (consume_lifecycle_events == [])
                    tr_unit = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "r4_unit.db"))
                    adv_eth = make_advice("SELL", "Cao", entry_price=1660.0)
                    tr_unit.maybe_create_track("ETH", "4h", adv_eth, candle_ts=1000)
                    tr_unit.process_closed_candle("ETH", "4h", Candle(ts=15400, open=1660.0, high=1662.0, low=1658.0, close=1660.0))
                    tr_unit.consume_lifecycle_events()

                    _seed_legacy_pending_track(tr_unit, "ETH", "1h", adv_eth, candle_ts=15400)
                    res_unit = tr_unit.process_closed_candle("ETH", "1h", Candle(ts=19000, open=1660.0, high=1661.0, low=1659.0, close=1660.0))
                    self.assertEqual(res_unit.status, TrackStatus.EXPIRED.value)
                    self.assertIn("REJECTED_CONCURRENT_SAME_ASSET", res_unit.result_note)
                    self.assertEqual(tr_unit.consume_lifecycle_events(), [])

                    # Case A2: Live Orchestrator dispatch path (_execute_pass3b_entry -> _dispatch_tracker_lifecycle_events -> TestServer)
                    live_db = os.path.join(tmp_dir, "r4_live.db")
                    orch = IndicatorOrchestrator(tracker_db_path=live_db)
                    orch._notifier = notifier
                    tr = orch.outcome_tracker
                    orch._startup_history_cutoff_ts[("ETH", "1h")] = 0
                    orch._startup_history_cutoff_ts[("XAU", "1h")] = 0
                    orch._startup_history_cutoff_ts[("SOL", "1h")] = 0

                    tr.maybe_create_track("ETH", "4h", adv_eth, candle_ts=1000)
                    tr.process_closed_candle("ETH", "4h", Candle(ts=15400, open=1660.0, high=1662.0, low=1658.0, close=1660.0))
                    tr.consume_lifecycle_events()

                    _seed_legacy_pending_track(tr, "ETH", "1h", adv_eth, candle_ts=15400)
                    self.assertTrue(
                        orch._execute_pass3b_entry(
                            "ETH", "1h",
                            Candle(ts=19000, open=1660.0, high=1661.0, low=1659.0, close=1660.0),
                            adv_next=None,
                            ts_step=19000,
                        )
                    )
                    await asyncio.gather(*list(orch._active_dispatch_tasks))
                    conn = sqlite3.connect(live_db)
                    try:
                        eth_1h_row = conn.execute(
                            "SELECT status, result_note FROM signal_tracks WHERE asset='ETH' AND timeframe='1h'"
                        ).fetchone()
                    finally:
                        conn.close()
                    self.assertIsNotNone(eth_1h_row)
                    self.assertEqual(eth_1h_row[0], TrackStatus.EXPIRED.value)
                    self.assertIn("REJECTED_CONCURRENT_SAME_ASSET", eth_1h_row[1])
                    self.assertEqual(len(received), 0)

                    # Case B: Positive controls via _execute_pass3b_entry on same notifier -> natural 5-bar timeout & INVALIDATED both emit ORDER_EXPIRED
                    adv_xau_lim = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4,
                        entry_type="wait_pullback", entry_zone=2500.0, take_profit_1=2550.0,
                    )
                    tr.maybe_create_track("XAU", "1h", adv_xau_lim, candle_ts=1000)
                    for i in range(1, 5):
                        tr.process_closed_candle("XAU", "1h", Candle(ts=1000 + i * 3600, open=2600.0, high=2610.0, low=2590.0, close=2600.0))
                        tr.consume_lifecycle_events()
                    self.assertTrue(
                        orch._execute_pass3b_entry(
                            "XAU", "1h",
                            Candle(ts=1000 + 5 * 3600, open=2600.0, high=2610.0, low=2590.0, close=2600.0),
                            adv_next=None,
                            ts_step=1000 + 5 * 3600,
                        )
                    )
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    adv_sol_lim = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4,
                        entry_type="wait_pullback", entry_zone=150.0, take_profit_1=155.0,
                    )
                    tr.maybe_create_track("SOL", "1h", adv_sol_lim, candle_ts=1000)
                    adv_sol_inv = TradeAdvice(
                        action="BUY", confidence="Cao", confidence_score=4,
                        entry_type="wait_pullback", entry_zone=150.0, take_profit_1=155.0,
                        validity={"status": AdviceValidityStatus.INVALIDATED.value},
                    )
                    self.assertTrue(
                        orch._execute_pass3b_entry(
                            "SOL", "1h",
                            Candle(ts=4600, open=160.0, high=162.0, low=158.0, close=160.0),
                            adv_next=adv_sol_inv,
                            ts_step=4600,
                        )
                    )
                    await asyncio.gather(*list(orch._active_dispatch_tasks))

                    self.assertEqual(len(received), 2)
                    self.assertIn("HẾT HẠN | XAU 1h | BUY", received[0]["content"])
                    self.assertIn("HẾT HẠN | SOL 1h | BUY", received[1]["content"])
            finally:
                await notifier.close()
                await server.close()

        asyncio.run(_run())

    def test_r3_round2_major1_closed_4h_track_poll_restart_parity(self):
        """[REGRESSION] Closed 4h track at 12:00 with 0 prior 1h tracks produces identical SQLite rows (only 4h SELL @ 16:00) on poll vs restart."""
        import copy as _copy
        import sqlite3
        from engine import make_advice

        t_1200 = 1795435200  # 12:00 UTC
        t_1300 = t_1200 + 3600
        t_1400 = t_1200 + 2 * 3600
        t_1500 = t_1200 + 3 * 3600
        t_1600 = t_1200 + 4 * 3600  # 16:00 UTC (shared 4h + 1h close)

        bars_4h = [
            Candle(ts=t_1200 - i * 14400, open=1700.0, high=1702.0, low=1698.0, close=1700.0)
            for i in range(60, 0, -1)
        ] + [
            Candle(ts=t_1200, open=1700.0, high=1702.0, low=1650.0, close=1660.0),
            Candle(ts=t_1600, open=1660.0, high=1662.0, low=1658.0, close=1659.0),
        ]
        bars_1h = [
            Candle(ts=t_1200 - i * 3600, open=1700.0, high=1702.0, low=1698.0, close=1700.0)
            for i in range(60, 0, -1)
        ] + [
            Candle(ts=t_1200, open=1700.0, high=1702.0, low=1698.0, close=1700.0),
            Candle(ts=t_1300, open=1700.0, high=1701.0, low=1690.0, close=1692.0),
            Candle(ts=t_1400, open=1692.0, high=1695.0, low=1688.0, close=1690.0),
            Candle(ts=t_1500, open=1690.0, high=1692.0, low=1685.0, close=1688.0),
            Candle(ts=t_1600, open=1688.0, high=1690.0, low=1655.0, close=1659.0),
        ]

        def _run_mode(mode: str):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                orig_sleep = asyncio.sleep
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = os.path.join(tmp_dir, f"r2_m1_{mode}.db")
                        tr = SignalOutcomeTracker(db_path=db_path)
                        # Seed 1 closed 4h track closing at 12:00 UTC, and 0 tracks on 1h
                        tr.maybe_create_track("ETH", "4h", make_advice("SELL", "Cao", entry_price=1700.0), candle_ts=t_1200 - 2 * 14400)
                        tr.process_closed_candle("ETH", "4h", Candle(ts=t_1200 - 14400, open=1700.0, high=1701.0, low=1699.0, close=1700.0))
                        tr.process_closed_candle("ETH", "4h", Candle(ts=t_1200, open=1700.0, high=1702.0, low=1650.0, close=1660.0))
                        self.assertEqual(len(tr._active_tracks), 0)

                        async def _no_sleep(*_a, **_kw):
                            return None

                        asyncio.sleep = _no_sleep
                        CONFIG["assets"] = {
                            "ETH": {**orig_assets["ETH"], "enabled": True, "timeframes": ["1h", "4h"]},
                        }
                        orch = IndicatorOrchestrator(outcome_tracker=tr)

                        async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                            src = bars_4h if tf == "4h" else bars_1h
                            return [c for c in src if start_ts_utc is None or int(c.ts) >= int(start_ts_utc)]

                        def _mock_advice(asset, tf, ind, decision_ts_utc=None):
                            ts_d = int(decision_ts_utc or 0)
                            if tf == "1h" and ts_d in (t_1300, t_1600):
                                return make_advice("SELL", "Cao", entry_price=1690.0 if ts_d == t_1300 else 1659.0)
                            if tf == "4h" and ts_d == t_1600:
                                return make_advice("SELL", "Cao", entry_price=1659.0)
                            return TradeAdvice(action="WAIT", confidence="Thấp", confidence_score=1)

                        orch._fetch = _mock_fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: t_1600 + 30
                        orch._rules.evaluate = lambda *a, **kw: []
                        orch._compute_advice_for_asset = _mock_advice

                        if mode == "restart":
                            await orch._init_buffers()
                        else:
                            await orch._process_portfolio_close({"ETH": ["1h", "4h"]}, target_close_ts=t_1600)

                        conn = sqlite3.connect(db_path)
                        try:
                            rows = conn.execute(
                                "SELECT timeframe, signal_candle_ts, direction, status FROM signal_tracks WHERE asset='ETH' ORDER BY signal_candle_ts ASC, timeframe ASC"
                            ).fetchall()
                        finally:
                            conn.close()
                        return rows
                finally:
                    asyncio.sleep = orig_sleep
                    CONFIG["assets"] = orig_assets

            return asyncio.run(_inner())

        rows_poll = _run_mode("poll")
        rows_restart = _run_mode("restart")
        self.assertEqual(rows_poll, rows_restart)
        self.assertEqual(rows_poll, [
            ("4h", t_1200 - 2 * 14400, "SELL", TrackStatus.CLOSED_TP3.value),
            ("4h", t_1600, "SELL", TrackStatus.PENDING_ENTRY.value),
        ])

    def test_r3_round2_major2_4h_insert_db_error_defers_1h_and_recovers_4h_on_retry(self):
        """[R3] Transient SQLite INSERT error on 4h holds same-asset same-direction 1h across live poll, replay, and deferred flush, recovering 4h on retry."""
        import copy as _copy
        import sqlite3
        from engine import make_advice

        t_1600 = 1795449600  # 16:00 UTC
        t_1700 = t_1600 + 3600

        def _make_one_shot_fail_tracker(db_path: str) -> tuple[SignalOutcomeTracker, dict]:
            tr = SignalOutcomeTracker(db_path=db_path)
            fail_state = {"fail_next_4h": True}
            orig_save_status = tr._save_track_status

            def _wrapped_save(track, insert_or_ignore=False):
                if fail_state["fail_next_4h"] and track.asset == "ETH" and track.timeframe == "4h":
                    fail_state["fail_next_4h"] = False
                    return "error"
                return orig_save_status(track, insert_or_ignore=insert_or_ignore)

            tr._save_track_status = _wrapped_save
            return tr, fail_state

        def _seed_eth_bufs(orch: IndicatorOrchestrator, up_to_ts: int):
            h1 = [Candle(ts=up_to_ts - (60 - i) * 3600, open=1700.0, high=1702.0, low=1698.0, close=1700.0) for i in range(60)]
            h4 = [Candle(ts=up_to_ts - (60 - i) * 14400, open=1700.0, high=1702.0, low=1698.0, close=1700.0) for i in range(60)]
            orch._bufs["ETH"] = {"1h": CircularBuffer(300, "ETH", "1h"), "4h": CircularBuffer(300, "ETH", "4h")}
            for c in h1:
                orch._bufs["ETH"]["1h"].push(c)
            for c in h4:
                orch._bufs["ETH"]["4h"].push(c)
            return h1, h4

        # (a) Live _process_portfolio_close
        async def _run_live():
            orig_assets = _copy.deepcopy(CONFIG["assets"])
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    db_path = os.path.join(tmp_dir, "m2_live.db")
                    tr, _ = _make_one_shot_fail_tracker(db_path)
                    orch = IndicatorOrchestrator(outcome_tracker=tr)
                    CONFIG["assets"] = {"ETH": {**orig_assets["ETH"], "enabled": True, "timeframes": ["1h", "4h"]}}
                    _seed_eth_bufs(orch, t_1600)
                    orch._last_processed_close_ts[("ETH", "1h")] = t_1600 - 3600
                    orch._last_processed_close_ts[("ETH", "4h")] = t_1600 - 14400
                    orch._rules.evaluate = lambda *a, **kw: []
                    orch._compute_advice_for_asset = lambda asset, tf, ind, decision_ts_utc=None: make_advice("SELL", "Cao", entry_price=1699.0)

                    b1_16 = Candle(ts=t_1600, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
                    b4_16 = Candle(ts=t_1600, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
                    b1_17 = Candle(ts=t_1700, open=1699.0, high=1700.0, low=1697.0, close=1698.0)

                    async def _fetch_p1(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        return [b1_16] if tf == "1h" else [b4_16]

                    orch._fetch = _fetch_p1
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t_1600 + 30
                    await orch._process_portfolio_close({"ETH": ["1h", "4h"]}, target_close_ts=t_1600)

                    # After 1-shot 4h write failure: 0 rows in DB, both 4h and 1h parked
                    conn = sqlite3.connect(db_path)
                    try:
                        rows1 = conn.execute("SELECT timeframe, direction FROM signal_tracks").fetchall()
                    finally:
                        conn.close()
                    self.assertEqual(rows1, [])
                    self.assertIn(("ETH", "4h"), orch._pending_advice_inserts)
                    self.assertIn(("ETH", "1h"), orch._pending_advice_inserts)

                    # Poll 2: ONLY 1h closes at 17:00 -> setup flush MUST still retry 4h first and persist ONLY 4h
                    async def _fetch_p2(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                        return [b1_16, b1_17] if tf == "1h" else [b4_16]

                    orch._fetch = _fetch_p2
                    orch._effective_observed_ts = lambda cfg, now_ts=None: t_1700 + 30
                    await orch._process_portfolio_close({"ETH": ["1h"]}, target_close_ts=t_1700)

                    conn2 = sqlite3.connect(db_path)
                    try:
                        rows2 = conn2.execute("SELECT timeframe, signal_candle_ts, direction FROM signal_tracks").fetchall()
                    finally:
                        conn2.close()
                    self.assertEqual(rows2, [("4h", t_1600, "SELL")])
                    self.assertEqual(orch._pending_advice_inserts, {})
            finally:
                CONFIG["assets"] = orig_assets

        asyncio.run(_run_live())

        # (b) Replay _replay_synced_and_backfill_portfolio
        with tempfile.TemporaryDirectory() as tmp_rep:
            db_rep = os.path.join(tmp_rep, "m2_rep.db")
            tr_rep, _ = _make_one_shot_fail_tracker(db_rep)
            orch_rep = IndicatorOrchestrator(outcome_tracker=tr_rep)
            h1, h4 = _seed_eth_bufs(orch_rep, t_1600)
            b1_16 = Candle(ts=t_1600, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
            b4_16 = Candle(ts=t_1600, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
            orch_rep._rules.evaluate = lambda *a, **kw: []
            orch_rep._compute_advice_for_asset = lambda asset, tf, ind, decision_ts_utc=None: make_advice("SELL", "Cao", entry_price=1699.0)
            orch_rep._replay_synced_and_backfill_asset(
                "ETH", ["1h", "4h"],
                {"1h": h1 + [b1_16], "4h": h4 + [b4_16]},
                {"1h": h1 + [b1_16], "4h": h4 + [b4_16]},
                {"1h": t_1600 - 3600, "4h": t_1600 - 14400},
            )
            conn_r1 = sqlite3.connect(db_rep)
            try:
                self.assertEqual(conn_r1.execute("SELECT timeframe FROM signal_tracks").fetchall(), [])
            finally:
                conn_r1.close()
            # Subsequent flush recovers ONLY 4h
            orch_rep._flush_pending_advice_inserts_for_asset("ETH", {"1h", "4h"}, set(), set(), dispatch_live=False)
            conn_r2 = sqlite3.connect(db_rep)
            try:
                self.assertEqual(conn_r2.execute("SELECT timeframe, signal_candle_ts, direction FROM signal_tracks").fetchall(), [("4h", t_1600, "SELL")])
            finally:
                conn_r2.close()
            self.assertEqual(orch_rep._pending_advice_inserts, {})

        # (c) Deferred capital entries flush (_flush_deferred_capital_entries)
        orig_assets = _copy.deepcopy(CONFIG["assets"])
        try:
            with tempfile.TemporaryDirectory() as tmp_def:
                db_def = os.path.join(tmp_def, "m2_def.db")
                tr_def, _ = _make_one_shot_fail_tracker(db_def)
                orch_def = IndicatorOrchestrator(outcome_tracker=tr_def)
                CONFIG["assets"] = {"ETH": {**orig_assets["ETH"], "enabled": True, "timeframes": ["1h", "4h"]}}
                b1_16 = Candle(ts=t_1600, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
                b4_16 = Candle(ts=t_1600, open=1700.0, high=1702.0, low=1698.0, close=1699.0)
                adv_s = make_advice("SELL", "Cao", entry_price=1699.0)
                orch_def._deferred_capital_entries_by_ts[t_1600] = [
                    ("ETH", "1h", b1_16, adv_s),
                    ("ETH", "4h", b4_16, adv_s),
                ]
                orch_def._flush_deferred_capital_entries(max_ts=t_1600)
                conn_d1 = sqlite3.connect(db_def)
                try:
                    self.assertEqual(conn_d1.execute("SELECT timeframe FROM signal_tracks").fetchall(), [])
                finally:
                    conn_d1.close()
                orch_def._flush_deferred_capital_entries()
                conn_d2 = sqlite3.connect(db_def)
                try:
                    self.assertEqual(conn_d2.execute("SELECT timeframe, signal_candle_ts, direction FROM signal_tracks").fetchall(), [("4h", t_1600, "SELL")])
                finally:
                    conn_d2.close()
                self.assertEqual(orch_def._pending_advice_inserts, {})
                self.assertEqual(orch_def._deferred_capital_entries_by_ts, {})
        finally:
            CONFIG["assets"] = orig_assets

    def test_r3_round3_multi_timestamp_deferred_flush_preserves_4h_1600_and_blocks_slot_steal(self):
        """[R3] Transient 4h INSERT failure at earliest deferred timestamp pauses later timestamps (20:00 and 17:00 opposite 1h), matching clean control."""
        import copy as _copy
        import sqlite3
        from engine import make_advice

        t_1600 = 1795449600  # 2026-11-23 16:00 UTC (shared 4h + 1h close)
        t_1700 = t_1600 + 3600
        t_1800 = t_1600 + 2 * 3600
        t_1900 = t_1600 + 3 * 3600
        t_2000 = t_1600 + 4 * 3600  # 2026-11-23 20:00 UTC (shared 4h + 1h close)

        def _run_scenario(with_1700_buy: bool, inject_1600_4h_fail: bool):
            async def _inner():
                orig_assets = _copy.deepcopy(CONFIG["assets"])
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = os.path.join(tmp_dir, f"r3_multi_{with_1700_buy}_{inject_1600_4h_fail}.db")
                        orch = IndicatorOrchestrator(tracker_db_path=db_path)
                        orch._startup_yahoo_grace_seconds = 0.02
                        tr = orch.outcome_tracker
                        tr._sim_cfg.MAX_ACTIVE_POSITIONS = 5

                        # Keep 4 slots occupied when testing 17:00 slot-steal (BTC, SOL, XAU, WTI); WTI is always open+inflight Yahoo
                        open_seed = ("BTC", "SOL", "XAU", "WTI") if with_1700_buy else ("WTI",)
                        for a in open_seed:
                            px = 80.0 if a == "WTI" else 100.0
                            adv_o = TradeAdvice(
                                action="BUY", confidence="Cao", confidence_score=4,
                                entry_type="now", entry_price=px, take_profit_1=px * 1.1,
                                tp_levels=[{"label": "TP1", "price": px * 1.1}, {"label": "TP2", "price": px * 1.2}, {"label": "TP3", "price": px * 1.3}],
                            )
                            tr.maybe_create_track(a, "1h", adv_o, candle_ts=t_1600 - 2 * 3600)
                            tr.process_closed_candle(a, "1h", Candle(ts=t_1600 - 3600, open=px, high=px * 1.001, low=px * 0.999, close=px))
                            tr.consume_lifecycle_events()

                        CONFIG["assets"] = {
                            "ETH": {**orig_assets["ETH"], "enabled": True, "timeframes": ["1h", "4h"]},
                            "WTI": {**orig_assets["WTI"], "enabled": True, "timeframes": ["1h"]},
                        }
                        # Pre-fill buffers up to t_1600 - 1 bar so 16:00..20:00 replay chronologically while WTI stalls
                        eth_h1 = [Candle(ts=t_1600 - (60 - i) * 3600, open=1700.0, high=1702.0, low=1698.0, close=1700.0) for i in range(60)]
                        eth_h4 = [Candle(ts=t_1600 - (60 - i) * 14400, open=1700.0, high=1702.0, low=1698.0, close=1700.0) for i in range(60)]
                        wti_h1 = [Candle(ts=t_1600 - (60 - i) * 3600, open=80.0, high=80.2, low=79.8, close=80.0) for i in range(60)]
                        orch._bufs["ETH"] = {"1h": CircularBuffer(300, "ETH", "1h"), "4h": CircularBuffer(300, "ETH", "4h")}
                        orch._bufs["WTI"] = {"1h": CircularBuffer(300, "WTI", "1h")}
                        for c in eth_h1:
                            orch._bufs["ETH"]["1h"].push(c)
                        for c in eth_h4:
                            orch._bufs["ETH"]["4h"].push(c)
                        for c in wti_h1:
                            orch._bufs["WTI"]["1h"].push(c)
                        orch._last_processed_close_ts[("ETH", "1h")] = t_1600 - 3600
                        orch._last_processed_close_ts[("ETH", "4h")] = t_1600 - 14400
                        orch._last_processed_close_ts[("WTI", "1h")] = t_1600 - 3600
                        orch._startup_history_cutoff_ts[("ETH", "1h")] = t_1600 - 3600
                        orch._startup_history_cutoff_ts[("ETH", "4h")] = t_1600 - 14400
                        orch._startup_history_cutoff_ts[("WTI", "1h")] = t_1600 - 3600

                        eth_bars_1h = [
                            Candle(ts=t_1600, open=1700.0, high=1702.0, low=1698.0, close=1699.0),
                            Candle(ts=t_1700, open=1699.0, high=1701.0, low=1695.0, close=1696.0),
                            Candle(ts=t_1800, open=1696.0, high=1698.0, low=1694.0, close=1695.0),
                            Candle(ts=t_1900, open=1695.0, high=1697.0, low=1693.0, close=1694.0),
                            Candle(ts=t_2000, open=1699.0, high=1701.0, low=1695.0, close=1697.0),
                        ]
                        eth_bars_4h = [
                            Candle(ts=t_1600, open=1700.0, high=1702.0, low=1698.0, close=1699.0),
                            Candle(ts=t_2000, open=1699.0, high=1701.0, low=1695.0, close=1697.0),
                        ]
                        wti_bars_1h = [
                            Candle(ts=ts_w, open=80.0, high=80.2, low=79.8, close=80.0)
                            for ts_w in (t_1600, t_1700, t_1800, t_1900, t_2000)
                        ]

                        wti_gate = asyncio.Event()
                        async def _mock_fetch(asset, cfg, tf, limit=5, observed_at_utc=None, start_ts_utc=None):
                            if asset == "ETH":
                                return eth_bars_1h if tf == "1h" else eth_bars_4h
                            await wti_gate.wait()
                            return wti_bars_1h

                        def _mock_advice(asset, tf, ind, decision_ts_utc=None):
                            if asset != "ETH":
                                return None
                            ts_d = int(decision_ts_utc or 0)
                            if ts_d in (t_1600, t_2000):
                                return make_advice("SELL", "Cao", entry_price=1699.0)
                            if with_1700_buy and tf == "1h" and ts_d == t_1700:
                                return make_advice("BUY", "Cao", entry_price=1696.0)
                            return TradeAdvice(action="WAIT", confidence="Thấp", confidence_score=1)

                        orch._fetch = _mock_fetch
                        orch._effective_observed_ts = lambda cfg, now_ts=None: t_2000 + 30
                        orch._rules.evaluate = lambda *a, **kw: []
                        orch._compute_advice_for_asset = _mock_advice

                        if inject_1600_4h_fail:
                            conn_trg = sqlite3.connect(db_path)
                            try:
                                conn_trg.execute(
                                    f"""
                                    CREATE TRIGGER fail_eth_4h_1600 BEFORE INSERT ON signal_tracks
                                    WHEN NEW.asset = 'ETH' AND NEW.timeframe = '4h' AND NEW.signal_candle_ts = {t_1600}
                                    BEGIN
                                        SELECT RAISE(ABORT, 'transient_eth_4h_1600_fail');
                                    END;
                                    """
                                )
                                conn_trg.commit()
                            finally:
                                conn_trg.close()

                        await orch._process_portfolio_close({"ETH": ["1h", "4h"], "WTI": ["1h"]}, target_close_ts=t_2000)
                        self.assertIn("WTI", orch._inflight_yahoo_assets)
                        wti_gate.set()
                        if orch._background_yahoo_tasks:
                            await asyncio.gather(*list(orch._background_yahoo_tasks))

                        if inject_1600_4h_fail:
                            # Before recovery: neither 17:00 nor 20:00 jumped ahead of stalled 16:00!
                            conn_mid = sqlite3.connect(db_path)
                            try:
                                mid_eth = conn_mid.execute("SELECT timeframe, signal_candle_ts FROM signal_tracks WHERE asset='ETH'").fetchall()
                            finally:
                                conn_mid.close()
                            self.assertEqual(mid_eth, [])
                            self.assertIn(("ETH", "4h"), orch._pending_advice_inserts)
                            self.assertTrue(len(orch._deferred_capital_entries_by_ts) >= 1)

                            # Drop trigger (DB healthy) and run follow-up poll
                            conn_drop = sqlite3.connect(db_path)
                            try:
                                conn_drop.execute("DROP TRIGGER IF EXISTS fail_eth_4h_1600")
                                conn_drop.commit()
                            finally:
                                conn_drop.close()

                            await orch._process_portfolio_close({"ETH": ["1h"], "WTI": ["1h"]}, target_close_ts=t_2000)

                        conn_fin = sqlite3.connect(db_path)
                        try:
                            eth_rows = conn_fin.execute(
                                "SELECT timeframe, signal_candle_ts, entry_filled_at_ts, direction, status "
                                "FROM signal_tracks WHERE asset='ETH' ORDER BY signal_candle_ts ASC, timeframe ASC"
                            ).fetchall()
                        finally:
                            conn_fin.close()
                        return (
                            eth_rows,
                            round(float(tr.free_cash), 6),
                            dict(orch._pending_advice_inserts),
                            dict(orch._deferred_capital_entries_by_ts),
                        )
                finally:
                    CONFIG["assets"] = orig_assets

            return asyncio.run(_inner())

        ctrl_a, cash_ctrl_a, pend_ca, def_ca = _run_scenario(with_1700_buy=False, inject_1600_4h_fail=False)
        rec_a, cash_rec_a, pend_ra, def_ra = _run_scenario(with_1700_buy=False, inject_1600_4h_fail=True)
        self.assertEqual(ctrl_a, [("4h", t_1600, t_2000, "SELL", TrackStatus.OPEN.value)])
        self.assertEqual(rec_a, ctrl_a)
        self.assertEqual(cash_rec_a, cash_ctrl_a)
        self.assertEqual((pend_ca, def_ca, pend_ra, def_ra), ({}, {}, {}, {}))

        ctrl_b, cash_ctrl_b, pend_cb, def_cb = _run_scenario(with_1700_buy=True, inject_1600_4h_fail=False)
        rec_b, cash_rec_b, pend_rb, def_rb = _run_scenario(with_1700_buy=True, inject_1600_4h_fail=True)
        self.assertEqual(ctrl_b, [("4h", t_1600, t_2000, "SELL", TrackStatus.OPEN.value)])
        self.assertEqual(rec_b, ctrl_b)
        self.assertEqual(cash_rec_b, cash_ctrl_b)
        self.assertEqual((pend_cb, def_cb, pend_rb, def_rb), ({}, {}, {}, {}))


class TestHotfixOrphanYahooDotenv(unittest.TestCase):
    """Regression tests for H1..H4 (orphan pending migration, Yahoo historical gaps/sync, hardened dotenv)."""

    def test_h1_migrate_orphaned_asset_pending_tracks_preserves_open_positions(self):
        import sqlite3
        from engine import make_advice, migrate_orphaned_asset_tracks

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "orphan_h1.db")
            t0 = SignalOutcomeTracker(db_path=db_path, config=CONFIG)
            # 1) Orphaned asset OIL pending_entry (must be auto-expired on next startup)
            t0.maybe_create_track(
                "OIL",
                "1h",
                make_advice("SELL", "Cao", entry_price=70.0),
                candle_ts=1_795_804_200,
            )
            # 2) Orphaned asset OIL open position (must NEVER be touched!)
            t0.maybe_create_track(
                "OIL",
                "4h",
                make_advice("BUY", "Cao", entry_price=70.0),
                candle_ts=1_795_804_200,
            )
            res_open = t0.process_closed_candle(
                "OIL",
                "4h",
                Candle(ts=1_795_804_200 + 14400, open=70.0, high=70.2, low=69.8, close=70.0),
            )
            self.assertEqual(res_open.status, TrackStatus.OPEN.value)
            cash_after_open = float(t0.free_cash)
            # 3) Active asset BTC pending_entry (must stay pending_entry)
            t0.maybe_create_track(
                "BTC",
                "1h",
                make_advice("BUY", "Cao", entry_price=40000.0, entry_type="wait_pullback"),
                candle_ts=1_795_804_200,
            )
            del t0

            t1 = SignalOutcomeTracker(db_path=db_path, config=CONFIG)
            self.assertTrue(t1._init_ok)
            self.assertNotIn("OIL_1h", t1._active_tracks)
            self.assertIn("OIL_4h", t1._active_tracks)
            self.assertIn("BTC_1h", t1._active_tracks)
            self.assertAlmostEqual(float(t1.free_cash), cash_after_open, places=6)

            conn = sqlite3.connect(db_path)
            try:
                rows = {
                    (r[0], r[1]): (r[2], r[3], r[4])
                    for r in conn.execute(
                        "SELECT asset, timeframe, status, result_note, closed_at_ts FROM signal_tracks"
                    ).fetchall()
                }
            finally:
                conn.close()

            self.assertEqual(rows[("OIL", "1h")][0], TrackStatus.EXPIRED.value)
            self.assertEqual(rows[("OIL", "1h")][1], "asset_deprecated_or_disabled_migration")
            self.assertIsNotNone(rows[("OIL", "1h")][2])
            self.assertEqual(rows[("OIL", "4h")][0], TrackStatus.OPEN.value)
            self.assertEqual(rows[("BTC", "1h")][0], TrackStatus.PENDING_ENTRY.value)
            self.assertEqual(migrate_orphaned_asset_tracks(db_path), 0)

    def test_h2_yahoo_filter_contiguous_advances_confirmed_historical_gap_but_defers_recent_and_non_yahoo(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tr = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "h2.db"), config=CONFIG)
            orch = IndicatorOrchestrator(outcome_tracker=tr)
            t0 = 1_795_651_200  # Thu 2026-11-26 00:00 UTC
            wti_feed = [
                Candle(ts=t0, open=68.0, high=68.5, low=67.5, close=68.0),
                Candle(ts=t0 + 7200, open=68.2, high=68.7, low=67.9, close=68.4),
            ]
            # Recent Yahoo gap (< max(2*tf, 7200)) must still defer
            _, recent_closed = orch._filter_contiguous_candles(
                "WTI", "1h", wti_feed, last_proc=t0, obs_ts=t0 + 7200 + 300
            )
            self.assertEqual(recent_closed, [])

            # Confirmed historical Yahoo gap (>= max(2*tf, 7200)) must advance
            _, hist_closed = orch._filter_contiguous_candles(
                "WTI", "1h", wti_feed, last_proc=t0, obs_ts=t0 + 3600 + 7200
            )
            self.assertEqual([int(c.ts) for c in hist_closed], [t0 + 7200])

            # Non-Yahoo assets (XAU / BTC) must still defer regardless of gap age
            for non_yahoo in ("XAU", "BTC"):
                _, ny_closed = orch._filter_contiguous_candles(
                    non_yahoo, "1h", wti_feed, last_proc=t0, obs_ts=t0 + 86400 + 3600
                )
                self.assertEqual(ny_closed, [], msg=f"{non_yahoo} should defer missing bar")

    def test_h3_yahoo_trim_unpaired_shared_tail_allows_4h_when_1h_passed_holiday_gap(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tr = SignalOutcomeTracker(db_path=os.path.join(tmp_dir, "h3.db"), config=CONFIG)
            orch = IndicatorOrchestrator(outcome_tracker=tr)
            t_boundary = 1_794_787_200  # Mon 2026-11-16 00:00 UTC
            bars_1h_passed = [
                Candle(ts=1_794_607_200, open=30.0, high=30.5, low=29.5, close=30.2),
                Candle(ts=1_794_783_600, open=30.2, high=30.6, low=30.0, close=30.4),
                Candle(ts=1_794_790_800, open=30.4, high=30.8, low=30.1, close=30.6),
            ]
            bars_4h = [
                Candle(ts=t_boundary, open=30.0, high=30.6, low=29.5, close=30.4),
            ]

            synced_xag = orch._trim_unpaired_shared_tail(
                "XAG",
                {"1h": bars_1h_passed, "4h": bars_4h},
                anchor_by_tf={"1h": 1_794_607_200, "4h": 0},
            )
            self.assertEqual([int(c.ts) for c in synced_xag["4h"]], [t_boundary])
            self.assertEqual(
                [int(c.ts) for c in synced_xag["1h"]],
                [1_794_607_200, 1_794_783_600, 1_794_790_800],
            )

            # Contrast 1: XAG when 1h has NOT progressed past t_boundary must still block 4h
            synced_xag_wait = orch._trim_unpaired_shared_tail(
                "XAG",
                {"1h": bars_1h_passed[:2], "4h": bars_4h},
                anchor_by_tf={"1h": 1_794_607_200, "4h": 0},
            )
            self.assertEqual(synced_xag_wait["4h"], [])

            # Contrast 2: XAU (twelvedata, non-Yahoo) must still block unpaired 4h even when max(1h) > t_boundary
            synced_xau = orch._trim_unpaired_shared_tail(
                "XAU",
                {"1h": bars_1h_passed, "4h": bars_4h},
                anchor_by_tf={"1h": 1_794_607_200, "4h": 0},
            )
            self.assertEqual(synced_xau["4h"], [])
            self.assertEqual([int(c.ts) for c in synced_xau["1h"]], [1_794_607_200, 1_794_783_600])

    def test_h4_load_dotenv_bom_export_and_empty_env_override(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp_dir:
            env_path = os.path.join(tmp_dir, ".env")
            with open(env_path, "wb") as f:
                f.write('\ufeffexport OKX_DEMO_API_KEY="bom_key"\nEXECUTION_MODE=\'TESTNET\'\n'.encode("utf-8"))

            with patch.dict(
                os.environ,
                {"OKX_DEMO_API_KEY": "", "EXECUTION_MODE": "SHADOW"},
                clear=False,
            ):
                _load_dotenv(env_path)
                self.assertEqual(os.environ["OKX_DEMO_API_KEY"], "bom_key")
                self.assertEqual(os.environ["EXECUTION_MODE"], "SHADOW")


if __name__ == "__main__":
    unittest.main()



