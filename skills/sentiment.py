"""
skills/sentiment.py — Finansal Haber Duyarlılık Analizi Modülü

Finnhub REST API üzerinden haberleri çeker ve Claude API ile
duyarlılık (sentiment) analizi yapar.
"""

import json
import logging
import requests
from datetime import datetime, timedelta

try:
    import anthropic
    HAS_ANTHROPIC = True
except ImportError:
    HAS_ANTHROPIC = False

logger = logging.getLogger("claw.sentiment")


class SentimentAnalyzer:
    """Finnhub ve Claude ile haber bazlı finansal duyarlılık analizi."""

    def __init__(self, config: dict):
        self.config = config
        self.sentiment_cfg = config.get("sentiment", {})
        self.claude_cfg = config.get("claude", {})
        self.finnhub_cfg = config.get("finnhub", {})
        
        self.enabled = self.sentiment_cfg.get("enabled", True)
        self.cache_minutes = self.sentiment_cfg.get("cache_minutes", 15)
        self.max_headlines = self.sentiment_cfg.get("max_headlines", 8)
        
        self.claude_api_key = self.claude_cfg.get("api_key")
        self.finnhub_api_key = self.finnhub_cfg.get("api_key")
        
        self._cache = {}  # {symbol: {"data": dict, "timestamp": datetime}}
        
        self._check_config()
        
        if HAS_ANTHROPIC and self.claude_api_key:
            self.client = anthropic.Anthropic(api_key=self.claude_api_key)
        else:
            self.client = None

    def _check_config(self):
        """Konfigürasyon eksikliklerini kontrol eder ve uyarır."""
        if not self.enabled:
            logger.info("ℹ️ Sentiment analizi devre dışı bırakıldı.")
            return
            
        if not HAS_ANTHROPIC:
            logger.warning("⚠️ anthropic kütüphanesi yüklü değil! Sentiment analizi çalışmayacak.")
            
        if not self.claude_api_key:
            logger.warning("⚠️ Claude API key bulunamadı!")
            
        if not self.finnhub_api_key:
            logger.warning("⚠️ Finnhub API key bulunamadı!")
            
    def is_enabled(self) -> bool:
        """Sentiment analizinin konfigüre ve aktif olup olmadığını kontrol eder."""
        return bool(self.enabled and HAS_ANTHROPIC and self.claude_api_key and self.finnhub_api_key)

    def _get_default_response(self) -> dict:
        """Hata durumunda veya devre dışı olduğunda dönülecek varsayılan yanıt."""
        return {
            "sentiment": "NEUTRAL",
            "score": 0.0,
            "confidence": 0.0,
            "key_factors": [],
            "risk_alerts": [],
            "source": "default"
        }

    # Bu kalıpları taşıyan başlıklar şirket haberi değil genel piyasa özetidir.
    # İçlerinde sembol geçse bile ("...Why AAPL, TSM, MU Are In Focus") o
    # şirkete dair bilgi taşımazlar; sentiment'i piyasa gürültüsüne çevirirler.
    _MARKET_NOISE = (
        "futures", "premarket", "pre-market", "market wrap", "stocks to watch",
        "movers", "market close", "closing bell", "opening bell", "dow jones",
        "s&p 500", "nasdaq composite", "wall street", "market update",
        "biggest movers", "in focus", "top stocks", "trending tickers",
    )

    def _fetch_news(self, symbol: str) -> list:
        """
        Finnhub'dan sembol haberlerini çeker ve alakasızları eler.

        Ham liste üç sorun içeriyor: genel piyasa özetleri, aynı haberin
        farklı kaynaklardan tekrarı ve şirket adının hiç geçmediği kayıtlar.
        Hepsi Claude'a gönderilen bağlamı seyreltiyordu.
        """
        to_date = datetime.utcnow()
        from_date = to_date - timedelta(days=7)

        url = "https://finnhub.io/api/v1/company-news"
        params = {
            "symbol": symbol,
            "from": from_date.strftime("%Y-%m-%d"),
            "to": to_date.strftime("%Y-%m-%d"),
            "token": self.finnhub_api_key
        }

        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()

        news = resp.json()
        if not isinstance(news, list):
            return []

        if not self.sentiment_cfg.get("min_headline_relevance", True):
            return news[:self.max_headlines]

        # En yeniden eskiye sırala
        news = sorted(news, key=lambda n: n.get("datetime", 0), reverse=True)

        filtered = []
        seen_headlines = set()
        skipped_noise = 0

        for item in news:
            headline = (item.get("headline") or "").strip()
            if not headline:
                continue

            lowered = headline.lower()

            # Tekrarları ele (aynı haber birden çok kaynakta)
            fingerprint = lowered[:70]
            if fingerprint in seen_headlines:
                continue
            seen_headlines.add(fingerprint)

            # Genel piyasa özetlerini ele
            if any(pattern in lowered for pattern in self._MARKET_NOISE):
                skipped_noise += 1
                continue

            filtered.append(item)
            if len(filtered) >= self.max_headlines:
                break

        if skipped_noise:
            logger.info(
                f"🧹 {symbol}: {skipped_noise} genel piyasa başlığı elendi, "
                f"{len(filtered)} şirket haberi kaldı."
            )

        # Filtre her şeyi elediyse ham listeye düş — hiç haber yok demektense
        # zayıf sinyal yine de bilgi taşır.
        if not filtered:
            logger.info(f"📰 {symbol}: alakalı haber kalmadı, ham listeye düşülüyor.")
            return news[:self.max_headlines]

        return filtered

    def _analyze_with_claude(self, symbol: str, news_items: list) -> dict:
        """Haberleri Claude'a gönderip duyarlılık analizi yaptırır."""
        if not news_items:
            logger.info(f"📰 {symbol} için haber bulunamadı.")
            return self._get_default_response()

        news_text = "\n\n".join(
            f"Title: {item.get('headline')}\nSummary: {item.get('summary')}"
            for item in news_items
        )

        system_prompt = (
            f"You are a financial sentiment analyst. Analyze the following news articles about {symbol} "
            "and provide a structured assessment. Respond ONLY with a valid JSON object matching this structure:\n"
            "{\n"
            '  "sentiment": "BULLISH",\n'
            '  "score": 0.72,\n'
            '  "confidence": 0.85,\n'
            '  "key_factors": ["reason 1", "reason 2"],\n'
            '  "risk_alerts": ["risk 1", "risk 2"]\n'
            "}"
        )

        model = self.claude_cfg.get("model", "claude-haiku-4-5-20251001")
        max_tokens = self.claude_cfg.get("max_tokens", 512)

        message = self.client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system_prompt,
            messages=[
                {"role": "user", "content": f"Here are the recent news articles for {symbol}:\n\n{news_text}"}
            ]
        )

        content = message.content[0].text
        
        try:
            start_idx = content.find('{')
            end_idx = content.rfind('}') + 1
            if start_idx != -1 and end_idx != -1:
                json_str = content[start_idx:end_idx]
                result = json.loads(json_str)
                result["source"] = "claude"
                return result
            else:
                raise ValueError("JSON objesi bulunamadı")
        except Exception as e:
            logger.error(f"❌ Claude JSON parse hatası ({symbol}): {e}\nYanıt: {content}")
            return self._get_default_response()

    def analyze(self, symbol: str) -> dict:
        """Bir sembol için sentiment analizi yapar, gerekirse önbellekten döner."""
        if not self.is_enabled():
            return self._get_default_response()
            
        now = datetime.utcnow()
        
        if symbol in self._cache:
            cache_entry = self._cache[symbol]
            age = now - cache_entry["timestamp"]
            if age < timedelta(minutes=self.cache_minutes):
                logger.info(f"⚡ {symbol} için sentiment önbellekten alındı. (Yaş: {age.total_seconds():.0f}s)")
                return cache_entry["data"]

        try:
            logger.info(f"🔍 {symbol} için haberler çekiliyor...")
            news_items = self._fetch_news(symbol)
            
            logger.info(f"🧠 {symbol} için Claude ile sentiment analizi yapılıyor...")
            result = self._analyze_with_claude(symbol, news_items)
            
            self._cache[symbol] = {
                "data": result,
                "timestamp": now
            }
            
            emoji = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "⚪"}.get(result.get("sentiment"), "⚪")
            logger.info(f"{emoji} {symbol} Sentiment: {result.get('sentiment')} (Skor: {result.get('score')})")
            
            return result
            
        except Exception as e:
            logger.error(f"❌ Sentiment analizinde beklenmeyen hata ({symbol}): {e}")
            return self._get_default_response()

    def analyze_batch(self, symbols: list[str]) -> dict[str, dict]:
        """Birden fazla sembol için analiz yapar."""
        results = {}
        for sym in symbols:
            results[sym] = self.analyze(sym)
        return results

    def get_cache_status(self) -> dict:
        """Önbellek istatistiklerini döndürür."""
        now = datetime.utcnow()
        status = {}
        for sym, entry in self._cache.items():
            age = (now - entry["timestamp"]).total_seconds() / 60.0
            status[sym] = f"{age:.1f} dakika eski"
            
        return {
            "total_items": len(self._cache),
            "items": status
        }
