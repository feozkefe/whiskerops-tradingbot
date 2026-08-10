"""
skills/agents.py — Çoklu-Ajan Karar Sistemi (TradingAgents İlhamı)

Bir yatırım firmasının departmanlarını simüle eder:
1. Analistler: Teknik, Haber, Temel analiz
2. Tartışma: Bull (Boğa) vs Bear (Ayı) karşıt argümanlar
3. Fon Yöneticisi: Nihai karar

Referans: github.com/TauricResearch/TradingAgents (Apache 2.0)
"""

import json
import logging
from datetime import datetime, timedelta

try:
    import anthropic
    HAS_ANTHROPIC = True
except ImportError:
    HAS_ANTHROPIC = False

logger = logging.getLogger("claw.agents")

# Ayrık güven seviyelerinin sayısal karşılığı.
# Modelden 0.0-1.0 arası ondalık istendiğinde neredeyse her seferinde aynı
# değere (0.72) demir atıyordu — sahte hassasiyet. Ayrık seviyeler hem
# modelin gerçekten ayırt edebildiği bir ölçek, hem de sabit bir sayıya
# yapışması durumunda bunu fark etmek kolay.
_CONFIDENCE_LEVELS = {"LOW": 0.30, "MEDIUM": 0.60, "HIGH": 0.85}


def _confidence_to_float(value) -> float:
    """LOW/MEDIUM/HIGH etiketini sayıya çevirir; sayı gelirse olduğu gibi kabul eder."""
    if isinstance(value, str):
        return _CONFIDENCE_LEVELS.get(value.strip().upper(), 0.30)
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


# ─── Temel Analist Ajanı ──────────────────────────────────────────────

class FundamentalAnalyst:
    """Temel analiz raporu üreten ajan. Claude ile fiyat/değerleme yorumu yapar."""

    SYSTEM_PROMPT = (
        "You are a Fundamental Analyst at a professional investment firm. "
        "Assess the stock using ONLY the data provided in the message. "
        "CRITICAL: if a figure is missing or marked 'n/a', say it is unavailable. "
        "Never state a number that does not appear in the input, and never rely on "
        "figures you remember from training — they are stale and likely wrong. "
        "If the fundamental block is unavailable, lower your confidence accordingly "
        "and say your view is technical-only.\n"
        "Focus on: valuation versus growth, profitability trend, balance-sheet risk, "
        "and whether analyst consensus agrees with the price trend. "
        "Be concise (max 150 words). Respond in JSON:\n"
        '{"assessment": "...", "outlook": "POSITIVE/NEGATIVE/NEUTRAL", '
        '"confidence": 0.0-1.0, "key_points": ["..."]}'
    )

    def __init__(self, client, model: str, max_tokens: int, fundamentals=None):
        self.client = client
        self.model = model
        self.max_tokens = max_tokens
        self.fundamentals = fundamentals

    def analyze(self, symbol: str, technical_data: dict) -> dict:
        """Temel analiz raporu üretir."""
        price = technical_data.get("price", 0) or 0

        # Gerçek temel veri bloğu. Bu blok olmadan ajan sadece teknik
        # göstergeleri görüp "değerleme" yorumu yapmaya çalışıyordu.
        if self.fundamentals is not None and self.fundamentals.is_enabled():
            fundamental_block = self.fundamentals.build_context(symbol, price)
        else:
            fundamental_block = "Fundamental data unavailable."

        prompt = (
            f"Stock: {symbol}\n\n"
            f"--- FUNDAMENTAL DATA ---\n{fundamental_block}\n\n"
            f"--- TECHNICAL DATA ---\n"
            f"Current Price: ${technical_data.get('price', 0):.2f}\n"
            f"SMA20: {technical_data.get('sma_fast', 0):.2f}, SMA50: {technical_data.get('sma_slow', 0):.2f}\n"
            f"RSI: {technical_data.get('rsi', 0):.1f}\n"
            f"MACD: {technical_data.get('macd', {}).get('macd', 0):.4f}, "
            f"Signal: {technical_data.get('macd', {}).get('signal', 0):.4f}\n"
            f"Bollinger %B: {technical_data.get('bollinger', {}).get('pct_b', 0):.2f}\n"
            f"VWAP: {technical_data.get('vwap', 0):.2f}\n"
            f"Technical Score: {technical_data.get('score', 0):.2f} ({technical_data.get('strength', 'N/A')})\n"
            f"Indicator Votes: {technical_data.get('indicator_votes', {})}"
        )

        try:
            message = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=self.SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
            )
            content = message.content[0].text
            start = content.find("{")
            end = content.rfind("}") + 1
            if start != -1 and end > start:
                return json.loads(content[start:end])
        except Exception as e:
            logger.error(f"❌ Temel Analist hatası ({symbol}): {e}")

        return {"assessment": "Analiz yapılamadı", "outlook": "NEUTRAL", "confidence": 0.0, "key_points": []}


# ─── Bull / Bear Tartışma Ajanları ─────────────────────────────────────

class DebateAgent:
    """Bull veya Bear tarafı temsil eden tartışma ajanı."""

    def __init__(self, client, model: str, max_tokens: int, side: str):
        self.client = client
        self.model = model
        self.max_tokens = max_tokens
        self.side = side  # "BULL" veya "BEAR"

        # Her iki tarafa da ortak kural: argüman verilen veriye dayanmalı.
        # Uydurulmuş rakam, tartışmayı bilgi değil retorik yarışına çeviriyor.
        grounding = (
            "Every claim you make must cite a specific figure from the DATA sections. "
            "Do NOT introduce numbers, events, or company facts that are not in the input — "
            "your training data is stale and fabricated figures poison the decision. "
            "If the data does not support a strong case for your side, say so plainly and "
            "set a LOW conviction. An honest weak argument is more useful than a "
            "persuasive invented one.\n"
            "Respond in JSON:\n"
            '{"argument": "...", "key_points": ["..."], "conviction": 0.0-1.0}'
        )

        if side == "BULL":
            self.system_prompt = (
                "You are the BULL (bullish) analyst in an investment debate. "
                "You have been assigned the buy-side case. "
                "Build the strongest case for buying that the data actually supports. "
                "If countering the Bear's arguments, address them directly.\n" + grounding
            )
        else:
            self.system_prompt = (
                "You are the BEAR (bearish) analyst in an investment debate. "
                "You have been assigned the caution/sell-side case. "
                "Build the strongest case for caution that the data actually supports — "
                "risks, stretched valuation, weak or conflicting signals. "
                "If countering the Bull's arguments, address them directly.\n" + grounding
            )

    def argue(self, symbol: str, context: str, opponent_argument: str = None) -> dict:
        """Argüman sunar veya karşı argüman yapar."""
        prompt = f"Stock: {symbol}\n\nDATA:\n{context}"
        if opponent_argument:
            prompt += f"\n\nOPPONENT'S ARGUMENT TO COUNTER:\n{opponent_argument}"
            prompt += "\n\nCounter their specific points and strengthen your position."

        try:
            message = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=self.system_prompt,
                messages=[{"role": "user", "content": prompt}],
            )
            content = message.content[0].text
            start = content.find("{")
            end = content.rfind("}") + 1
            if start != -1 and end > start:
                result = json.loads(content[start:end])
                emoji = "🐂" if self.side == "BULL" else "🐻"
                logger.info(f"{emoji} {self.side} {symbol}: {result.get('argument', '')[:80]}...")
                return result
        except Exception as e:
            logger.error(f"❌ {self.side} hatası ({symbol}): {e}")

        return {"argument": "Argüman üretilemedi", "key_points": [], "conviction": 0.0}


# ─── Fon Yöneticisi Ajanı ─────────────────────────────────────────────

class FundManager:
    """Tartışma sonuçlarını değerlendirip nihai kararı veren ajan."""

    SYSTEM_PROMPT = (
        "You are the Fund Manager making the final investment decision.\n\n"
        "IMPORTANT — how to read the debate: the Bull and Bear analysts were "
        "ASSIGNED their sides. They argue their position regardless of what the "
        "data says, and their 'conviction' scores are role artifacts, not beliefs. "
        "Do NOT reward whichever side wrote more persuasively. Instead, check each "
        "claim against the DATA sections and discount any claim the data does not "
        "support. If both sides are equally grounded, the honest answer is HOLD.\n\n"
        "Weigh, in order:\n"
        "1. Agreement among technical indicators (a 1-of-5 vote is weak evidence)\n"
        "2. Fundamental data and analyst consensus, where available\n"
        "3. News sentiment, discounted if headlines are generic market commentary\n"
        "4. Portfolio context: existing exposure, slots used, today's P&L\n"
        "5. Risk/reward — and remember short selling is disabled\n\n"
        "Set confidence honestly. Low confidence with HOLD is a perfectly good "
        "outcome; inventing conviction is not.\n\n"
        "Confidence must be one of exactly three levels — do not invent decimals:\n"
        "  LOW    = the data is thin, conflicting, or mostly missing\n"
        "  MEDIUM = a reasonable case exists but with real counter-evidence\n"
        "  HIGH   = multiple independent sources agree and the data is complete\n"
        "Most real setups are LOW or MEDIUM. Reserve HIGH for genuine agreement.\n\n"
        "You MUST respond with this exact JSON structure:\n"
        "{\n"
        '  "decision": "BUY" or "SELL" or "HOLD",\n'
        '  "confidence": "LOW" or "MEDIUM" or "HIGH",\n'
        '  "position_modifier": 0.5-1.0,\n'
        '  "reasoning": "2-3 sentence summary of your decision",\n'
        '  "bull_score": 0.0-1.0,\n'
        '  "bear_score": 0.0-1.0\n'
        "}"
    )

    def __init__(self, client, model: str, max_tokens: int):
        self.client = client
        self.model = model
        self.max_tokens = max_tokens

    def decide(self, symbol: str, debate_summary: str) -> dict:
        """Tüm verileri değerlendirip nihai kararı verir."""
        try:
            # Asistan cevabını "{" ile ön-doldur: model JSON'u sürdürmek
            # zorunda kalır. Formatı prompt'ta rica etmek yeterli olmadı —
            # sistem prompt'u uzayınca model analiz talimatlarını izleyip
            # çıktı formatını unutuyor ve 5000+ karakterlik düzyazı yazıyordu.
            message = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=self.SYSTEM_PROMPT,
                messages=[
                    {"role": "user", "content": f"Stock: {symbol}\n\n{debate_summary}"},
                    {"role": "assistant", "content": "{"},
                ],
            )
            content = "{" + message.content[0].text
            start = content.find("{")
            end = content.rfind("}") + 1
            if start != -1 and end > start:
                result = json.loads(content[start:end])
                result["confidence"] = _confidence_to_float(result.get("confidence"))
                emoji = {"BUY": "🟢", "SELL": "🔴", "HOLD": "⚪"}.get(result.get("decision"), "⚪")
                logger.info(
                    f"🎯 Fon Yöneticisi {symbol}: {emoji} {result.get('decision')} "
                    f"(güven: {result.get('confidence', 0):.0%}) — {result.get('reasoning', '')[:100]}"
                )
                return result

            # JSON hiç bulunamadı — genelde cevabın max_tokens'a takılıp
            # yarıda kesilmesi demek. Eskiden burada hiçbir log yoktu ve
            # hata sessizce "güven %0 + HOLD" olarak görünüyordu.
            logger.error(
                f"❌ Fon Yöneticisi {symbol}: yanıtta geçerli JSON yok "
                f"(stop_reason={getattr(message, 'stop_reason', '?')}, "
                f"{len(content)} karakter). Yanıt sonu: ...{content[-120:]!r}"
            )
        except Exception as e:
            logger.error(f"❌ Fon Yöneticisi hatası ({symbol}): {e}")

        return {
            "decision": "HOLD",
            "confidence": 0.0,
            "position_modifier": 1.0,
            "reasoning": "Fon Yöneticisi karar veremedi, güvenli tarafta kal",
            "bull_score": 0.0,
            "bear_score": 0.0,
        }


# ─── Tek Çağrılık Kapı Bekçisi ────────────────────────────────────────

class SingleCallJudge:
    """
    Tüm kanıtı tek çağrıda değerlendiren sade karar katmanı.

    Bull/Bear tartışması sisteme bilgi eklemiyordu — altı ajan da aynı
    veriyi görüp aynı şeyi farklı kelimelerle yazıyordu. Bu sınıf aynı
    veriyi tek çağrıda değerlendirir: %98 daha ucuz, bilgi kaybı yok.

    Rolü bir KAPI BEKÇİSİ: yeni pozisyon açmadan önce "haberlerde veya
    temel verilerde bunu engelleyecek bir şey var mı" diye bakar.
    Alım üretemez, sadece geçirir veya veto eder.
    """

    SYSTEM_PROMPT = (
        "You are the risk gatekeeper for a systematic trading bot. A technical "
        "model has already produced a BUY signal for this stock. Your ONLY job is "
        "to decide whether anything in the news or fundamentals should STOP this "
        "trade.\n\n"
        "You are not asked to find reasons to buy — the buy case is already made. "
        "You are the last check for things a price model cannot see: litigation, "
        "regulatory action, accounting problems, guidance cuts, executive exits, "
        "merger or delisting risk, or fundamentals that flatly contradict the setup.\n\n"
        "Judge ONLY on the data provided. Never use figures or events you remember "
        "from training — they are stale. If the news is routine market commentary "
        "or there is nothing material, the correct answer is PROCEED.\n\n"
        "Default to PROCEED. Veto only for something concrete and material that you "
        "can point to in the input. Vetoing on vague unease is a false positive and "
        "costs real money in missed trades.\n\n"
        "Confidence must be exactly LOW, MEDIUM or HIGH.\n\n"
        "Respond with ONLY this JSON:\n"
        "{\n"
        '  "decision": "PROCEED" or "VETO",\n'
        '  "confidence": "LOW" or "MEDIUM" or "HIGH",\n'
        '  "position_modifier": 0.5-1.0,\n'
        '  "reason": "one sentence, cite the specific data point"\n'
        "}"
    )

    def __init__(self, client, model: str, max_tokens: int):
        self.client = client
        self.model = model
        self.max_tokens = max_tokens
        # Her model asistan ön-doldurmayı desteklemiyor (Sonnet 5 etmiyor).
        # İlk 400 hatasında kapatılır ve bir daha denenmez.
        self._prefill_supported = True

    def _create(self, prompt: str):
        """JSON çıktısını ön-doldurmayla zorlar; model desteklemiyorsa düşer."""
        messages = [{"role": "user", "content": prompt}]
        if self._prefill_supported:
            messages.append({"role": "assistant", "content": "{"})

        try:
            message = self.client.messages.create(
                model=self.model, max_tokens=self.max_tokens,
                system=self.SYSTEM_PROMPT, messages=messages,
            )
            text = message.content[0].text
            return message, ("{" + text) if self._prefill_supported else text
        except Exception as e:
            if self._prefill_supported and "prefill" in str(e).lower():
                logger.info(
                    f"ℹ️ {self.model} ön-doldurmayı desteklemiyor, "
                    f"bundan sonra ön-doldurmasız çağrılacak."
                )
                self._prefill_supported = False
                return self._create(prompt)
            raise

    def evaluate(self, symbol: str, technical: dict, fundamental_text: str,
                 news_items: list, portfolio_context: dict = None) -> dict:
        """Tek çağrıda geçir/veto kararı üretir."""
        news_block = "No recent company news available."
        if news_items:
            news_block = "\n".join(
                f"- {item.get('headline', '')}" for item in news_items[:8]
            )

        votes = technical.get("indicator_votes", {})
        portfolio_block = ""
        if portfolio_context:
            portfolio_block = (
                f"\n--- PORTFOLIO ---\n"
                f"Open positions: {portfolio_context.get('open_positions', 0)}/"
                f"{portfolio_context.get('max_positions', 0)}. "
                f"Market regime: {portfolio_context.get('market_regime', 'UNKNOWN')}.\n"
            )

        prompt = (
            f"Stock: {symbol}\n"
            f"Proposed action: BUY at ${technical.get('price', 0):.2f}\n\n"
            f"--- TECHNICAL SIGNAL ---\n"
            f"Score {technical.get('score', 0):+.2f} ({technical.get('strength', 'N/A')}), "
            f"indicator votes: {votes}\n"
            f"RSI {technical.get('rsi', 0):.1f}, "
            f"SMA20 {technical.get('sma_fast', 0):.2f} vs SMA50 {technical.get('sma_slow', 0):.2f}\n\n"
            f"--- FUNDAMENTALS ---\n{fundamental_text}\n\n"
            f"--- RECENT NEWS HEADLINES ---\n{news_block}\n"
            f"{portfolio_block}"
        )

        try:
            message, content = self._create(prompt)
            start, end = content.find("{"), content.rfind("}") + 1

            if start != -1 and end > start:
                result = json.loads(content[start:end])
                verdict = str(result.get("decision", "PROCEED")).upper()
                confidence = _confidence_to_float(result.get("confidence"))
                reason = result.get("reason", "")

                emoji = "🛑" if verdict == "VETO" else "✅"
                logger.info(
                    f"{emoji} Kapı bekçisi {symbol}: {verdict} "
                    f"(güven: {confidence:.0%}) — {reason[:110]}"
                )

                return {
                    "decision": "HOLD" if verdict == "VETO" else "BUY",
                    "confidence": confidence,
                    "position_modifier": float(result.get("position_modifier", 1.0) or 1.0),
                    "reasoning": reason,
                    "bull_score": 0.0,
                    "bear_score": 0.0,
                    "debate_log": [],
                    "source": "agents",
                    "mode": "single",
                }

            logger.error(
                f"❌ Kapı bekçisi {symbol}: yanıtta JSON yok "
                f"(stop_reason={getattr(message, 'stop_reason', '?')})"
            )
        except Exception as e:
            logger.error(f"❌ Kapı bekçisi hatası ({symbol}): {e}")

        # Hata durumunda işlemi ENGELLEME: teknik sinyal zaten onaylanmış,
        # LLM'in çökmesi iyi bir işlemi kaçırmak için gerekçe değil.
        return {
            "decision": "BUY",
            "confidence": 0.0,
            "position_modifier": 1.0,
            "reasoning": "Kapı bekçisi yanıt veremedi, teknik sinyal korundu",
            "bull_score": 0.0, "bear_score": 0.0, "debate_log": [],
            "source": "default", "mode": "single",
        }


# ─── Ana Orkestratör ──────────────────────────────────────────────────

class AgentOrchestrator:
    """TradingAgents ilhamıyla çoklu-ajan karar sistemini yönetir."""

    def __init__(self, config: dict, fundamentals=None):
        self.config = config
        self.fundamentals = fundamentals
        self.agents_cfg = config.get("agents", {})
        self.claude_cfg = config.get("claude", {})
        self.enabled = self.agents_cfg.get("enabled", False)
        self.debate_rounds = self.agents_cfg.get("debate_rounds", 2)
        self.cache_minutes = self.agents_cfg.get("cache_minutes", 30)
        self.only_actionable = self.agents_cfg.get("only_actionable", True)

        self._cache = {}  # {symbol: {"data": dict, "timestamp": datetime}}

        # Claude client
        api_key = self.claude_cfg.get("api_key")
        model = self.claude_cfg.get("model", "claude-haiku-4-5-20251001")
        max_tokens = self.claude_cfg.get("max_tokens", 512)

        # mode="single": tek çağrılık kapı bekçisi (varsayılan, ~$0.5-1.6/ay)
        # mode="debate": Bull/Bear tartışması (6 çağrı, ~$25/ay)
        self.mode = self.agents_cfg.get("mode", "single")
        judge_model = self.agents_cfg.get("judge_model") or model

        if HAS_ANTHROPIC and api_key and self.enabled:
            client = anthropic.Anthropic(api_key=api_key)
            self.judge = SingleCallJudge(client, judge_model, max_tokens)
            self.fundamental = FundamentalAnalyst(client, model, max_tokens, fundamentals)
            self.bull = DebateAgent(client, model, max_tokens, "BULL")
            self.bear = DebateAgent(client, model, max_tokens, "BEAR")
            self.fund_manager = FundManager(client, model, max_tokens)
            logger.info("🏛️ Çoklu-ajan sistemi başlatıldı (Temel + Bull/Bear + Fon Yöneticisi)")
        else:
            self.fundamental = None
            self.judge = None
            if not self.enabled:
                logger.info("ℹ️ Çoklu-ajan sistemi devre dışı")
            elif not HAS_ANTHROPIC:
                logger.warning("⚠️ anthropic kütüphanesi yüklü değil, ajan sistemi çalışmayacak")
            elif not api_key:
                logger.warning("⚠️ Claude API key bulunamadı, ajan sistemi çalışmayacak")

    def is_enabled(self) -> bool:
        return self.enabled and self.fundamental is not None

    def _get_default_decision(self, signal: str = "HOLD") -> dict:
        """Varsayılan karar (ajan sistemi devre dışı veya hata durumunda)."""
        return {
            "decision": signal,
            "confidence": 0.0,
            "position_modifier": 1.0,
            "reasoning": "Ajan sistemi devre dışı, teknik sinyal kullanılıyor",
            "bull_score": 0.0,
            "bear_score": 0.0,
            "debate_log": [],
            "source": "default",
        }

    def should_debate(self, signal: str) -> bool:
        """Bu sinyal için tartışma yapılmalı mı?"""
        if self.only_actionable:
            return signal in ("BUY", "SELL")
        return True

    def run_analysis(
        self,
        symbol: str,
        technical_data: dict,
        sentiment_data: dict,
        portfolio_context: dict = None,
        news_items: list = None,
    ) -> dict:
        """
        Tam çoklu-ajan analizi çalıştırır.

        1. Temel Analist → rapor
        2. Bull vs Bear → karşıt tartışma (N tur)
        3. Fon Yöneticisi → nihai karar
        """
        if not self.is_enabled():
            return self._get_default_decision(technical_data.get("signal", "HOLD"))

        signal = technical_data.get("signal", "HOLD")

        # Maliyet optimizasyonu: HOLD sinyalleri için tartışma yapma
        if not self.should_debate(signal):
            logger.info(f"⏭️ {symbol}: Sinyal {signal}, tartışma atlanıyor")
            return self._get_default_decision(signal)

        # Cache kontrolü. Anahtar pozisyon durumunu da içerir: aynı sembol
        # için "elimizde var" ve "elimizde yok" farklı kararlar gerektirir.
        now = datetime.utcnow()
        holds = bool(portfolio_context and portfolio_context.get("holds_symbol"))
        cache_key = (symbol, holds)

        if cache_key in self._cache:
            cache_entry = self._cache[cache_key]
            age = now - cache_entry["timestamp"]
            if age < timedelta(minutes=self.cache_minutes):
                logger.info(f"⚡ {symbol} ajan kararı cache'den alındı (yaş: {age.total_seconds():.0f}s)")
                return cache_entry["data"]

        # Tek çağrı modu: kapı bekçisi. Yalnızca YENİ pozisyon açarken
        # anlamlı — bir çıkışı LLM'e sormuyoruz, bütçe satışı engellememeli.
        if self.mode == "single":
            if signal != "BUY":
                return self._get_default_decision(signal)

            fundamental_text = "Fundamental data unavailable."
            if self.fundamentals is not None and self.fundamentals.is_enabled():
                fundamental_text = self.fundamentals.build_context(
                    symbol, technical_data.get("price", 0) or 0
                )

            decision = self.judge.evaluate(
                symbol, technical_data, fundamental_text,
                news_items or [], portfolio_context,
            )
            self._cache[cache_key] = {"data": decision, "timestamp": now}
            return decision

        logger.info(f"🏛️ {symbol} için çoklu-ajan analizi başlıyor...")

        # ─── 1. Analist Raporları ────────────────────────────
        # Teknik analiz zaten elimizde (technical_data)
        # Sentiment zaten elimizde (sentiment_data)
        # Temel analiz → Claude

        logger.info(f"📋 {symbol}: Temel Analist çalışıyor...")
        fundamental_report = self.fundamental.analyze(symbol, technical_data)

        # Tüm analist verilerini derle
        context = self._build_context(
            symbol, technical_data, sentiment_data, fundamental_report, portfolio_context
        )

        # ─── 2. Bull vs Bear Tartışması ──────────────────────
        debate_log = []
        bull_argument = None
        bear_argument = None

        for round_num in range(1, self.debate_rounds + 1):
            logger.info(f"💬 {symbol}: Tartışma Turu {round_num}/{self.debate_rounds}")

            # Bull argüman sunar (ilk turda serbest, sonraki turlarda Bear'a karşı)
            bull_result = self.bull.argue(
                symbol, context,
                opponent_argument=bear_argument if bear_argument else None
            )
            bull_argument = bull_result.get("argument", "")
            debate_log.append({
                "round": round_num,
                "side": "BULL",
                "argument": bull_argument,
                "conviction": bull_result.get("conviction", 0),
            })

            # Bear karşı argüman sunar
            bear_result = self.bear.argue(
                symbol, context,
                opponent_argument=bull_argument
            )
            bear_argument = bear_result.get("argument", "")
            debate_log.append({
                "round": round_num,
                "side": "BEAR",
                "argument": bear_argument,
                "conviction": bear_result.get("conviction", 0),
            })

        # ─── 3. Fon Yöneticisi Kararı ───────────────────────
        debate_summary = self._build_debate_summary(
            symbol, context, debate_log, fundamental_report
        )

        logger.info(f"🎯 {symbol}: Fon Yöneticisi karar veriyor...")
        decision = self.fund_manager.decide(symbol, debate_summary)
        decision["debate_log"] = debate_log
        decision["source"] = "agents"
        decision["fundamental"] = fundamental_report

        # Cache'e kaydet
        self._cache[cache_key] = {"data": decision, "timestamp": now}

        return decision

    def _build_context(
        self,
        symbol: str,
        technical: dict,
        sentiment: dict,
        fundamental: dict,
        portfolio: dict = None,
    ) -> str:
        """Tüm analist verilerini tartışma için birleştirir."""
        lines = [
            f"=== ANALYST REPORTS FOR {symbol} ===",
            "",
            "--- TECHNICAL ANALYSIS ---",
            f"Signal: {technical.get('signal')} (Score: {technical.get('score', 0):.2f}, "
            f"Strength: {technical.get('strength', 'N/A')})",
            f"Price: ${technical.get('price', 0):.2f}",
            f"Indicator Votes: {technical.get('indicator_votes', {})}",
            f"SMA20: {technical.get('sma_fast', 0):.2f}, SMA50: {technical.get('sma_slow', 0):.2f}",
            f"RSI: {technical.get('rsi', 0):.1f}",
            f"MACD: {technical.get('macd', {}).get('histogram', 0):.4f}",
            f"Bollinger %B: {technical.get('bollinger', {}).get('pct_b', 0):.2f}",
            f"VWAP: {technical.get('vwap', 0):.2f}",
            "",
            "--- NEWS SENTIMENT ---",
            f"Sentiment: {sentiment.get('sentiment', 'N/A')} "
            f"(Score: {sentiment.get('score', 0):.2f}, "
            f"Confidence: {sentiment.get('confidence', 0):.0%})",
            f"Key Factors: {sentiment.get('key_factors', [])}",
            f"Risk Alerts: {sentiment.get('risk_alerts', [])}",
            "",
            "--- FUNDAMENTAL ASSESSMENT ---",
            f"Outlook: {fundamental.get('outlook', 'N/A')} "
            f"(Confidence: {fundamental.get('confidence', 0):.0%})",
            f"Assessment: {fundamental.get('assessment', 'N/A')}",
            f"Key Points: {fundamental.get('key_points', [])}",
        ]

        # Portföy durumu. Bu olmadan Fon Yöneticisi neyi yönettiğini bilmiyor:
        # pozisyonda mı, kârda mı, portföy dolu mu — hiçbirini göremiyordu.
        if portfolio:
            lines += ["", "--- PORTFOLIO CONTEXT ---"]
            if portfolio.get("holds_symbol"):
                lines.append(
                    f"We ALREADY HOLD {symbol}: {portfolio.get('qty', '?')} shares, "
                    f"entry ${portfolio.get('avg_entry_price', 0):.2f}, "
                    f"unrealised P&L ${portfolio.get('unrealized_pl', 0):+.2f} "
                    f"({portfolio.get('unrealized_plpc', 0):+.2f}%)."
                )
            else:
                lines.append(f"We do NOT currently hold {symbol}. This would open a new position.")

            lines.append(
                f"Open positions: {portfolio.get('open_positions', 0)}/"
                f"{portfolio.get('max_positions', 0)} slots used."
            )
            lines.append(
                f"Account equity ${portfolio.get('equity', 0):,.2f}, "
                f"today's P&L ${portfolio.get('daily_pnl', 0):+,.2f}."
            )
            if portfolio.get("market_regime"):
                lines.append(f"Market regime: {portfolio['market_regime']}.")
            lines.append(
                "Note: short selling is disabled, so a SELL decision only has effect "
                "if we already hold the stock. If we do not hold it and you are not "
                "convinced by the buy case, answer HOLD. Never answer BUY merely "
                "because SELL would have no effect — that is not a reason to buy."
            )

        return "\n".join(lines)

    def _build_debate_summary(
        self,
        symbol: str,
        context: str,
        debate_log: list,
        fundamental: dict,
    ) -> str:
        """Fon Yöneticisi için tartışma özeti oluşturur."""
        lines = [context, "", "=== DEBATE TRANSCRIPT ===", ""]

        for entry in debate_log:
            emoji = "🐂" if entry["side"] == "BULL" else "🐻"
            lines.append(
                f"{emoji} {entry['side']} (Round {entry['round']}, "
                f"Conviction: {entry['conviction']:.0%}):"
            )
            lines.append(entry["argument"])
            lines.append("")

        lines.append("=== YOUR DECISION ===")
        lines.append("Based on ALL the above data and debate, make your final decision.")

        return "\n".join(lines)

    def get_cache_status(self) -> dict:
        """Cache durumunu döndürür."""
        now = datetime.utcnow()
        return {
            "total_items": len(self._cache),
            "items": {
                f"{sym}{' (pozisyonda)' if holds else ''}":
                    f"{(now - entry['timestamp']).total_seconds() / 60:.1f} dk"
                for (sym, holds), entry in self._cache.items()
            },
        }
