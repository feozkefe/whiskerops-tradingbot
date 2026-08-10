"""
skills/execution.py — Alpaca Paper Trading Emir Modülü

Alpaca REST API üzerinden doğrudan HTTP çağrıları ile:
- Hesap bilgisi sorgulama
- Market / Bracket order gönderme
- Pozisyon sorgulama ve kapatma
"""

import requests
import logging
from datetime import datetime

logger = logging.getLogger("claw.execution")


class OrderExecutor:
    """Alpaca Paper Trading API ile emir yönetimi."""

    def __init__(self, config: dict):
        alpaca_cfg = config["alpaca"]
        self.base_url = alpaca_cfg["base_url"].rstrip("/")
        self.headers = {
            "APCA-API-KEY-ID": alpaca_cfg["api_key"],
            "APCA-API-SECRET-KEY": alpaca_cfg["secret_key"],
            "Content-Type": "application/json",
        }
        self.risk_cfg = config["risk"]
        # Koruma emirleri için varsayılan GTC: "day" ile stop/take-profit
        # bacakları gün sonunda expire oluyor ve pozisyon gecelemeyi
        # korumasız geçiriyordu.
        self.protective_tif = self.risk_cfg.get("protective_time_in_force", "gtc")

    # ─── Hesap Bilgileri ───────────────────────────────────────────────

    def get_account(self) -> dict:
        """Hesap bilgilerini döndürür (bakiye, alım gücü vs.)."""
        url = f"{self.base_url}/account"
        resp = requests.get(url, headers=self.headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        logger.info(
            f"Hesap bakiyesi: ${float(data['equity']):,.2f} | "
            f"Alım gücü: ${float(data['buying_power']):,.2f}"
        )
        return data

    def get_equity(self) -> float:
        """Mevcut toplam portföy değerini döndürür."""
        account = self.get_account()
        return float(account["equity"])

    def get_buying_power(self) -> float:
        """Kullanılabilir alım gücünü döndürür."""
        account = self.get_account()
        return float(account["buying_power"])

    # ─── Pozisyon Yönetimi ─────────────────────────────────────────────

    def get_positions(self) -> list:
        """Tüm açık pozisyonları döndürür."""
        url = f"{self.base_url}/positions"
        resp = requests.get(url, headers=self.headers, timeout=10)
        resp.raise_for_status()
        positions = resp.json()
        logger.info(f"Açık pozisyon sayısı: {len(positions)}")
        return positions

    def get_position(self, symbol: str) -> dict | None:
        """Belirli bir sembol için açık pozisyonu döndürür. Yoksa None."""
        url = f"{self.base_url}/positions/{symbol}"
        resp = requests.get(url, headers=self.headers, timeout=10)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def cancel_orders_for_symbol(self, symbol: str) -> int:
        """
        Bir sembole ait açık emirleri iptal eder.

        Returns:
            İptal edilen emir sayısı.
        """
        cancelled = 0
        try:
            open_orders = self.get_orders(status="open")
        except Exception as e:
            logger.warning(f"⚠️ {symbol}: açık emirler alınamadı: {e}")
            return 0

        for order in open_orders:
            if order.get("symbol") != symbol:
                continue
            try:
                resp = requests.delete(
                    f"{self.base_url}/orders/{order['id']}",
                    headers=self.headers, timeout=10,
                )
                # 404/422: emir zaten dolmuş veya iptal olmuş — sorun değil
                if resp.status_code < 300 or resp.status_code in (404, 422):
                    cancelled += 1
            except Exception as e:
                logger.warning(f"⚠️ {symbol}: emir iptal edilemedi: {e}")

        if cancelled:
            logger.info(f"🚫 {symbol}: {cancelled} açık emir iptal edildi.")
        return cancelled

    def close_position(self, symbol: str) -> dict:
        """
        Belirli bir sembol için pozisyonu kapatır.

        Koruma emirleri (OCO stop/take-profit) hisseleri rezerve ettiği için
        önce onlar iptal edilmeli; aksi halde Alpaca "kullanılabilir adet yok"
        diyerek 403 döndürüyor ve çıkış sessizce başarısız oluyor.
        """
        self.cancel_orders_for_symbol(symbol)

        url = f"{self.base_url}/positions/{symbol}"
        resp = requests.delete(url, headers=self.headers, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        logger.info(f"📤 Pozisyon kapatıldı: {symbol}")
        return result

    def close_all_positions(self) -> list:
        """Tüm açık pozisyonları kapatır."""
        url = f"{self.base_url}/positions"
        resp = requests.delete(url, headers=self.headers, timeout=10)
        resp.raise_for_status()
        logger.warning("⚠️ Tüm pozisyonlar kapatıldı!")
        return resp.json()

    # ─── Emir Gönderimi ────────────────────────────────────────────────

    def submit_bracket_order(
        self,
        symbol: str,
        qty: int,
        side: str,
        current_price: float,
    ) -> dict:
        """
        Bracket order gönderir: Ana emir + Stop-Loss + Take-Profit.

        Args:
            symbol: Hisse senedi sembolü (ör: "AAPL")
            qty: Adet
            side: "buy" veya "sell"
            current_price: Mevcut fiyat (SL/TP hesabı için)

        Returns:
            Alpaca order response dict
        """
        stop_loss_pct = self.risk_cfg["stop_loss_pct"] / 100
        take_profit_pct = self.risk_cfg["take_profit_pct"] / 100

        if side == "buy":
            stop_price = round(current_price * (1 - stop_loss_pct), 2)
            take_profit_price = round(current_price * (1 + take_profit_pct), 2)
        else:
            stop_price = round(current_price * (1 + stop_loss_pct), 2)
            take_profit_price = round(current_price * (1 - take_profit_pct), 2)

        url = f"{self.base_url}/orders"

        def build(tif: str) -> dict:
            return {
                "symbol": symbol,
                "qty": str(qty),
                "side": side,
                "type": "market",
                "time_in_force": tif,
                "order_class": "bracket",
                "take_profit": {"limit_price": str(take_profit_price)},
                "stop_loss": {"stop_price": str(stop_price)},
            }

        # Önce GTC dene: koruma bacakları gün sonunda ölmesin. Broker market
        # emirde GTC kabul etmezse "day"e düş — bu durumda mutabakat adımı
        # (ensure_position_protection) pozisyonu ertesi gün yeniden korur.
        tif = self.protective_tif
        resp = requests.post(url, headers=self.headers, json=build(tif), timeout=10)

        if resp.status_code == 422 and tif != "day":
            logger.warning(
                f"⚠️ {symbol}: '{tif}' bracket emri reddedildi ({resp.text[:120]}), "
                f"'day' ile tekrar deneniyor."
            )
            tif = "day"
            resp = requests.post(url, headers=self.headers, json=build(tif), timeout=10)

        resp.raise_for_status()
        result = resp.json()

        logger.info(
            f"📊 Bracket Order gönderildi: {side.upper()} {qty}x {symbol} @ ~${current_price:.2f} | "
            f"SL: ${stop_price:.2f} | TP: ${take_profit_price:.2f} | "
            f"TIF: {tif} | Order ID: {result['id']}"
        )
        return result

    def get_open_orders_by_symbol(self) -> dict:
        """Açık emirleri sembole göre gruplar."""
        grouped: dict[str, list] = {}
        for order in self.get_orders(status="open"):
            grouped.setdefault(order["symbol"], []).append(order)
        return grouped

    def submit_protective_oco(self, symbol: str, qty, reference_price: float) -> dict:
        """
        Açıkta kalmış bir pozisyon için OCO koruma emri yazar.

        OCO = take-profit limit + stop-loss; biri dolunca diğeri iptal olur.
        GTC olduğu için gün sonunda expire olmaz.

        Args:
            symbol: Hisse sembolü
            qty: Korunacak adet (pozisyondaki miktar)
            reference_price: SL/TP hesabında baz alınacak fiyat (giriş fiyatı)
        """
        stop_loss_pct = self.risk_cfg["stop_loss_pct"] / 100
        take_profit_pct = self.risk_cfg["take_profit_pct"] / 100

        stop_price = round(reference_price * (1 - stop_loss_pct), 2)
        take_profit_price = round(reference_price * (1 + take_profit_pct), 2)

        order_data = {
            "symbol": symbol,
            "qty": str(qty),
            "side": "sell",
            "type": "limit",
            "time_in_force": "gtc",
            "order_class": "oco",
            "take_profit": {"limit_price": str(take_profit_price)},
            "stop_loss": {"stop_price": str(stop_price)},
        }

        url = f"{self.base_url}/orders"
        resp = requests.post(url, headers=self.headers, json=order_data, timeout=10)
        resp.raise_for_status()
        result = resp.json()

        logger.info(
            f"🛡️ Koruma emri yazıldı: {symbol} {qty} adet | "
            f"SL: ${stop_price:.2f} | TP: ${take_profit_price:.2f} | Order ID: {result['id']}"
        )
        return result

    def submit_market_order(
        self, symbol: str, qty: int, side: str
    ) -> dict:
        """Basit market order gönderir (bracket olmadan)."""
        order_data = {
            "symbol": symbol,
            "qty": str(qty),
            "side": side,
            "type": "market",
            "time_in_force": "day",
        }
        url = f"{self.base_url}/orders"
        resp = requests.post(url, headers=self.headers, json=order_data, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        logger.info(f"📊 Market Order: {side.upper()} {qty}x {symbol} | ID: {result['id']}")
        return result

    # ─── Emir Sorgulama ────────────────────────────────────────────────

    def get_orders(self, status: str = "open") -> list:
        """Emirleri listeler. status: open, closed, all"""
        url = f"{self.base_url}/orders"
        params = {"status": status, "limit": 50}
        resp = requests.get(url, headers=self.headers, params=params, timeout=10)
        resp.raise_for_status()
        return resp.json()

    def get_fill_activities(self, after: str = None, page_size: int = 100) -> list:
        """
        Gerçekleşen dolum kayıtlarını döndürür (kısmi dolumlar dahil).

        Bu uç nokta gerçekleşen K/Z için otoriter kaynaktır: emir kaydı
        "ne istediğimizi", dolum kaydı "gerçekte ne olduğunu" söyler.

        Args:
            after: Bu ISO zaman damgasından sonrası (dahil değil)
            page_size: Sayfa başına kayıt
        """
        url = f"{self.base_url}/account/activities/FILL"
        params = {"page_size": page_size, "direction": "asc"}
        if after:
            params["after"] = after

        collected = []
        while True:
            resp = requests.get(url, headers=self.headers, params=params, timeout=15)
            resp.raise_for_status()
            page = resp.json()
            if not page:
                break
            collected.extend(page)
            if len(page) < page_size:
                break
            # Sayfalama: son kaydın id'sinden devam et
            params["page_token"] = page[-1]["id"]

        return collected

    def get_order(self, order_id: str) -> dict | None:
        """Tek bir emri id ile getirir. Bulunamazsa None."""
        url = f"{self.base_url}/orders/{order_id}"
        resp = requests.get(url, headers=self.headers, params={"nested": "true"}, timeout=10)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def cancel_all_orders(self) -> list:
        """Tüm açık emirleri iptal eder."""
        url = f"{self.base_url}/orders"
        resp = requests.delete(url, headers=self.headers, timeout=10)
        resp.raise_for_status()
        logger.warning("⚠️ Tüm açık emirler iptal edildi!")
        return resp.json()

    # ─── Piyasa Durumu ─────────────────────────────────────────────────

    def is_market_open(self) -> bool:
        """Piyasanın açık olup olmadığını kontrol eder."""
        url = f"{self.base_url}/clock"
        resp = requests.get(url, headers=self.headers, timeout=10)
        resp.raise_for_status()
        clock = resp.json()
        is_open = clock["is_open"]
        logger.info(
            f"Piyasa durumu: {'AÇIK ✅' if is_open else 'KAPALI ❌'} | "
            f"Sonraki açılış: {clock.get('next_open', 'N/A')}"
        )
        return is_open
