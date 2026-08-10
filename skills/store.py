"""
skills/store.py — SQLite Kayıt Katmanı

Markdown günlük okunabilir ama sorgulanamaz. Bu modül botun ürettiği her
kararı ve gerçekleşen her dolumu yapısal olarak saklar, ikisini eşleştirip
kapanan işlemlerin gerçekleşen K/Z'sini ve çıkış sebebini türetir.

Üç tablo:
  decisions — botun her döngüde her sembol için verdiği karar (sinyal,
              skor, sentiment, ajan kararı, nihai aksiyon, gerekçe)
  fills     — Alpaca'dan çekilen gerçekleşen dolumlar (otoriter kaynak)
  trades    — fills'ten FIFO eşleşmeyle türetilen tamamlanmış işlemler

Bu olmadan "ajan katmanı işe yarıyor mu" sorusu cevaplanamaz: elde karar
kaydı ve sonuç kaydı yoksa ikisini ilişkilendirmek de mümkün değil.
"""

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("claw.store")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "logs" / "claw.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT    NOT NULL,
    cycle_id        TEXT    NOT NULL,
    symbol          TEXT    NOT NULL,
    tech_signal     TEXT,
    score           REAL,
    strength        TEXT,
    votes_json      TEXT,
    price           REAL,
    sentiment       TEXT,
    sentiment_score REAL,
    agent_source    TEXT,
    agent_decision  TEXT,
    agent_confidence REAL,
    agent_reasoning TEXT,
    final_signal    TEXT,
    action          TEXT,
    reason          TEXT,
    qty             INTEGER,
    market_regime   TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_symbol_ts ON decisions(symbol, ts);
CREATE INDEX IF NOT EXISTS idx_decisions_cycle     ON decisions(cycle_id);

CREATE TABLE IF NOT EXISTS fills (
    id          TEXT PRIMARY KEY,
    ts          TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL,
    qty         REAL NOT NULL,
    price       REAL NOT NULL,
    order_id    TEXT,
    order_type  TEXT
);
CREATE INDEX IF NOT EXISTS idx_fills_symbol_ts ON fills(symbol, ts);

CREATE TABLE IF NOT EXISTS trades (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol        TEXT NOT NULL,
    qty           REAL NOT NULL,
    opened_at     TEXT NOT NULL,
    closed_at     TEXT NOT NULL,
    entry_price   REAL NOT NULL,
    exit_price    REAL NOT NULL,
    gross_pnl     REAL NOT NULL,
    return_pct    REAL NOT NULL,
    holding_hours REAL,
    exit_reason   TEXT,
    entry_fill_id TEXT,
    exit_fill_id  TEXT,
    UNIQUE(entry_fill_id, exit_fill_id)
);
CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol);
"""


class TradeStore:
    """Kararları ve gerçekleşen işlemleri SQLite'ta saklar."""

    def __init__(self, config: dict = None, db_path=None):
        cfg = (config or {}).get("store", {})
        self.enabled = cfg.get("enabled", True)
        path = db_path or cfg.get("db_path") or DEFAULT_DB_PATH

        self.db_path = Path(path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

        logger.info(f"🗄️ Kayıt veritabanı: {self.db_path}")

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    # ─── Karar Kaydı ───────────────────────────────────────────────────

    def record_decision(
        self,
        cycle_id: str,
        signal: dict,
        action: str,
        reason: str,
        qty: int = 0,
        market_regime: str = None,
    ):
        """
        Bir sembol için verilen kararı kaydeder.

        Args:
            cycle_id: Döngüyü tanımlayan kimlik (aynı taramadaki kararlar eşleşsin)
            signal: market_data'nın ürettiği, main'in zenginleştirdiği sinyal sözlüğü
            action: ONAYLANDI / ATLANDI / REDDEDİLDİ / HATA
            reason: Karar gerekçesi
            qty: Nihai adet (işlem yapıldıysa)
            market_regime: RISK_ON / RISK_OFF
        """
        if not self.enabled:
            return

        sentiment = signal.get("sentiment") or {}
        agent = signal.get("agent_decision") or {}

        try:
            self._conn.execute(
                """
                INSERT INTO decisions (
                    ts, cycle_id, symbol, tech_signal, score, strength, votes_json,
                    price, sentiment, sentiment_score, agent_source, agent_decision,
                    agent_confidence, agent_reasoning, final_signal, action, reason,
                    qty, market_regime
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    cycle_id,
                    signal.get("symbol"),
                    # original_signal varsa teknik sinyal odur (ajan üzerine yazmış)
                    signal.get("original_signal") or signal.get("signal"),
                    signal.get("score"),
                    signal.get("strength"),
                    json.dumps(signal.get("indicator_votes") or {}),
                    signal.get("price"),
                    sentiment.get("sentiment"),
                    sentiment.get("score"),
                    agent.get("source"),
                    agent.get("decision"),
                    agent.get("confidence"),
                    (agent.get("reasoning") or "")[:500],
                    signal.get("signal"),
                    action,
                    (reason or "")[:500],
                    qty,
                    market_regime,
                ),
            )
            self._conn.commit()
        except Exception as e:
            logger.error(f"❌ Karar kaydedilemedi ({signal.get('symbol')}): {e}")

    # ─── Dolum Senkronizasyonu ─────────────────────────────────────────

    def _last_fill_time(self) -> str | None:
        row = self._conn.execute("SELECT MAX(ts) AS t FROM fills").fetchone()
        return row["t"] if row and row["t"] else None

    def sync_fills(self, executor) -> int:
        """
        Alpaca'dan yeni dolumları çeker ve kaydeder.

        Returns:
            Eklenen yeni dolum sayısı.
        """
        if not self.enabled:
            return 0

        after = self._last_fill_time()
        try:
            activities = executor.get_fill_activities(after=after)
        except Exception as e:
            logger.error(f"❌ Dolum kayıtları alınamadı: {e}")
            return 0

        inserted = 0
        for act in activities:
            try:
                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO fills (id, ts, symbol, side, qty, price, order_id)
                    VALUES (?,?,?,?,?,?,?)
                    """,
                    (
                        act.get("id"),
                        act.get("transaction_time"),
                        act.get("symbol"),
                        act.get("side"),
                        float(act.get("qty") or 0),
                        float(act.get("price") or 0),
                        act.get("order_id"),
                    ),
                )
                inserted += cursor.rowcount if cursor.rowcount > 0 else 0
            except Exception as e:
                logger.warning(f"⚠️ Dolum kaydedilemedi: {e}")

        self._conn.commit()

        if inserted:
            logger.info(f"🗄️ {inserted} yeni dolum kaydedildi ({len(activities)} görüldü).")
        return inserted

    def enrich_fill_order_types(self, executor, limit: int = 25) -> int:
        """
        Emir tipi bilinmeyen satış dolumları için emir detayını çeker.

        Çıkış sebebini (stop mu, hedef mi, sinyal mi) belirlemek için gerekir.
        """
        if not self.enabled:
            return 0

        rows = self._conn.execute(
            """
            SELECT DISTINCT order_id FROM fills
            WHERE side = 'sell' AND order_type IS NULL AND order_id IS NOT NULL
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        updated = 0
        for row in rows:
            order_id = row["order_id"]
            try:
                order = executor.get_order(order_id)
            except Exception as e:
                logger.warning(f"⚠️ Emir detayı alınamadı ({order_id[:8]}): {e}")
                continue

            if not order:
                order_type = "unknown"
            else:
                order_type = order.get("type") or "unknown"

            self._conn.execute(
                "UPDATE fills SET order_type = ? WHERE order_id = ?",
                (order_type, order_id),
            )
            updated += 1

        self._conn.commit()
        return updated

    # ─── İşlem Türetme (FIFO) ──────────────────────────────────────────

    @staticmethod
    def _exit_reason(order_type: str | None) -> str:
        """Satış emrinin tipinden çıkış sebebini çıkarır."""
        if order_type == "stop" or order_type == "stop_limit":
            return "STOP_LOSS"
        if order_type == "limit":
            return "TAKE_PROFIT"
        if order_type == "market":
            return "SINYAL_SATIS"
        return "BILINMIYOR"

    def rebuild_trades(self) -> int:
        """
        Dolumlardan tamamlanmış işlemleri FIFO ile türetir.

        Her sembol için alışlar bir kuyruğa girer, her satış kuyruğun
        başındaki alışlarla eşleştirilir. Kısmi dolumlar doğal olarak
        birden fazla eşleşme üretebilir.

        Returns:
            Veritabanındaki toplam işlem sayısı.
        """
        if not self.enabled:
            return 0

        # Kısmi dolumları emir bazında topla. Alpaca tek bir emri birden çok
        # FILL kaydı olarak döndürür (7 adet = 4+3 gibi); bunlar ayrı işlem
        # değil, aynı işlemin parçalarıdır. Toplamadan FIFO uygulanırsa tek
        # bir alım-satım dört ayrı "işlem" gibi görünür ve isabet oranı,
        # işlem sayısı gibi tüm metrikler bozulur.
        rows = self._conn.execute(
            """
            SELECT
                MIN(id)                        AS id,
                MIN(ts)                        AS ts,
                symbol,
                side,
                SUM(qty)                       AS qty,
                SUM(qty * price) / SUM(qty)    AS price,
                order_id,
                MAX(order_type)                AS order_type
            FROM fills
            GROUP BY order_id, symbol, side
            ORDER BY ts ASC, id ASC
            """
        ).fetchall()

        open_lots: dict[str, list] = {}
        trades = []

        for fill in rows:
            symbol = fill["symbol"]
            qty = float(fill["qty"])
            price = float(fill["price"])

            if fill["side"] == "buy":
                open_lots.setdefault(symbol, []).append({
                    "qty": qty, "price": price,
                    "ts": fill["ts"], "fill_id": fill["id"],
                })
                continue

            # Satış: FIFO ile alış lotlarını tüket
            remaining = qty
            queue = open_lots.get(symbol, [])
            while remaining > 1e-9 and queue:
                lot = queue[0]
                matched = min(lot["qty"], remaining)

                gross = (price - lot["price"]) * matched
                ret_pct = ((price / lot["price"]) - 1) * 100 if lot["price"] else 0.0

                trades.append({
                    "symbol": symbol,
                    "qty": matched,
                    "opened_at": lot["ts"],
                    "closed_at": fill["ts"],
                    "entry_price": lot["price"],
                    "exit_price": price,
                    "gross_pnl": gross,
                    "return_pct": ret_pct,
                    "holding_hours": _hours_between(lot["ts"], fill["ts"]),
                    "exit_reason": self._exit_reason(fill["order_type"]),
                    "entry_fill_id": lot["fill_id"],
                    "exit_fill_id": fill["id"],
                })

                lot["qty"] -= matched
                remaining -= matched
                if lot["qty"] <= 1e-9:
                    queue.pop(0)

        for t in trades:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO trades (
                    symbol, qty, opened_at, closed_at, entry_price, exit_price,
                    gross_pnl, return_pct, holding_hours, exit_reason,
                    entry_fill_id, exit_fill_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    t["symbol"], t["qty"], t["opened_at"], t["closed_at"],
                    t["entry_price"], t["exit_price"], t["gross_pnl"],
                    t["return_pct"], t["holding_hours"], t["exit_reason"],
                    t["entry_fill_id"], t["exit_fill_id"],
                ),
            )
        self._conn.commit()

        total = self._conn.execute("SELECT COUNT(*) AS c FROM trades").fetchone()["c"]
        return total

    def sync(self, executor) -> dict:
        """Dolumları çek, emir tiplerini tamamla, işlemleri yeniden türet."""
        fills = self.sync_fills(executor)
        self.enrich_fill_order_types(executor)
        trades = self.rebuild_trades()
        return {"fills_seen": fills, "trades_total": trades}

    def position_entry_time(self, symbol: str) -> str | None:
        """
        Açık pozisyonun giriş zamanını döndürür (ISO).

        Alpaca pozisyon kaydında giriş zamanı yok; dolumlardan çıkarıyoruz:
        son satıştan SONRAKİ ilk alım, o pozisyonun açılış anıdır.
        """
        if not self.enabled:
            return None

        last_sell = self._conn.execute(
            "SELECT MAX(ts) AS t FROM fills WHERE symbol = ? AND side = 'sell'",
            (symbol,),
        ).fetchone()
        cutoff = last_sell["t"] if last_sell and last_sell["t"] else ""

        row = self._conn.execute(
            "SELECT MIN(ts) AS t FROM fills WHERE symbol = ? AND side = 'buy' AND ts > ?",
            (symbol, cutoff),
        ).fetchone()
        return row["t"] if row and row["t"] else None

    def position_age_days(self, symbol: str) -> float | None:
        """Açık pozisyonun kaç gündür tutulduğunu döndürür."""
        entry = self.position_entry_time(symbol)
        if not entry:
            return None
        try:
            start = datetime.fromisoformat(entry.replace("Z", "+00:00"))
            return (datetime.now(timezone.utc) - start).total_seconds() / 86400
        except Exception:
            return None

    # ─── Performans Özeti ──────────────────────────────────────────────

    def performance_summary(self) -> dict:
        """Tamamlanmış işlemler üzerinden temel performans metrikleri."""
        rows = self._conn.execute("SELECT * FROM trades").fetchall()
        if not rows:
            return {"trades": 0}

        pnls = [r["gross_pnl"] for r in rows]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        gross_win = sum(wins)
        gross_loss = abs(sum(losses))

        by_reason = {}
        for r in rows:
            key = r["exit_reason"] or "BILINMIYOR"
            entry = by_reason.setdefault(key, {"n": 0, "pnl": 0.0})
            entry["n"] += 1
            entry["pnl"] += r["gross_pnl"]

        return {
            "trades": len(rows),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": len(wins) / len(rows) * 100,
            "total_pnl": sum(pnls),
            "avg_win": (gross_win / len(wins)) if wins else 0.0,
            "avg_loss": (-gross_loss / len(losses)) if losses else 0.0,
            "profit_factor": (gross_win / gross_loss) if gross_loss else float("inf"),
            "best": max(pnls),
            "worst": min(pnls),
            "avg_holding_hours": sum(r["holding_hours"] or 0 for r in rows) / len(rows),
            "by_exit_reason": by_reason,
        }

    def agent_comparison(self) -> dict:
        """
        Ajan katmanının etkisini ölçmek için karar dağılımı.

        Ajanların gerçekten karar değiştirip değiştirmediğini ve hangi
        yönde değiştirdiğini gösterir. A/B testinin ham malzemesi.
        """
        rows = self._conn.execute(
            """
            SELECT agent_source, tech_signal, final_signal, COUNT(*) AS n
            FROM decisions
            WHERE tech_signal IN ('BUY','SELL')
            GROUP BY agent_source, tech_signal, final_signal
            """
        ).fetchall()
        return {
            f"{r['agent_source']}:{r['tech_signal']}->{r['final_signal']}": r["n"]
            for r in rows
        }


def _hours_between(start_iso: str, end_iso: str) -> float:
    """İki ISO zaman damgası arasındaki saat farkı."""
    try:
        start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        end = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
        return (end - start).total_seconds() / 3600
    except Exception:
        return 0.0
