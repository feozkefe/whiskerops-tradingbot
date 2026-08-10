"""
backtest.py — Stratejinin geçmiş veri üzerinde simülasyonu

Amaç: "bu bot para kazandırır mı" sorusunu canlı parayla denemeden önce
ölçmek. Botun gerçek kodunu kullanır — MarketDataFetcher.score_row ile
sinyal, RiskManager ile pozisyon boyutu ve risk kuralları. Yeniden
implementasyon değil, aynı fonksiyonlar.

Kullanım:
    python backtest.py                       # varsayılan ayarlarla
    python backtest.py --days 180            # 180 günlük pencere
    python backtest.py --timeframe 1Day
    python backtest.py --no-regime           # rejim filtresi olmadan
    python backtest.py --slippage-bps 10

NELER SİMÜLE EDİLMEZ — sonuçları yorumlarken bunları unutma:

1. LLM katmanı (sentiment + ajan tartışması). Geçmişe dönük haber verisi
   noktasal olarak alınamıyor ve her barda LLM çağırmak binlerce dolar
   tutardı. Backtest SADECE teknik + risk katmanını ölçer. Ajan katmanının
   değeri ancak canlı paper'da A/B ile ölçülebilir.
2. Bilanço filtresi. Ücretsiz planda geçmişe dönük "o gün bilinen" bilanço
   takvimi yok; bugünkü takvimi geçmişe uygulamak ileriye bakma olur.
3. Gerçek dolum davranışı. Emirlerin piyasayı etkilemediği varsayılır.

Bu yüzden buradaki sonuç canlı sonucun ÜST SINIRI sayılmalı, tahmini değil.
"""

import argparse
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from main import load_config
from skills.market_data import MarketDataFetcher
from skills.risk_manager import RiskManager

logging.basicConfig(level=logging.WARNING, format="%(levelname)-7s | %(message)s")
logging.getLogger("urllib3").setLevel(logging.WARNING)
# "pozisyon limiti doldu" gibi uyarılar backtest'te beklenen davranış ve
# binlerce satır üretiyor; sonucu okunmaz hale getiriyorlar.
logging.getLogger("claw.risk_manager").setLevel(logging.ERROR)
logging.getLogger("claw.market_data").setLevel(logging.ERROR)
logging.getLogger("claw.main").setLevel(logging.ERROR)
logger = logging.getLogger("claw.backtest")


class Backtester:
    """Geçmiş barlar üzerinde botun karar mantığını adım adım çalıştırır."""

    def __init__(self, config: dict, args):
        self.config = config
        self.args = args

        self.fetcher = MarketDataFetcher(config)
        # journal=False: gerçek risk kuralları, sahte günlük kaydı yok
        self.risk = RiskManager(config, journal=False)

        self.symbols = list(config["trading"]["symbols"])
        self.timeframe = args.timeframe or config["trading"]["timeframe"]
        self.regime_symbol = config.get("market_regime", {}).get("symbol", "SPY")
        self.regime_period = config.get("market_regime", {}).get("sma_period", 200)
        self.use_regime = (
            not args.no_regime
            and config.get("market_regime", {}).get("enabled", False)
        )

        self.stop_pct = config["risk"]["stop_loss_pct"] / 100
        self.tp_pct = config["risk"]["take_profit_pct"] / 100
        self.max_positions = config["risk"]["max_open_positions"]
        self.slippage = args.slippage_bps / 10_000

        self.equity = args.initial_equity
        self.start_equity = args.initial_equity
        self.cash = args.initial_equity

        self.positions: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.equity_curve: list[tuple] = []
        self.blocked_by_regime = 0
        self.blocked_by_risk = 0

    # ─── Veri ──────────────────────────────────────────────────────────

    def warmup_bars(self) -> int:
        """
        Sinyal üretmeden önce geçilmesi gereken bar sayısı.

        En uzun gösterge penceresi kadar veri birikmeden üretilen sinyaller
        anlamsızdır. Rejim filtresi açıkken 200 günlük ortalama en uzun
        pencere olur ve bunu hesaba katmazsak test süresinin çoğunda rejim
        "hesaplanamadı" durumunda kalır — sonuç stratejinin değil ısınma
        artefaktının ölçümü olur.
        """
        longest = self.config["indicators"].get("sma_slow", 50)
        if self.use_regime:
            longest = max(longest, self.regime_period)
        return longest + 5

    def load_data(self) -> dict:
        """Tüm semboller + rejim endeksi için göstergeli bar verisi çeker."""
        need = list(dict.fromkeys(self.symbols + [self.regime_symbol]))

        # Test penceresinin TAMAMINDA göstergeler hazır olsun diye ısınma
        # verisini ayrıca çekiyoruz. Bar başına ~1.45 takvim günü (hafta
        # sonu + tatil) varsayımıyla.
        warmup_calendar_days = int(self.warmup_bars() * 1.5) + 30
        self.fetch_days = self.args.days + warmup_calendar_days

        print(f"📥 {len(need)} sembol × {self.timeframe} | "
              f"test {self.args.days} gün + ısınma {warmup_calendar_days} gün "
              f"= {self.fetch_days} gün veri çekiliyor...")

        raw = self.fetcher.get_bars_multi(
            need, timeframe=self.timeframe, lookback_days=self.fetch_days,
            end_date=getattr(self.args, 'end', None)
        )

        data = {}
        for symbol, df in raw.items():
            if len(df) < self.config["indicators"].get("sma_slow", 50) + 5:
                continue
            data[symbol] = self.fetcher.add_indicators(df).reset_index(drop=True)

        missing = [s for s in self.symbols if s not in data]
        if missing:
            print(f"⚠️  Yetersiz veri, atlanan: {', '.join(missing[:10])}"
                  + (f" (+{len(missing) - 10})" if len(missing) > 10 else ""))

        print(f"✅ {len(data)} sembol yüklendi\n")
        return data

    def build_regime_series(self, data: dict) -> pd.Series:
        """Rejim endeksinin her bardaki 'yükseliş rejiminde mi' değerini üretir."""
        df = data.get(self.regime_symbol)
        if df is None or self.regime_period >= len(df):
            return pd.Series(dtype=bool)

        sma = df["close"].rolling(window=self.regime_period).mean()
        series = (df["close"] >= sma)
        series.index = df["timestamp"]
        return series

    # ─── Simülasyon ────────────────────────────────────────────────────

    def run(self, data: dict) -> dict:
        regime_series = self.build_regime_series(data)

        # Tüm sembollerin bar zamanlarını birleştir
        timeline = sorted({
            ts for symbol, df in data.items() if symbol in self.symbols
            for ts in df["timestamp"]
        })
        if len(timeline) < 2:
            raise RuntimeError("Simülasyon için yeterli bar yok.")

        # Hızlı erişim: {sembol: {timestamp: satır}}
        indexed = {
            symbol: df.set_index("timestamp")
            for symbol, df in data.items()
        }

        warmup = self.warmup_bars()
        pending: list[dict] = []

        if len(timeline) <= warmup + 10:
            raise RuntimeError(
                f"Isınma sonrası test için yeterli bar yok "
                f"({len(timeline)} bar, ısınma {warmup}). --days değerini artırın."
            )

        print(f"⏳ {len(timeline)} bar yüklendi | ısınma {warmup} bar | "
              f"test edilen {len(timeline) - warmup} bar")
        print(f"   Test dönemi: {str(timeline[warmup])[:16]} → {str(timeline[-1])[:16]}\n")

        for i, ts in enumerate(timeline):
            # 1) Bekleyen girişleri bu barın AÇILIŞINDA gerçekleştir.
            #    Sinyal önceki barın kapanışında üretildi — ileriye bakma yok.
            for order in pending:
                self._open_position(order, indexed, ts)
            pending = []

            # 2) Açık pozisyonlarda stop / hedef bu barın aralığında tetiklendi mi?
            self._process_exits(indexed, ts)

            # 3) Isınma dönemi bitmeden sinyal üretme
            if i < warmup or i >= len(timeline) - 1:
                self._mark_equity(indexed, ts)
                continue

            # 4) Bu barın kapanışında sinyalleri üret
            signals = []
            for symbol in self.symbols:
                df = indexed.get(symbol)
                if df is None or ts not in df.index:
                    continue
                row = df.loc[ts]
                if pd.isna(row.get("sma_slow")) or pd.isna(row.get("rsi")):
                    continue
                try:
                    signals.append(self.fetcher.score_row(symbol, row))
                except Exception as e:
                    # Sessizce yutma: sinyal üretilemiyorsa backtest hiçbir şey
                    # test etmiyor demektir ve bu sonuçtan anlaşılmaz.
                    logger.warning(f"{symbol} @ {ts}: sinyal üretilemedi — {e}")
                    continue

            pending = self._decide(signals, regime_series, ts)
            self._mark_equity(indexed, ts)

        # Simülasyon sonunda kalan pozisyonları son fiyattan kapat
        self._close_all(indexed, timeline[-1])
        return self._results(timeline, warmup, data)

    def _decide(self, signals: list, regime_series, ts) -> list:
        """Sinyalleri sıralar, filtreleri uygular, açılacak pozisyonları döndürür."""
        regime_ok = True
        if self.use_regime and len(regime_series):
            prior = regime_series[regime_series.index <= ts]
            regime_ok = bool(prior.iloc[-1]) if len(prior) else True

        # Canlı bottaki sıralama: önce SELL, sonra güce göre
        signals.sort(key=lambda s: (s["signal"] != "SELL", -abs(s.get("score") or 0)))

        orders = []
        for sig in signals:
            symbol = sig["symbol"]

            if sig["signal"] == "SELL":
                if symbol in self.positions:
                    self._queue_exit(symbol, "SINYAL_SATIS")
                continue

            if sig["signal"] != "BUY":
                continue
            if symbol in self.positions:
                continue
            if not regime_ok:
                self.blocked_by_regime += 1
                continue

            # Gerçek risk kuralları: pozisyon limiti, sektör limiti, boyut
            open_positions = [{"symbol": s} for s in self.positions]
            check = self.risk.pre_trade_check(sig, self.equity, open_positions)
            if not check["approved"]:
                self.blocked_by_risk += 1
                continue

            qty = check["qty"]
            if qty <= 0:
                continue

            # Nakit yetmiyorsa açma
            if qty * sig["price"] > self.cash:
                continue

            orders.append({"symbol": symbol, "qty": qty})
            # Aynı döngüde limitleri doğru saymak için pozisyonu şimdiden say
            self.positions[symbol] = {"pending": True, "qty": qty}

            if len(self.positions) >= self.max_positions:
                break

        # Geçici işaretleri temizle
        for order in orders:
            self.positions.pop(order["symbol"], None)

        return orders

    def _open_position(self, order: dict, indexed: dict, ts):
        symbol, qty = order["symbol"], order["qty"]
        df = indexed.get(symbol)
        if df is None or ts not in df.index:
            return

        fill = float(df.loc[ts]["open"]) * (1 + self.slippage)
        cost = fill * qty
        if cost > self.cash:
            return

        self.cash -= cost
        self.positions[symbol] = {
            "qty": qty,
            "entry": fill,
            "entry_ts": ts,
            "stop": fill * (1 - self.stop_pct),
            "target": fill * (1 + self.tp_pct),
        }

    def _process_exits(self, indexed: dict, ts):
        for symbol in list(self.positions):
            position = self.positions[symbol]
            if position.get("pending"):
                continue

            if position.get("exit_queued"):
                df = indexed.get(symbol)
                if df is not None and ts in df.index:
                    self._close(symbol, float(df.loc[ts]["open"]) * (1 - self.slippage),
                                ts, position.pop("exit_queued"))
                continue

            df = indexed.get(symbol)
            if df is None or ts not in df.index:
                continue
            bar = df.loc[ts]

            low, high, open_ = float(bar["low"]), float(bar["high"]), float(bar["open"])

            # Gap aşağı: stop seviyesinin altında açıldıysa fiili çıkış açılıştır.
            if open_ <= position["stop"]:
                self._close(symbol, open_ * (1 - self.slippage), ts, "STOP_LOSS")
                continue

            # Aynı barda hem stop hem hedef görüldüyse hangisinin önce olduğu
            # bilinemez; kötümser varsayım: stop.
            if low <= position["stop"]:
                self._close(symbol, position["stop"] * (1 - self.slippage), ts, "STOP_LOSS")
            elif high >= position["target"]:
                self._close(symbol, position["target"] * (1 - self.slippage), ts, "TAKE_PROFIT")

    def _queue_exit(self, symbol: str, reason: str):
        if symbol in self.positions and not self.positions[symbol].get("pending"):
            self.positions[symbol]["exit_queued"] = reason

    def _close(self, symbol: str, price: float, ts, reason: str):
        position = self.positions.pop(symbol, None)
        if not position or position.get("pending"):
            return

        qty = position["qty"]
        proceeds = price * qty
        self.cash += proceeds
        pnl = (price - position["entry"]) * qty

        self.trades.append({
            "symbol": symbol,
            "qty": qty,
            "entry": position["entry"],
            "exit": price,
            "entry_ts": position["entry_ts"],
            "exit_ts": ts,
            "pnl": pnl,
            "return_pct": (price / position["entry"] - 1) * 100,
            "reason": reason,
        })

    def _close_all(self, indexed: dict, ts):
        for symbol in list(self.positions):
            df = indexed.get(symbol)
            if df is None or df.empty:
                continue
            last = float(df.iloc[-1]["close"])
            self._close(symbol, last, ts, "SIMULASYON_SONU")

    def _mark_equity(self, indexed: dict, ts):
        holdings = 0.0
        for symbol, position in self.positions.items():
            if position.get("pending"):
                continue
            df = indexed.get(symbol)
            if df is None or ts not in df.index:
                holdings += position["entry"] * position["qty"]
            else:
                holdings += float(df.loc[ts]["close"]) * position["qty"]

        self.equity = self.cash + holdings
        self.equity_curve.append((ts, self.equity))

    # ─── Sonuçlar ──────────────────────────────────────────────────────

    def _results(self, timeline, warmup: int, data: dict) -> dict:
        # Isınma barlarını dışarıda bırak: o dönemde işlem yapılmadığı için
        # dahil edilirse getiri ve düşüş metrikleri sulanır.
        test_start = timeline[warmup]
        curve = pd.Series(
            [e for t, e in self.equity_curve if t >= test_start],
            index=[t for t, _ in self.equity_curve if t >= test_start],
        )

        peak = curve.cummax()
        drawdown = (curve / peak - 1) * 100
        max_dd = float(drawdown.min()) if len(drawdown) else 0.0

        pnls = [t["pnl"] for t in self.trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gross_win = sum(wins)
        gross_loss = abs(sum(losses))

        total_return = (self.equity / self.start_equity - 1) * 100
        days = max((timeline[-1] - test_start).days, 1)

        # Karşılaştırma ölçütü aynı test penceresinden hesaplanmalı
        benchmark = None
        bench_df = data.get(self.args.benchmark)
        if bench_df is not None:
            window = bench_df[bench_df["timestamp"] >= test_start]
            if len(window) >= 2:
                benchmark = (
                    float(window.iloc[-1]["close"]) / float(window.iloc[0]["close"]) - 1
                ) * 100

        by_reason = {}
        for t in self.trades:
            entry = by_reason.setdefault(t["reason"], {"n": 0, "pnl": 0.0})
            entry["n"] += 1
            entry["pnl"] += t["pnl"]

        return {
            "start": test_start,
            "end": timeline[-1],
            "benchmark": benchmark,
            "days": days,
            "bars": len(timeline),
            "start_equity": self.start_equity,
            "end_equity": self.equity,
            "total_return_pct": total_return,
            "annualised_pct": ((self.equity / self.start_equity) ** (365 / days) - 1) * 100,
            "max_drawdown_pct": max_dd,
            "trades": len(self.trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": (len(wins) / len(self.trades) * 100) if self.trades else 0.0,
            "avg_win": (gross_win / len(wins)) if wins else 0.0,
            "avg_loss": (-gross_loss / len(losses)) if losses else 0.0,
            "profit_factor": (gross_win / gross_loss) if gross_loss else float("inf"),
            "by_reason": by_reason,
            "blocked_by_regime": self.blocked_by_regime,
            "blocked_by_risk": self.blocked_by_risk,
            "curve": curve,
        }


def benchmark_return(fetcher: MarketDataFetcher, symbol: str, days: int, timeframe: str):
    """Karşılaştırma için al-ve-tut getirisi."""
    try:
        data = fetcher.get_bars_multi([symbol], timeframe=timeframe, lookback_days=days)
        df = data.get(symbol)
        if df is None or df.empty:
            return None
        return (float(df.iloc[-1]["close"]) / float(df.iloc[0]["close"]) - 1) * 100
    except Exception:
        return None


def print_results(r: dict, benchmark: float | None, benchmark_symbol: str):
    pf = r["profit_factor"]
    pf_text = "∞" if pf == float("inf") else f"{pf:.2f}"

    print("=" * 66)
    print("  📊 BACKTEST SONUÇLARI")
    print("=" * 66)
    print(f"\n  Dönem            : {str(r['start'])[:16]} → {str(r['end'])[:16]}")
    print(f"  Süre             : {r['days']} gün ({r['bars']} bar)")
    print(f"\n  Başlangıç        : ${r['start_equity']:,.2f}")
    print(f"  Bitiş            : ${r['end_equity']:,.2f}")
    print(f"  Toplam getiri    : {r['total_return_pct']:+.2f}%")
    print(f"  Yıllıklandırılmış: {r['annualised_pct']:+.2f}%")
    print(f"  Maks. düşüş      : {r['max_drawdown_pct']:.2f}%")

    if benchmark is not None:
        edge = r["total_return_pct"] - benchmark
        verdict = "üstünde ✅" if edge > 0 else "altında ❌"
        print(f"\n  {benchmark_symbol} al-ve-tut  : {benchmark:+.2f}%")
        print(f"  Fark             : {edge:+.2f} puan — benchmark'ın {verdict}")

    print(f"\n  İşlem sayısı     : {r['trades']}")
    if r["trades"]:
        print(f"  Kazanan/Kaybeden : {r['wins']} / {r['losses']}  (isabet %{r['win_rate']:.1f})")
        print(f"  Ort. kazanç      : ${r['avg_win']:+,.2f}")
        print(f"  Ort. kayıp       : ${r['avg_loss']:+,.2f}")
        print(f"  Profit factor    : {pf_text}")
        print("\n  Çıkış sebepleri:")
        for reason, d in sorted(r["by_reason"].items()):
            print(f"     {reason:<18} {d['n']:>4} işlem   ${d['pnl']:+,.2f}")

    print(f"\n  Rejim filtresi engelledi : {r['blocked_by_regime']}")
    print(f"  Risk kuralları engelledi : {r['blocked_by_risk']}")

    print("\n" + "-" * 66)
    print("  ⚠️  LLM katmanı, bilanço filtresi ve piyasa etkisi simüle EDİLMEDİ.")
    print("     Bu sonuç canlı performansın üst sınırıdır, tahmini değil.")
    print("-" * 66 + "\n")


def main():
    parser = argparse.ArgumentParser(description="Claw Trading Bot — backtest")
    parser.add_argument("--days", type=int, default=365, help="Geriye dönük gün sayısı")
    parser.add_argument("--timeframe", default=None, help="1Hour / 1Day (varsayılan: config)")
    parser.add_argument("--initial-equity", type=float, default=100_000.0)
    parser.add_argument("--slippage-bps", type=float, default=5.0,
                        help="Dolum kayması, baz puan (5 = %%0.05)")
    parser.add_argument("--no-regime", action="store_true",
                        help="Piyasa rejimi filtresini devre dışı bırak")
    parser.add_argument("--benchmark", default="SPY")
    parser.add_argument("--end", default=None,
                        help="Test penceresinin bitiş tarihi (YYYY-AA-GG). Geçmiş dönem testleri için.")
    # Sepet parametreleri: config'i değiştirmeden farklı vade profillerini
    # aynı motorla karşılaştırabilmek için.
    parser.add_argument("--stop", type=float, default=None,
                        help="Stop-loss %% (varsayılan: config)")
    parser.add_argument("--target", type=float, default=None,
                        help="Take-profit %% (varsayılan: config)")
    parser.add_argument("--max-positions", type=int, default=None,
                        help="Aynı anda açık pozisyon sayısı (varsayılan: config)")
    parser.add_argument("--symbols", default=None,
                        help="Virgülle ayrılmış sembol listesi (varsayılan: config)")
    parser.add_argument("--label", default=None, help="Çıktıda gösterilecek isim")
    parser.add_argument("--position-pct", type=float, default=None,
                        help="Pozisyon başına bakiye yüzdesi (varsayılan: config)")
    parser.add_argument("--threshold", type=float, default=None,
                        help="Sinyal eşiği (varsayılan: config, 0.3)")
    parser.add_argument("--trend-filter", action="store_true",
                        help="Hisse kendi uzun vadeli ortalamasının altındaysa alma")
    args = parser.parse_args()

    config = load_config()

    # CLI ile verilen sepet parametreleri config'i geçersiz kılar.
    if args.stop is not None:
        config["risk"]["stop_loss_pct"] = args.stop
    if args.target is not None:
        config["risk"]["take_profit_pct"] = args.target
    if args.max_positions is not None:
        config["risk"]["max_open_positions"] = args.max_positions
    if args.symbols:
        config["trading"]["symbols"] = [s.strip().upper() for s in args.symbols.split(",")]
    if args.position_pct is not None:
        config["risk"]["max_position_pct"] = args.position_pct
    if args.threshold is not None:
        config["indicators"]["signal_threshold"] = args.threshold
    if args.trend_filter:
        config["indicators"]["trend_filter"] = True

    if args.label:
        print(f"\n### SEPET: {args.label} ###")
    print(
        f"    stop %{config['risk']['stop_loss_pct']} | "
        f"hedef %{config['risk']['take_profit_pct']} | "
        f"maks pozisyon {config['risk']['max_open_positions']} | "
        f"{len(config['trading']['symbols'])} sembol"
    )

    tester = Backtester(config, args)

    data = tester.load_data()
    if not data:
        print("❌ Veri yüklenemedi.")
        return

    results = tester.run(data)
    print_results(results, results.get("benchmark"), args.benchmark)


if __name__ == "__main__":
    main()
