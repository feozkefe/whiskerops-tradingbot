"""
skills/fundamentals.py — Temel Veri ve Bilanço Takvimi Modülü

Finnhub üzerinden ücretsiz planda erişilebilen temel verileri sağlar:
- Bilanço (earnings) takvimi → bilanço öncesi pozisyon açmayı engellemek için
- Temel metrikler (F/K, marj, büyüme, beta, 52 hafta aralığı)
- Analist tavsiye dağılımı

Neden bilanço filtresi: bilanço günü hisse çift haneli gap yapabilir.
Bracket stop-loss emri gap'te korumaz — fiyat stop seviyesinin altında
açılır ve emir oradan dolar. Hiçbir teknik gösterge bunu önceden bilemez,
bu yüzden tek çare pozisyonu hiç açmamaktır.
"""

import logging
import requests
from datetime import datetime, timedelta, date

logger = logging.getLogger("claw.fundamentals")

BASE_URL = "https://finnhub.io/api/v1"


class FundamentalsProvider:
    """Finnhub temel veri sağlayıcısı — takvim, metrikler, analist görüşü."""

    def __init__(self, config: dict):
        self.config = config
        self.cfg = config.get("fundamentals", {})
        self.api_key = config.get("finnhub", {}).get("api_key", "")

        self.enabled = self.cfg.get("enabled", True)
        self.blackout_days = self.cfg.get("earnings_blackout_days", 3)
        self.lookahead_days = self.cfg.get("calendar_lookahead_days", 21)
        self.metrics_cache_hours = self.cfg.get("metrics_cache_hours", 12)

        # {sembol: "YYYY-MM-DD"} — gün başına bir kez yenilenir
        self._earnings: dict[str, str] = {}
        self._earnings_loaded_on: date | None = None

        # {sembol: {"data": dict, "timestamp": datetime}}
        self._metrics_cache: dict[str, dict] = {}
        self._reco_cache: dict[str, dict] = {}

        if not self.api_key:
            logger.warning("⚠️ Finnhub API key yok, temel veri modülü devre dışı.")
            self.enabled = False

    def is_enabled(self) -> bool:
        return bool(self.enabled and self.api_key)

    # ─── Bilanço Takvimi ───────────────────────────────────────────────

    def refresh_earnings_calendar(self, force: bool = False) -> int:
        """
        Önümüzdeki N günün bilanço takvimini çeker.

        Takvim uç noktası tarih aralığı için TÜM sembolleri döndürdüğünden
        43 sembol için tek istek yeterli. Gün başına bir kez yenilenir.

        Returns:
            Takvimde bulunan sembol sayısı.
        """
        if not self.is_enabled():
            return 0

        today = date.today()
        if not force and self._earnings_loaded_on == today:
            return len(self._earnings)

        start = today
        end = today + timedelta(days=self.lookahead_days)

        try:
            resp = requests.get(
                f"{BASE_URL}/calendar/earnings",
                params={
                    "from": start.strftime("%Y-%m-%d"),
                    "to": end.strftime("%Y-%m-%d"),
                    "token": self.api_key,
                },
                timeout=20,
            )
            resp.raise_for_status()
            rows = resp.json().get("earningsCalendar") or []
        except Exception as e:
            logger.error(f"❌ Bilanço takvimi çekilemedi: {e}")
            return len(self._earnings)

        calendar: dict[str, str] = {}
        for row in rows:
            symbol = row.get("symbol")
            when = row.get("date")
            if not symbol or not when:
                continue
            # Aynı sembol için birden fazla kayıt varsa en yakın tarihi tut
            if symbol not in calendar or when < calendar[symbol]:
                calendar[symbol] = when

        self._earnings = calendar
        self._earnings_loaded_on = today
        logger.info(
            f"📅 Bilanço takvimi yenilendi: {len(calendar)} sembol "
            f"({start} → {end})"
        )
        return len(calendar)

    def days_until_earnings(self, symbol: str) -> int | None:
        """Sembolün bilançosuna kaç gün kaldığını döndürür. Takvimde yoksa None."""
        if not self.is_enabled():
            return None

        self.refresh_earnings_calendar()
        when = self._earnings.get(symbol)
        if not when:
            return None

        try:
            earnings_date = datetime.strptime(when, "%Y-%m-%d").date()
        except ValueError:
            return None

        return (earnings_date - date.today()).days

    def earnings_blackout(self, symbol: str) -> tuple[bool, str]:
        """
        Sembol bilanço yasak penceresinde mi?

        Returns:
            (engellensin_mi, gerekçe)
        """
        days = self.days_until_earnings(symbol)
        if days is None:
            return False, ""

        if 0 <= days <= self.blackout_days:
            when = self._earnings.get(symbol, "?")
            return True, (
                f"📅 Bilanço yakın: {symbol} {when} tarihinde bilanço açıklıyor "
                f"({days} gün kaldı, eşik {self.blackout_days}). "
                f"Bilanço gap'inde stop-loss korumaz, pozisyon açılmıyor."
            )

        return False, ""

    # ─── Temel Metrikler ───────────────────────────────────────────────

    def get_metrics(self, symbol: str) -> dict:
        """Sembolün temel metriklerini döndürür (önbellekli)."""
        if not self.is_enabled():
            return {}

        now = datetime.utcnow()
        cached = self._metrics_cache.get(symbol)
        if cached and (now - cached["timestamp"]) < timedelta(hours=self.metrics_cache_hours):
            return cached["data"]

        try:
            resp = requests.get(
                f"{BASE_URL}/stock/metric",
                params={"symbol": symbol, "metric": "all", "token": self.api_key},
                timeout=15,
            )
            resp.raise_for_status()
            metrics = resp.json().get("metric") or {}
        except Exception as e:
            logger.warning(f"⚠️ {symbol} temel metrikleri alınamadı: {e}")
            return {}

        self._metrics_cache[symbol] = {"data": metrics, "timestamp": now}
        return metrics

    def get_recommendation(self, symbol: str) -> dict:
        """En güncel analist tavsiye dağılımını döndürür (önbellekli)."""
        if not self.is_enabled():
            return {}

        now = datetime.utcnow()
        cached = self._reco_cache.get(symbol)
        if cached and (now - cached["timestamp"]) < timedelta(hours=self.metrics_cache_hours):
            return cached["data"]

        try:
            resp = requests.get(
                f"{BASE_URL}/stock/recommendation",
                params={"symbol": symbol, "token": self.api_key},
                timeout=15,
            )
            resp.raise_for_status()
            rows = resp.json() or []
        except Exception as e:
            logger.warning(f"⚠️ {symbol} analist tavsiyeleri alınamadı: {e}")
            return {}

        latest = rows[0] if rows else {}
        self._reco_cache[symbol] = {"data": latest, "timestamp": now}
        return latest

    # ─── Ajan Bağlamı ──────────────────────────────────────────────────

    def build_context(self, symbol: str, price: float = 0.0) -> str:
        """
        Temel Analist ajanı için gerçek temel veri bloğu üretir.

        Bu blok olmadan ajan yalnızca teknik göstergeleri görüyor ama
        "sektöre göre değerleme" yorumu yapması isteniyordu — yani veriye
        değil eğitim hafızasına dayanıyordu.
        """
        if not self.is_enabled():
            return "Fundamental data unavailable."

        m = self.get_metrics(symbol)
        reco = self.get_recommendation(symbol)

        if not m and not reco:
            return "Fundamental data unavailable."

        def fmt(value, suffix="", digits=2):
            if value is None:
                return "n/a"
            try:
                return f"{float(value):.{digits}f}{suffix}"
            except (TypeError, ValueError):
                return str(value)

        lines = []

        pe = m.get("peTTM") or m.get("peBasicExclExtraTTM")
        lines.append(
            f"Valuation: P/E (TTM) {fmt(pe)}, Forward P/E {fmt(m.get('forwardPE'))}, "
            f"PEG {fmt(m.get('forwardPEG'))}, P/B {fmt(m.get('pbQuarterly') or m.get('pbAnnual'))}"
        )
        lines.append(
            f"Profitability: gross margin {fmt(m.get('grossMarginTTM'), '%')}, "
            f"net margin {fmt(m.get('netProfitMarginTTM'), '%')}, "
            f"ROE {fmt(m.get('roeTTM'), '%')}"
        )
        lines.append(
            f"Growth: EPS YoY {fmt(m.get('epsGrowthTTMYoy'), '%')}, "
            f"revenue YoY {fmt(m.get('revenueGrowthTTMYoy'), '%')}, "
            f"5Y EPS CAGR {fmt(m.get('epsGrowth5Y'), '%')}"
        )

        hi, lo = m.get("52WeekHigh"), m.get("52WeekLow")
        range_note = ""
        if hi and lo and price and float(hi) > float(lo):
            pos = (price - float(lo)) / (float(hi) - float(lo)) * 100
            range_note = f", currently {pos:.0f}% of the way up that range"
        lines.append(
            f"52-week range: {fmt(lo)} – {fmt(hi)}{range_note}. "
            f"Beta {fmt(m.get('beta'))}"
        )
        lines.append(
            f"Leverage: LT debt/equity {fmt(m.get('longTermDebt/equityQuarterly'))}, "
            f"dividend yield {fmt(m.get('currentDividendYieldTTM'), '%')}"
        )

        if reco:
            total = sum(
                int(reco.get(k) or 0)
                for k in ("strongBuy", "buy", "hold", "sell", "strongSell")
            )
            if total:
                lines.append(
                    f"Analyst consensus ({reco.get('period', 'latest')}, {total} analysts): "
                    f"{reco.get('strongBuy', 0)} strong buy, {reco.get('buy', 0)} buy, "
                    f"{reco.get('hold', 0)} hold, {reco.get('sell', 0)} sell, "
                    f"{reco.get('strongSell', 0)} strong sell"
                )

        days = self.days_until_earnings(symbol)
        if days is not None:
            lines.append(f"Next earnings in {days} day(s) ({self._earnings.get(symbol)}).")

        return "\n".join(lines)
