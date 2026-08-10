"""
main.py — Claw Trading Bot v3.0 Orkestratörü

Ana döngü: Piyasa açıkken belirli aralıklarla çalışır.
Akış: market_data → sinyal → sentiment → ajan tartışması → risk_check → execution → log

Kullanım:
    python main.py              # Sürekli döngü (piyasa açıkken)
    python main.py --once       # Tek seferlik tarama ve çıkış
    python main.py --status     # Hesap durumunu göster
"""

import json
import sys
import os
import time
import signal
import logging
import argparse
from datetime import datetime
from pathlib import Path

# Windows konsol encoding düzeltmesi (cp1254 emoji desteklemez)
if sys.platform == "win32":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Proje kökünü Python path'e ekle
PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from skills.market_data import MarketDataFetcher
from skills.execution import OrderExecutor
from skills.risk_manager import RiskManager
from skills.sentiment import SentimentAnalyzer
from skills.agents import AgentOrchestrator
from skills.notifier import TelegramNotifier

# ─── Logging Ayarları ──────────────────────────────────────────────────

LOG_FORMAT = "%(asctime)s │ %(name)-20s │ %(levelname)-7s │ %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
    datefmt=LOG_DATE_FORMAT,
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(PROJECT_ROOT / "logs" / "bot.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("claw.main")

# ─── Graceful Shutdown ─────────────────────────────────────────────────

_running = True


def _shutdown_handler(signum, frame):
    global _running
    logger.info("🛑 Kapatma sinyali alındı, bot güvenli şekilde durduruluyor...")
    _running = False


signal.signal(signal.SIGINT, _shutdown_handler)
signal.signal(signal.SIGTERM, _shutdown_handler)


# ─── Config Yükleme ───────────────────────────────────────────────────

def load_config() -> dict:
    """config/settings.json dosyasından konfigürasyonu yükler."""
    config_path = PROJECT_ROOT / "config" / "settings.json"
    if not config_path.exists():
        logger.error(f"❌ Config dosyası bulunamadı: {config_path}")
        logger.error("config/settings.json dosyasını oluşturun ve API anahtarlarınızı ekleyin.")
        sys.exit(1)

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    logger.info("✅ Konfigürasyon yüklendi")
    return config


# ─── Ana Trading Döngüsü ──────────────────────────────────────────────

def run_trading_cycle(
    market_data: MarketDataFetcher,
    executor: OrderExecutor,
    risk_mgr: RiskManager,
    sentiment_analyzer: SentimentAnalyzer,
    agent_orchestrator: AgentOrchestrator,
    notifier: TelegramNotifier,
    config: dict,
) -> dict:
    """
    Tek bir trading döngüsü çalıştırır.

    Returns:
        Döngü özet raporu
    """
    cycle_start = datetime.now()
    summary = {
        "timestamp": cycle_start.isoformat(),
        "signals": [],
        "orders": [],
        "skipped": [],
        "errors": [],
    }

    # 1. Piyasa açık mı?
    try:
        if not executor.is_market_open():
            logger.info("⏸️ Piyasa kapalı, döngü atlanıyor.")
            summary["status"] = "MARKET_CLOSED"
            return summary
    except Exception as e:
        logger.error(f"❌ Piyasa durumu kontrol edilemedi: {e}")
        summary["errors"].append(f"Clock check: {e}")
        summary["status"] = "ERROR"
        return summary

    # 2. Hesap bilgilerini al
    try:
        equity = executor.get_equity()
        risk_mgr.set_start_equity(equity)
    except Exception as e:
        logger.error(f"❌ Hesap bilgisi alınamadı: {e}")
        summary["errors"].append(f"Account: {e}")
        summary["status"] = "ERROR"
        return summary

    # 3. Açık pozisyonları al
    try:
        positions = executor.get_positions()
    except Exception as e:
        logger.error(f"❌ Pozisyonlar alınamadı: {e}")
        positions = []
        summary["errors"].append(f"Positions: {e}")

    # 4. Tüm sembolleri tara
    logger.info(f"🔍 Sembol taraması başlıyor... ({len(config['trading']['symbols'])} sembol)")
    signals = market_data.scan_all_symbols()

    # Pozisyon slotları sınırlı (risk.max_open_positions). Sinyaller liste
    # sırasıyla işlenirse slotlar config'de önce yazan sembollere gider.
    # Skor gücüne göre sıralayınca slotlar en güçlü adaylara gider.
    signals.sort(key=lambda s: abs(s.get("score") or 0), reverse=True)

    # 4.5. LLM katmanına giden aday sayısını sınırla.
    # Claude maliyeti aksiyonlu sinyal sayısıyla büyür, o da evren büyüklüğüyle.
    # Sinyaller skora göre sıralı olduğu için baştan N tanesi en güçlü adaylar.
    # Tavan dışında kalan sinyaller iptal olmaz: teknik sinyalleriyle akmaya
    # devam eder, sadece LLM yorumu almazlar. Böylece bütçe bir çıkışı engellemez.
    max_llm = config["trading"].get("max_llm_candidates", 5)
    actionable = [s for s in signals if s["signal"] in ("BUY", "SELL")]
    llm_symbols = {s["symbol"] for s in actionable[:max_llm]}

    if len(actionable) > len(llm_symbols):
        logger.info(
            f"💰 Maliyet tavanı: {len(actionable)} aksiyonlu sinyalden en güçlü "
            f"{len(llm_symbols)} tanesi LLM katmanına gidiyor "
            f"({', '.join(sorted(llm_symbols))})"
        )

    # 4.6. Sentiment analizi — sadece LLM tavanına giren semboller için.
    sentiments = {}
    if sentiment_analyzer.is_enabled():
        if llm_symbols:
            logger.info(
                f"🧠 Sentiment analizi çalıştırılıyor "
                f"({len(llm_symbols)}/{len(signals)} sembol)..."
            )
            sentiments = sentiment_analyzer.analyze_batch(sorted(llm_symbols))
        else:
            logger.info("🧠 Aksiyonlu sinyal yok, sentiment analizi atlanıyor.")

    for sig in signals:
        summary["signals"].append(sig)

        if sig["signal"] == "ERROR":
            summary["errors"].append(f"{sig['symbol']}: {sig['reason']}")
            continue

        # 5. Sentiment verisi
        sent = sentiments.get(sig["symbol"], sentiment_analyzer._get_default_response())
        sig["sentiment"] = sent

        # 5.5 Çoklu-Ajan Karar Sistemi (aktifse, ve maliyet tavanına girdiyse)
        if sig["symbol"] in llm_symbols:
            agent_decision = agent_orchestrator.run_analysis(sig["symbol"], sig, sent)
        else:
            agent_decision = agent_orchestrator._get_default_decision(sig["signal"])
        sig["agent_decision"] = agent_decision

        # Ajan sistemi aktifse, Fon Yöneticisi kararını kullan
        if agent_decision.get("source") == "agents":
            fm_decision = agent_decision["decision"]
            fm_confidence = agent_decision.get("confidence", 0)
            fm_reasoning = agent_decision.get("reasoning", "")

            # Fon Yöneticisi teknik sinyali override edebilir
            if fm_decision != sig["signal"]:
                logger.info(
                    f"🎯 {sig['symbol']}: Fon Yöneticisi sinyal değiştirdi: "
                    f"{sig['signal']} → {fm_decision} (güven: {fm_confidence:.0%})"
                )
                sig["original_signal"] = sig["signal"]
                sig["signal"] = fm_decision
                sig["reason"] = f"Ajan kararı: {fm_reasoning}"
                notifier.notify_signal_override(
                    sig["symbol"], sig["original_signal"], fm_decision,
                    fm_confidence, fm_reasoning,
                )
        else:
            # Ajan devre dışı → eski sentiment filtresi
            if sig["signal"] == "BUY" and sent["sentiment"] == "BEARISH" and sent["confidence"] >= 0.5:
                reason = (
                    f"🛑 Sentiment filtresi: BEARISH (skor: {sent['score']:.2f}, "
                    f"güven: {sent['confidence']:.0%}). Alım engellendi."
                )
                logger.warning(f"🔴 {sig['symbol']}: {reason}")
                risk_mgr.log_decision(
                    symbol=sig["symbol"], signal="BUY", decision="SENTIMENT_RED",
                    reason=reason, qty=0, price=sig["price"],
                )
                summary["skipped"].append({"symbol": sig["symbol"], "signal": "BUY", "reason": reason})
                continue

        # 6. Risk kontrolü
        check = risk_mgr.pre_trade_check(sig, equity, positions)

        if not check["approved"]:
            summary["skipped"].append({
                "symbol": sig["symbol"],
                "signal": sig["signal"],
                "reason": check["reason"],
            })
            continue

        # 6.5. Pozisyon boyutu ayarlaması (ajan veya sentiment bazlı)
        final_qty = check["qty"]
        if agent_decision.get("source") == "agents":
            # Fon Yöneticisi pozisyon modifier kullanır
            modifier = agent_decision.get("position_modifier", 1.0)
            final_qty = max(1, int(check["qty"] * modifier))
            if modifier < 1.0:
                logger.info(
                    f"🎯 {sig['symbol']}: Fon Yöneticisi pozisyon ayarladı: "
                    f"{check['qty']} → {final_qty} adet (modifier: {modifier:.0%})"
                )
        elif sig["signal"] == "BUY" and sent["sentiment"] == "NEUTRAL":
            final_qty = max(1, int(check["qty"] * 0.75))
            logger.info(
                f"⚪ {sig['symbol']}: Sentiment NEUTRAL, pozisyon küçültüldü: "
                f"{check['qty']} → {final_qty} adet"
            )

        # 7. Emir gönder
        try:
            if sig["signal"] == "BUY":
                order = executor.submit_bracket_order(
                    symbol=sig["symbol"],
                    qty=final_qty,
                    side="buy",
                    current_price=sig["price"],
                )
                sentiment_note = f" | Sentiment: {sent['sentiment']}"
                risk_mgr.log_decision(
                    symbol=sig["symbol"],
                    signal="BUY",
                    decision="ONAYLANDI",
                    reason=check["reason"] + sentiment_note,
                    qty=final_qty,
                    price=sig["price"],
                    result=f"Order ID: {order['id'][:8]}...",
                )
                summary["orders"].append({
                    "symbol": sig["symbol"],
                    "side": "BUY",
                    "qty": final_qty,
                    "price": sig["price"],
                    "order_id": order["id"],
                    "sentiment": sent["sentiment"],
                })
                notifier.notify_order(
                    sig["symbol"], "BUY", final_qty, sig["price"],
                    order["id"], sent["sentiment"], agent_decision,
                )
                # Pozisyon listesi döngü başında bir kez çekiliyor. Aynı döngüde
                # açtığımız pozisyonu eklemezsek max_open_positions kontrolü her
                # sembolde eski sayıyı görür ve limit sessizce aşılır.
                positions.append({"symbol": sig["symbol"], "qty": str(final_qty)})

            elif sig["signal"] == "SELL":
                # Mevcut pozisyonu kapat
                result = executor.close_position(sig["symbol"])
                risk_mgr.log_decision(
                    symbol=sig["symbol"],
                    signal="SELL",
                    decision="ONAYLANDI",
                    reason=check["reason"],
                    qty=check["qty"],
                    price=sig["price"],
                    result="Pozisyon kapatıldı",
                )
                summary["orders"].append({
                    "symbol": sig["symbol"],
                    "side": "SELL",
                    "qty": check["qty"],
                    "price": sig["price"],
                    "order_id": result.get("id", "N/A"),
                })
                # Kapatılan pozisyon listeden düşmeli, yoksa açılan slot
                # bu döngüde tekrar kullanılamaz.
                positions = [p for p in positions if p["symbol"] != sig["symbol"]]

        except Exception as e:
            error_msg = f"❌ {sig['symbol']} emir hatası: {e}"
            logger.error(error_msg)
            risk_mgr.log_decision(
                symbol=sig["symbol"],
                signal=sig["signal"],
                decision="HATA",
                reason=str(e),
                qty=final_qty,
                price=sig["price"],
                result="BAŞARISIZ",
            )
            summary["errors"].append(error_msg)

    # 7. Döngü özeti
    duration = (datetime.now() - cycle_start).total_seconds()
    summary["status"] = "COMPLETED"
    summary["duration_seconds"] = round(duration, 2)

    logger.info(
        f"✅ Döngü tamamlandı ({duration:.1f}s) | "
        f"Sinyaller: {len(summary['signals'])} | "
        f"Emirler: {len(summary['orders'])} | "
        f"Atlanan: {len(summary['skipped'])} | "
        f"Hatalar: {len(summary['errors'])}"
    )

    return summary


# ─── Hesap Durumu Raporu ───────────────────────────────────────────────

def show_status(executor: OrderExecutor, risk_mgr: RiskManager):
    """Hesap ve bot durumunu konsola yazdırır."""
    print("\n" + "=" * 60)
    print("  🐾 CLAW TRADING BOT — Durum Raporu")
    print("=" * 60)

    try:
        account = executor.get_account()
        print(f"\n  💰 Toplam Bakiye:    ${float(account['equity']):>12,.2f}")
        print(f"  💵 Nakit:            ${float(account['cash']):>12,.2f}")
        print(f"  📊 Alım Gücü:       ${float(account['buying_power']):>12,.2f}")
        print(f"  📈 Portföy Değeri:   ${float(account['portfolio_value']):>12,.2f}")
    except Exception as e:
        print(f"\n  ❌ Hesap bilgisi alınamadı: {e}")

    try:
        positions = executor.get_positions()
        print(f"\n  📋 Açık Pozisyonlar ({len(positions)}):")
        if positions:
            for p in positions:
                pnl = float(p.get("unrealized_pl", 0))
                emoji = "🟢" if pnl >= 0 else "🔴"
                print(
                    f"     {emoji} {p['symbol']:6s} | "
                    f"{p['qty']:>4s} adet @ ${float(p['avg_entry_price']):>8.2f} | "
                    f"P&L: ${pnl:>+8.2f}"
                )
        else:
            print("     (Açık pozisyon yok)")
    except Exception as e:
        print(f"\n  ❌ Pozisyonlar alınamadı: {e}")

    risk_status = risk_mgr.get_status()
    print(f"\n  📊 Risk Durumu:")
    print(f"     Tarih:            {risk_status['trading_date']}")
    print(f"     Günlük P&L:       ${risk_status['daily_pnl']:>+8.2f}")
    print(f"     Bugünkü İşlem:    {risk_status['trades_today']}")
    print(f"     Günlük Kilitli:   {'EVET ⛔' if risk_status['daily_locked'] else 'Hayır ✅'}")

    print("\n" + "=" * 60 + "\n")


# ─── Ana Giriş Noktası ────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="🐾 Claw Trading Bot — Disiplinli ve Risk Odaklı Otomatik Trading",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Örnekler:
  python main.py              Sürekli döngü (piyasa açıkken)
  python main.py --once       Tek seferlik tarama
  python main.py --status     Hesap durumunu göster
        """,
    )
    parser.add_argument("--once", action="store_true", help="Tek döngü çalıştır ve çık")
    parser.add_argument("--status", action="store_true", help="Hesap durumunu göster")
    args = parser.parse_args()

    # Banner
    print("""
    ╔═══════════════════════════════════════════════════╗
    ║  🐾 CLAW TRADING BOT v3.0                        ║
    ║  Multi-Agent AI Trading Engine                    ║
    ║  Bull/Bear Debate + Fund Manager Decision         ║
    ║  5 Indicators + Sentiment + Agent Reasoning       ║
    ║  Alpaca Paper Trading                             ║
    ╚═══════════════════════════════════════════════════╝
    """)

    # Config yükle
    config = load_config()

    # Modülleri başlat
    market_data = MarketDataFetcher(config)
    executor = OrderExecutor(config)
    risk_mgr = RiskManager(config)
    sentiment_analyzer = SentimentAnalyzer(config)
    agent_orchestrator = AgentOrchestrator(config)
    notifier = TelegramNotifier(config)

    if sentiment_analyzer.is_enabled():
        logger.info("🧠 Sentiment analizi aktif (Claude + Finnhub)")
    if agent_orchestrator.is_enabled():
        logger.info("🏛️ Çoklu-ajan sistemi aktif (Bull/Bear Tartışma + Fon Yöneticisi)")
    if notifier.is_enabled():
        logger.info("📱 Telegram bildirimleri aktif")
        notifier.notify_bot_started()

    logger.info("🚀 Bot başlatılıyor...")

    # Status modu
    if args.status:
        show_status(executor, risk_mgr)
        return

    # Tek seferlik mod
    if args.once:
        logger.info("🔂 Tek seferlik mod — bir döngü çalıştırılacak")
        summary = run_trading_cycle(market_data, executor, risk_mgr, sentiment_analyzer, agent_orchestrator, notifier, config)
        print(f"\n📋 Döngü Özeti: {json.dumps(summary, indent=2, default=str)}")
        return

    # Sürekli döngü
    interval = config["trading"]["check_interval_seconds"]
    logger.info(f"♻️ Sürekli mod — her {interval} saniyede bir kontrol edilecek")

    while _running:
        try:
            summary = run_trading_cycle(market_data, executor, risk_mgr, sentiment_analyzer, agent_orchestrator, notifier, config)

            # Telegram döngü özeti
            notifier.notify_cycle_summary(summary)

            if summary.get("status") == "MARKET_CLOSED":
                logger.info(f"😴 Piyasa kapalı, {interval * 5} saniye bekleniyor...")
                for _ in range(interval * 5):
                    if not _running:
                        break
                    time.sleep(1)
            else:
                logger.info(f"⏳ Sonraki döngü {interval} saniye sonra...")
                for _ in range(interval):
                    if not _running:
                        break
                    time.sleep(1)

        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.error(f"❌ Beklenmeyen hata: {e}", exc_info=True)
            logger.info(f"🔄 {interval} saniye sonra tekrar denenecek...")
            for _ in range(interval):
                if not _running:
                    break
                time.sleep(1)

    logger.info("👋 Claw Trading Bot kapatıldı. Güle güle!")


if __name__ == "__main__":
    main()
