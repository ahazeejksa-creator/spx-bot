import os
import csv
import logging
import requests
import pandas as pd
from datetime import datetime, timezone
from flask import Flask, request, jsonify

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("IrisWebBot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
PRICE_FEED_URL = os.getenv("PRICE_FEED_URL", "")
PRICE_FEED_API_KEY = os.getenv("PRICE_FEED_API_KEY", "")
LOG_FILE = os.getenv("TRADE_LOG_FILE", "spx_ticks.csv")
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "100000.0"))
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "0.75"))

app = Flask(__name__)


class IrisEngine:
    def __init__(self, capital: float):
        self.capital = capital
        self.cash = capital
        self.positions = 0
        self.entry_price = 0.0
        self.current_price = 0.0
        self.price_source = "uninitialized"
        self.price_history = []
        self.realized_pnl = 0.0
        self.trade_history = []
        self.is_trading_active = True
        self.gateway_connected = False
        self.last_indicators = {
            "ema_9": 0.0,
            "ema_21": 0.0,
            "rsi": 0.0,
            "support": 0.0,
            "resistance": 0.0,
        }

    def check_gateway_status(self) -> bool:
        self.gateway_connected = os.getenv("GATEWAY_CONNECTED", "false").lower() == "true"
        return self.gateway_connected

    def send_telegram(self, text: str, reply_markup=None):
        if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            logger.warning("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            requests.post(url, json=payload, timeout=10).raise_for_status()
        except Exception as e:
            logger.error("Telegram send error: %s", e)

    def keyboard(self):
        return {
            "inline_keyboard": [
                [
                    {"text": "💰 الرصيد", "callback_data": "/balance"},
                    {"text": "📊 الأرباح/الخسائر", "callback_data": "/pnl"},
                ],
                [
                    {"text": "📈 الحالة", "callback_data": "/status"},
                    {"text": "🎯 التوقع", "callback_data": "/forecast"},
                ],
                [
                    {"text": "🛑 إيقاف الكل", "callback_data": "/stop"},
                    {"text": "▶️ تشغيل", "callback_data": "/start"},
                ],
            ]
        }

    def fetch_live_price(self):
        if not PRICE_FEED_URL:
            return None, "no_feed_configured"
        headers = {"Authorization": f"Bearer {PRICE_FEED_API_KEY}"} if PRICE_FEED_API_KEY else {}
        try:
            resp = requests.get(PRICE_FEED_URL, headers=headers, timeout=8)
            resp.raise_for_status()
            data = resp.json()
            price = float(data["price"])
            if price <= 0:
                return None, "invalid_price"
            return price, "live"
        except Exception as e:
            logger.error("Price feed error: %s", e)
            return None, "feed_error"

    def update_indicators(self):
        if len(self.price_history) < 2:
            return
        s = pd.Series(self.price_history[-100:], dtype="float64")
        ema9 = float(s.ewm(span=9, adjust=False).mean().iloc[-1])
        ema21 = float(s.ewm(span=21, adjust=False).mean().iloc[-1])
        delta = s.diff()
        gain = delta.where(delta > 0, 0.0).rolling(window=min(14, len(s))).mean().iloc[-1]
        loss = (-delta.where(delta < 0, 0.0)).rolling(window=min(14, len(s))).mean().iloc[-1]
        if loss == 0:
            rsi = 100.0 if gain > 0 else 50.0
        else:
            rsi = float(100.0 - (100.0 / (1.0 + (gain / loss))))
        win = min(20, len(s))
        self.last_indicators = {
            "ema_9": ema9,
            "ema_21": ema21,
            "rsi": rsi,
            "support": float(s.rolling(win).min().iloc[-1]),
            "resistance": float(s.rolling(win).max().iloc[-1]),
        }

    def log_tick(self, status: str, conflict: bool):
        exists = os.path.exists(LOG_FILE)
        fields = [
            "ts_utc", "price", "source", "ema_9", "ema_21",
            "rsi", "gateway_ok", "conflict", "status",
        ]
        row = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "price": self.current_price,
            "source": self.price_source,
            "ema_9": self.last_indicators["ema_9"],
            "ema_21": self.last_indicators["ema_21"],
            "rsi": self.last_indicators["rsi"],
            "gateway_ok": self.gateway_connected,
            "conflict": conflict,
            "status": status,
        }
        try:
            with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fields)
                if not exists:
                    writer.writeheader()
                writer.writerow(row)
        except Exception as e:
            logger.error("Log write error: %s", e)

    def unrealized_pnl(self):
        if self.positions == 0 or self.entry_price <= 0 or self.current_price <= 0:
            return 0.0, 0.0
        pct = (self.current_price - self.entry_price) / self.entry_price * self.positions * 100.0
        usd = self.cash * (pct / 100.0)
        return usd, pct

    def close_all_positions(self, reason="STOP"):
        if self.positions == 0 or self.entry_price <= 0:
            return None
        usd, pct = self.unrealized_pnl()
        action = "CLOSE LONG" if self.positions > 0 else "CLOSE SHORT"
        self.cash += usd
        self.realized_pnl += usd
        rec = {
            "action": f"{action} ({reason})",
            "entry": self.entry_price,
            "exit": self.current_price,
            "pnl_usd": usd,
            "pnl_pct": pct,
            "closed_at": datetime.now(timezone.utc).isoformat(),
        }
        self.trade_history.append(rec)
        self.positions = 0
        self.entry_price = 0.0
        return rec

    def build_morning_report(self) -> str:
        price, source = self.fetch_live_price()
        if price is not None:
            self.current_price = price
            self.price_history.append(price)
            self.update_indicators()
        self.price_source = source
        gw = self.check_gateway_status()
        ind = self.last_indicators
        return (
            "🌅 *تقرير ما قبل السوق (SPX)*\n"
            f"الوقت (UTC): `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}`\n"
            f"مصدر السعر: *{source}* | البوابة: *{'متصل 🟢' if gw else 'غير مؤكد 🟡'}*\n"
            f"السعر: *{self.current_price:.2f}* | RSI: *{ind['rsi']:.2f}*\n"
            f"الدعم / المقاومة: *{ind['support']:.2f}* / *{ind['resistance']:.2f}*"
        )

    def handle_command(self, cmd: str) -> str:
        cmd = (cmd or "").strip().lower().split("@")[0]
        gw = self.check_gateway_status()
        u_usd, u_pct = self.unrealized_pnl()
        ind = self.last_indicators

        if cmd == "/start":
            self.is_trading_active = True
            return (
                "▶️ *تم تفعيل وضع المراقبة/التداول*\n"
                f"البوابة: *{'متصل 🟢' if gw else 'غير مؤكد 🟡'}* | المصدر: *{self.price_source}*"
            )
        if cmd == "/status":
            pos = "LONG 📈" if self.positions == 1 else ("SHORT 📉" if self.positions == -1 else "FLAT ⚪")
            return (
                "📈 *حالة النظام والصفقات*\n"
                f"التلقائي: *{'نشط 🟢' if self.is_trading_active else 'متوقف 🔴'}*\n"
                f"البوابة: *{'متصل 🟢' if gw else 'غير مؤكد 🟡'}* | المصدر: *{self.price_source}*\n"
                f"السعر: *{self.current_price:.2f}* | الصفقة: *{pos}*\n"
                f"EMA 9/21: *{ind['ema_9']:.2f}* / *{ind['ema_21']:.2f}* | RSI: *{ind['rsi']:.2f}*\n"
                f"العائمة: *${u_usd:+,.2f} ({u_pct:+.2f}%)*"
            )
        if cmd == "/balance":
            return (
                "💰 *الرصيد*\n"
                f"النقدي: *${self.cash:,.2f}* | المحققة: *${self.realized_pnl:+,.2f}*\n"
                f"غير المحققة: *${u_usd:+,.2f}* | الإجمالي: *${self.cash + u_usd:,.2f}*"
            )
        if cmd == "/pnl":
            return (
                "📊 *الأرباح والخسائر*\n"
                f"المحققة: *${self.realized_pnl:+,.2f}*\n"
                f"العائمة: *${u_usd:+,.2f} ({u_pct:+.2f}%)*\n"
                f"الصافي: *${self.realized_pnl + u_usd:+,.2f}*"
            )
        if cmd == "/forecast":
            expected = self.cash * (TAKE_PROFIT_PCT / 100.0)
            return (
                "🎯 *توقع الربح*\n"
                f"الهدف: *+{TAKE_PROFIT_PCT:.2f}%* (~${expected:,.2f})\n"
                f"الصفقات المغلقة: *{len(self.trade_history)}*"
            )
        if cmd == "/stop":
            self.is_trading_active = False
            closed = self.close_all_positions("MANUAL STOP")
            if closed:
                return f"🛑 *تم الإيقاف وإغلاق الصفقة* ({closed['pnl_usd']:+,.2f} USD)"
            return "🛑 *تم إيقاف التداول التلقائي* (لا توجد صفقات مفتوحة)."
        return "أمر غير معروف. استخدم `/start`, `/status`, `/balance`, `/pnl`, `/forecast`, `/stop`."

    def run_tick(self, conflict: bool = False):
        price, source = self.fetch_live_price()
        self.price_source = source
        if price is None:
            self.log_tick(f"blocked_{source}", conflict)
            return {"status": f"blocked_{source}"}

        self.current_price = price
        self.price_history.append(price)
        self.update_indicators()

        if not self.is_trading_active:
            self.log_tick("paused", conflict)
            return {"status": "paused"}
        if conflict:
            self.log_tick("blocked_by_conflict", conflict)
            return {"status": "blocked_by_conflict"}
        if not self.check_gateway_status():
            self.log_tick("blocked_gateway_disconnected", conflict)
            return {"status": "blocked_gateway_disconnected"}

        self.log_tick("monitored_live", conflict)
        return {"status": "monitored_live", "price": price}


engine = IrisEngine(INITIAL_CAPITAL)


@app.route("/", methods=["GET", "HEAD"])
def root():
    return jsonify({"service": "iris-spx-bot", "status": "live"})


@app.get("/health")
def health():
    return jsonify({"ok": True, "ts_utc": datetime.now(timezone.utc).isoformat()})


@app.route("/morning-report", methods=["GET", "POST"])
def morning_report():
    msg = engine.build_morning_report()
    engine.send_telegram(msg, reply_markup=engine.keyboard())
    return jsonify({"sent": True, "source": engine.price_source})


@app.post("/tick")
def tick():
    data = request.get_json(silent=True) or {}
    conflict = bool(data.get("conflict", False))
    return jsonify(engine.run_tick(conflict=conflict))


@app.get("/metrics")
def metrics():
    rows = 0
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            rows = max(0, sum(1 for _ in f) - 1)
    return jsonify({
        "ticks_logged": rows,
        "price_source": engine.price_source,
        "last_price": engine.current_price,
        "closed_trades": len(engine.trade_history),
        "realized_pnl": engine.realized_pnl,
    })


@app.post("/telegram-webhook")
def telegram_webhook():
    if TELEGRAM_WEBHOOK_SECRET:
        hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if hdr != TELEGRAM_WEBHOOK_SECRET:
            return jsonify({"ok": False}), 403

    update = request.get_json(silent=True) or {}
    if "callback_query" in update:
        cq = update["callback_query"]
        reply = engine.handle_command(cq.get("data", ""))
        engine.send_telegram(reply, reply_markup=engine.keyboard())
        if TELEGRAM_BOT_TOKEN:
            try:
                requests.post(
                    f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery",
                    json={"callback_query_id": cq.get("id")},
                    timeout=5,
                )
            except Exception as e:
                logger.error("Callback ack error: %s", e)
    elif "message" in update:
        text = update["message"].get("text", "")
        if text.startswith("/"):
            reply = engine.handle_command(text)
            engine.send_telegram(reply, reply_markup=engine.keyboard())
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
