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

        # Gün bazında tek sefer gönderilen bildirimler için işaretçiler
        self._daily_limit_notified = None
        self._daily_summary_sent = None
        self._market_open_notified = None
        self._update_offset = None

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

    def drain_pending_updates(self):
        """
        Başlangıçta bekleyen mesajları tüketir.

        Bot kapalıyken gönderilmiş eski komutların açılışta hepsinin birden
        çalışmasını engeller — "/hepsinikapat" gibi bir komutun günler sonra
        aniden işlemesi istenmez.
        """
        if not self.is_enabled():
            return
        try:
            resp = requests.get(f"{self.api_url}/getUpdates", timeout=10)
            result = resp.json().get("result") or []
            if result:
                self._update_offset = result[-1]["update_id"] + 1
                logger.info(f"📥 {len(result)} bekleyen Telegram mesajı atlandı.")
        except Exception as e:
            logger.warning(f"⚠️ Bekleyen mesajlar temizlenemedi: {e}")

    def poll_commands(self) -> list:
        """
        Telegram'dan yeni komutları çeker.

        Ayrı bir dinleyici süreç yerine her döngüde bir kez yoklanır:
        döngü aralığı kadar gecikme olur ama tek süreç, tek hata noktası.

        Returns:
            Komut adları listesi (baştaki '/' olmadan, küçük harf).
        """
        if not self.is_enabled():
            return []

        params = {"timeout": 0}
        if self._update_offset:
            params["offset"] = self._update_offset

        try:
            resp = requests.get(f"{self.api_url}/getUpdates", params=params, timeout=10)
            data = resp.json()
        except Exception as e:
            logger.warning(f"⚠️ Telegram komutları alınamadı: {e}")
            return []

        if not data.get("ok"):
            return []

        commands = []
        for update in data.get("result", []):
            self._update_offset = update["update_id"] + 1
            message = update.get("message") or {}

            # Sadece yetkili sohbetten gelen komutlar işlenir.
            if str(message.get("chat", {}).get("id")) != str(self.chat_id):
                continue

            text = (message.get("text") or "").strip()
            if text.startswith("/"):
                commands.append(text.split()[0].lstrip("/").lower())

        if commands:
            logger.info(f"📥 Telegram komutu alındı: {', '.join(commands)}")
        return commands

    def notify_command_ack(self, text: str):
        """Komut sonucunu bildirir."""
        self._send(f"🎛️ <b>KOMUT</b>\n\n{text}")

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

    def notify_market_open(self, equity: float, positions: list, regime: dict,
                           universe_size: int) -> bool:
        """
        Piyasa açılışında günün ilk döngüsünde bir kez gönderilir.

        Returns:
            Bu çağrıda gönderildiyse True, bugün zaten gönderildiyse False.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        if self._market_open_notified == today:
            return False
        self._market_open_notified = today

        regime_name = (regime or {}).get("regime", "UNKNOWN")
        regime_emoji = {"RISK_ON": "🟢", "RISK_OFF": "🔴"}.get(regime_name, "⚪")
        regime_line = (regime or {}).get("reason", "")

        if positions:
            pos_text = ""
            total_pl = 0.0
            for p in positions:
                pl = float(p.get("unrealized_pl") or 0)
                total_pl += pl
                emoji = "🟢" if pl >= 0 else "🔴"
                pos_text += (
                    f"   {emoji} <b>{p.get('symbol')}</b> {p.get('qty')} adet "
                    f"@ ${float(p.get('avg_entry_price') or 0):.2f} "
                    f"→ ${pl:+.2f}\n"
                )
            pos_block = (
                f"\n📦 <b>Açık Pozisyonlar ({len(positions)}):</b>\n{pos_text}"
                f"   <i>Toplam açık K/Z: ${total_pl:+.2f}</i>\n"
            )
        else:
            pos_block = "\n📦 <b>Açık pozisyon yok</b> — gün temiz başlıyor.\n"

        self._send(
            f"🔔 <b>PİYASA AÇILDI</b>\n"
            f"📅 {datetime.now().strftime('%d.%m.%Y %H:%M')}\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 Bakiye: <b>${equity:,.2f}</b>\n"
            f"🔍 Takip: {universe_size} hisse\n"
            f"{regime_emoji} Rejim: <b>{regime_name}</b>\n"
            f"   <i>{regime_line}</i>\n"
            f"{pos_block}"
        )
        return True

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
        """
        Fon Yöneticisi teknik sinyali değiştirdiğinde bildirim.

        Değişiklik HOLD'a doğruysa hiçbir emir gönderilmez. Bu durumu emir
        bildirimiyle aynı görünümde yollamak "işlem açıldı" izlenimi veriyordu;
        başlık artık sonucu açıkça söylüyor.
        """
        if new == "HOLD":
            self._send(
                f"🛑 <b>AJAN VETO — İŞLEM YAPILMADI</b>\n\n"
                f"📌 <b>{symbol}</b>\n"
                f"   Teknik sinyal {original} idi, ajanlar HOLD dedi.\n"
                f"   Güven: {confidence:.0%}\n"
                f"   📝 {reasoning[:200]}\n\n"
                f"<i>Pozisyon açılmadı, portföyünüz değişmedi.</i>"
            )
        else:
            self._send(
                f"🎯 <b>AJAN SİNYAL DEĞİŞİKLİĞİ</b>\n\n"
                f"📌 <b>{symbol}</b>\n"
                f"   {original} → <b>{new}</b>\n"
                f"   Güven: {confidence:.0%}\n"
                f"   📝 {reasoning[:200]}"
            )

    def notify_time_stop(self, symbol: str, days: float, progress: float):
        """Zaman stopu ile pozisyon kapatıldığında bildirim."""
        self._send(
            f"⏳ <b>ZAMAN STOPU</b>\n\n"
            f"📌 <b>{symbol}</b> pozisyonu kapatıldı.\n"
            f"   {days:.0f} gündür açıktı, hareket %{progress:.2f}\n\n"
            f"<i>Ne kâra ne zarara giden pozisyon sermayeyi ve bir slotu "
            f"kilitliyordu.</i>"
        )

    def notify_rotation(self, out_symbol: str, out_score: float,
                        in_symbol: str, in_score: float):
        """Rotasyon yapıldığında bildirim."""
        self._send(
            f"🔄 <b>ROTASYON</b>\n\n"
            f"➖ Çıkan: <b>{out_symbol}</b> (skor {out_score:+.2f})\n"
            f"➕ Giren: <b>{in_symbol}</b> (skor {in_score:+.2f})\n\n"
            f"<i>Portföy doluydu; daha güçlü aday zayıflamış pozisyonun "
            f"yerini aldı.</i>"
        )

    def notify_earnings_exit(self, symbol: str, days: int):
        """Bilanço öncesi pozisyon kapatıldığında bildirim."""
        self._send(
            f"📅 <b>BİLANÇO ÖNCESİ ÇIKIŞ</b>\n\n"
            f"📌 <b>{symbol}</b> pozisyonu kapatıldı.\n"
            f"   Bilançoya {days} gün kaldı.\n\n"
            f"<i>Bilanço gap'inde stop-loss koruma sağlamaz — "
            f"tek gerçek koruma pozisyonda olmamak.</i>"
        )

    def notify_protection_repaired(self, symbols: list):
        """Korumasız kalmış pozisyonlara yeniden stop/TP yazıldığında bildirim."""
        self._send(
            f"🛡️ <b>KORUMA EMRİ YENİLENDİ</b>\n\n"
            f"Şu pozisyonların stop-loss/take-profit emri yoktu, yeniden yazıldı:\n"
            f"   {', '.join(symbols)}\n\n"
            f"<i>Bracket bacakları gün sonunda expire olmuştu.</i>"
        )

    def notify_daily_limit_hit(self, equity: float, daily_pnl: float, limit_pct: float):
        """
        Günlük zarar limiti tetiklendiğinde bir kez bildirim gönderir.

        Limit aktifken her döngüde tekrar göndermemek için gün bazında
        tek seferlik tutulur.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        if self._daily_limit_notified == today:
            return
        self._daily_limit_notified = today

        self._send(
            f"⛔ <b>GÜNLÜK ZARAR LİMİTİ AŞILDI</b>\n\n"
            f"💰 Bakiye: ${equity:,.2f}\n"
            f"📉 Günlük P&L: ${daily_pnl:+,.2f}\n"
            f"🚧 Limit: %{limit_pct:.0f}\n\n"
            f"<b>Bugün yeni pozisyon açılmayacak.</b>\n"
            f"<i>Açık pozisyonların stop/take-profit emirleri çalışmaya devam eder.</i>"
        )

    def notify_cycle_summary(self, summary: dict):
        """
        Döngü özeti bildirim.

        Atlanan işlemler burada toplu olarak özetlenir. Sembol başına ayrı
        mesaj göndermek 43 sembollük evrende kullanılamaz hale geliyordu
        (tek döngüde 6+ "limit doldu" mesajı).
        """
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

        # Atlanan BUY/SELL'leri gerekçeye göre grupla — HOLD'lar zaten gürültü.
        actionable_skips = [s for s in skipped if s.get("signal") in ("BUY", "SELL")]
        if actionable_skips:
            grouped = {}
            for s in actionable_skips:
                key = self._skip_reason_key(s.get("reason", ""))
                grouped.setdefault(key, []).append(s["symbol"])
            text += "\n⏭️ <b>Atlananlar:</b>\n"
            for reason, symbols in grouped.items():
                text += f"   {reason}: {', '.join(symbols[:6])}"
                text += f" (+{len(symbols) - 6})\n" if len(symbols) > 6 else "\n"

        if errors:
            text += "\n❌ <b>Hatalar:</b>\n"
            for e in errors[:3]:
                text += f"   {e[:100]}\n"

        self._send(text)

    @staticmethod
    def _skip_reason_key(reason: str) -> str:
        """Uzun gerekçe metnini kısa bir gruplama etiketine indirger."""
        if "zaten açık pozisyon" in reason:
            return "Zaten pozisyonda"
        if "sektöründe zaten" in reason:
            return "Sektör limiti"
        if "Maksimum açık pozisyon" in reason:
            return "Pozisyon limiti dolu"
        if "short açılmaz" in reason:
            return "Pozisyon yok (short kapalı)"
        if "zarar limiti" in reason:
            return "Günlük zarar limiti"
        if "bilanço" in reason.lower():
            return "Bilanço yakın"
        if "rejim" in reason.lower() or "piyasa trendi" in reason.lower():
            return "Piyasa rejimi olumsuz"
        return "Diğer"

    def notify_daily_summary(self, equity: float, daily_pnl: float,
                             positions: list, trades_today: int) -> bool:
        """
        Günlük özet bildirim. Gün başına bir kez gönderilir.

        Returns:
            Bu çağrıda gönderildiyse True, bugün zaten gönderilmişse False.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        if self._daily_summary_sent == today:
            return False
        self._daily_summary_sent = today

        pnl_emoji = "📈" if daily_pnl >= 0 else "📉"
        pnl_pct = (daily_pnl / (equity - daily_pnl) * 100) if (equity - daily_pnl) else 0.0

        ranked = sorted(
            positions,
            key=lambda p: float(p.get("unrealized_pl") or 0),
            reverse=True,
        )

        pos_text = ""
        open_pl = 0.0
        for p in ranked[:10]:
            pl = float(p.get("unrealized_pl") or 0)
            open_pl += pl
            emoji = "🟢" if pl >= 0 else "🔴"
            pos_text += (
                f"   {emoji} <b>{p.get('symbol')}</b> {p.get('qty')} adet → ${pl:+.2f}\n"
            )

        highlight = ""
        if len(ranked) >= 2:
            best, worst = ranked[0], ranked[-1]
            highlight = (
                f"\n🏆 En iyi: {best.get('symbol')} "
                f"${float(best.get('unrealized_pl') or 0):+.2f}\n"
                f"🥀 En kötü: {worst.get('symbol')} "
                f"${float(worst.get('unrealized_pl') or 0):+.2f}\n"
            )

        self._send(
            f"🌙 <b>GÜN SONU RAPORU</b>\n"
            f"📅 {datetime.now().strftime('%d.%m.%Y')}\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 Bakiye: <b>${equity:,.2f}</b>\n"
            f"{pnl_emoji} Günlük P&L: <b>${daily_pnl:+.2f}</b> ({pnl_pct:+.2f}%)\n"
            f"🔄 Bugünkü işlem: {trades_today}\n"
            f"📦 Açık pozisyon: {len(positions)}\n"
            f"{highlight}"
            f"\n<b>Portföy:</b>\n{pos_text or '   (açık pozisyon yok)'}"
            f"\n<i>Açık pozisyonların toplam K/Z'si: ${open_pl:+.2f}</i>"
        )
        return True

    def notify_error(self, error: str):
        """Kritik hata bildirimi."""
        self._send(
            f"🚨 <b>KRİTİK HATA</b>\n\n"
            f"❌ {error[:500]}\n\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
