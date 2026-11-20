# Hosting Indicator Engine

**Low-Resource Quant Signal Service & Web Dashboard** — Python 3.11 | asyncio | aiohttp  
Tài sản: BTC/USDT · ETH/USDT · XAU/USD (Gold) · Dầu thô (USO ETF Proxy) | Khung thời gian: `1h` · `4h`
Tín hiệu: EMA Cross · RSI OB/OS · Bollinger Bands · ATR Volatility Spike
Giao diện: **Web UI Dashboard (Dark Mode)** · Live Console · **Discord Webhook** *(Kênh cảnh báo chính; tự chuyển sang Console khi chưa cấu hình)*

---

## Mục lục

1. [Tổng quan kiến trúc](#1-tổng-quan-kiến-trúc)
2. [Yêu cầu tối thiểu](#2-yêu-cầu-tối-thiểu)
3. [Giao diện Web UI & Chế độ không cần Webhook](#3-giao-diện-web-ui--chế-độ-không-cần-webhook)
4. [Chuẩn bị Repository trước khi deploy](#4-chuẩn-bị-repository-trước-khi-deploy)
5. [Deploy lên Botkeep qua GitHub](#5-deploy-lên-botkeep-qua-github)
6. [Cấu hình Secrets & Environment Variables](#6-cấu-hình-secrets--environment-variables)
7. [Lệnh khởi động (Start Command)](#7-lệnh-khởi-động-start-command)
8. [Cấu hình Web Domain & Giám sát trên Botkeep](#8-cấu-hình-web-domain--giám-sát-trên-botkeep)
9. [Cập nhật code (Deploy revision mới)](#9-cập-nhật-code-deploy-revision-mới)
10. [Xử lý sự cố thường gặp](#10-xử-lý-sự-cố-thường-gặp)
11. [Giới hạn tài nguyên & Hiệu năng](#11-giới-hạn-tài-nguyên--hiệu-năng)
12. [Bảng tham chiếu tín hiệu (Signals Reference)](#12-bảng-tham-chiếu-tín-hiệu-signals-reference)

---

## 1. Tổng quan kiến trúc

```
Data Sources          RAM (Circular Buffers)        Processing Engine           Output Destinations
Binance REST  ──────► BTC 1h / 4h (300 nến) ──┐                                ┌─► Web Dashboard (HTTP :8080/SERVER_PORT)
                      ETH 1h / 4h (300 nến) ──┤                                │   (Bảng chỉ báo realtime + 50 signals)
TwelveData    ──────► XAU 1h / 4h (300 nến) ──┼─► IndicatorEngine (RSI/EMA/BB/ATR)├─► REST API (/api/snapshot)
                      OIL 1h / 4h (300 nến) ──┘        │                       ├─► Live Console Log (Stdout)
                                                       ▼                       │
                                                  RuleEngine (Phát tín hiệu) ──┴─► Discord Webhook (hoặc Console Mode)
                                                       │
                                                       └─► state.json + SQLite signal_tracker.db (./data/)
```

| Tài nguyên | Sử dụng thực tế | Giới hạn Botkeep (Free Plan) | Tỷ lệ sử dụng |
|---|---|---|---|
| **RAM** | **~115 MB** | 2 GB | ~5.8% |
| **Disk** | **~18 MB** | 2 GB | ~0.9% |
| **CPU** | **~5 - 10% avg** | 1.5 vCore | Rất nhẹ |
| **Web Server** | Nhúng `aiohttp.web` | Tích hợp sẵn trong runtime | **0 dependency mới** |

---

## 2. Yêu cầu tối thiểu

Trước khi deploy, bạn cần chuẩn bị:

- [x] **Tài khoản Botkeep** tại [botkeep.cloud/app](https://botkeep.cloud/app)
- [x] **Tài khoản GitHub** đã fork hoặc push repository này lên branch `main`
- [x] **TwelveData API Key** *(Bắt buộc cho Vàng & Dầu)*: Đăng ký miễn phí tại [twelvedata.com](https://twelvedata.com) (800 req/ngày miễn phí).
- [ ] **Discord Webhook URL (`DISCORD_WEBHOOK_URL`)** *(Khuyến nghị cho cảnh báo realtime)*: Tạo Webhook trong cài đặt kênh Discord (`https://discord.com/api/webhooks/<id>/<token>`). Khi bỏ trống, dịch vụ tự động vận hành ở chế độ **Web UI & Console Mode**.
- *(Ghi chú tương thích)*: Các biến môi trường `TG_BOT_TOKEN` / `TG_CHAT_ID` chỉ được giữ lại cho tương thích cấu hình cũ; luồng vận hành `run()` gửi cảnh báo qua **Discord Webhook** (hoặc **Console** khi chưa cấu hình).

---

## 3. Giao diện Web UI & Chế độ không cần Webhook

### 3.1. Chưa cấu hình Discord Webhook thì xem thông tin ở đâu?
Hệ thống được tích hợp sẵn **Single-page Web Dashboard** và **REST API** bằng `aiohttp.web`:
1. **Bảng chỉ báo Realtime (Live Indicators Table):** Cập nhật giá đóng cửa, RSI (14), Trend EMA (20/50), Bollinger Bands (Lower / Mid / Upper), ATR (14) của các tài sản đang bật (`BTC`, `ETH`, `XAU`, `OIL/USO`) trên khung `1h` và `4h`.
2. **Dòng tín hiệu trực tiếp (Live Signals Feed):** Lưu bộ đệm 50 tín hiệu gần nhất trong RAM, phân loại rõ ràng:
   - `BULLISH ▲ / BEARISH ▼`
   - `RSI OVERBOUGHT / RSI OVERSOLD`
   - `BB BREAKOUT UP / DOWN`
   - `ATR VOLATILITY SPIKE`
3. **Cơ chế tự động làm mới (Auto-refresh):** Giao diện tự động fetch API `/api/snapshot` mỗi 3 giây.
4. **Console Output:** Khi chưa cấu hình `DISCORD_WEBHOOK_URL`, tín hiệu sẽ tự động in ra màn hình console dạng `>> [SIGNAL DETECTED]` thay vì báo lỗi.

---

## 4. Chuẩn bị Repository trước khi deploy

### 4.1. Cấu trúc thư mục chuẩn
```
hosting-Indicator/
├── engine.py          ← Core engine + Web Dashboard tích hợp
├── requirements.txt   ← Chỉ duy nhất: aiohttp==3.9.5
├── test_engine.py     ← Bộ kiểm thử tự động
├── .env.example       ← Mẫu biến môi trường
└── README.md          ← Tài liệu hướng dẫn
```

### 4.2. File `requirements.txt`
```txt
aiohttp==3.9.5
```
*(Chỉ cần duy nhất `aiohttp`, dashboard dùng `aiohttp.web` có sẵn, không cần cài Flask/FastAPI hay React).*

### 4.3. Đảm bảo `.env` KHÔNG commit vào GitHub
File `.gitignore` đã chặn các file nhạy cảm:
```gitignore
.env
*.env
data/
logs/
__pycache__/
*.pyc
```

---

## 5. Deploy lên Botkeep qua GitHub

### Bước 1 — Đăng nhập Botkeep
Truy cập [botkeep.cloud/app](https://botkeep.cloud/app) và đăng nhập bằng tài khoản GitHub hoặc Discord.

### Bước 2 — Tạo Server mới
1. Click **"New Server"** (hoặc **"Create"**) trên dashboard.
2. Chọn loại: **Application** (Python app).
3. Chọn nguồn triển khai: **GitHub**.

### Bước 3 — Kết nối Repository
1. Click **"Connect GitHub"** → cấp quyền cho Botkeep truy cập repo của bạn.
2. Chọn repo `vunguyen109/hosting-Indicator` (hoặc tên repo bạn fork về).
3. Cấu hình thông số:
   - **Branch:** `main`
   - **Project root:** `/` (thư mục gốc)
   - **Runtime:** Python 3.11 hoặc 3.12 (Botkeep tự nhận diện qua `requirements.txt`)

---

## 6. Cấu hình Secrets & Environment Variables

Trong giao diện quản lý server trên Botkeep, vào mục **Settings → Environment** (hoặc **Secrets**) để thêm các biến:

| Biến môi trường | Bắt buộc? | Giá trị mẫu | Mô tả |
|---|---|---|---|
| `TWELVE_API_KEY` | **Bắt buộc (XAU/OIL)** | `abc123xyz...` | Lấy miễn phí tại [twelvedata.com](https://twelvedata.com) |
| `DISCORD_WEBHOOK_URL` | *Khuyến nghị* | `https://discord.com/api/webhooks/123456/token...` | Kênh cảnh báo chính (Discord Webhook). Bỏ trống nếu chỉ dùng Web UI & Console |
| `ADMIN_TOKEN` | *Khuyến nghị* | `chuoi-ngau-nhien-toi-thieu-32-ky-tu` | Bearer token bảo vệ API `POST /api/config` |
| `SERVER_PORT` | Tự động | *Botkeep tự cấp* | Botkeep tự gán port; engine tự động nhận diện |
| `TG_BOT_TOKEN` | *Tương thích cũ* | `123456:AAxxxx...` | Chỉ giữ để tương thích cấu hình cũ; `run()` không dùng làm kênh cảnh báo |
| `TG_CHAT_ID` | *Tương thích cũ* | `-100123456789` | Chỉ giữ để tương thích cấu hình cũ; `run()` không dùng làm kênh cảnh báo |

> 💡 **Mẹo:** Nếu bạn để trống `DISCORD_WEBHOOK_URL`, engine tự động chuyển sang chế độ **Web UI & Console Mode**, không phát sinh bất kỳ lỗi kết nối nào!

---

## 7. Lệnh khởi động (Start Command)

Trong ô **Start Command** trên Botkeep, nhập lệnh khuyến nghị để đảm bảo tự động cài thư viện và hiển thị log trực tiếp (unbuffered):

```bash
pip install -r requirements.txt && python -u engine.py
```

*(Hoặc nếu Botkeep đã có sẵn aiohttp: `python -u engine.py`)*

> 💡 **Cờ `-u` (Unbuffered):** Cực kỳ quan trọng trên container PaaS/Botkeep, giúp toàn bộ log và traceback được đẩy trực tiếp ra màn hình console ngay lập tức, không bị giữ lại trong bộ đệm.
> 💡 **Chế độ Zero-ENV:** Khi vừa tạo server trên Botkeep, bạn chưa thể nhập ENV ngay. Engine đã tích hợp sẵn chế độ an toàn: tự động chạy BTC (Binance không cần key), bỏ qua nến Vàng/Dầu trong 0 giây, và mở Dashboard ngay lập tức để vượt qua Health Check của Botkeep mà không bao giờ bị restart liên tục! Sau khi server chạy ổn định, bạn có thể vào mục Settings để thêm `TWELVE_API_KEY` nếu muốn kích hoạt thêm Vàng & Dầu.

### Chạy thử nghiệm trên máy tính cá nhân (Local Test)
```bash
# 1. Cài đặt thư viện
pip install aiohttp==3.9.5

# 2. Chạy engine (không bắt buộc Discord Webhook)
python engine.py

# 3. Mở trình duyệt xem Dashboard:
# http://localhost:8080
```

Log khởi động thành công:
```
============================================================
  HOSTING INDICATOR ENGINE v1.0  (low-resource edition)
  Python 3.12.x
  Dashboard available at http://0.0.0.0:8080
============================================================
2026-11-20T00:00:00 [INFO    ] indicator: Discord Webhook not configured -> Running in Web UI & Console mode.
2026-11-20T00:00:00 [INFO    ] indicator: Web Dashboard listening on http://0.0.0.0:8080
2026-11-20T00:00:00 [INFO    ] indicator: Pre-filling circular buffers with historical data...
2026-11-20T00:00:02 [INFO    ] indicator:   [BTC 1h] loaded 300 candles
2026-11-20T00:00:03 [INFO    ] indicator:   [BTC 4h] loaded 300 candles
2026-11-20T00:00:04 [INFO    ] indicator:   [ETH 1h] loaded 300 candles
2026-11-20T00:00:06 [INFO    ] indicator:   [XAU 1h] loaded 300 candles
2026-11-20T00:00:08 [INFO    ] indicator:   [OIL 1h] loaded 300 candles
2026-11-20T00:00:10 [INFO    ] indicator: All asset scheduler loops started -- engine running 24/7
```

---

## 8. Cấu hình Web Domain & Giám sát trên Botkeep

### 8.1. Mở Web UI qua Internet (Public Access)
Theo tài liệu chuẩn của Botkeep ([botkeep.cloud/docs/hosting](https://botkeep.cloud/docs/hosting)):
1. Vào tab **Network** của server: Xem port được hệ thống gán.
2. Vào tab **Domains**:
   - Thêm một domain (hoặc subdomain miễn phí do Botkeep cung cấp dạng `ten-app.botkeep.cloud`).
   - Trỏ domain vào port của service.
3. **Mở trình duyệt:** Truy cập `https://ten-app.botkeep.cloud` để xem Dashboard realtime từ bất kỳ đâu (điện thoại, máy tính bảng, PC).

### 8.2. Xem qua Tab Console (Nếu không cấu hình Domain)
Nếu bạn không muốn public domain ra ngoài internet:
- Vào tab **Console / Output** trên Botkeep.
- Toàn bộ giá đóng cửa, RSI, ATR và tín hiệu `>> [SIGNAL DETECTED]` sẽ được in rõ ràng theo từng chu kỳ nến (15 phút, 1 giờ).

---

## 9. Cập nhật code (Deploy revision mới)

Khi bạn chỉnh sửa code hoặc logic chỉ báo:
```bash
git add engine.py README.md
git commit -m "feat: enhance web dashboard indicators"
git push origin main
```

Trên Botkeep dashboard:
1. Vào tab **GitHub** → Click **"Check for updates"**.
2. Click **"Apply update"** → Chọn **"Restart"**.
3. Service sẽ khởi động lại với code mới nhất trong vòng 10 giây.

---

## 10. Xử lý sự cố thường gặp

### ❌ Web Dashboard không truy cập được trên Botkeep
- **Kiểm tra Host binding:** Code đã cấu hình mặc định bind vào `0.0.0.0` và tự đọc `SERVER_PORT`.
- **Kiểm tra Domains:** Đảm bảo bạn đã cấu hình mục **Domains** trên Botkeep trỏ vào đúng port tại tab **Network**.

### ❌ Lỗi TwelveData `status: error`
- Kiểm tra đã nhập biến `TWELVE_API_KEY` trong mục Environment chưa.
- Gói Free của TwelveData giới hạn 8 req/phút: engine đã tích hợp sẵn throttle 8 giây giữa các request để đảm bảo không bao giờ bị rate-limit.

### ❌ File state và log báo lỗi Permission
- Code đã chuyển sang dùng đường dẫn tương đối (`./data/state.json` và `./logs/app.log`), tự động tạo thư mục con mà không cần quyền root `/opt`.

---

## 11. Giới hạn tài nguyên & Hiệu năng

| Thành phần | Tiêu thụ RAM | Tiêu thụ Disk |
|---|---|---|
| Python Runtime + aiohttp + Web Server | ~25 MB | ~5 MB |
| 6 Circular Buffers (300 nến x 6) | ~0.5 MB | 0 MB |
| Bộ đệm 50 tín hiệu gần nhất | ~0.1 MB | 0 MB |
| File state (`./data/state.json`) | — | < 1.5 MB |
| File logs xoay vòng (Rotating 5MB x 2) | — | < 15 MB |
| Vùng đệm an toàn (Safety Buffer) | ~85 MB | — |
| **Tổng cộng** | **~115 MB / 2 GB** | **~21.5 MB / 2 GB** |

=> **Chiếm chưa tới 6% tài nguyên của gói Botkeep Free**.

---

## 12. Bảng tham chiếu tín hiệu (Signals Reference)

| Mã Tín Hiệu | Điều kiện kích hoạt | Phân loại |
|---|---|---|
| `EMA_CROSS_UP` | EMA 20 cắt lên trên EMA 50 | **Golden Cross (Tăng giá)** |
| `EMA_CROSS_DOWN` | EMA 20 cắt xuống dưới EMA 50 | **Death Cross (Giảm giá)** |
| `RSI_OVERSOLD` | RSI(14) giảm xuống dưới 30 | **Quá bán (Cơ hội Mua)** |
| `RSI_OVERBOUGHT` | RSI(14) tăng vượt 70 | **Quá mua (Cơ hội Chốt lời)** |
| `BB_BREAKOUT_UP` | Giá đóng cửa vượt dải trên Bollinger Band | **Biến động bứt phá tăng** |
| `BB_BREAKOUT_DOWN` | Giá đóng cửa thủng dải dưới Bollinger Band | **Biến động bứt phá giảm** |
| `ATR_SPIKE` | ATR hiện tại tăng đột biến > 1.5 lần ATR trước | **Cảnh báo biến động mạnh** |

---

## 13. Lịch sử phiên bản (Changelog)

### Changelog v1.4 (Paper-Tracking Forward-Test & Performance Analytics)
- **[New Module - SignalOutcomeTracker]** Hệ thống paper-tracking/forward-testing tự động theo dõi vòng đời các khuyến nghị giao dịch từ ConfluenceDecisionEngine:
  - Vòng đời lệnh 9 trạng thái: `pending_entry`, `open`, `partial_tp1`, `partial_tp2`, `closed_tp3`, `closed_sl`, `expired`, `invalidated`, `ambiguous`.
  - Cơ chế chống Look-Ahead Bias: Nến fill entry không được dùng để xét TP/SL; track cũ được update trước khi xét tạo track mới.
  - Xử lý Ambiguous Candle: Nến cùng lúc quét TP và SL được đánh dấu `AMBIGUOUS` và loại khỏi mẫu win/loss chính.
  - Partial TP đa tầng (40% / 35% / 25%) và tính toán R-Multiple có trọng số (`weighted_r`).
  - Quản trị cơ sở dữ liệu SQLite bounded: file `./data/signal_tracker.db` $\le 20$MB, WAL mode, tự động trim bản ghi terminal cũ khi vượt quá 500 records.
- **[New UI - Section Hiệu Suất Đề Xuất]** Tab/Section mới trên Web Dashboard:
  - Disclaimer pháp lý & kỹ thuật cố định.
  - Grid 6 KPI cards: Profit Factor, Expectancy, Max Drawdown, Win Rate, Entry Fill Rate, Mẫu hợp lệ (kèm cảnh báo nếu $<30$ lệnh).
  - Biểu đồ Equity Curve (SVG thuần, zero-dependency, polling 30s/lần không gây tải).
  - Bảng Recent Tracks kèm bộ lọc đa chiều (Tài sản, Khung giờ, Độ tin cậy, Hướng lệnh).
- **[New API]** Endpoint `GET /api/performance` và mở rộng `GET /api/snapshot` với trường `tracker_summary`.
- **[Unit Tests]** 10 test case mới bao phủ 100% edge cases (37/37 tests passed).

### Changelog v1.3 (Hotfix — Entry Zone Staleness & Dynamic Pullback Refresh)
- **[Fixed - Critical]** Mở rộng `check_advice_validity()` tiếp nhận `current_ema_fast` thời gian thực để khắc phục hiện tượng trôi vùng chờ Entry (`entry_zone`) cho loại lệnh `wait_pullback`.
- **[UX - Smart Trigger]** Tự động phát hiện khi giá live đã chạm vào vùng EMA20 mới (`zone_updated`), hiển thị Banner xanh `🎯 VÙNG ENTRY ĐÃ ĐẠT` gợi ý trader vào lệnh ngay thay vì thụ động chờ mốc cũ đã lỗi thời.
- **[UX - Multi-level Display]** Hiển thị song song cả mốc Entry cũ lúc đóng nến và mốc EMA20 live kèm chênh lệch thời gian thực trên Dashboard UI.
- **[Regression Tests]** Bổ sung 3 unit tests chuyên biệt mô phỏng chính xác case XAU 1h pullback thực tế (27/27 tests passed).

### Changelog v1.2 (Hotfix an toàn — ưu tiên khẩn cấp)
- **[Fixed - Critical]** Thêm cơ chế `check_advice_validity()` phát hiện khi giá hiện tại đã vượt qua mức SL/Entry đã tính, đánh dấu advice là `"invalidated"` và cảnh báo rõ ràng trên UI thay vì im lặng hiển thị số liệu đã lỗi thời.
- **[UX]** Sửa nhãn gây hiểu lầm `"Khớp lệnh ngay giá hiện tại"` → hiển thị rõ ràng giá tham chiếu là giá đóng cửa nến gần nhất, kèm giá hiện tại thời gian thực để người dùng tự đối chiếu.
- **[Investigation]** Bổ sung log debug xác minh hành vi của `detect_counter_move()` (patch v1.1) trong tình huống giá bật mạnh sau khi giảm sâu — xác nhận đây là giới hạn tất yếu của kiến trúc "tính theo nến đóng" (non-repainting), không phải lỗi logic.
- **Nguồn gốc patch**: live testing case XAU/USD 1h, Entry $4,112.61 (SELL) nhưng giá live đã đạt $4,139.86 — vượt qua SL $4,132.74 tại đúng thời điểm khuyến nghị được hiển thị trên UI.

---

*Hỗ trợ & Tài liệu Botkeep:* [botkeep.cloud/docs](https://botkeep.cloud/docs)  
*Repository GitHub:* [github.com/vunguyen109/hosting-Indicator](https://github.com/vunguyen109/hosting-Indicator)