# 🐾 Claw Trading Bot

**Disiplinli, risk odaklı, LLM destekli otomatik trading ajanı.**
Alpaca **paper trading** ortamında çalışır — teknik indikatörlerle sinyal üretir, risk kurallarından geçirir, LLM katmanına son bir "kapı bekçisi" kontrolü yaptırır ve her kararı gerekçesiyle birlikte kaydeder.

```
╔═══════════════════════════════════════════════════╗
║  🐾 CLAW TRADING BOT v3.0                         ║
║  5 Indicators + Sentiment + Agent Reasoning       ║
║  Alpaca Paper Trading                             ║
╚═══════════════════════════════════════════════════╝
```

> [!WARNING]
> **Bu bir eğitim/araştırma projesidir. Yatırım tavsiyesi değildir.**
> Varsayılan olarak yalnızca Alpaca **paper trading** (sanal para) hesabına bağlanır. Gerçek para ile çalıştırmak tamamen sizin sorumluluğunuzdadır; algoritmik alım-satım sermayenizin tamamını kaybetmenize yol açabilir. Kod "olduğu gibi", hiçbir garanti verilmeden sunulur.

---

## Ne yapar?

Her döngüde şu hattı işletir:

```
Sembol taraması (43 hisse)
        ↓
5 teknik indikatör → ağırlıklı skor  (SMA / RSI / MACD / Bollinger / VWAP)
        ↓
Piyasa rejimi filtresi  (SPY 200 günlük SMA'nın altındaysa alım yok)
        ↓
Maliyet tavanı: en güçlü 5 sinyal LLM katmanına gider
        ↓
Kapı bekçisi (Claude)  → PROCEED / VETO  + güven skoru
        ↓
Risk yöneticisi  (pozisyon boyutu, sektör limiti, günlük zarar limiti)
        ↓
Emir + otomatik stop-loss / take-profit
        ↓
SQLite kaydı + trading_journal.md + Telegram bildirimi
```

## Öne çıkan özellikler

| Özellik | Açıklama |
|---|---|
| **5 indikatörlü sinyal skoru** | SMA crossover, RSI, MACD, Bollinger, VWAP — her biri ağırlıklı oy verir (`signal_weights`) |
| **LLM kapı bekçisi** | Yalnızca aksiyonlu sinyaller için tek Claude çağrısı: haberlerde kırmızı bayrak (dava, regülasyon, muhasebe, guidance) varsa işlemi veto eder |
| **Sentiment analizi** | Finnhub haber başlıkları + Claude ile sembol bazlı duyarlılık, 15 dk cache |
| **Temel veri filtresi** | Bilanço takvimi: açıklamadan önceki 3 gün yeni pozisyon açılmaz, açık pozisyonlar bilanço öncesi kapatılır |
| **Risk yöneticisi** | İşlem başına %0.5 risk, pozisyon başına maks %10, %3 stop / %6 hedef, günlük %5 zarar limiti |
| **Sektör yoğunlaşma limiti** | Aynı sektörde en fazla 2 pozisyon — tek bir şoka aşırı maruz kalmayı önler |
| **Pozisyon rotasyonu** | Belirgin biçimde daha güçlü bir aday çıkarsa (min. 0.30 skor avantajı) zayıf pozisyonla takas eder |
| **Zaman stopu** | 20 gün boyunca %1'den az ilerleme kaydeden pozisyon kapatılır — sermaye ölü işlemde bekletilmez |
| **Telegram kill switch** | Telefondan `/durdur`, `/hepsinikapat` ile bot anında durdurulabilir |
| **Backtest motoru** | Aynı strateji mantığı geçmiş veride, slippage ve benchmark karşılaştırmasıyla ölçülür |
| **Şeffaf kayıt** | Her karar gerekçesiyle `logs/trading_journal.md` ve SQLite'a yazılır |

### Maliyet notu

LLM katmanı başlangıçta her sembol için çoklu-ajan tartışması (Bull/Bear + Fon Yöneticisi) çalıştırıyordu — aylık ~$25. Katman, yalnızca aksiyonlu sinyaller için tek çağrılık bir kapı bekçisine indirildi: **~$0.54/ay**. Çoklu-ajan modu kodda duruyor, `agents.mode` ile açılabilir.

---

## Kurulum

**Gereksinim:** Python 3.10+

```bash
git clone https://github.com/feozkefe/whiskerops-tradingbot.git
```

```bash
cd whiskerops-tradingbot && pip install -r requirements.txt
```

API anahtarlarınızı ayarlayın:

```bash
cp .env.example .env
```

`.env` dosyasını doldurun (bu dosya git tarafından **takip edilmez**):

```ini
ALPACA_API_KEY=        # https://app.alpaca.markets/paper/dashboard/overview
ALPACA_SECRET_KEY=
FINNHUB_API_KEY=       # https://finnhub.io/dashboard
ANTHROPIC_API_KEY=     # https://console.anthropic.com/settings/keys
TELEGRAM_BOT_TOKEN=    # @BotFather
TELEGRAM_CHAT_ID=      # boş bırakılırsa otomatik algılanmaya çalışılır
```

> `config/settings.json` yalnızca `${DEGISKEN}` yer tutucuları içerir ve git'te takip edilir. Gerçek anahtarlar sadece `.env` içinde durur.

Alpaca dışındaki servisler isteğe bağlıdır — Finnhub, Anthropic veya Telegram anahtarı verilmezse ilgili katman kendini kapatır, bot teknik sinyallerle çalışmaya devam eder.

---

## Kullanım

Sürekli mod (piyasa açıkken, `check_interval_seconds` aralığıyla):

```bash
python main.py
```

Tek seferlik tarama:

```bash
python main.py --once
```

Hesap durumu (bakiye, açık pozisyonlar, günlük P&L):

```bash
python main.py --status
```

Gerçekleşen işlemlerin performans raporu:

```bash
python main.py --report
```

### Backtest

```bash
python backtest.py --days 365 --benchmark SPY
```

Parametre taraması için:

```bash
python backtest.py --days 730 --timeframe 1Day --stop 3 --target 6 --max-positions 5 --label "baseline"
```

Kullanılabilir bayraklar: `--days`, `--timeframe`, `--initial-equity`, `--slippage-bps`, `--no-regime`, `--benchmark`, `--end`, `--stop`, `--target`, `--max-positions`, `--symbols`, `--position-pct`, `--threshold`, `--trend-filter`, `--label`.

### Telegram komutları

| Komut | Etki |
|---|---|
| `/durum` | Bakiye, açık pozisyonlar, bot durumu |
| `/durdur` | Yeni pozisyon açmayı durdurur (çıkışlar ve koruma emirleri çalışmaya devam eder) |
| `/devam` | Duraklatmayı kaldırır |
| `/hepsinikapat` | Tüm pozisyonları kapatır ve botu duraklatır |
| `/rapor` | Gerçekleşen işlem performansı |
| `/yardim` | Komut listesi |

---

## Proje yapısı

```
├── main.py                  # Döngü orkestrasyonu, CLI, Telegram komut işleme
├── backtest.py              # Geçmiş veri üzerinde strateji ölçümü
├── config/
│   ├── settings.json        # Tüm parametreler (anahtarlar ${YERTUTUCU})
│   └── soul.md              # Stratejinin ve kuralların insan-okur tanımı
├── skills/
│   ├── market_data.py       # Alpaca bar verisi + 5 indikatör + skorlama
│   ├── execution.py         # Emir iletimi, pozisyon/koruma yönetimi
│   ├── risk_manager.py      # Pozisyon boyutu, limitler, günlük zarar kontrolü
│   ├── agents.py            # LLM katmanı: kapı bekçisi + çoklu-ajan modu
│   ├── sentiment.py         # Haber başlığı duyarlılık analizi
│   ├── fundamentals.py      # Bilanço takvimi ve temel metrikler (Finnhub)
│   ├── notifier.py          # Telegram bildirim + komut arayüzü
│   └── store.py             # SQLite kayıt katmanı
└── logs/
    └── trading_journal.md   # Her kararın gerekçeli kaydı
```

`logs/bot.log` ve `logs/claw.db` çalışma anında üretilir ve versiyonlanmaz.

## Yapılandırma

Tüm davranış `config/settings.json` üzerinden ayarlanır. Sık dokunulan bölümler:

- **`trading`** — takip edilen semboller, zaman dilimi, döngü aralığı, LLM'e giden maks. aday sayısı
- **`indicators`** — SMA/RSI/MACD/Bollinger periyotları, sinyal eşiği, trend filtresi
- **`risk`** — işlem başına risk, maks. pozisyon büyüklüğü, stop/hedef yüzdeleri, günlük zarar limiti
- **`signal_weights`** — beş indikatörün skora katkı ağırlıkları (toplam 1.0)
- **`rotation` / `time_stop`** — pozisyon takası ve zaman stopu kuralları
- **`market_regime`** — SPY 200 SMA rejim filtresi
- **`agents`** — LLM modu (`single` / çoklu-ajan), model seçimi, cache süresi

## Prensipler

Projenin tasarım felsefesi `config/soul.md` dosyasında:

1. **Sermayeyi koru** — kâr ikinci öncelik, zarar etmemek birinci.
2. **Disiplini bozma** — kurallar duygulara göre değişmez.
3. **Şeffaf ol** — her karar gerekçesiyle kayıt altına alınır.
4. **Basit tut** — karmaşık stratejiler yerine test edilmiş, güvenilir sinyaller.

## Lisans

[MIT](LICENSE) © 2026 Feyza Özkefe
