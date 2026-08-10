"""
skills/notifier.py — Telegram Bildirim Modülü

Trading bot kararlarını, emirleri ve uyarıları
Telegram üzerinden anlık bildirim olarak gönderir.

Kullanım:
    1. Telegram'da @BotFather'dan bot oluşturun
    2. Bot token'ı settings.json'a ekleyin
    3. Bot'a /start mesajı gönderin
    4. Chat ID'yi alın (veya bot otomatik alır)
"""

import json
import logging
import requests
from datetime import datetime

logger = logging.getLogger("claw.notifier")


class TelegramNotifier:
    """Telegram Bot API ile bildirim gönderir."""

    BASE_URL = "https://api.telegram.org/bot{token}"

    def __init__(self, config: dict):
        self.config = config
        self.telegram_cfg = config.get("telegram", {})
        self.enabled = self.telegram_cfg.get("enabled", False)
        self.token = self.telegram_cfg.get("bot_token", "")
        self.chat_id = self.telegram_cfg.get("chat_id", "")

        if self.enabled and self.token:
            self.api_url = self.BASE_URL.format(token=self.token)
            # Chat ID yoksa otomatik bulmaya çalış
            if not self.chat_id:
                self._auto_detect_chat_id()
            if self.chat_id:
                logger.info(f"📱 Telegram bildirimleri aktif (Chat ID: {self.chat_id})")
            else:
                logger.warning(
                    "⚠️ Telegram chat_id bulunamadı! "
                    "Bot'a Telegram'dan bir mesaj gönderin, sonra botu yeniden başlatın."
                )
        else:
            self.api_url = None
            if not self.enabled:
                logger.info("ℹ️ Telegram bildirimleri devre dışı")

    def is_enabled(self) -> bool:
        return bool(self.enabled and self.token and self.chat_id)

    def _auto_detect_chat_id(self):
        """Son gelen mesajdan chat_id'yi otomatik algılar."""
        try:
            resp = requests.get(f"{self.api_url}/getUpdates", timeout=5)
            data = resp.json()
            if data.get("ok") and data.get("result"):
                # En son mesajın chat_id'sini al
                last_update = data["result"][-1]
                message = last_update.get("message", {})
                chat_id = message.get("chat", {}).get("id")
                if chat_id:
                    self.chat_id = str(chat_id)
                    logger.info(f"🔍 Chat ID otomatik algılandı: {self.chat_id}")
        except Exception as e:
            logger.warning(f"⚠️ Chat ID otomatik algılanamadı: {e}")

    def _send(self, text: str, parse_mode: str = "HTML") -> bool:
        """Telegram'a mesaj gönderir."""
        if not self.is_enabled():
            return False

        try:
            payload = {
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            }
            resp = requests.post(
                f"{self.api_url}/sendMessage",
                json=payload,
                timeout=10,
            )
            if resp.status_code == 200:
                return True
            else:
                logger.error(f"❌ Telegram gönderim hatası: {resp.status_code} — {resp.text}")
                return False
        except Exception as e:
            logger.error(f"❌ Telegram bağlantı hatası: {e}")
            return False

    # ─── Bildirim Şablonları ───────────────────────────────────────────

    def notify_bot_started(self):
        """Bot başlatıldığında bildirim gönderir."""
        self._send(
            "🐾 <b>CLAW BOT v3.0 BAŞLATILDI</b>\n\n"
            f"⏰ {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
            "📊 Multi-Agent AI Trading Engine\n"
            "🐂🐻 Bull/Bear Tartışma Aktif\n"
            "━━━━━━━━━━━━━━━━━━━━━"
        )

    def notify_order(self, symbol: str, side: str, qty: int, price: float,
                     order_id: str, sentiment: str = "", agent_decision: dict = None):
        """Emir gönderildiğinde bildirim."""
        emoji = "🟢" if side == "BUY" else "🔴"
        agent_info = ""
        if agent_decision and agent_decision.get("source") == "agents":
            agent_info = (
                f"\n\n🎯 <b>Fon Yöneticisi:</b>\n"
                f"   Güven: {agent_decision.get('confidence', 0):.0%}\n"
                f"   🐂 Bull: {agent_decision.get('bull_score', 0):.0%} vs "
                f"🐻 Bear: {agent_decision.get('bear_score', 0):.0%}\n"
                f"   {agent_decision.get('reasoning', '')[:150]}"
            )

        self._send(
            f"{emoji} <b>EMİR GÖNDERİLDİ — {side}</b>\n\n"
            f"📌 <b>{symbol}</b>\n"
            f"💰 Fiyat: ${price:.2f}\n"
            f"📦 Adet: {qty}\n"
            f"💵 Toplam: ${price * qty:.2f}\n"
            f"🔖 Order: <code>{order_id[:12]}</code>\n"
            f"📰 Sentiment: {sentiment}"
            f"{agent_info}"
        )

    def notify_signal_override(self, symbol: str, original: str, new: str,
                               confidence: float, reasoning: str):
        """Fon Yöneticisi sinyal değiştirdiğinde bildirim."""
        self._send(
            f"🎯 <b>AJAN SİNYAL DEĞİŞİKLİĞİ</b>\n\n"
            f"📌 <b>{symbol}</b>\n"
            f"   {original} → <b>{new}</b>\n"
            f"   Güven: {confidence:.0%}\n"
            f"   📝 {reasoning[:200]}"
        )

    def notify_skip(self, symbol: str, signal: str, reason: str):
        """İşlem atlandığında bildirim (sadece BUY/SELL atlamalarında)."""
        if signal in ("BUY", "SELL"):
            self._send(
                f"⏭️ <b>İŞLEM ATLANDI</b>\n\n"
                f"📌 {symbol} ({signal})\n"
                f"📝 {reason[:200]}"
            )

    def notify_cycle_summary(self, summary: dict):
        """Döngü özeti bildirim."""
        orders = summary.get("orders", [])
        errors = summary.get("errors", [])
        skipped = summary.get("skipped", [])
        duration = summary.get("duration_seconds", 0)

        if not orders and not errors:
            # Sadece emirler veya hatalar varsa bildirim gönder
            return

        text = f"📋 <b>DÖNGÜ ÖZETİ</b>\n⏱ {duration:.1f}s\n\n"

        if orders:
            text += "✅ <b>Emirler:</b>\n"
            for o in orders:
                text += f"   {o['side']} {o['symbol']} x{o['qty']} @ ${o['price']:.2f}\n"

        if errors:
            text += "\n❌ <b>Hatalar:</b>\n"
            for e in errors[:3]:
                text += f"   {e[:100]}\n"

        self._send(text)

    def notify_daily_summary(self, equity: float, daily_pnl: float,
                             positions: list, trades_today: int):
        """Günlük özet bildirim."""
        pnl_emoji = "📈" if daily_pnl >= 0 else "📉"
        pos_text = ""
        for p in positions[:10]:
            sym = p.get("symbol", "?")
            pnl = float(p.get("unrealized_pl", 0))
            emoji = "🟢" if pnl >= 0 else "🔴"
            pos_text += f"   {emoji} {sym}: ${pnl:+.2f}\n"

        self._send(
            f"📊 <b>GÜNLÜK RAPOR</b>\n\n"
            f"💰 Bakiye: ${equity:,.2f}\n"
            f"{pnl_emoji} Günlük P&L: ${daily_pnl:+.2f}\n"
            f"📦 Açık Pozisyon: {len(positions)}\n"
            f"🔄 Bugünkü İşlem: {trades_today}\n\n"
            f"<b>Pozisyonlar:</b>\n{pos_text}"
        )

    def notify_error(self, error: str):
        """Kritik hata bildirimi."""
        self._send(
            f"🚨 <b>KRİTİK HATA</b>\n\n"
            f"❌ {error[:500]}\n\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
