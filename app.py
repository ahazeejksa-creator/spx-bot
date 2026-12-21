# -*- coding: utf-8 -*-
"""
SPX Options Momentum & Liquidity Trading Bot (Render Web Service + Flask + Webhook)
-----------------------------------------------------------------------------------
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
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "25.0"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "20.0"))
STRATEGY_LOOP_SECONDS = int(os.getenv("STRATEGY_LOOP_SECONDS", "60"))
ENABLE_BACKGROUND_LOOP = os.getenv("ENABLE_BACKGROUND_LOOP", "true").lower() == "true"

# Options Simulation Configuration (SPX / SPXW)
CONTRACT_MULTIPLIER = 100
DEFAULT_OPTION_PREMIUM = float(os.getenv("DEFAULT_OPTION_PREMIUM", "2.40"))  # $240 per contract
MIN_OPTION_PREMIUM = float(os.getenv("MIN_OPTION_PREMIUM", "1.80"))
MAX_OPTION_PREMIUM = float(os.getenv("MAX_OPTION_PREMIUM", "3.00"))
OPTION_DELTA = float(os.getenv("OPTION_DELTA", "0.50"))
CONTRACTS_PER_TRADE = int(os.getenv("CONTRACTS_PER_TRADE", "1"))
STRIKE_OFFSET_POINTS = float(os.getenv("STRIKE_OFFSET_POINTS", "0.0"))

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

        # Option position state: "CALL", "PUT", or None
        self.option_type = None
        self.contracts = 0
        self.strike_price = 0.0
        self.entry_premium = 0.0      # e.g. 2.40 ($240 per contract)
        self.current_premium = 0.0
        self.entry_spot = 0.0         # SPX index price at entry

        # Backward-compatible fields
        self.positions = 0            # 1 = CALL, -1 = PUT, 0 = FLAT
        self.entry_price = 0.0
        self.current_price = 0.0

        self.feed_status = "no_feed_configured"
        self.gateway_status = "غير مؤكد"
        self.last_indicators = {}
        self.realized_pnl = 0.0
        self.trade_history = []
        self.is_trading_active = True
        self.last_update_id = None
        logger.info("Initialized SPX Options Simulator with capital: $%.2f", self.capital)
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
        np.random.seed(int(time.time()) % 10000)
        base_price = self.current_price if self.current_price > 0 else 5850.0
        dates = pd.date_range(end=datetime.now(timezone.utc), periods=100, freq="5min")
        # تقييد العوائد الدورية لتفادي قفزات مئات النقاط في دقيقة
        returns = np.clip(np.random.normal(0.0, 0.0008, 100), -0.0025, 0.0025)
        prices = base_price * np.cumprod(1 + returns)
        # تثبيت آخر شمعة قرب السعر الحالي لتفادي انحراف مفاجئ
        scale = base_price / prices[-1] if prices[-1] else 1.0
        prices = prices * (1 + (scale - 1) * 0.35)
        return pd.DataFrame({
            "timestamp": dates,
            "open": prices * (1 + np.random.normal(0, 0.00015, 100)),
            "high": prices * (1 + np.abs(np.random.normal(0.0003, 0.0003, 100))),
            "low": prices * (1 - np.abs(np.random.normal(0.0003, 0.0003, 100))),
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

    def _estimate_entry_premium(self, spot_price):
        # Keeps simulated contract premium in a realistic range ($1.80 - $3.00 -> $180 - $300)
        seed = int(round(spot_price * 10)) % 13
        premium = MIN_OPTION_PREMIUM + (seed / 12.0) * (MAX_OPTION_PREMIUM - MIN_OPTION_PREMIUM)
        return round(float(np.clip(premium, MIN_OPTION_PREMIUM, MAX_OPTION_PREMIUM)), 2)

    def _update_option_mark_to_market(self):
        if not self.option_type or self.contracts <= 0 or self.entry_premium <= 0 or self.entry_spot <= 0:
            self.current_premium = 0.0
            return
        spot_delta = self.current_price - self.entry_spot
        directional_move = spot_delta if self.option_type == "CALL" else -spot_delta
        new_premium = self.entry_premium + (directional_move * OPTION_DELTA)
        # Option premium cannot go below $0.05 in simulation
        self.current_premium = round(max(0.05, float(new_premium)), 2)

    def get_unrealized_pnl(self):
        if not self.option_type or self.contracts <= 0 or self.entry_premium <= 0:
            return 0.0, 0.0
        self._update_option_mark_to_market()
        cost_basis = self.entry_premium * CONTRACT_MULTIPLIER * self.contracts
        current_value = self.current_premium * CONTRACT_MULTIPLIER * self.contracts
        pnl_usd = current_value - cost_basis
        pnl_pct = (pnl_usd / cost_basis * 100.0) if cost_basis > 0 else 0.0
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
        if self.option_type and self.contracts > 0:
            self._update_option_mark_to_market()
            open_value = self.current_premium * CONTRACT_MULTIPLIER * self.contracts
            return self.cash + open_value
        return self.cash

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

    def _open_option_position(self, option_type, spot_price):
        qty = max(1, CONTRACTS_PER_TRADE)
        premium = self._estimate_entry_premium(spot_price)
        cost_usd = premium * CONTRACT_MULTIPLIER * qty
        if self.cash < cost_usd:
            return False
        self.cash -= cost_usd
        self.option_type = option_type
        self.contracts = qty
        self.entry_spot = spot_price
        self.strike_price = round(spot_price + (STRIKE_OFFSET_POINTS if option_type == "CALL" else -STRIKE_OFFSET_POINTS), 0)
        self.entry_premium = premium
        self.current_premium = premium
        self.positions = 1 if option_type == "CALL" else -1
        self.entry_price = premium
        label = "CALL" if option_type == "CALL" else "PUT"
        self.send_telegram_alert(
            f"🚀 *SPX {label} BUY (محاكاة)*\n"
            f"العقد: *{self.strike_price:.0f} {label}* | الكمية: *{qty}*\n"
            f"سعر العقد: *${premium:.2f}* (${cost_usd:,.0f})\n"
            f"سعر المؤشر (SPX): *{spot_price:.2f}*"
        )
        return True

    def close_all_positions_immediately(self, reason="EMERGENCY STOP"):
        if not self.option_type or self.contracts <= 0:
            return {"closed": False, "action": None, "pnl_usd": 0.0, "pnl_pct": 0.0}
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        exit_value = self.current_premium * CONTRACT_MULTIPLIER * self.contracts
        action = f"SELL {self.option_type} ({self.strike_price:.0f})"
        entry_prem = self.entry_premium
        exit_prem = self.current_premium
        exit_spot = self.current_price
        self.cash += exit_value
        self.realized_pnl += pnl_usd
        self.trade_history.append({
            "action": f"{action} - {reason}",
            "strike": self.strike_price,
            "entry_premium": entry_prem,
            "exit_premium": exit_prem,
            "contracts": self.contracts,
            "pnl_usd": pnl_usd,
            "pnl_pct": pnl_pct,
            "closed_at": datetime.now(timezone.utc).isoformat(),
        })
        self.option_type = None
        self.contracts = 0
        self.strike_price = 0.0
        self.entry_premium = 0.0
        self.current_premium = 0.0
        self.entry_spot = 0.0
        self.positions = 0
        self.entry_price = 0.0
        return {
            "closed": True,
            "action": action,
            "entry_premium": entry_prem,
            "exit_premium": exit_prem,
            "exit_spot": exit_spot,
            "pnl_usd": pnl_usd,
            "pnl_pct": pnl_pct,
        }

    def send_telegram_alert(self, message, chat_id=None, reply_markup=None):
        target_chat = chat_id or TELEGRAM_CHAT_ID
        if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE" or not target_chat:
            logger.info("[Telegram Mock -> %s]: %s", target_chat, message)
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": target_chat,
            "text": message,
            "parse_mode": "Markdown",
            "reply_markup": reply_markup if reply_markup is not None else self.get_control_keyboard(),
        }
        try:
            requests.post(url, json=payload, timeout=8)
        except Exception as e:
            logger.error("Telegram send error: %s", e)

    def answer_callback_query(self, callback_query_id):
        if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE" or not callback_query_id:
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery"
        try:
            requests.post(url, json={"callback_query_id": callback_query_id}, timeout=5)
        except Exception as e:
            logger.error("Telegram callback ack error: %s", e)

    def refresh_market_snapshot(self):
        df = self.calculate_indicators(self.fetch_spx_data())
        latest = df.iloc[-1]
        self.current_price = float(latest["close"])
        self.last_indicators = {
            "rsi": float(latest["rsi"]),
            "ema_9": float(latest["ema_9"]),
            "ema_21": float(latest["ema_21"]),
            "support": float(latest["support"]),
            "resistance": float(latest["resistance"]),
        }
        self._update_option_mark_to_market()
        return df

    def build_morning_report(self):
        try:
            self.refresh_market_snapshot()
        except Exception as e:
            logger.warning("Morning report snapshot warning: %s", e)
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        ind = self.last_indicators
        return (
            "🌅 *تقرير ما قبل السوق (SPX Options)*\n"
            f"الوقت (UTC): *{now_utc}*\n"
            f"مصدر السعر: *{self.feed_status}* | البوابة: *{self.gateway_status}*\n"
            f"SPX: *{self.current_price:.2f}* | RSI: *{ind.get('rsi', 0.0):.2f}*\n"
            f"الدعم / المقاومة: *{ind.get('support', 0.0):.2f}* / *{ind.get('resistance', 0.0):.2f}*"
        )

    def cmd_start(self):
        self.is_trading_active = True
        mode = "محاكاة عقود (Options Simulation)" if SIMULATION_MODE else "تداول فعلي"
        return (
            "🚀 *تم بدء/استئناف عمل البوت (SPX Options Bot)*\n"
            f"الوضع: {mode}\nالحالة: *نشط*\n"
            f"مصدر السعر: *{self.feed_status}* | البوابة: *{self.gateway_status}*"
        )

    def cmd_status(self):
        state = "نشط 🟢" if self.is_trading_active else "متوقف 🔴"
        ind = self.last_indicators
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        if self.option_type and self.contracts > 0:
            pos_label = f"{self.strike_price:.0f} {self.option_type} (×{self.contracts})"
            entry_text = f"${self.entry_premium:.2f} (الحالي: ${self.current_premium:.2f})"
        else:
            pos_label = "لا توجد صفقة مفتوحة ⚪"
            entry_text = "0.00"
        return (
            "📊 *حالة السوق والصفقات (SPX Options)*\n"
            f"حالة البوت: *{state}*\n"
            f"مصدر السعر: *{self.feed_status}* | البوابة: *{self.gateway_status}*\n"
            f"سعر المؤشر (SPX): *{self.current_price:.2f}*\n"
            f"RSI (14): *{ind.get('rsi', 0.0):.2f}*\n"
            f"EMA 9 / 21: *{ind.get('ema_9', 0.0):.2f}* / *{ind.get('ema_21', 0.0):.2f}*\n"
            f"الدعم / المقاومة: *{ind.get('support', 0.0):.2f}* / *{ind.get('resistance', 0.0):.2f}*\n\n"
            f"العقد الحالي: *{pos_label}*\n"
            f"سعر العقد: *{entry_text}*\n"
            f"الربح/الخسارة العائمة: *${pnl_usd:+,.2f} ({pnl_pct:+.2f}%)*"
        )

    def cmd_balance(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        equity = self.get_equity()
        return (
            "💰 *الرصيد الحالي للحساب*\n"
            f"رأس المال المبدئي: *${self.capital:,.2f}*\n"
            f"الرصيد النقدي (Cash): *${self.cash:,.2f}*\n"
            f"الربح/الخسارة المحققة: *${self.realized_pnl:+,.2f}*\n"
            f"الربح/الخسارة غير المحققة: *${unrealized_usd:+,.2f}*\n"
            f"إجمالي القيمة (Equity): *${equity:,.2f}*"
        )

    def cmd_forecast(self):
        if self.option_type and self.contracts > 0 and self.entry_premium > 0:
            cost_basis = self.entry_premium * CONTRACT_MULTIPLIER * self.contracts
            target_premium = self.entry_premium * (1 + TAKE_PROFIT_PCT / 100.0)
            expected_usd = cost_basis * (TAKE_PROFIT_PCT / 100.0)
            return (
                "📈 *توقع الربح للعقد المفتوح*\n"
                f"العقد: *{self.strike_price:.0f} {self.option_type}* (×{self.contracts})\n"
                f"هدف جني الربح: *+{TAKE_PROFIT_PCT:.0f}%* (سعر عقد مستهدف: *${target_premium:.2f}*)\n"
                f"الربح المتوقع: *+${expected_usd:,.2f}*"
            )
        sample_cost = DEFAULT_OPTION_PREMIUM * CONTRACT_MULTIPLIER * max(1, CONTRACTS_PER_TRADE)
        projected_usd = sample_cost * (TAKE_PROFIT_PCT / 100.0)
        return (
            "📈 *توقع الربح*\n"
            "لا توجد صفقة مفتوحة حالياً.\n"
            f"متوسط تكلفة العقد: *${DEFAULT_OPTION_PREMIUM:.2f}* (${sample_cost:,.0f})\n"
            f"الربح المتوقع للصفقة القادمة (+{TAKE_PROFIT_PCT:.0f}%): *+${projected_usd:,.2f}*"
        )

    def cmd_pnl(self):
        pnl = self.get_total_pnl()
        return (
            "📊 *مجموع الأرباح والخسائر الحالية (PnL)*\n"
            f"المحققة: *${pnl['realized_usd']:+,.2f}*\n"
            f"غير المحققة: *${pnl['unrealized_usd']:+,.2f} ({pnl['unrealized_pct']:+.2f}%)*\n"
            f"الإجمالي الكلي: *${pnl['total_usd']:+,.2f} ({pnl['total_pct']:+.2f}%)*"
        )

    def cmd_stop(self):
        self.is_trading_active = False
        closed_info = self.close_all_positions_immediately(reason="
