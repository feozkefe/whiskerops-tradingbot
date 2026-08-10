"""
skills/market_data.py — Piyasa Verisi ve Teknik Analiz Modülü

Alpaca Data API üzerinden:
- Geçmiş bar verisi (OHLCV) çekme
- SMA (Simple Moving Average) hesaplama
- RSI (Relative Strength Index) hesaplama
- Alım/Satım sinyali üretme
"""

import requests
import pandas as pd
import numpy as np
import logging
from datetime import datetime, timedelta

logger = logging.getLogger("claw.market_data")


class MarketDataFetcher:
    """Alpaca'dan piyasa verisi çeker ve teknik analiz sinyalleri üretir."""

    # Alpaca çoklu-sembol uç noktası tek istekte bu kadar sembol kabul eder.
    MAX_SYMBOLS_PER_REQUEST = 200

    def __init__(self, config: dict):
        alpaca_cfg = config["alpaca"]
        self.data_url = alpaca_cfg.get("data_url", "https://data.alpaca.markets/v2")
        self.headers = {
            "APCA-API-KEY-ID": alpaca_cfg["api_key"],
            "APCA-API-SECRET-KEY": alpaca_cfg["secret_key"],
        }
        self.indicators_cfg = config["indicators"]
        self.trading_cfg = config["trading"]
        self.signal_weights_cfg = config.get("signal_weights", {})
        self.market_regime_cfg = config.get("market_regime", {})

    # ─── Veri Çekme ────────────────────────────────────────────────────

    def get_bars(self, symbol: str, timeframe: str = None, lookback_days: int = None) -> pd.DataFrame:
        """
        Alpaca'dan geçmiş bar verisi çeker.

        Args:
            symbol: Hisse senedi sembolü
            timeframe: Bar periyodu (ör: "1Hour", "1Day")
            lookback_days: Kaç günlük veri çekileceği

        Returns:
            OHLCV DataFrame (columns: open, high, low, close, volume)
        """
        timeframe = timeframe or self.trading_cfg["timeframe"]
        lookback_days = lookback_days or self.trading_cfg["lookback_days"]

        # Ücretsiz planda son 15 dk verisi kısıtlı — 20 dk geriye çekiyoruz
        end = datetime.utcnow() - timedelta(minutes=20)
        start = end - timedelta(days=lookback_days)

        url = f"{self.data_url}/stocks/{symbol}/bars"
        params = {
            "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "timeframe": timeframe,
            "limit": 1000,
            "adjustment": "split",  # Hisse bölünmelerine göre düzelt
            "feed": "iex",  # Ücretsiz plan için IEX feed kullan
        }

        resp = requests.get(url, headers=self.headers, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        df = self._bars_to_df(data.get("bars", []))
        if df.empty:
            logger.warning(f"⚠️ {symbol} için bar verisi bulunamadı!")
            return df

        logger.info(f"📈 {symbol}: {len(df)} bar çekildi ({df['timestamp'].iloc[0]} → {df['timestamp'].iloc[-1]})")
        return df

    def _bars_to_df(self, bars: list) -> pd.DataFrame:
        """Alpaca bar listesini normalize edilmiş OHLCV DataFrame'e çevirir."""
        if not bars:
            return pd.DataFrame()

        df = pd.DataFrame(bars)
        df = df.rename(columns={
            "t": "timestamp",
            "o": "open",
            "h": "high",
            "l": "low",
            "c": "close",
            "v": "volume",
        })

        # Sadece gerekli sütunları tut
        df = df[["timestamp", "open", "high", "low", "close", "volume"]]
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df = df.sort_values("timestamp").reset_index(drop=True)
        return df

    def get_bars_multi(
        self,
        symbols: list[str],
        timeframe: str = None,
        lookback_days: int = None,
        end_date: str = None,
    ) -> dict[str, pd.DataFrame]:
        """
        Birden fazla sembolün bar verisini tek uç noktadan toplu çeker.

        Sembol başına ayrı istek atmak yerine Alpaca'nın çoklu-sembol
        uç noktasını kullanır: 40 sembol için 40 istek yerine 1 istek.

        Args:
            symbols: Sembol listesi
            timeframe: Bar periyodu (ör: "1Hour")
            lookback_days: Kaç günlük veri

        Returns:
            {sembol: OHLCV DataFrame}. Veri dönmeyen semboller sözlükte yer almaz.
        """
        if not symbols:
            return {}

        timeframe = timeframe or self.trading_cfg["timeframe"]
        lookback_days = lookback_days or self.trading_cfg["lookback_days"]

        # Ücretsiz planda son 15 dk verisi kısıtlı — 20 dk geriye çekiyoruz.
        # end_date verilirse pencere oraya kaydırılır (geçmiş dönem testleri).
        if end_date:
            end = datetime.strptime(end_date, "%Y-%m-%d")
        else:
            end = datetime.utcnow() - timedelta(minutes=20)
        start = end - timedelta(days=lookback_days)

        url = f"{self.data_url}/stocks/bars"
        raw: dict[str, list] = {}

        for i in range(0, len(symbols), self.MAX_SYMBOLS_PER_REQUEST):
            chunk = symbols[i:i + self.MAX_SYMBOLS_PER_REQUEST]
            page_token = None

            # Alpaca sembol başına değil toplam bar sayısına göre sayfalar,
            # bu yüzden next_page_token bitene kadar dönmek gerekir.
            while True:
                params = {
                    "symbols": ",".join(chunk),
                    "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "timeframe": timeframe,
                    "limit": 10000,
                    "adjustment": "split",
                    "feed": "iex",
                }
                if page_token:
                    params["page_token"] = page_token

                resp = requests.get(url, headers=self.headers, params=params, timeout=30)
                resp.raise_for_status()
                data = resp.json()

                for sym, bars in (data.get("bars") or {}).items():
                    raw.setdefault(sym, []).extend(bars)

                page_token = data.get("next_page_token")
                if not page_token:
                    break

        result = {sym: self._bars_to_df(bars) for sym, bars in raw.items()}
        result = {sym: df for sym, df in result.items() if not df.empty}

        missing = [s for s in symbols if s not in result]
        logger.info(
            f"📈 Toplu veri: {len(result)}/{len(symbols)} sembol çekildi"
            + (f" | veri yok: {', '.join(missing[:10])}" if missing else "")
        )
        return result

    # ─── Teknik İndikatörler ───────────────────────────────────────────

    def calculate_sma(self, series: pd.Series, period: int) -> pd.Series:
        """Simple Moving Average hesaplar."""
        return series.rolling(window=period, min_periods=period).mean()

    def calculate_rsi(self, series: pd.Series, period: int = None) -> pd.Series:
        """
        Relative Strength Index hesaplar.

        RSI = 100 - (100 / (1 + RS))
        RS = ortalama_kazanç / ortalama_kayıp
        """
        period = period or self.indicators_cfg["rsi_period"]
        delta = series.diff()

        gain = delta.where(delta > 0, 0.0)
        loss = (-delta).where(delta < 0, 0.0)

        avg_gain = gain.rolling(window=period, min_periods=period).mean()
        avg_loss = loss.rolling(window=period, min_periods=period).mean()

        # Wilder's smoothing (EMA tarzı)
        for i in range(period, len(series)):
            avg_gain.iloc[i] = (avg_gain.iloc[i - 1] * (period - 1) + gain.iloc[i]) / period
            avg_loss.iloc[i] = (avg_loss.iloc[i - 1] * (period - 1) + loss.iloc[i]) / period

        rs = avg_gain / avg_loss
        rsi = 100 - (100 / (1 + rs))
        return rsi

    def calculate_ema(self, series: pd.Series, period: int) -> pd.Series:
        """Exponential Moving Average hesaplar."""
        return series.ewm(span=period, adjust=False).mean()

    def calculate_macd(self, series: pd.Series, fast: int, slow: int, signal: int):
        """
        MACD hesaplar.
        MACD Line = EMA(fast) - EMA(slow)
        Signal Line = EMA(signal) of MACD Line
        Histogram = MACD Line - Signal Line
        """
        macd_line = self.calculate_ema(series, fast) - self.calculate_ema(series, slow)
        signal_line = self.calculate_ema(macd_line, signal)
        histogram = macd_line - signal_line
        return macd_line, signal_line, histogram

    def calculate_bollinger_bands(self, series: pd.Series, period: int, std_dev: float):
        """Bollinger Bands ve %B hesaplar."""
        middle_band = series.rolling(window=period, min_periods=period).mean()
        std = series.rolling(window=period, min_periods=period).std()
        upper_band = middle_band + (std_dev * std)
        lower_band = middle_band - (std_dev * std)
        pct_b = (series - lower_band) / (upper_band - lower_band)
        return upper_band, middle_band, lower_band, pct_b

    def calculate_vwap(self, df: pd.DataFrame) -> pd.Series:
        """Volume Weighted Average Price hesaplar."""
        typical_price = (df['high'] + df['low'] + df['close']) / 3
        cum_vol_price = (typical_price * df['volume']).cumsum()
        cum_vol = df['volume'].cumsum()
        vwap = cum_vol_price / cum_vol
        return vwap

    def add_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """DataFrame'e SMA, RSI, MACD, Bollinger Bands ve VWAP sütunlarını ekler."""
        sma_fast = self.indicators_cfg.get("sma_fast", 20)
        sma_slow = self.indicators_cfg.get("sma_slow", 50)
        rsi_period = self.indicators_cfg.get("rsi_period", 14)
        
        # Yeni indikatörler için varsayılanlar
        macd_fast = self.indicators_cfg.get("macd_fast", 12)
        macd_slow = self.indicators_cfg.get("macd_slow", 26)
        macd_signal = self.indicators_cfg.get("macd_signal", 9)
        # settings.json bu anahtarları "bollinger_*" olarak tanımlıyor; eski
        # "bb_*" isimleri hiç eşleşmediği için config değerleri yok sayılıyordu.
        bb_period = self.indicators_cfg.get("bollinger_period", 20)
        bb_std = self.indicators_cfg.get("bollinger_std", 2)

        df = df.copy()
        df["sma_fast"] = self.calculate_sma(df["close"], sma_fast)
        df["sma_slow"] = self.calculate_sma(df["close"], sma_slow)
        df["rsi"] = self.calculate_rsi(df["close"], rsi_period)
        
        macd_line, sig_line, hist = self.calculate_macd(df["close"], macd_fast, macd_slow, macd_signal)
        df["macd_line"] = macd_line
        df["macd_signal"] = sig_line
        df["macd_hist"] = hist
        
        upper, middle, lower, pct_b = self.calculate_bollinger_bands(df["close"], bb_period, bb_std)
        df["bb_upper"] = upper
        df["bb_middle"] = middle
        df["bb_lower"] = lower
        df["bb_pct_b"] = pct_b
        
        df["vwap"] = self.calculate_vwap(df)

        # Uzun vadeli trend ortalaması. dropna zorunlu sütunlarına DAHİL
        # DEĞİL: yeterli bar yoksa NaN kalır ve filtre uygulanmaz, sinyal
        # üretimi tamamen durmaz.
        trend_period = self.indicators_cfg.get("trend_sma_period", 200)
        df["sma_trend"] = df["close"].rolling(window=trend_period, min_periods=trend_period).mean()

        return df

    # ─── Sinyal Üretimi ────────────────────────────────────────────────

    def get_signals(self, symbol: str, df: pd.DataFrame = None) -> dict:
        """
        Belirli bir sembol için teknik analiz sinyali üretir ve kompozit skorlama uygular.

        Args:
            symbol: Hisse sembolü
            df: Önceden çekilmiş bar verisi. Verilmezse tek sembollük istek atılır.
        """
        if df is None:
            df = self.get_bars(symbol)
        if df.empty:
            return {
                "symbol": symbol,
                "signal": "HOLD",
                "reason": "Veri bulunamadı",
                "price": 0,
                "sma_fast": 0,
                "sma_slow": 0,
                "rsi": 0,
                "score": 0.0,
                "strength": "WEAK",
                "indicator_votes": {},
                "macd": {},
                "bollinger": {},
                "vwap": 0.0,
                "timestamp": datetime.utcnow().isoformat(),
            }

        df = self.add_indicators(df)

        # NaN olmayan son satırı al
        ready = df.dropna(subset=["sma_fast", "sma_slow", "rsi", "macd_line", "bb_middle", "vwap"])
        if ready.empty:
            # Geniş sembol evreninde bazı hisselerde SMA50'yi dolduracak kadar bar olmayabilir.
            raise ValueError(
                f"göstergeler için yeterli bar yok ({len(df)} bar var, "
                f"en az {self.indicators_cfg.get('sma_slow', 50)} gerekli)"
            )

        return self.score_row(symbol, ready.iloc[-1])

    def score_row(self, symbol: str, latest) -> dict:
        """
        Gösterge değerleri hesaplanmış TEK bir bar satırından sinyal üretir.

        get_signals bunu son bar için çağırır; backtest her tarihsel bar için
        çağırır. Skorlama mantığı tek yerde durduğu için backtest gerçekten
        canlı stratejiyi test eder — yeniden implementasyon değil.
        """
        price = float(latest["close"])
        sma_fast_val = float(latest["sma_fast"])
        sma_slow_val = float(latest["sma_slow"])
        rsi_val = float(latest["rsi"])
        
        macd_line = float(latest["macd_line"])
        macd_sig = float(latest["macd_signal"])
        macd_hist = float(latest["macd_hist"])
        
        bb_up = float(latest["bb_upper"])
        bb_mid = float(latest["bb_middle"])
        bb_low = float(latest["bb_lower"])
        bb_pct = float(latest["bb_pct_b"])
        
        vwap_val = float(latest["vwap"])

        rsi_overbought = self.indicators_cfg.get("rsi_overbought", 70)
        rsi_oversold = self.indicators_cfg.get("rsi_oversold", 30)

        # Kompozit Sinyal Skorlaması (Oylama)
        votes = {
            "sma_crossover": 0,
            "rsi": 0,
            "macd": 0,
            "bollinger": 0,
            "vwap": 0
        }

        # 1. SMA Crossover
        if sma_fast_val > sma_slow_val:
            votes["sma_crossover"] = 1
        elif sma_fast_val < sma_slow_val:
            votes["sma_crossover"] = -1

        # 2. RSI
        if rsi_val < rsi_oversold:
            votes["rsi"] = 1
        elif rsi_val > rsi_overbought:
            votes["rsi"] = -1

        # 3. MACD
        if macd_line > macd_sig:
            votes["macd"] = 1
        elif macd_line < macd_sig:
            votes["macd"] = -1

        # 4. Bollinger Bands
        if price <= bb_low:
            votes["bollinger"] = 1
        elif price >= bb_up:
            votes["bollinger"] = -1

        # 5. VWAP
        if price > vwap_val:
            votes["vwap"] = 1
        elif price < vwap_val:
            votes["vwap"] = -1

        # Ağırlıklar — settings.json'daki signal_weights bloğundan okunur.
        # Sabit kodlanmışken config'deki değerler hiçbir etki yapmıyordu.
        weights = {
            "sma_crossover": 0.25,
            "rsi": 0.20,
            "macd": 0.25,
            "bollinger": 0.15,
            "vwap": 0.15,
        }
        weights.update(self.signal_weights_cfg)

        # Final Skor Hesabı
        score = sum(votes[ind] * weights.get(ind, 0) for ind in votes)

        threshold = self.indicators_cfg.get("signal_threshold", 0.3)

        if score > threshold:
            signal = "BUY"
        elif score < -threshold:
            signal = "SELL"
        else:
            signal = "HOLD"

        # Hisse bazında trend filtresi: kendi uzun vadeli ortalamasının
        # altındaki bir hissede alım sinyali bastırılır. Endeks seviyesinde
        # aynı fikir (rejim filtresi) ölçülebilir fayda vermişti.
        trend_blocked = False
        sma_trend = latest.get("sma_trend") if hasattr(latest, "get") else latest["sma_trend"]
        if (
            self.indicators_cfg.get("trend_filter", False)
            and signal == "BUY"
            and sma_trend == sma_trend  # NaN değilse
            and price < float(sma_trend)
        ):
            signal = "HOLD"
            trend_blocked = True

        abs_score = abs(score)
        if abs_score > 0.7:
            strength = "STRONG"
        elif abs_score > 0.3:
            strength = "MODERATE"
        else:
            strength = "WEAK"

        reason = (
            f"Skor: {score:.2f} ({strength}). "
            f"Oylar: SMA={votes['sma_crossover']}, RSI={votes['rsi']}, "
            f"MACD={votes['macd']}, BB={votes['bollinger']}, VWAP={votes['vwap']}"
        )
        if trend_blocked:
            reason += " | 📉 Trend filtresi: hisse uzun vadeli ortalamasının altında, alım bastırıldı"

        result = {
            "symbol": symbol,
            "signal": signal,
            "price": price,
            "sma_fast": sma_fast_val,
            "sma_slow": sma_slow_val,
            "rsi": rsi_val,
            "score": score,
            "strength": strength,
            "indicator_votes": votes,
            "macd": {
                "macd": macd_line,
                "signal": macd_sig,
                "histogram": macd_hist
            },
            "bollinger": {
                "upper": bb_up,
                "middle": bb_mid,
                "lower": bb_low,
                "pct_b": bb_pct
            },
            "vwap": vwap_val,
            "reason": reason,
            # Satır bir DataFrame'den geliyorsa timestamp sütundur; timestamp'e
            # göre indekslenmiş bir DataFrame'den geliyorsa satırın adıdır.
            "timestamp": str(
                latest["timestamp"] if "timestamp" in latest.index else latest.name
            ),
        }

        emoji = {"BUY": "🟢", "SELL": "🔴", "HOLD": "⚪"}.get(signal, "⚪")
        logger.info(f"{emoji} {symbol}: {signal} (Skor: {score:.2f} {strength}) @ ${price:.2f} — {reason}")

        return result

    def get_market_regime(self) -> dict:
        """
        Genel piyasa trendini belirler: endeks uzun vadeli ortalamasının üstünde mi?

        Bu tarz trend-takip eden long stratejiler düşüş rejiminde para kaybeder:
        göstergeler alım sinyali üretmeye devam eder ama sinyaller çalışmaz.
        Tek bir rejim filtresi, tek tek sinyalleri iyileştirmeye çalışmaktan
        genelde daha etkilidir.

        Returns:
            {"ok": bool, "regime": "RISK_ON"/"RISK_OFF"/"UNKNOWN",
             "symbol": str, "price": float, "sma": float, "reason": str}
        """
        cfg = self.market_regime_cfg
        symbol = cfg.get("symbol", "SPY")
        period = cfg.get("sma_period", 200)

        unknown = {
            "ok": True,           # veri yoksa işlemi engelleme
            "regime": "UNKNOWN",
            "symbol": symbol,
            "price": 0.0,
            "sma": 0.0,
            "reason": "Rejim verisi alınamadı, filtre uygulanmadı.",
        }

        try:
            # 200 günlük ortalama için ~400 takvim günü veri gerekir.
            df = self.get_bars(symbol, timeframe="1Day", lookback_days=period * 2 + 60)
        except Exception as e:
            logger.warning(f"⚠️ Piyasa rejimi belirlenemedi ({symbol}): {e}")
            return unknown

        if df.empty or len(df) < period:
            logger.warning(
                f"⚠️ Piyasa rejimi için yeterli veri yok "
                f"({len(df)} bar, {period} gerekli)."
            )
            return unknown

        sma = float(df["close"].rolling(window=period).mean().iloc[-1])
        price = float(df["close"].iloc[-1])
        risk_on = price >= sma

        regime = "RISK_ON" if risk_on else "RISK_OFF"
        pct = (price / sma - 1) * 100 if sma else 0.0
        reason = (
            f"{symbol} ${price:.2f}, {period} günlük ortalama ${sma:.2f} "
            f"({pct:+.1f}%) → {regime}"
        )

        emoji = "🟢" if risk_on else "🔴"
        logger.info(f"{emoji} Piyasa rejimi: {reason}")

        return {
            "ok": risk_on or not cfg.get("block_buys_below_sma", True),
            "regime": regime,
            "symbol": symbol,
            "price": price,
            "sma": sma,
            "reason": reason,
        }

    def get_latest_price(self, symbol: str) -> float:
        """Bir sembolün son kapanış fiyatını döndürür."""
        df = self.get_bars(symbol, lookback_days=5)
        if df.empty:
            raise ValueError(f"{symbol} için fiyat verisi alınamadı!")
        return float(df.iloc[-1]["close"])

    def scan_all_symbols(self) -> list[dict]:
        """
        Tüm takip edilen semboller için sinyal taraması yapar.

        Bar verisi tek toplu istekte çekilir; sembol sayısı arttıkça
        tarama süresi ve istek sayısı sabit kalır.
        """
        symbols = self.trading_cfg["symbols"]

        try:
            bars_by_symbol = self.get_bars_multi(symbols)
        except Exception as e:
            logger.error(f"❌ Toplu veri çekimi başarısız, tek tek denenecek: {e}")
            bars_by_symbol = {}

        results = []
        for symbol in symbols:
            try:
                signal = self.get_signals(symbol, df=bars_by_symbol.get(symbol))
                results.append(signal)
            except Exception as e:
                logger.error(f"❌ {symbol} taraması başarısız: {e}")
                results.append({
                    "symbol": symbol,
                    "signal": "ERROR",
                    "reason": str(e),
                    "price": 0,
                    "sma_fast": 0,
                    "sma_slow": 0,
                    "rsi": 0,
                    "score": 0.0,
                    "strength": "WEAK",
                    "indicator_votes": {},
                    "macd": {},
                    "bollinger": {},
                    "vwap": 0.0,
                    "timestamp": datetime.utcnow().isoformat(),
                })
        return results
