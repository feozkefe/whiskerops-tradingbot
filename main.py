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
import re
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
from skills.fundamentals import FundamentalsProvider
from skills.store import TradeStore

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
# Telegram /durdur ile yeni pozisyon açma durdurulur. Çıkışlar ve koruma
# emirleri çalışmaya devam eder — duraklatma "riski dondur" demek değil,
# "yeni risk alma" demek.
_paused = False
# En son LLM analizi yapılan bar. Aynı bar tekrar analiz edilmez.
_last_analyzed_bar = None


def _shutdown_handler(signum, frame):
    global _running
    logger.info("🛑 Kapatma sinyali alındı, bot güvenli şekilde durduruluyor...")
    _running = False


signal.signal(signal.SIGINT, _shutdown_handler)
signal.signal(signal.SIGTERM, _shutdown_handler)


# ─── Config Yükleme ───────────────────────────────────────────────────

_ENV_PLACEHOLDER = re.compile(r"^\$\{([A-Z0-9_]+)\}$")


def _load_env_file(path: Path):
    """
    .env dosyasını okuyup ortam değişkenlerine yazar.

    Zaten tanımlı değişkenler ezilmez — böylece CI veya kabuk üzerinden
    verilen değerler .env'i geçersiz kılabilir.
    """
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        # Tırnak içine alınmış değerleri soy
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def _resolve_env(node):
    """Config ağacındaki "${DEGISKEN}" yer tutucularını gerçek değerlerle değiştirir."""
    if isinstance(node, dict):
        return {key: _resolve_env(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_resolve_env(item) for item in node]
    if isinstance(node, str):
        match = _ENV_PLACEHOLDER.match(node)
        if match:
            var_name = match.group(1)
            value = os.environ.get(var_name, "")
            if not value:
                logger.error(
                    f"❌ {var_name} tanımlı değil. .env dosyanızı kontrol edin "
                    f"(.env.example dosyasını kopyalayıp doldurun)."
                )
                sys.exit(1)
            return value
    return node


def load_config() -> dict:
    """config/settings.json dosyasından konfigürasyonu yükler."""
    config_path = PROJECT_ROOT / "config" / "settings.json"
    if not config_path.exists():
        logger.error(f"❌ Config dosyası bulunamadı: {config_path}")
        logger.error("config/settings.json dosyasını oluşturun ve API anahtarlarınızı ekleyin.")
        sys.exit(1)

    _load_env_file(PROJECT_ROOT / ".env")

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    # Anahtarlar settings.json'da değil .env'de durur; burada yerine konur.
    config = _resolve_env(config)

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
    fundamentals: FundamentalsProvider = None,
    store: TradeStore = None,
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

    # 2. Hesap bilgilerini al ve günlük zarar durumunu senkronize et
    try:
        account = executor.get_account()
        equity = float(account["equity"])
        last_equity = float(account.get("last_equity") or 0)

        locked = risk_mgr.sync_from_account(equity, last_equity)
        summary["daily_pnl"] = round(risk_mgr.get_status()["daily_pnl"], 2)

        if locked:
            logger.warning("⛔ Günlük zarar limiti aktif — bu döngüde yeni pozisyon açılmayacak.")
            notifier.notify_daily_limit_hit(
                equity, risk_mgr.get_status()["daily_pnl"], risk_mgr.get_status()["daily_loss_limit_pct"]
            )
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

    # 3.2. Korumasız pozisyon var mı? Varsa stop/take-profit yeniden yazılır.
    # Yeni pozisyon açmadan ÖNCE çalışır: eldeki sermayeyi korumak, yenisini
    # riske atmaktan önce gelir.
    try:
        repaired = reconcile_position_protection(executor, positions, notifier)
        if repaired:
            summary["protection_repaired"] = repaired
    except Exception as e:
        logger.error(f"❌ Koruma mutabakatı başarısız: {e}")
        summary["errors"].append(f"Protection: {e}")

    # 3.3. Bilanço öncesi çıkış.
    # Girişi engelleyip elde tutmaya devam etmek asimetrikti: aynı gap
    # riskini açmayı tehlikeli bulup taşımayı kabul ediyorduk. Stop emri
    # gap'te korumadığı için tek gerçek koruma pozisyonda olmamaktır.
    if fundamentals is not None and config.get("fundamentals", {}).get("exit_before_earnings", True):
        for position in list(positions):
            symbol = position.get("symbol")
            if not symbol or not position.get("avg_entry_price"):
                continue

            in_blackout, blackout_reason = fundamentals.earnings_blackout(symbol)
            if not in_blackout:
                continue

            days = fundamentals.days_until_earnings(symbol)
            logger.warning(f"📅 {symbol}: bilançoya {days} gün kaldı — pozisyon kapatılıyor.")
            try:
                executor.close_position(symbol)
                positions = [p for p in positions if p["symbol"] != symbol]
                risk_mgr.record_trade()
                risk_mgr.log_decision(
                    symbol=symbol, signal="SELL", decision="ONAYLANDI",
                    reason=f"Bilanço öncesi çıkış ({days} gün kaldı)",
                    qty=position.get("qty", 0), price=float(position.get("current_price") or 0),
                    result="Pozisyon kapatıldı",
                )
                summary["orders"].append({
                    "symbol": symbol, "side": "SELL",
                    "qty": position.get("qty", 0),
                    "price": float(position.get("current_price") or 0),
                    "order_id": "earnings-exit",
                })
                notifier.notify_earnings_exit(symbol, days)
            except Exception as e:
                logger.error(f"❌ {symbol} bilanço çıkışı başarısız: {e}")
                summary["errors"].append(f"Earnings exit {symbol}: {e}")

    # 3.5. Piyasa rejimi — düşüş rejiminde yeni long açılmaz.
    # Döngü başına bir kez hesaplanır, tüm sembolleri ilgilendirir.
    regime = {"ok": True, "regime": "DISABLED", "reason": "Rejim filtresi kapalı."}
    if config.get("market_regime", {}).get("enabled", False):
        regime = market_data.get_market_regime()
    summary["regime"] = regime.get("regime")

    if not regime["ok"]:
        logger.warning(f"🔴 Piyasa rejimi olumsuz — yeni alım yapılmayacak. {regime['reason']}")

    # 3.6. Günün ilk açık döngüsünde "piyasa açıldı" bildirimi.
    # Notifier gün başına bir kez gönderir, bu yüzden her döngüde çağrılabilir
    # ve bot gün ortasında yeniden başlatılsa da tekrar mesaj atmaz.
    if notifier.notify_market_open(
        equity=equity,
        positions=positions,
        regime=regime,
        universe_size=len(config["trading"]["symbols"]),
    ):
        logger.info("🔔 Piyasa açılış bildirimi gönderildi.")

    # 4. Tüm sembolleri tara
    logger.info(f"🔍 Sembol taraması başlıyor... ({len(config['trading']['symbols'])} sembol)")
    signals = market_data.scan_all_symbols()

    # 4.5. LLM katmanına giden aday sayısını sınırla.
    # Claude maliyeti aksiyonlu sinyal sayısıyla büyür, o da evren büyüklüğüyle.
    # Tavan yön gözetmez, en güçlü sinyalleri seçer. Tavan dışında kalanlar
    # iptal olmaz: teknik sinyalleriyle akmaya devam eder, sadece LLM yorumu
    # almazlar. Böylece bütçe hiçbir zaman bir çıkışı engellemez.
    max_llm = config["trading"].get("max_llm_candidates", 5)
    actionable = sorted(
        [s for s in signals if s["signal"] in ("BUY", "SELL")],
        key=lambda s: abs(s.get("score") or 0),
        reverse=True,
    )
    llm_symbols = {s["symbol"] for s in actionable[:max_llm]}

    # İşleme sırası: önce SELL'ler, sonra güce göre BUY'lar.
    # Satışlar pozisyon slotu açtığı için önce işlenmeli — aksi halde açılan
    # slot, o sırada zaten reddedilmiş daha güçlü adaylar yerine sonradan
    # gelen zayıf bir adaya gidiyordu.
    signals.sort(key=lambda s: (s.get("signal") != "SELL", -abs(s.get("score") or 0)))

    if len(actionable) > len(llm_symbols):
        logger.info(
            f"💰 Maliyet tavanı: {len(actionable)} aksiyonlu sinyalden en güçlü "
            f"{len(llm_symbols)} tanesi LLM katmanına gidiyor "
            f"({', '.join(sorted(llm_symbols))})"
        )

    # 4.52. Zaman stopu — hiçbir yere gitmeyen pozisyon sermayeyi kilitler.
    # Ne stop ne hedef tetikleniyor, sinyal de çıkış demiyorsa pozisyon
    # süresiz durabiliyordu. Bir slot işgal etmenin de maliyeti var.
    ts_cfg = config.get("time_stop", {})
    if ts_cfg.get("enabled", False) and store is not None:
        max_days = ts_cfg.get("max_holding_days", 20)
        min_progress = ts_cfg.get("min_progress_pct", 1.0)

        for position in list(positions):
            symbol = position.get("symbol")
            if not symbol or not position.get("avg_entry_price"):
                continue

            age = store.position_age_days(symbol)
            if age is None or age < max_days:
                continue

            progress = abs(float(position.get("unrealized_plpc") or 0) * 100)
            if progress >= min_progress:
                continue  # hareket var, zamana bırak

            logger.warning(
                f"⏳ {symbol}: {age:.0f} gündür açık ve %{progress:.2f} hareket "
                f"(eşik %{min_progress}) — zaman stopu, pozisyon kapatılıyor."
            )
            try:
                executor.close_position(symbol)
                positions = [p for p in positions if p["symbol"] != symbol]
                risk_mgr.record_trade()
                summary["orders"].append({
                    "symbol": symbol, "side": "SELL",
                    "qty": position.get("qty", 0),
                    "price": float(position.get("current_price") or 0),
                    "order_id": "time-stop",
                })
                notifier.notify_time_stop(symbol, age, progress)
            except Exception as e:
                logger.error(f"❌ {symbol} zaman stopu başarısız: {e}")
                summary["errors"].append(f"Time stop {symbol}: {e}")

    # 4.55. Aynı barı tekrar tekrar analiz etme.
    # Günlük barda sinyal gün içinde değişemez; her döngüde LLM çağırmak
    # aynı sonucu üretip parayı yakıyordu (günde 10 döngü = 10x maliyet).
    global _last_analyzed_bar
    latest_bar = max(
        (str(s.get("timestamp") or "") for s in signals if s.get("signal") != "ERROR"),
        default="",
    )
    if latest_bar and latest_bar == _last_analyzed_bar:
        if llm_symbols:
            logger.info(f"⏭️ Yeni bar yok ({latest_bar[:16]}), LLM katmanı atlanıyor.")
        llm_symbols = set()
    elif latest_bar:
        _last_analyzed_bar = latest_bar

    # 4.57. Rotasyon — portföy doluyken daha iyi aday çıkarsa takas.
    # Bu olmadan sıralamanın dolu portföyde hükmü yok: skoru 0.65 olan
    # adaylar, skoru 0.15'e düşmüş bir pozisyon slot işgal ettiği için
    # reddediliyordu. Eşik olmadan bot sürekli takas yapıp komisyon yer.
    rot_cfg = config.get("rotation", {})
    if (
        rot_cfg.get("enabled", False)
        and not _paused
        and regime["ok"]
        and len(positions) >= config["risk"]["max_open_positions"]
    ):
        advantage = rot_cfg.get("min_score_advantage", 0.30)
        swaps_left = rot_cfg.get("max_swaps_per_cycle", 1)

        min_hold = rot_cfg.get("min_holding_days", 3)
        scored = {s["symbol"]: (s.get("score") or 0) for s in signals}

        # Yeni açılmış pozisyonlar rotasyona kapalı. Aksi halde bot saatler
        # önce aldığı hisseyi biraz daha yüksek skorlu bir aday için satıp
        # iki yönlü spread ödüyor — skor gürültüsü işlem maliyetine dönüşür.
        held = set()
        for p in positions:
            symbol = p.get("symbol")
            if not symbol:
                continue
            age = store.position_age_days(symbol) if store is not None else None
            if age is not None and age < min_hold:
                logger.debug(f"↩️ {symbol}: {age:.1f} gün, rotasyona kapalı (min {min_hold})")
                continue
            held.add(symbol)

        # En zayıf pozisyon: skoru en düşük olan (negatif = zayıflamış)
        held_scored = [(sym, scored.get(sym, 0)) for sym in held if sym in scored]
        candidates = [
            s for s in signals
            if s["signal"] == "BUY" and s["symbol"] not in held
        ]

        while swaps_left > 0 and held_scored and candidates:
            weakest_sym, weakest_score = min(held_scored, key=lambda x: x[1])
            best = max(candidates, key=lambda s: s.get("score") or 0)
            best_score = best.get("score") or 0

            if best_score < weakest_score + advantage:
                break  # kayda değer üstünlük yok, takas etme

            logger.info(
                f"🔄 Rotasyon: {best['symbol']} (skor {best_score:+.2f}) → "
                f"{weakest_sym} (skor {weakest_score:+.2f}) yerine geçiyor. "
                f"Üstünlük {best_score - weakest_score:+.2f} >= {advantage}"
            )
            try:
                executor.close_position(weakest_sym)
                positions = [p for p in positions if p["symbol"] != weakest_sym]
                risk_mgr.record_trade()
                summary["orders"].append({
                    "symbol": weakest_sym, "side": "SELL", "qty": 0,
                    "price": 0.0, "order_id": "rotation",
                })
                summary.setdefault("rotations", []).append(
                    {"out": weakest_sym, "in": best["symbol"]}
                )
                notifier.notify_rotation(weakest_sym, weakest_score,
                                         best["symbol"], best_score)
                # Slot açıldı; adayın alımı normal akışta yapılacak.
                held_scored = [x for x in held_scored if x[0] != weakest_sym]
                candidates = [c for c in candidates if c["symbol"] != best["symbol"]]
                swaps_left -= 1
            except Exception as e:
                logger.error(f"❌ Rotasyon başarısız ({weakest_sym}): {e}")
                summary["errors"].append(f"Rotation {weakest_sym}: {e}")
                break

    # 4.6. Haber/sentiment verisi.
    # single modda ayrı sentiment çağrısı yapılmaz — kapı bekçisi ham
    # başlıkları kendi okur, iki ayrı LLM çağrısı gereksiz.
    sentiments = {}
    news_by_symbol = {}
    single_mode = config.get("agents", {}).get("mode", "single") == "single"

    if llm_symbols and single_mode:
        for symbol in sorted(llm_symbols):
            try:
                news_by_symbol[symbol] = sentiment_analyzer._fetch_news(symbol)
            except Exception as e:
                logger.warning(f"⚠️ {symbol} haberleri alınamadı: {e}")
                news_by_symbol[symbol] = []
        logger.info(f"📰 {len(llm_symbols)} sembol için haber başlıkları çekildi (LLM'siz).")
    elif sentiment_analyzer.is_enabled():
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
            held = next((p for p in positions if p["symbol"] == sig["symbol"]), None)
            portfolio_context = {
                "holds_symbol": held is not None,
                "qty": held.get("qty") if held else None,
                "avg_entry_price": float(held.get("avg_entry_price") or 0) if held else 0.0,
                "unrealized_pl": float(held.get("unrealized_pl") or 0) if held else 0.0,
                "unrealized_plpc": float(held.get("unrealized_plpc") or 0) * 100 if held else 0.0,
                "open_positions": len(positions),
                "max_positions": config["risk"]["max_open_positions"],
                "equity": equity,
                "daily_pnl": risk_mgr.get_status()["daily_pnl"],
                "market_regime": regime.get("regime"),
            }
            agent_decision = agent_orchestrator.run_analysis(
                sig["symbol"], sig, sent, portfolio_context,
                news_items=news_by_symbol.get(sig["symbol"]),
            )
        else:
            agent_decision = agent_orchestrator._get_default_decision(sig["signal"])
        sig["agent_decision"] = agent_decision

        # Ajan sistemi aktifse, Fon Yöneticisi kararını kullan
        if agent_decision.get("source") == "agents":
            fm_decision = agent_decision["decision"]
            fm_confidence = agent_decision.get("confidence", 0)
            fm_reasoning = agent_decision.get("reasoning", "")

            # GUARDRAIL: ajan katmanı bir risk filtresidir, sinyal üreticisi değil.
            # Teknik katman BUY demediyse ajan yeni pozisyon AÇTIRAMAZ. Aksi halde
            # tek bir halüsinasyon, düşüş sinyali veren bir hisseyi alıma çevirebilir
            # (testte AMD teknik olarak -0.65 SELL iken ajan BUY'a çevirmişti).
            # Ajan hâlâ veto edebilir (→ HOLD) ve pozisyonu küçültebilir.
            if fm_decision == "BUY" and sig["signal"] != "BUY":
                logger.warning(
                    f"🛡️ {sig['symbol']}: Ajan {sig['signal']} → BUY çevirmek istedi, "
                    f"engellendi. Teknik katman onaylamadan yeni pozisyon açılmaz. "
                    f"HOLD'a düşürüldü."
                )
                fm_decision = "HOLD"
                agent_decision["decision"] = "HOLD"
                agent_decision["guardrail"] = f"{sig['signal']}→BUY yükseltmesi engellendi"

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

        # 5.8. Alım öncesi sert filtreler. Yalnızca yeni alımları engeller —
        # bir çıkış hiçbir zaman filtreye takılmamalı.
        if sig["signal"] == "BUY":
            blocked_reason = None

            if _paused:
                blocked_reason = "⏸️ Bot duraklatıldı (/devam ile açılır), yeni pozisyon açılmıyor."
            elif not regime["ok"]:
                blocked_reason = (
                    f"🔴 Piyasa rejimi olumsuz. {regime['reason']} "
                    f"Düşüş rejiminde yeni long açılmıyor."
                )
            elif fundamentals is not None:
                in_blackout, earnings_reason = fundamentals.earnings_blackout(sig["symbol"])
                if in_blackout:
                    blocked_reason = earnings_reason

            if blocked_reason:
                logger.info(f"⛔ {sig['symbol']}: {blocked_reason}")
                risk_mgr.log_decision(
                    symbol=sig["symbol"], signal="BUY", decision="ATLANDI",
                    reason=blocked_reason, qty=0, price=sig["price"],
                )
                summary["skipped"].append({
                    "symbol": sig["symbol"], "signal": "BUY", "reason": blocked_reason,
                })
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
                risk_mgr.record_trade()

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
                risk_mgr.record_trade()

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

    # 7.5. Kararları ve gerçekleşen dolumları kalıcı kayda geç.
    # Tek noktadan yazıyoruz: döngü içindeki her çıkış yoluna ayrı çağrı
    # koymak yerine özetten mutabakat yapıyoruz, böylece hiçbir sembol
    # kayıt dışı kalmıyor.
    if store is not None:
        try:
            cycle_id = cycle_start.isoformat()
            ordered = {o["symbol"]: o for o in summary["orders"]}
            skipped = {s["symbol"]: s for s in summary["skipped"]}

            for sig in summary["signals"]:
                symbol = sig.get("symbol")
                if symbol in ordered:
                    action = "ONAYLANDI"
                    reason = f"Emir gönderildi: {ordered[symbol]['side']}"
                    qty = ordered[symbol].get("qty") or 0
                elif symbol in skipped:
                    action = "ATLANDI"
                    reason = skipped[symbol].get("reason", "")
                    qty = 0
                else:
                    action = "HATA"
                    reason = sig.get("reason", "")
                    qty = 0

                store.record_decision(
                    cycle_id, sig, action, reason, qty, regime.get("regime")
                )

            sync_result = store.sync(executor)
            summary["store"] = sync_result
        except Exception as e:
            logger.error(f"❌ Kayıt katmanı hatası: {e}")
            summary["errors"].append(f"Store: {e}")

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


def handle_telegram_commands(notifier, executor, risk_mgr, store):
    """
    Telegram'dan gelen kontrol komutlarını işler.

    Desteklenen: /durum, /durdur, /devam, /hepsinikapat, /rapor, /yardim
    """
    global _paused, _running

    for command in notifier.poll_commands():
        try:
            if command in ("durum", "status"):
                account = executor.get_account()
                positions = executor.get_positions()
                lines = [
                    f"💰 Bakiye: ${float(account['equity']):,.2f}",
                    f"📉 Günlük P&L: ${risk_mgr.get_status()['daily_pnl']:+,.2f}",
                    f"📦 Açık pozisyon: {len(positions)}",
                    f"🎛️ Durum: {'⏸️ DURAKLATILDI' if _paused else '▶️ ÇALIŞIYOR'}",
                ]
                for p in positions:
                    lines.append(
                        f"   {p['symbol']} {p['qty']} adet → "
                        f"${float(p.get('unrealized_pl') or 0):+.2f}"
                    )
                notifier.notify_command_ack("\n".join(lines))

            elif command in ("durdur", "stop", "pause"):
                _paused = True
                notifier.notify_command_ack(
                    "⏸️ <b>Yeni pozisyon açma durduruldu.</b>\n\n"
                    "Açık pozisyonların stop/hedef emirleri çalışmaya devam eder. "
                    "Devam için /devam"
                )

            elif command in ("devam", "resume", "start"):
                _paused = False
                notifier.notify_command_ack("▶️ <b>Devam ediliyor.</b> Yeni pozisyon açılabilir.")

            elif command in ("hepsinikapat", "closeall"):
                positions = executor.get_positions()
                if not positions:
                    notifier.notify_command_ack("📦 Açık pozisyon yok, kapatılacak bir şey yok.")
                    continue
                closed = []
                for p in positions:
                    try:
                        executor.close_position(p["symbol"])
                        closed.append(p["symbol"])
                        risk_mgr.record_trade()
                    except Exception as e:
                        logger.error(f"❌ {p['symbol']} kapatılamadı: {e}")
                _paused = True
                notifier.notify_command_ack(
                    f"🛑 <b>{len(closed)} pozisyon kapatıldı:</b> {', '.join(closed)}\n\n"
                    f"Bot ayrıca duraklatıldı. Devam için /devam"
                )

            elif command in ("rapor", "report"):
                summary = store.performance_summary() if store else {}
                if not summary.get("trades"):
                    notifier.notify_command_ack("📊 Henüz tamamlanmış işlem yok.")
                else:
                    pf = summary["profit_factor"]
                    notifier.notify_command_ack(
                        f"📊 <b>Performans</b>\n\n"
                        f"İşlem: {summary['trades']}\n"
                        f"İsabet: %{summary['win_rate']:.0f} "
                        f"({summary['wins']}/{summary['losses']})\n"
                        f"Toplam K/Z: ${summary['total_pnl']:+,.2f}\n"
                        f"Profit factor: {'∞' if pf == float('inf') else f'{pf:.2f}'}"
                    )

            elif command in ("yardim", "help", "start"):
                notifier.notify_command_ack(
                    "<b>Komutlar</b>\n"
                    "/durum — bakiye, pozisyonlar, bot durumu\n"
                    "/durdur — yeni pozisyon açmayı durdur\n"
                    "/devam — devam et\n"
                    "/hepsinikapat — tüm pozisyonları kapat ve duraklat\n"
                    "/rapor — gerçekleşen işlem performansı"
                )

        except Exception as e:
            logger.error(f"❌ Komut işlenemedi ({command}): {e}")
            notifier.notify_command_ack(f"❌ '{command}' çalıştırılamadı: {e}")


def reconcile_position_protection(executor, positions, notifier) -> list:
    """
    Koruma emri olmayan açık pozisyonlara OCO stop/take-profit yazar.

    Bracket bacakları gün sonunda expire olduğu (veya herhangi bir sebeple
    iptal olduğu) için pozisyonlar korumasız kalabiliyor. Bu adım her döngüde
    çalışır ve boşluğu kapatır — sadece TIF'i GTC yapmaktan daha sağlam,
    çünkü bacak nasıl düşerse düşsün kendini onarır.

    Returns:
        Yeniden korunan sembollerin listesi.
    """
    if not positions:
        return []

    try:
        open_orders = executor.get_open_orders_by_symbol()
    except Exception as e:
        logger.error(f"❌ Açık emirler alınamadı, koruma kontrolü atlandı: {e}")
        return []

    repaired = []
    for position in positions:
        symbol = position.get("symbol")
        qty = position.get("qty")

        # Bu döngüde açtığımız pozisyonların bracket'i zaten var; onların
        # sözlüğünde avg_entry_price olmaz, atla.
        if not symbol or not position.get("avg_entry_price"):
            continue

        has_protection = any(
            o.get("side") == "sell" for o in open_orders.get(symbol, [])
        )
        if has_protection:
            continue

        entry_price = float(position["avg_entry_price"])
        logger.warning(
            f"🛡️ {symbol}: açık pozisyonun koruma emri yok! "
            f"({qty} adet @ ${entry_price:.2f}) — OCO yazılıyor."
        )
        try:
            executor.submit_protective_oco(symbol, qty, entry_price)
            repaired.append(symbol)
        except Exception as e:
            logger.error(f"❌ {symbol} koruma emri yazılamadı: {e}")

    if repaired:
        notifier.notify_protection_repaired(repaired)

    return repaired


def send_daily_summary(executor, risk_mgr, notifier):
    """Gün sonu özetini Telegram'a gönderir. Notifier gün başına bir kez yollar."""
    try:
        account = executor.get_account()
        positions = executor.get_positions()
        status = risk_mgr.get_status()
        sent = notifier.notify_daily_summary(
            equity=float(account["equity"]),
            daily_pnl=status["daily_pnl"],
            positions=positions,
            trades_today=status["trades_today"],
        )
        if sent:
            logger.info("📊 Gün sonu raporu gönderildi.")
    except Exception as e:
        logger.error(f"❌ Gün sonu raporu gönderilemedi: {e}")


# ─── Hesap Durumu Raporu ───────────────────────────────────────────────

def show_status(executor: OrderExecutor, risk_mgr: RiskManager):
    """Hesap ve bot durumunu konsola yazdırır."""
    print("\n" + "=" * 60)
    print("  🐾 CLAW TRADING BOT — Durum Raporu")
    print("=" * 60)

    try:
        account = executor.get_account()
        # Günlük P&L hesaptan senkronize edilmeli, yoksa rapor hep 0 gösterir.
        risk_mgr.sync_from_account(
            float(account["equity"]),
            float(account.get("last_equity") or 0),
        )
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


def show_report(store: TradeStore, executor: OrderExecutor):
    """Gerçekleşen işlemler üzerinden performans raporu yazdırır."""
    print("\n" + "=" * 64)
    print("  📊 PERFORMANS RAPORU — gerçekleşen işlemler")
    print("=" * 64)

    try:
        store.sync(executor)
    except Exception as e:
        print(f"  ⚠️ Alpaca senkronizasyonu başarısız, mevcut kayıtla devam: {e}")

    p = store.performance_summary()
    if not p.get("trades"):
        print("\n  Henüz tamamlanmış işlem yok.")
        print("  (Pozisyon kapandıkça burası dolacak.)\n")
        return

    pf = p["profit_factor"]
    pf_text = "∞" if pf == float("inf") else f"{pf:.2f}"

    print(f"\n  İşlem sayısı      : {p['trades']}")
    print(f"  Kazanan / Kaybeden: {p['wins']} / {p['losses']}  (isabet %{p['win_rate']:.0f})")
    print(f"  Toplam K/Z        : ${p['total_pnl']:+,.2f}")
    print(f"  Ortalama kazanç   : ${p['avg_win']:+,.2f}")
    print(f"  Ortalama kayıp    : ${p['avg_loss']:+,.2f}")
    print(f"  Profit factor     : {pf_text}")
    print(f"  En iyi / En kötü  : ${p['best']:+,.2f} / ${p['worst']:+,.2f}")
    print(f"  Ort. tutma süresi : {p['avg_holding_hours']:.1f} saat")

    print("\n  Çıkış sebeplerine göre:")
    for reason, data in sorted(p["by_exit_reason"].items()):
        print(f"     {reason:<16} {data['n']:>3} işlem   ${data['pnl']:+,.2f}")

    comparison = store.agent_comparison()
    if comparison:
        print("\n  Ajan katmanının etkisi (teknik sinyal → nihai karar):")
        for key, count in sorted(comparison.items()):
            print(f"     {key:<34} {count}")
        print("\n  <i>Not: anlamlı A/B için ajanlar kapalı bir dönem de gerekir.</i>"
              .replace("<i>", "").replace("</i>", ""))

    print()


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
    parser.add_argument("--report", action="store_true",
                        help="Gerçekleşen işlemlerin performans raporunu göster")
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
    fundamentals = FundamentalsProvider(config)
    agent_orchestrator = AgentOrchestrator(config, fundamentals=fundamentals)
    notifier = TelegramNotifier(config)
    store = TradeStore(config)

    if fundamentals.is_enabled():
        count = fundamentals.refresh_earnings_calendar()
        logger.info(
            f"📅 Temel veri aktif (Finnhub) — bilanço takviminde {count} sembol, "
            f"yasak penceresi {fundamentals.blackout_days} gün"
        )
    if sentiment_analyzer.is_enabled():
        logger.info("🧠 Sentiment analizi aktif (Claude + Finnhub)")
    if agent_orchestrator.is_enabled():
        logger.info("🏛️ Çoklu-ajan sistemi aktif (Bull/Bear Tartışma + Fon Yöneticisi)")
    if notifier.is_enabled():
        logger.info("📱 Telegram bildirimleri aktif")
        notifier.notify_bot_started()

    logger.info("🚀 Bot başlatılıyor...")

    # Rapor modu
    if args.report:
        show_report(store, executor)
        return

    # Status modu
    if args.status:
        show_status(executor, risk_mgr)
        return

    # Tek seferlik mod
    if args.once:
        logger.info("🔂 Tek seferlik mod — bir döngü çalıştırılacak")
        summary = run_trading_cycle(market_data, executor, risk_mgr, sentiment_analyzer, agent_orchestrator, notifier, config, fundamentals, store)
        print(f"\n📋 Döngü Özeti: {json.dumps(summary, indent=2, default=str)}")
        return

    # Sürekli döngü
    interval = config["trading"]["check_interval_seconds"]
    logger.info(f"♻️ Sürekli mod — her {interval} saniyede bir kontrol edilecek")

    # Gün sonu raporunu yalnızca piyasanın bugün açık olduğu günlerde gönder.
    last_open_cycle_date = None

    notifier.drain_pending_updates()

    while _running:
        try:
            # Komutlar döngüden ÖNCE işlenir: /durdur verildiyse bu döngüde
            # zaten yeni pozisyon açılmasın.
            handle_telegram_commands(notifier, executor, risk_mgr, store)

            summary = run_trading_cycle(market_data, executor, risk_mgr, sentiment_analyzer, agent_orchestrator, notifier, config, fundamentals, store)

            # Telegram döngü özeti
            notifier.notify_cycle_summary(summary)

            today = datetime.now().strftime("%Y-%m-%d")
            if summary.get("status") == "COMPLETED":
                last_open_cycle_date = today

            if summary.get("status") == "MARKET_CLOSED":
                # Bugün açıktı, şimdi kapandı → günü kapat ve raporu gönder.
                if last_open_cycle_date == today:
                    send_daily_summary(executor, risk_mgr, notifier)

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
