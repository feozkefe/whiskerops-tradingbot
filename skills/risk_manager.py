"""
skills/risk_manager.py — Risk Yönetimi ve Günlük Modülü

Sorumluluklar:
- Pozisyon boyutu hesaplama (max %2 risk)
- Günlük P&L takibi ve %5 günlük zarar limiti
- İşlem öncesi risk kontrolü (pre-trade check)
- Tüm kararları trading_journal.md'ye kaydetme
"""

import os
import math
import logging
from datetime import datetime, date

logger = logging.getLogger("claw.risk_manager")

# Proje kökünü bul (bu dosyanın 2 üst dizini)
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOURNAL_PATH = os.path.join(PROJECT_ROOT, "logs", "trading_journal.md")


class RiskManager:
    """Pozisyon boyutu, günlük zarar limiti ve işlem günlüğü yönetimi."""

    def __init__(self, config: dict, journal: bool = True):
        # journal=False: backtest gerçek risk kurallarını kullanır ama
        # canlı işlem günlüğüne yazmaz.
        self.journal_enabled = journal
        self.risk_cfg = config["risk"]

        # risk_per_trade_pct: stop tetiklenirse kaybedilecek bakiye yüzdesi.
        # max_position_pct: tek pozisyonun bakiyeye oranı için sert tavan.
        # İkisi ayrı kavram: dar stop, risk sabitken pozisyonu büyütür — tavan
        # olmadan tek işlem portföyün tamamını yutabilir.
        self.risk_per_trade_pct = self.risk_cfg.get("risk_per_trade_pct", 0.5) / 100
        self.max_position_pct = self.risk_cfg.get("max_position_pct", 10.0) / 100
        self.stop_loss_pct = self.risk_cfg["stop_loss_pct"] / 100

        if "max_risk_per_trade_pct" in self.risk_cfg:
            logger.warning(
                "⚠️ config'deki 'max_risk_per_trade_pct' artık kullanılmıyor. "
                "Yerine 'risk_per_trade_pct' (gerçek risk) ve 'max_position_pct' "
                "(pozisyon tavanı) geçti."
            )
        self.take_profit_pct = self.risk_cfg["take_profit_pct"] / 100
        self.daily_loss_limit_pct = self.risk_cfg["daily_loss_limit_pct"] / 100
        self.max_open_positions = self.risk_cfg["max_open_positions"]
        self.max_per_sector = self.risk_cfg.get("max_positions_per_sector", 0)
        self.sectors = config.get("sectors", {})

        # Günlük P&L takibi
        self._daily_pnl = 0.0
        self._trading_date = date.today()
        self._start_equity = None
        self._trades_today = 0
        self._daily_locked = False

    # ─── Günlük Reset ──────────────────────────────────────────────────

    def _check_day_reset(self):
        """Yeni gün başladıysa günlük sayaçları sıfırla."""
        today = date.today()
        if today != self._trading_date:
            logger.info(f"📅 Yeni gün: {today} — Günlük sayaçlar sıfırlanıyor")
            self._trading_date = today
            self._daily_pnl = 0.0
            self._trades_today = 0
            self._daily_locked = False
            self._start_equity = None

    def set_start_equity(self, equity: float):
        """Günün başlangıç bakiyesini ayarla (günlük zarar hesabı için)."""
        self._check_day_reset()
        if self._start_equity is None:
            self._start_equity = equity
            logger.info(f"💰 Günün başlangıç bakiyesi: ${equity:,.2f}")

    def sync_from_account(self, equity: float, last_equity: float):
        """
        Günlük P&L'i doğrudan hesaptan senkronize eder ve gerekirse günü kilitler.

        Alpaca'nın `last_equity` alanı önceki kapanıştaki bakiyedir, yani
        `equity - last_equity` günün gerçek P&L'idir. İşlem işlem toplamaya
        çalışmaktan hem daha basit hem daha doğru: gerçekleşmemiş zararı,
        bot dışında kapanan bracket emirlerini ve komisyonu da kapsar.
        """
        self._check_day_reset()

        if last_equity and last_equity > 0:
            self._start_equity = last_equity
        else:
            self.set_start_equity(equity)

        self._daily_pnl = equity - self._start_equity

        if not self._daily_locked and self._daily_pnl < 0 and self._start_equity:
            loss_pct = abs(self._daily_pnl) / self._start_equity
            if loss_pct >= self.daily_loss_limit_pct:
                self._daily_locked = True
                logger.warning(
                    f"🛑 GÜNLÜK ZARAR LİMİTİ AŞILDI! "
                    f"Zarar: ${abs(self._daily_pnl):,.2f} "
                    f"(%{loss_pct * 100:.2f} >= %{self.daily_loss_limit_pct * 100:.0f}). "
                    f"Bugün yeni pozisyon açılmayacak."
                )

        return self._daily_locked

    def record_trade(self):
        """Gerçekleşen bir işlemi günlük sayaca ekler."""
        self._check_day_reset()
        self._trades_today += 1

    # ─── Pozisyon Boyutu Hesaplama ─────────────────────────────────────

    def calculate_position_size(self, equity: float, price: float) -> int:
        """
        Risk bazlı pozisyon boyutu hesaplar.

        İki kısıtın küçüğü alınır:

        1. Risk bazlı: stop tetiklendiğinde kaybedilecek tutar bakiyenin
           risk_per_trade_pct'ini geçmesin.
               pozisyon_değeri = (bakiye × risk%) / stop_mesafesi%
        2. Yoğunlaşma tavanı: tek pozisyon bakiyenin max_position_pct'ini
           geçmesin. Dar stop kullanıldığında (1) çok büyük çıkar, bu tavan
           tek işlemin portföyü domine etmesini engeller.

        Args:
            equity: Mevcut portföy değeri
            price: Hisse fiyatı

        Returns:
            Alınacak hisse adedi (bakiye yetersizse 0)
        """
        if price <= 0:
            logger.error("❌ Fiyat 0 veya negatif, pozisyon açılamaz!")
            return 0

        cap_value = equity * self.max_position_pct

        if self.stop_loss_pct > 0:
            risk_dollars = equity * self.risk_per_trade_pct
            risk_based_value = risk_dollars / self.stop_loss_pct
        else:
            # Stop yoksa risk hesaplanamaz, sadece tavan uygulanır.
            risk_based_value = cap_value

        position_value = min(risk_based_value, cap_value)
        binding = "risk" if risk_based_value <= cap_value else "tavan"

        qty = math.floor(position_value / price)

        if qty <= 0:
            logger.warning(
                f"⚠️ Pozisyon açılamıyor! Bakiye: ${equity:,.2f}, "
                f"hedef pozisyon: ${position_value:,.2f}, hisse fiyatı: ${price:.2f} "
                f"(1 adet bile alınamıyor)"
            )
            return 0

        actual_value = qty * price
        actual_risk = actual_value * self.stop_loss_pct

        logger.info(
            f"📐 Pozisyon: {qty} adet @ ${price:.2f} = ${actual_value:,.2f} "
            f"(bakiyenin %{actual_value / equity * 100:.1f}'i, kısıt: {binding}) | "
            f"stop tetiklenirse risk ${actual_risk:,.2f} "
            f"(%{actual_risk / equity * 100:.2f})"
        )
        return qty

    # ─── İşlem Öncesi Risk Kontrolü ────────────────────────────────────

    def pre_trade_check(
        self,
        signal: dict,
        equity: float,
        open_positions: list,
    ) -> dict:
        """
        İşlem öncesi tüm risk kurallarını kontrol eder.

        Returns:
            {
                "approved": True/False,
                "qty": pozisyon adedi,
                "reason": "onay veya red nedeni",
            }
        """
        self._check_day_reset()
        self.set_start_equity(equity)

        symbol = signal["symbol"]
        signal_type = signal["signal"]
        price = signal["price"]

        # 1. Sinyal kontrolü — sadece BUY/SELL işlenir
        if signal_type not in ("BUY", "SELL"):
            return {
                "approved": False,
                "qty": 0,
                "reason": f"İşlem yapılmaz: Sinyal = {signal_type}",
            }

        # 2. Günlük zarar limiti kontrolü
        if self._daily_locked:
            reason = (
                f"🛑 Günlük zarar limiti aşıldı! "
                f"Günlük P&L: ${self._daily_pnl:,.2f} "
                f"(Limit: -{self._start_equity * self.daily_loss_limit_pct:,.2f}). "
                f"Bugün yeni işlem açılamaz."
            )
            logger.warning(reason)
            self.log_decision(symbol, signal_type, "REDDEDİLDİ", reason, 0, price)
            return {"approved": False, "qty": 0, "reason": reason}

        # 3. Maksimum açık pozisyon kontrolü
        if signal_type == "BUY" and len(open_positions) >= self.max_open_positions:
            reason = (
                f"⚠️ Maksimum açık pozisyon limitine ulaşıldı "
                f"({len(open_positions)}/{self.max_open_positions})"
            )
            logger.warning(reason)
            self.log_decision(symbol, signal_type, "REDDEDİLDİ", reason, 0, price)
            return {"approved": False, "qty": 0, "reason": reason}

        # 4. Aynı sembolde açık pozisyon kontrolü
        held_symbols = [p["symbol"] for p in open_positions]
        if signal_type == "BUY" and symbol in held_symbols:
            reason = f"⚠️ {symbol} için zaten açık pozisyon var, tekrar alım yapılmaz."
            logger.info(reason)
            self.log_decision(symbol, signal_type, "ATLANDI", reason, 0, price)
            return {"approved": False, "qty": 0, "reason": reason}

        # 4.5. Sektör yoğunlaşma kontrolü.
        # 5 farklı sembol tutmak, hepsi aynı sektörse çeşitlendirme değil —
        # tek bir sektör haberi beş pozisyonu birden vurur.
        if signal_type == "BUY" and self.max_per_sector > 0 and self.sectors:
            sector = self.sectors.get(symbol)
            if sector:
                same_sector = [
                    p["symbol"] for p in open_positions
                    if self.sectors.get(p["symbol"]) == sector
                ]
                if len(same_sector) >= self.max_per_sector:
                    reason = (
                        f"⚠️ {sector} sektöründe zaten {len(same_sector)} pozisyon var "
                        f"(limit {self.max_per_sector}): {', '.join(same_sector)}. "
                        f"Yoğunlaşma riski, {symbol} alınmıyor."
                    )
                    logger.info(reason)
                    self.log_decision(symbol, signal_type, "ATLANDI", reason, 0, price)
                    return {"approved": False, "qty": 0, "reason": reason}

        # 5. SELL sinyali ama pozisyon yoksa
        if signal_type == "SELL" and symbol not in held_symbols:
            reason = f"ℹ️ {symbol} için SELL sinyali var ama açık pozisyon yok, short açılmaz."
            logger.info(reason)
            self.log_decision(symbol, signal_type, "ATLANDI", reason, 0, price)
            return {"approved": False, "qty": 0, "reason": reason}

        # 6. Pozisyon boyutu hesapla
        qty = self.calculate_position_size(equity, price)
        if qty == 0:
            reason = "⚠️ Hesaplanan pozisyon boyutu 0, yeterli bakiye yok."
            self.log_decision(symbol, signal_type, "REDDEDİLDİ", reason, 0, price)
            return {"approved": False, "qty": 0, "reason": reason}

        # ✅ Tüm kontroller geçildi
        reason = (
            f"✅ Risk kontrolü geçildi | "
            f"{qty} adet @ ${price:.2f} = ${qty * price:,.2f} | "
            f"Bakiyenin %{(qty * price / equity * 100):.1f}'i | "
            f"Sinyal: {signal['reason']}"
        )
        logger.info(reason)
        return {"approved": True, "qty": qty, "reason": reason}

    # ─── Günlük Kaydı ─────────────────────────────────────────────────

    def log_decision(
        self,
        symbol: str,
        signal: str,
        decision: str,
        reason: str,
        qty: int,
        price: float,
        result: str = "-",
    ):
        """
        Alınan kararı logs/trading_journal.md dosyasına yazar.

        Args:
            symbol: Hisse sembolü
            signal: BUY/SELL/HOLD
            decision: ONAYLANDI/REDDEDİLDİ/ATLANDI
            reason: Karar gerekçesi
            qty: Hisse adedi
            price: Hisse fiyatı
            result: İşlem sonucu (henüz bilinmiyorsa "-")
        """
        if not self.journal_enabled:
            return

        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # Özel karakterleri temizle (Markdown tablo bozulmasın)
        clean_reason = reason.replace("|", "/").replace("\n", " ")[:120]

        entry = f"| {timestamp} | {symbol} | {signal} | {decision} | {clean_reason} | {qty} | ${price:.2f} | {result} |\n"

        try:
            # Dosyanın sonuna ekle
            with open(JOURNAL_PATH, "a", encoding="utf-8") as f:
                f.write(entry)
            logger.debug(f"📝 Günlük kaydı yazıldı: {symbol} {signal} → {decision}")
        except Exception as e:
            logger.error(f"❌ Günlük yazılamadı: {e}")

    # ─── Durum Raporu ──────────────────────────────────────────────────

    def get_status(self) -> dict:
        """Mevcut risk yöneticisi durumunu döndürür."""
        self._check_day_reset()
        return {
            "trading_date": str(self._trading_date),
            "start_equity": self._start_equity,
            "daily_pnl": self._daily_pnl,
            "trades_today": self._trades_today,
            "daily_locked": self._daily_locked,
            "daily_loss_limit_pct": self.daily_loss_limit_pct * 100,
            "risk_per_trade_pct": self.risk_per_trade_pct * 100,
            "max_position_pct": self.max_position_pct * 100,
            "stop_loss_pct": self.stop_loss_pct * 100,
        }
