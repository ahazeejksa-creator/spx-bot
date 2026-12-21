# -*- coding: utf-8 -*-
"""
SPX Momentum & Liquidity Trading Bot (Render Web Service + Flask + Webhook)
---------------------------------------------------------------------------
Routes:
- GET  /                : Basic service status
- GET  /health          : Keep-alive health endpoint for Render / cron-job.org
- POST /telegram-webhook: Telegram Webhook endpoint (commands + callback buttons)
- GET/POST /morning-report: Pre-market SPX report trigger (e.g. 01:00 UTC / 4:00 AM Riyadh)
"""
import os
import time
import hmac
import logging
import threading
from datetime import datetime, timezone
import requests
import numpy as np
import pandas as pd
from flask import Flask, request, jsonify

# Logging setup
logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("SPXMomentumWebBot")

# Telegram & Trading Configuration
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "100000.0"))
SIMULATION_MODE = os.getenv("SIMULATION_MODE", "true").lower() == "true"
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "0.75"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.75"))
STRATEGY_LOOP_SECONDS = int(os.getenv("STRATEGY_LOOP_SECONDS", "60"))
ENABLE_BACKGROUND_LOOP = os.getenv("ENABLE_BACKGROUND_LOOP", "true").lower() == "true"

# Derayah Global (Interactive Brokers Gateway) Configuration
DATA_SOURCE = os.getenv("DATA_SOURCE", "derayah").lower()  # "derayah" or "mock"
DERAYAH_GATEWAY_URL = os.getenv("DERAYAH_GATEWAY_URL", "https://localhost:5000/v1/api").rstrip("/")
DERAYAH_VERIFY_SSL = os.getenv("DERAYAH_VERIFY_SSL", "false").lower() == "true"
SPX_CONID = os.getenv("SPX_CONID", "416904")
DERAYAH_BAR_SIZE = os.getenv("DERAYAH_BAR_SIZE", "5min")
DERAYAH_HISTORY_PERIOD = os.getenv("DERAYAH_HISTORY_PERIOD", "1d")

# Telegram Bot Commands Menu Configuration
BOT_COMMANDS = [
    {"command": "start", "description": "بدء التداول وعرض أزرار التحكم"},
    {"command": "status", "description": "عرض حالة السوق والصفقات المفتوحة"},
    {"command": "balance", "description": "عرض الرصيد الحالي للحساب"},
    {"command": "pnl", "description": "حساب مجموع الأرباح والخسائر الحالية"},
    {"command": "forecast", "description": "عرض توقع الربح للصفقة والحساب"},
    {"command": "stop", "description": "إيقاف جميع الصفقات فوراً وإيقاف التداول"},
]


class SPXSimulator:
    def __init__(self, initial_capital=100000.0):
        self.lock = threading.Lock()
        self.capital = initial_capital
        self.cash = initial_capital
        self.positions = 0  # 1 = LONG, -1 = SHORT, 0 = FLAT
        self.entry_price = 0.0
        self.current_price = 0.0
        self.feed_status = "no_feed_configured"
        self.gateway_status = "غير مؤكد"
        self.last_indicators = {}
        self.realized_pnl = 0.0
        self.trade_history = []
        self.is_trading_active = True
        self.last_update_id = None
        logger.info("Initialized SPX Simulator with capital: $%.2f", self.capital)
        self.register_telegram_commands()

    def register_telegram_commands(self):
        if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            logger.info("[Telegram Mock] Registered commands: %s", [c["command"] for c in BOT_COMMANDS])
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands"
        try:
            requests.post(url, json={"commands": BOT_COMMANDS}, timeout=5)
        except Exception as e:
            logger.error("Failed to register Telegram commands: %s", e)

    def _resolve_derayah_spx_conid(self):
        if SPX_CONID:
            return SPX_CONID
        search_url = f"{DERAYAH_GATEWAY_URL}/iserver/secdef/search"
        resp = requests.get(
            search_url,
            params={"symbol": "SPX", "secType": "IND"},
            verify=DERAYAH_VERIFY_SSL,
            timeout=10,
        )
        resp.raise_for_status()
        results = resp.json()
        for item in results:
            if item.get("symbol") == "SPX" and item.get("conid"):
                return str(item["conid"])
        raise ValueError("Could not resolve SPX conid from Derayah Global gateway.")

    def fetch_derayah_spx_data(self):
        if "localhost" in DERAYAH_GATEWAY_URL or "127.0.0.1" in DERAYAH_GATEWAY_URL:
            raise ConnectionError("DERAYAH_GATEWAY_URL points to localhost; unreachable from Render.")
        if not DERAYAH_VERIFY_SSL:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        conid = self._resolve_derayah_spx_conid()
        history_url = f"{DERAYAH_GATEWAY_URL}/iserver/marketdata/history"
        params = {
            "conid": conid,
            "bar": DERAYAH_BAR_SIZE,
            "period": DERAYAH_HISTORY_PERIOD,
        }
        resp = requests.get(history_url, params=params, verify=DERAYAH_VERIFY_SSL, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
        bars = payload.get("data", [])
        if not bars or len(bars) < 22:
            raise ValueError(f"Insufficient bars returned from Derayah Global gateway: {len(bars)}")
        return pd.DataFrame({
            "timestamp": pd.to_datetime([b["t"] for b in bars], unit="ms"),
            "open": [float(b["o"]) for b in bars],
            "high": [float(b["h"]) for b in bars],
            "low": [float(b["l"]) for b in bars],
            "close": [float(b["c"]) for b in bars],
            "volume": [float(b.get("v", 0)) for b in bars],
        })

    def get_mock_spx_data(self):
        np.random.seed(int(time.time()) % 1000)
        base_price = self.current_price if self.current_price > 0 else 5850.0
        dates = pd.date_range(end=datetime.now(timezone.utc), periods=100, freq="5min")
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

    def fetch_spx_data(self):
        if DATA_SOURCE == "derayah":
            try:
                df = self.fetch_derayah_spx_data()
                self.feed_status = "derayah_gateway"
                self.gateway_status = "متصل"
                return df
            except Exception as e:
                logger.warning("Derayah Global data fetch failed (%s). Falling back to mock data.", e)
                self.feed_status = "no_feed_configured"
                self.gateway_status = "غير مؤكد"
        else:
            self.feed_status = "mock"
            self.gateway_status = "محاكاة"
        return self.get_mock_spx_data()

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
        df["rsi"] = (100 - (100 / (1 + rs))).fillna(50.0)
        df["support"] = df["low"].rolling(window=20).min()
        df["resistance"] = df["high"].rolling(window=20).max()
        return df

    def get_unrealized_pnl(self):
        if self.positions == 0 or self.entry_price <= 0 or self.current_price <= 0:
            return 0.0, 0.0
        pnl_pct = (self.current_price - self.entry_price) / self.entry_price * self.positions * 100
        pnl_usd = self.cash * (pnl_pct / 100.0)
        return pnl_usd, pnl_pct

    def get_total_pnl(self):
        unrealized_usd, unrealized_pct = self.get_unrealized_pnl()
        total_pnl_usd = self.realized_pnl + unrealized_usd
        total_pnl_pct = (total_pnl_usd / self.capital * 100.0) if self.capital > 0 else 0.0
        return {
            "realized_usd": self.realized_pnl,
            "unrealized_usd": unrealized_usd,
            "unrealized_pct": unrealized_pct,
            "total_usd": total_pnl_usd,
            "total_pct": total_pnl_pct,
        }

    def get_equity(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        return self.cash + unrealized_usd

    def get_control_keyboard(self):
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
                    {"text": "▶️ تشغيل", "callback_data": "/start"},
                    {"text": "🛑 إيقاف الكل", "callback_data": "/stop"},
                ],
            ]
        }

    def close_all_positions_immediately(self, reason="EMERGENCY STOP"):
        if self.positions == 0 or self.entry_price <= 0:
            return {"closed": False, "action": None, "pnl_usd": 0.0, "pnl_pct": 0.0}
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        action = "CLOSE LONG" if self.positions > 0 else "CLOSE SHORT"
        self.cash += pnl_usd
        self.realized_pnl += pnl_usd
        self.trade_history.append({
            "action": f"{action} ({reason})",
            "entry": self.entry_price,
            "exit": self.current_price,
            "pnl_usd": pnl_usd,
            "pnl_pct": pnl_pct,
            "closed_at": datetime.now(timezone.utc).isoformat(),
        })
        self.positions = 0
        self.entry_price = 0.0
        return {"closed": True, "action": action, "pnl_usd": pnl_usd, "pnl_pct": pnl_pct}

    def send_telegram_alert(self, message, chat_id=None, reply_markup=None):
        target_chat = chat_id or TELEGRAM_CHAT_ID
        if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE"
