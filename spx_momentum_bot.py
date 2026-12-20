# -*- coding: utf-8 -*-
import os
import time
import threading
import logging
import requests
import numpy as np
import pandas as pd
from datetime import datetime
from flask import Flask

# إعداد السجل
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger("SPXMomentumBot")

# متغيرات البيئة - يتم ضبطها من لوحة تحكم رند
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")
INITIAL_CAPITAL = 100000.0

# سيرفر مصغر لخدمة ويب رندر لضمان بقاء البوت مفعلاً
app = Flask(__name__)

@app.route("/")
def health_check():
    return "Bot is running", 200

def run_web_server():
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

class SPXSimulator:
    def __init__(self, initial_capital=100000.0):
        self.capital = initial_capital
        self.cash = initial_capital
        self.positions = 0
        self.entry_price = 0.0
        self.trade_history = []
        logger.info("Initialized SPX Simulator with capital")

    def get_mock_spx_data(self):
        np.random.seed(int(time.time()) % 1000)
        base_price = 5850.0
        dates = pd.date_range(end=datetime.now(), periods=100, freq="5min")
        returns = np.random.normal(0.0001, 0.0012, 100)
        prices = base_price * np.cumprod(1 + returns)

        return pd.DataFrame({
            "timestamp": dates,
            "open": prices * (1 + np.random.normal(0, 0.0002, 100)),
            "high": prices * (1 + abs(np.random.normal(0.0005, 0.0005, 100))),
            "low": prices * (1 - abs(np.random.normal(0.0005, 0.0005, 100))),
            "close": prices,
            "volume": np.random.randint(10000, 500000, 100),
        })

    def calculate_indicators(self, df):
        df["ema_9"] = df["close"].ewm(span=9, adjust=False).mean()
        df["ema_21"] = df["close"].ewm(span=21, adjust=False).mean()

        exp1 = df["close"].ewm(span=12, adjust=False).mean()
        exp2 = df["close"].ewm(span=26, adjust=False).mean()
        df["macd"] = exp1 - exp2
        df["macd_signal"] = df["macd"].ewm(span=9, adjust=False).mean()

        delta = df["close"].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
        rs = gain / loss.replace(0, np.nan)
        df["rsi"] = 100 - (100 / (1 + rs))

        df["support"] = df["low"].rolling(window=20).min()
        df["resistance"] = df["high"].rolling(window=20).max()
        return df

    def send_telegram_alert(self, message):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            logger.info("[Telegram Mock]: " + message)
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "Markdown",
        }
        try:
            requests.post(url, json=payload, timeout=5)
        except Exception as e:
            logger.error(f"Telegram error: {e}")

    def run_strategy_cycle(self):
        df = self.get_mock_spx_data()
        df = self.calculate_indicators(df)

        latest = df.iloc[-1]
        prev = df.iloc[-2]

        current_price = latest["close"]
        rsi = latest["rsi"]
        ema9 = latest["ema_9"]
        ema21 = latest["ema_21"]

        if self.positions == 0:
            if ema9 > ema21 and prev["ema_9"] <= prev["ema_21"] and 45 < rsi < 70:
                self.positions = 1
                self.entry_price = current_price
                self.send_telegram_alert(f"🚀 *SPX BUY SIGNAL* at {round(current_price, 2)}")
            elif ema9 < ema21 and prev["ema_9"] >= prev["ema_21"] and 30 < rsi < 55:
                self.positions = -1
                self.entry_price = current_price
                self.send_telegram_alert(f"📉 *SPX SHORT SIGNAL* at {round(current_price, 2)}")
        else:
            pnl_pct = (current_price - self.entry_price) / self.entry_price * self.positions * 100
            if abs(pnl_pct) >= 0.75:
                action = "CLOSE LONG" if self.positions > 0 else "CLOSE SHORT"
                self.send_telegram_alert(f"🔔 *{action}* PnL: {round(pnl_pct, 2)}%")
                self.positions = 0
                self.entry_price = 0.0

if __name__ == "__main__":
    # تشغيل سيرفر الويب في الخلفية للرد على طلبات Render
    threading.Thread(target=run_web_server, daemon=True).start()
    
    bot = SPXSimulator()
    bot.send_telegram_alert("🤖 *SPX Bot Started in Simulation Mode with Web Server*")
    while True:
        bot.run_strategy_cycle()
        time.sleep(60)
