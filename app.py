# -*- coding: utf-8 -*-
"""
SPX Options Smart Liquidity & Regime Bot (Render Web Service + Flask + Webhook)
Fast Smart Entry/Exit + Regime & Liquidity Filter + Persistent EOD Ledger
"""
import os
import json
import time
import hmac
import logging
import threading
from datetime import datetime, timezone, timedelta
import requests
import numpy as np
import pandas as pd
from flask import Flask, request, jsonify

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("SPXSmartBot")


def _env_float(name, default):
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return float(default)
    try:
        return float(raw)
    except ValueError:
        return float(default)


def _env_int(name, default):
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return int(default)
    try:
        return int(float(raw))
    except ValueError:
        return int(default)


def _env_bool(name, default=False):
    raw = (os.getenv(name, "") or "").strip().lower()
    if not raw:
        return bool(default)
    return raw in ("1", "true", "yes", "on")


# --- Telegram & Runtime Config ---
TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE") or "").strip()
TELEGRAM_WEBHOOK_SECRET = (os.getenv("TELEGRAM_WEBHOOK_SECRET", "") or "").strip()
INITIAL_CAPITAL = _env_float("INITIAL_CAPITAL", 100000.0)
SIMULATION_MODE = _env_bool("SIMULATION_MODE", True)
STRATEGY_LOOP_SECONDS = max(15, _env_int("STRATEGY_LOOP_SECONDS", 30))
ENABLE_BACKGROUND_LOOP = _env_bool("ENABLE_BACKGROUND_LOOP", True)

# Optional external JSON backup endpoint (GET returns JSON state, POST/PUT saves JSON state)
STATE_SYNC_URL = (os.getenv("STATE_SYNC_URL", "") or "").strip()
STATE_SYNC_TOKEN = (os.getenv("STATE_SYNC_TOKEN", "") or "").strip()
REPORT_TZ_OFFSET_HOURS = _env_float("REPORT_TZ_OFFSET_HOURS", 3.0)  # Riyadh UTC+3

_raw_state_path = (os.getenv("STATE_FILE_PATH", "/tmp/simulator_state.json") or "").strip()
STATE_FILE_PATH = _raw_state_path if _raw_state_path.startswith("/tmp") or "/" not in _raw_state_path else "/tmp/simulator_state.json"

# --- Smart Fast Entry, Regime & Exit Config ---
TAKE_PROFIT_PCT = _env_float("TAKE_PROFIT_PCT", 55.0)
FAST_SCALP_TP_PCT = _env_float("FAST_SCALP_TP_PCT", 22.0)
STOP_LOSS_PCT = _env_float("STOP_LOSS_PCT", 16.0)
SL_HARD_BUFFER_PCT = max(0.0, _env_float("SL_HARD_BUFFER_PCT", 8.0))
MIN_HOLD_SECONDS = max(0, _env_int("MIN_HOLD_SECONDS", 45))
COOLDOWN_SECONDS = max(0, _env_int("COOLDOWN_SECONDS", 90))
TRAILING_START_PCT = _env_float("TRAILING_START_PCT", 14.0)
TRAILING_GAP_PCT = _env_float("TRAILING_GAP_PCT", 9.0)

MIN_SIGNAL_SCORE = _env_float("MIN_SIGNAL_SCORE", 76.0)
MAX_CONTRACTS_PER_TRADE = max(1, _env_int("MAX_CONTRACTS_PER_TRADE", 2))
MIN_VOLUME_RATIO = _env_float("MIN_VOLUME_RATIO", 1.25)

# --- Options Modeling ---
CONTRACT_MULTIPLIER = 100
DEFAULT_OPTION_PREMIUM = _env_float("DEFAULT_OPTION_PREMIUM", 2.40)
MIN_OPTION_PREMIUM = _env_float("MIN_OPTION_PREMIUM", 1.80)
MAX_OPTION_PREMIUM = _env_float("MAX_OPTION_PREMIUM", 3.00)
OPTION_DELTA = float(np.clip(_env_float("OPTION_DELTA", 0.48), 0.10, 0.90))
STRIKE_OFFSET_POINTS = _env_float("STRIKE_OFFSET_POINTS", 0.0)

SLIPPAGE_USD = max(0.0, _env_float("SLIPPAGE_USD", 0.06))
COMMISSION_PER_CONTRACT = max(0.0, _env_float("COMMISSION_PER_CONTRACT", 2.50))
THETA_PER_MINUTE = max(0.0, _env_float("THETA_PER_MINUTE", 0.008))
MOCK_MAX_STEP_POINTS = max(0.5, _env_float("MOCK_MAX_STEP_POINTS", 3.0))

# --- Derayah Global (IBKR Client Portal Gateway) ---
DATA_SOURCE = (os.getenv("DATA_SOURCE", "derayah") or "derayah").strip().lower()
DERAYAH_GATEWAY_URL = (os.getenv("DERAYAH_GATEWAY_URL", "https://localhost:5000/v1/api") or "").strip().rstrip("/")
DERAYAH_VERIFY_SSL = _env_bool("DERAYAH_VERIFY_SSL", False)
SPX_CONID = (os.getenv("SPX_CONID", "416904") or "").strip()
DERAYAH_BAR_SIZE = (os.getenv("DERAYAH_BAR_SIZE", "5min") or "5min").strip()
DERAYAH_HISTORY_PERIOD = (os.getenv("DERAYAH_HISTORY_PERIOD", "1d") or "1d").strip()

BOT_COMMANDS = [
    {"command": "start", "description": "بدء التداول وعرض أزرار التحكم"},
    {"command": "status", "description": "عرض حالة السوق والسيولة والزخم"},
    {"command": "balance", "description": "عرض الرصيد الحالي للحساب"},
    {"command": "pnl", "description": "حساب مجموع الأرباح والخسائر الحالية"},
    {"command": "forecast", "description": "عرض توقع الربح للصفقة والحساب"},
    {"command": "eod", "description": "ملخص نهاية اليوم والتكلفة الإجمالية"},
    {"command": "stop", "description": "إيقاف جميع الصفقات فوراً وإيقاف التداول"},
]


class SPXSimulator:
    def __init__(self, initial_capital=100000.0):
        self.lock = threading.Lock()
        self.capital = initial_capital
        self.cash = initial_capital

        self.option_type = None
        self.contracts = 0
        self.strike_price = 0.0
        self.entry_premium = 0.0
        self.current_premium = 0.0
        self.peak_pnl_pct = 0.0
        self.trailing_stop_pct = None
        self.entry_spot = 0.0
        self.entry_time_ts = 0.0
        self.last_exit_ts = 0.0
        self.entry_commission = 0.0

        self.positions = 0
        self.entry_price = 0.0
        self.current_price = 5850.0

        self.feed_status = "no_feed_configured"
        self.gateway_status = "غير مؤكد"
        self.last_indicators = {}
        self.last_signal = {"direction": None, "score": 0.0, "volume_ratio": 1.0, "contracts": 0, "structure": "انتظار", "regime": "انتظار"}
        self.realized_pnl = 0.0
        self.total_commissions = 0.0
        self.trade_history = []
        self.is_trading_active = True
        self.last_update_id = None

        self._load_state()
        logger.info("Initialized SPX Smart Bot | Simulation=%s | Capital=$%.2f", SIMULATION_MODE, self.capital)
        threading.Thread(target=self.register_telegram_commands, daemon=True).start()

    def _sync_headers(self):
        headers = {"Content-Type": "application/json"}
        if STATE_SYNC_TOKEN:
            headers["Authorization"] = f"Bearer {STATE_SYNC_TOKEN}"
        return headers

    def _export_state_payload(self):
        return {
            "capital": self.capital,
            "cash": self.cash,
            "realized_pnl": self.realized_pnl,
            "total_commissions": self.total_commissions,
            "is_trading_active": self.is_trading_active,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "trade_history": self.trade_history[-500:],
        }

    def _apply_state_payload(self, data):
        if not isinstance(data, dict):
            return
        if float(data.get("capital", self.capital)) != self.capital:
            return
        saved_trades = list(data.get("trade_history", []))
        saved_cash = float(data.get("cash", self.cash))
        saved_realized = float(data.get("realized_pnl", 0.0))
        saved_comms = float(data.get("total_commissions", 0.0))
        # Guard against accidental reset to initial capital when trades exist
        if not saved_trades and saved_cash == self.capital and self.trade_history:
            return
        self.cash = saved_cash
        self.realized_pnl = saved_realized
        self.total_commissions = saved_comms
        self.is_trading_active = bool(data.get("is_trading_active", True))
        self.trade_history = saved_trades

    def _save_state(self):
        payload = self._export_state_payload()
        try:
            parent = os.path.dirname(STATE_FILE_PATH)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(STATE_FILE_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
        except Exception as e:
            logger.warning("Failed to persist local state: %s", e)

        if STATE_SYNC_URL:
            try:
                requests.put(STATE_SYNC_URL, json=payload, headers=self._sync_headers(), timeout=6)
            except Exception as e:
                logger.warning("Remote state sync failed: %s", e)

    def _load_state(self):
        loaded = False
        if STATE_SYNC_URL:
            try:
                resp = requests.get(STATE_SYNC_URL, headers=self._sync_headers(), timeout=6)
                if resp.ok:
                    self._apply_state_payload(resp.json())
                    loaded = True
            except Exception as e:
                logger.warning("Remote state load failed: %s", e)

        if not loaded and os.path.exists(STATE_FILE_PATH):
            try:
                with open(STATE_FILE_PATH, "r", encoding="utf-8") as f:
                    self._apply_state_payload(json.load(f))
            except Exception as e:
                logger.warning("Failed to load local state: %s", e)

    def register_telegram_commands(self):
        if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands"
        try:
            requests.post(url, json={"commands": BOT_COMMANDS}, timeout=5)
        except Exception as e:
            logger.error("Failed to register Telegram commands: %s", e)

    def _report_now(self):
        tz = timezone(timedelta(hours=REPORT_TZ_OFFSET_HOURS))
        return datetime.now(tz)

    def _today_stats(self):
        now_local = self._report_now()
        today_str = now_local.strftime("%Y-%m-%d")
        tz = timezone(timedelta(hours=REPORT_TZ_OFFSET_HOURS))

        today_trades = []
        for t in self.trade_history:
            raw_ts = str(t.get("closed_at", ""))
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                local_day = dt.astimezone(tz).strftime("%Y-%m-%d")
            except Exception:
                local_day = raw_ts[:10]
            if local_day == today_str:
                today_trades.append(t)

        # Fallback to latest session trades so EOD never falsely reports 0 after midnight reset
        used_fallback = False
        if not today_trades and self.trade_history:
            last_day = str(self.trade_history[-1].get("closed_at", ""))[:10]
            today_trades = [t for t in self.trade_history if str(t.get("closed_at", "")).startswith(last_day)]
            used_fallback = True

        day_pnl = sum(float(t.get("pnl_usd", 0.0)) for t in today_trades)
        return today_str, today_trades, day_pnl, used_fallback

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
        for item in resp.json():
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
        resp = requests.get(
            f"{DERAYAH_GATEWAY_URL}/iserver/marketdata/history",
            params={"conid": conid, "bar": DERAYAH_BAR_SIZE, "period": DERAYAH_HISTORY_PERIOD},
            verify=DERAYAH_VERIFY_SSL,
            timeout=10,
        )
        resp.raise_for_status()
        bars = resp.json().get("data", [])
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
        rng = np.random.default_rng()
        prev_spot = self.current_price if self.current_price > 0 else 5850.0
        step = float(np.clip(rng.normal(0.0, 1.2), -MOCK_MAX_STEP_POINTS, MOCK_MAX_STEP_POINTS))
        new_spot = max(1000.0, prev_spot + step)

        dates = pd.date_range(end=datetime.now(timezone.utc), periods=100, freq="5min")
        back_steps = np.clip(rng.normal(0.0, 1.0, 99), -2.5, 2.5)
        prices = np.empty(100, dtype=float)
        prices[-1] = new_spot
        for i in range(98, -1, -1):
            prices[i] = max(1000.0, prices[i + 1] - back_steps[i])

        vol_base = rng.integers(30000, 90000, 100).astype(float)
        move_boost = np.abs(np.diff(prices, prepend=prices[0])) * 18000.0
        volumes = np.clip(vol_base + move_boost, 15000, 450000)

        return pd.DataFrame({
            "timestamp": dates,
            "open": prices - rng.uniform(-0.7, 0.7, 100),
            "high": prices + np.abs(rng.normal(1.0, 0.5, 100)),
            "low": prices - np.abs(rng.normal(1.0, 0.5, 100)),
            "close": prices,
            "volume": volumes,
        })

    def fetch_spx_data(self):
        if DATA_SOURCE == "derayah":
            try:
                df = self.fetch_derayah_spx_data()
                self.feed_status = "derayah_gateway"
                self.gateway_status = "متصل"
                return df
            except Exception as e:
                logger.warning("Derayah Global fetch failed (%s).", e)
                self.feed_status = "no_feed_configured"
                self.gateway_status = "غير مؤكد"
                if not SIMULATION_MODE:
                    raise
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
        vol_avg = df["volume"].rolling(window=20).mean().replace(0, np.nan)
        df["vol_ratio"] = (df["volume"] / vol_avg).fillna(1.0)
        return df

    def _evaluate_liquidity_momentum(self, df):
        latest, prev = df.iloc[-1], df.iloc[-2]
        close = float(latest["close"])
        prev_close = float(prev["close"])
        ema9 = float(latest["ema_9"])
        ema21 = float(latest["ema_21"])
        macd = float(latest["macd"])
        macd_sig = float(latest["macd_signal"])
        rsi = float(latest["rsi"])
        vol_ratio = float(latest.get("vol_ratio", 1.0))
        resistance = float(latest["resistance"])
        support = float(latest["support"])

        # Trend clarity (regime) check: avoid choppy sideways entries
        ema_spread_pct = abs(ema9 - ema21) / max(1.0, close) * 100.0
        trending = ema_spread_pct >= 0.015

        bull_score = 0.0
        bear_score = 0.0
        structure = "نطاق عرضي"
        regime = "اتجاه واضح" if trending else "تذبذب عرضي"

        if ema9 > ema21:
            bull_score += 25.0
            if float(prev["ema_9"]) <= float(prev["ema_21"]):
                bull_score += 10.0
        elif ema9 < ema21:
            bear_score += 25.0
            if float(prev["ema_9"]) >= float(prev["ema_21"]):
                bear_score += 10.0

        if macd > macd_sig:
            bull_score += 15.0
        elif macd < macd_sig:
            bear_score += 15.0

        if 55.0 <= rsi <= 75.0:
            bull_score += 15.0
        elif 25.0 <= rsi <= 45.0:
            bear_score += 15.0

        if vol_ratio >= MIN_VOLUME_RATIO:
            liq_pts = min(20.0, (vol_ratio - 1.0) * 32.0 + 10.0)
            if ema9 >= ema21:
                bull_score += liq_pts
            if ema9 <= ema21:
                bear_score += liq_pts

        broke_resistance = close >= resistance * 0.9995 and prev_close < resistance * 1.001
        broke_support = close <= support * 1.0005 and prev_close > support * 0.999

        if broke_resistance:
            bull_score += 20.0
            structure = f"اختراق مقاومة {resistance:.0f}"
        elif broke_support:
            bear_score += 20.0
            structure = f"كسر دعم {support:.0f}"
        elif close >= ema21 and ema9 > ema21:
            structure = f"صاعد أعلى {support:.0f}"
        elif close <= ema21 and ema9 < ema21:
            structure = f"هابط أدنى {resistance:.0f}"

        direction = None
        score = 0.0
        if trending and bull_score >= MIN_SIGNAL_SCORE and bull_score > bear_score and close >= ema21:
            direction = "CALL"
            score = min(100.0, bull_score)
        elif trending and bear_score >= MIN_SIGNAL_SCORE and bear_score > bull_score and close <= ema21:
            direction = "PUT"
            score = min(100.0, bear_score)

        if not direction or vol_ratio < MIN_VOLUME_RATIO:
            contracts = 0
        elif score >= 90.0 and vol_ratio >= 1.45 and (broke_resistance or broke_support):
            contracts = min(MAX_CONTRACTS_PER_TRADE, 2)
        else:
            contracts = 1

        return {
            "direction": direction,
            "score": round(score, 1),
            "volume_ratio": round(vol_ratio, 2),
            "contracts": contracts,
            "structure": structure,
            "regime": regime,
        }

    def _estimate_entry_premium(self, spot_price):
        seed = int(round(spot_price * 10)) % 13
        mid_premium = MIN_OPTION_PREMIUM + (seed / 12.0) * (MAX_OPTION_PREMIUM - MIN_OPTION_PREMIUM)
        fill_premium = mid_premium + SLIPPAGE_USD
        return round(float(max(0.10, fill_premium)), 2)

    def _update_option_mark_to_market(self):
        if not self.option_type or self.contracts <= 0 or self.entry_premium <= 0 or self.entry_spot <= 0:
            self.current_premium = 0.0
            return
        spot_delta = self.current_price - self.entry_spot
        directional_move = spot_delta if self.option_type == "CALL" else -spot_delta
        minutes_held = max(0.0, (time.time() - self.entry_time_ts) / 60.0) if self.entry_time_ts > 0 else 0.0
        theta_decay = min(self.entry_premium * 0.25, minutes_held * THETA_PER_MINUTE)
        raw_premium = self.entry_premium + (directional_move * OPTION_DELTA) - theta_decay
        floor_premium = max(0.25, self.entry_premium * 0.40)
        self.current_premium = round(max(floor_premium, float(raw_premium)), 2)

    def get_unrealized_pnl(self):
        if not self.option_type or self.contracts <= 0 or self.entry_premium <= 0:
            return 0.0, 0.0
        self._update_option_mark_to_market()
        est_exit_prem = max(0.20, self.current_premium - SLIPPAGE_USD)
        cost_basis = self.entry_premium * CONTRACT_MULTIPLIER * self.contracts
        est_exit_value = est_exit_prem * CONTRACT_MULTIPLIER * self.contracts
        est_exit_comm = COMMISSION_PER_CONTRACT * self.contracts
        pnl_usd = est_exit_value - cost_basis - self.entry_commission - est_exit_comm
        pnl_pct = (pnl_usd / cost_basis * 100.0) if cost_basis > 0 else 0.0

        if pnl_pct > self.peak_pnl_pct:
            self.peak_pnl_pct = pnl_pct
        if self.peak_pnl_pct >= TRAILING_START_PCT:
            candidate_trail = self.peak_pnl_pct - TRAILING_GAP_PCT
            locked_floor = max(5.0, self.peak_pnl_pct * 0.65)
            new_trail = max(candidate_trail, locked_floor)
            if self.trailing_stop_pct is None or new_trail > self.trailing_stop_pct:
                self.trailing_stop_pct = round(new_trail, 2)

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
                    {"text": "🌙 ملخص اليوم", "callback_data": "/eod"},
                    {"text": "▶️ تشغيل", "callback_data": "/start"},
                ],
                [
                    {"text": "🛑 إيقاف الكل", "callback_data": "/stop"},
                ],
            ]
        }

    def _open_option_position(self, option_type, spot_price, qty, score, vol_ratio, structure, regime):
        qty = max(1, min(MAX_CONTRACTS_PER_TRADE, int(qty)))
        premium = self._estimate_entry_premium(spot_price)
        cost_usd = premium * CONTRACT_MULTIPLIER * qty
        entry_comm = COMMISSION_PER_CONTRACT * qty
        if self.cash < (cost_usd + entry_comm):
            return False

        self.cash -= (cost_usd + entry_comm)
        self.total_commissions += entry_comm
        self.option_type = option_type
        self.contracts = qty
        self.entry_spot = spot_price
        self.strike_price = round(spot_price + (STRIKE_OFFSET_POINTS if option_type == "CALL" else -STRIKE_OFFSET_POINTS), 0)
        self.entry_premium = premium
        self.current_premium = premium
        self.peak_pnl_pct = 0.0
        self.trailing_stop_pct = None
        self.entry_time_ts = time.time()
        self.entry_commission = entry_comm
        self.positions = qty if option_type == "CALL" else -qty
        self.entry_price = premium

        mode_tag = "محاكاة" if SIMULATION_MODE else "تداول حي"
        self.send_telegram_alert(
            f"⚡ *SPX {option_type} BUY ({mode_tag})*\n"
            f"العقد: *{self.strike_price:.0f} {option_type}* | الكمية: *{qty} عقود*\n"
            f"النظام: *{regime}* | المستوى: *{structure}*\n"
            f"قوة: *{score:.0f}/100* (حجم ×{vol_ratio:.2f}) | دخول: *${premium:.2f}* | عمولة: *${entry_comm:.2f}*"
        )
        self._save_state()
        return True

    def close_all_positions_immediately(self, reason="EMERGENCY STOP"):
        if not self.option_type or self.contracts <= 0:
            return {"closed": False, "action": None, "pnl_usd": 0.0, "pnl_pct": 0.0}

        self._update_option_mark_to_market()
        exit_prem = round(max(0.20, self.current_premium - SLIPPAGE_USD), 2)
        entry_prem = self.entry_premium
        qty = self.contracts
        exit_spot = self.current_price

        total_cost = entry_prem * CONTRACT_MULTIPLIER * qty
        exit_value = exit_prem * CONTRACT_MULTIPLIER * qty
        exit_comm = COMMISSION_PER_CONTRACT * qty
        round_trip_comm = self.entry_commission + exit_comm
        net_pnl_usd = exit_value - total_cost - round_trip_comm
        net_pnl_pct = (net_pnl_usd / total_cost * 100.0) if total_cost > 0 else 0.0

        action = f"SELL {self.option_type} ({self.strike_price:.0f})"
        self.cash += (exit_value - exit_comm)
        self.total_commissions += exit_comm
        self.realized_pnl += net_pnl_usd
        self.last_exit_ts = time.time()

        self.trade_history.append({
            "action": f"{action} - {reason}",
            "strike": self.strike_price,
            "entry_premium": entry_prem,
            "exit_premium": exit_prem,
            "contracts": qty,
            "total_cost": total_cost,
            "exit_value": exit_value,
            "commissions": round_trip_comm,
            "pnl_usd": net_pnl_usd,
            "pnl_pct": net_pnl_pct,
            "closed_at": datetime.now(timezone.utc).isoformat(),
        })

        self.option_type = None
        self.contracts = 0
        self.strike_price = 0.0
        self.entry_premium = 0.0
        self.current_premium = 0.0
        self.peak_pnl_pct = 0.0
        self.trailing_stop_pct = None
        self.entry_spot = 0.0
        self.entry_time_ts = 0.0
        self.entry_commission = 0.0
        self.positions = 0
        self.entry_price = 0.0
        self._save_state()

        return {
            "closed": True,
            "action": action,
            "entry_premium": entry_prem,
            "exit_premium": exit_prem,
            "exit_spot": exit_spot,
            "commissions": round_trip_comm,
            "pnl_usd": net_pnl_usd,
            "pnl_pct": net_pnl_pct,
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
            "vol_ratio": float(latest.get("vol_ratio", 1.0)),
        }
        if len(df) >= 2:
            self.last_signal = self._evaluate_liquidity_momentum(df)
        self._update_option_mark_to_market()
        return df

    def build_morning_report(self):
        try:
            self.refresh_market_snapshot()
        except Exception as e:
            logger.warning("Morning report snapshot warning: %s", e)
        now_local = self._report_now().strftime("%Y-%m-%d %H:%M")
        ind = self.last_indicators
        return (
            "🌅 *تقرير ما قبل السوق (SPX Options)*\n"
            f"الوقت (UTC{REPORT_TZ_OFFSET_HOURS:+.0f}): *{now_local}*\n"
            f"مصدر السعر: *{self.feed_status}* | البوابة: *{self.gateway_status}*\n"
            f"SPX: *{self.current_price:.2f}* | RSI: *{ind.get('rsi', 0.0):.2f}*\n"
            f"السيولة (حجم ×): *{ind.get('vol_ratio', 1.0):.2f}*\n"
            f"الدعم / المقاومة: *{ind.get('support', 0.0):.2f}* / *{ind.get('resistance', 0.0):.2f}*"
        )

    def build_eod_report(self):
        today_str, today_trades, net_pnl, used_fallback = self._today_stats()
        total_trades = len(today_trades)
        wins = sum(1 for t in today_trades if float(t.get("pnl_usd", 0.0)) > 0)
        losses = sum(1 for t in today_trades if float(t.get("pnl_usd", 0.0)) < 0)
        total_contracts = sum(int(t.get("contracts", 1)) for t in today_trades)

        total_cost = sum(
            float(t.get("total_cost", float(t.get("entry_premium", 0.0)) * CONTRACT_MULTIPLIER * int(t.get("contracts", 1))))
            for t in today_trades
        )
        total_exit = sum(
            float(t.get("exit_value", float(t.get("exit_premium", 0.0)) * CONTRACT_MULTIPLIER * int(t.get("contracts", 1))))
            for t in today_trades
        )
        total_comms = sum(float(t.get("commissions", 0.0)) for t in today_trades)
        net_pct = (net_pnl / total_cost * 100.0) if total_cost > 0 else 0.0
        scope_note = " (آخر جلسة محفوظة)" if used_fallback else ""

        lines = [
            f"🌙 *ملخص نهاية اليوم (SPX Options EOD){scope_note}*",
            f"التاريخ: *{today_str}* | نسبة النجاح: *{(wins / total_trades * 100.0) if total_trades else 0.0:.1f}%*",
            f"عدد الصفقات: *{total_trades}* (عقود: *{total_contracts}* | رابح: *{wins}* | خاسر: *{losses}*)",
            f"التكلفة الإجمالية: *${total_cost:,.2f}* | التخارج: *${total_exit:,.2f}*",
            f"إجمالي العمولات: *${total_comms:,.2f}*",
            f"صافي الربح/الخسارة: *${net_pnl:+,.2f} ({net_pct:+.2f}%)*",
            f"الرصيد النقدي (Cash): *${self.cash:,.2f}* | الإجمالي المحقق: *${self.realized_pnl:+,.2f}*",
        ]

        if today_trades:
            lines.append("\n*تفاصيل الصفقات:*")
            for idx, t in enumerate(today_trades[-15:], start=1):
                entry_p = float(t.get("entry_premium", 0.0))
                exit_p = float(t.get("exit_premium", 0.0))
                qty = int(t.get("contracts", 1))
                pnl_u = float(t.get("pnl_usd", 0.0))
                pnl_p = float(t.get("pnl_pct", 0.0))
                lines.append(
                    f"{idx}. {t.get('action', '')} ×{qty} | "
                    f"${entry_p:.2f} → ${exit_p:.2f} | "
                    f"*{pnl_u:+,.2f}$ ({pnl_p:+.1f}%)*"
                )
        else:
            lines.append("\nلا توجد صفقات مغلقة مسجلة في السجل.")

        return "\n".join(lines)

    def cmd_start(self):
        self.is_trading_active = True
        self._save_state()
        mode = "محاكاة ذكية (سيولة + اتجاه + خروج سريع)" if SIMULATION_MODE else "تداول فعلي (Live)"
        return (
            "🚀 *تم بدء/استئناف عمل البوت (SPX Options Bot)*\n"
            f"الوضع: {mode} | الحالة: *نشط*\n"
            f"خروج سريع: *+{FAST_SCALP_TP_PCT:.0f}%* | هدف: *+{TAKE_PROFIT_PCT:.0f}%* | وقف: *-{STOP_LOSS_PCT:.0f}%*\n"
            f"مصدر السعر: *{self.feed_status}* | البوابة: *{self.gateway_status}*"
        )

    def cmd_status(self):
        state = "نشط 🟢" if self.is_trading_active else "متوقف 🔴"
        ind = self.last_indicators
        sig = self.last_signal
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        _, today_trades, day_pnl, _ = self._today_stats()
        if self.option_type and self.contracts > 0:
            pos_label = f"{self.strike_price:.0f} {self.option_type} (×{self.contracts})"
            entry_text = f"${self.entry_premium:.2f} (الحالي: ${self.current_premium:.2f})"
            trail_text = f"+{self.trailing_stop_pct:.1f}%" if self.trailing_stop_pct is not None else "غير مفعّل"
        else:
            pos_label = "لا توجد صفقة مفتوحة ⚪"
            entry_text = "0.00"
            trail_text = "-"
        return (
            "📊 *حالة السوق والصفقات (SPX Options)*\n"
            f"الحالة: *{state}* | النظام: *{sig.get('regime', 'انتظار')}*\n"
            f"المستوى: *{sig.get('structure', 'انتظار')}* | إشارة: *{sig.get('direction') or 'انتظار'}* ({sig.get('score', 0.0):.0f}/100)\n"
            f"السيولة (حجم ×): *{sig.get('volume_ratio', 1.0):.2f}* | صفقات اليوم: *{len(today_trades)}* (صافي: *${day_pnl:+,.2f}*)\n"
            f"مصدر السعر: *{self.feed_status}* | البوابة: *{self.gateway_status}*\n"
            f"SPX: *{self.current_price:.2f}* | RSI: *{ind.get('rsi', 0.0):.2f}*\n\n"
            f"العقد: *{pos_label}* | السعر: *{entry_text}* | الوقف المتحرك: *{trail_text}*\n"
            f"العائمة الصافية: *${pnl_usd:+,.2f} ({pnl_pct:+.2f}%)*"
        )

    def cmd_balance(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        equity = self.get_equity()
        return (
            "💰 *الرصيد الحالي للحساب*\n"
            f"رأس المال المبدئي: *${self.capital:,.2f}*\n"
            f"الرصيد النقدي (Cash): *${self.cash:,.2f}*\n"
            f"المحقق: *${self.realized_pnl:+,.2f}* | غير المحقق: *${unrealized_usd:+,.2f}*\n"
            f"إجمالي العمولات: *${self.total_commissions:,.2f}*\n"
            f"إجمالي القيمة (Equity): *${equity:,.2f}*"
        )

    def cmd_forecast(self):
        qty = self.contracts if (self.option_type and self.contracts > 0) else max(1, int(self.last_signal.get("contracts") or 1))
        prem = self.entry_premium if (self.option_type and self.entry_premium > 0) else DEFAULT_OPTION_PREMIUM
        cost_basis = prem * CONTRACT_MULTIPLIER * qty
        return (
            "📈 *توقع الربح*\n"
            f"الكمية: *{qty} عقود* | متوسط العقد: *${prem:.2f}* (${cost_basis:,.0f})\n"
            f"جني سريع: *+{FAST_SCALP_TP_PCT:.0f}%* | هدف أعلى: *+{TAKE_PROFIT_PCT:.0f}%* (${cost_basis * TAKE_PROFIT_PCT / 100.0:,.0f})"
        )

    def cmd_pnl(self):
        pnl = self.get_total_pnl()
        return (
            "📊 *مجموع الأرباح والخسائر الحالية (PnL)*\n"
            f"المحققة: *${pnl['realized_usd']:+,.2f}*\n"
            f"غير المحققة: *${pnl['unrealized_usd']:+,.2f} ({pnl['unrealized_pct']:+.2f}%)*\n"
            f"الإجمالي الكلي: *${pnl['total_usd']:+,.2f} ({pnl['total_pct']:+.2f}%)*"
        )

    def cmd_eod(self):
        return self.build_eod_report()

    def cmd_stop(self):
        self.is_trading_active = False
        closed_info = self.close_all_positions_immediately(reason="STOP ALL")
        if closed_info["closed"]:
            return (
                "🛑 *تم إيقاف جميع الصفقات فوراً وإيقاف التداول*\n"
                f"العقد: *{closed_info['action']}* | *{closed_info['entry_premium']:.2f} → ${closed_info['exit_premium']:.2f}*\n"
                f"العمولات: *${closed_info['commissions']:.2f}* | النتيجة: *${closed_info['pnl_usd']:+,.2f} ({closed_info['pnl_pct']:+.2f}%)*\n"
                f"الرصيد النقدي: *${self.cash:,.2f}*"
            )
        self._save_state()
        return "🛑 *تم إيقاف التداول التلقائي فوراً*\nلا توجد صفقات مفتوحة لإغلاقها حالياً."

    def handle_command(self, raw_text, chat_id=None):
        cmd = (raw_text or "").strip().split()[0].lower().split("@")[0]
        handlers = {
            "/start": self.cmd_start,
            "/status": self.cmd_status,
            "/balance": self.cmd_balance,
            "/pnl": self.cmd_pnl,
            "/forecast": self.cmd_forecast,
            "/profit": self.cmd_forecast,
            "/eod": self.cmd_eod,
            "/stop": self.cmd_stop,
            "/stop_all": self.cmd_stop,
        }
        handler = handlers.get(cmd)
        if not handler:
            return None
        with self.lock:
            reply = handler()
        self.send_telegram_alert(reply, chat_id=chat_id, reply_markup=self.get_control_keyboard())
        return reply

    def run_strategy_cycle(self):
        with self.lock:
            try:
                df = self.refresh_market_snapshot()
            except Exception as e:
                logger.error("Market snapshot failed (skipping cycle): %s", e)
                return

            if len(df) < 2 or not self.is_trading_active:
                return

            if not self.option_type:
                if not SIMULATION_MODE and self.feed_status != "derayah_gateway":
                    return
                if (time.time() - self.last_exit_ts) < COOLDOWN_SECONDS:
                    return
                sig = self._evaluate_liquidity_momentum(df)
                self.last_signal = sig
                if sig["direction"] and sig["contracts"] >= 1:
                    self._open_option_position(
                        sig["direction"],
                        self.current_price,
                        sig["contracts"],
                        sig["score"],
                        sig["volume_ratio"],
                        sig["structure"],
                        sig["regime"],
                    )
            else:
                pnl_usd, pnl_pct = self.get_unrealized_pnl()
                held_seconds = (time.time() - self.entry_time_ts) if self.entry_time_ts > 0 else 0.0
                hard_stop = -(STOP_LOSS_PCT + SL_HARD_BUFFER_PCT)
                sig = self.last_signal or {}
                regime_flip = (
                    held_seconds >= MIN_HOLD_SECONDS
                    and pnl_pct > 2.0
                    and sig.get("direction")
                    and sig.get("direction") != self.option_type
                )

                reason = None
                if pnl_pct >= TAKE_PROFIT_PCT:
                    reason = "TP"
                elif self.trailing_stop_pct is not None and pnl_pct <= self.trailing_stop_pct:
                    reason = "TRAILING STOP"
                elif held_seconds >= MIN_HOLD_SECONDS and pnl_pct >= FAST_SCALP_TP_PCT and sig.get("regime") == "تذبذب عرضي":
                    reason = "FAST TP"
                elif regime_flip:
                    reason = "REGIME EXIT"
                elif pnl_pct <= hard_stop:
                    reason = "HARD SL"
                elif held_seconds >= MIN_HOLD_SECONDS and pnl_pct <= -STOP_LOSS_PCT:
                    reason = "SL"

                if reason:
                    closed = self.close_all_positions_immediately(reason=reason)
                    if closed["closed"]:
                        self.send_telegram_alert(
                            f"🔔 *{closed['action']} ({reason})* | ${closed['entry_premium']:.2f} → ${closed['exit_premium']:.2f}\n"
                            f"Net PnL: {closed['pnl_pct']:+.1f}% (${closed['pnl_usd']:+,.2f}) | Comm: ${closed['commissions']:.2f}\n"
                            f"Cash: ${self.cash:,.2f}"
                        )


bot = SPXSimulator(initial_capital=INITIAL_CAPITAL)
app = Flask(__name__)


def _background_worker():
    time.sleep(5)
    while True:
        try:
            bot.run_strategy_cycle()
        except Exception as e:
            logger.error("Background strategy cycle error: %s", e)
        time.sleep(STRATEGY_LOOP_SECONDS)


if ENABLE_BACKGROUND_LOOP:
    threading.Thread(target=_background_worker, daemon=True).start()


@app.get("/")
def home():
    return jsonify({
        "ok": True,
        "service": "Iris Ultra SPX Options Bot",
        "simulation_mode": SIMULATION_MODE,
        "feed_status": bot.feed_status,
        "gateway_status": bot.gateway_status,
    })


@app.get("/health")
def health():
    return jsonify({"ok": True, "utc": datetime.now(timezone.utc).isoformat()})


@app.route("/morning-report", methods=["GET", "POST"])
def morning_report():
    msg = bot.build_morning_report()
    bot.send_telegram_alert(msg, reply_markup=bot.get_control_keyboard())
    return jsonify({"ok": True, "sent": True})


@app.route("/end-of-day", methods=["GET", "POST"])
def end_of_day_report():
    with bot.lock:
        msg = bot.build_eod_report()
    bot.send_telegram_alert(msg, reply_markup=bot.get_control_keyboard())
    return jsonify({"ok": True, "sent": True})


@app.post("/telegram-webhook")
def telegram_webhook():
    if TELEGRAM_WEBHOOK_SECRET:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(header_secret, TELEGRAM_WEBHOOK_SECRET):
            return jsonify({"ok": False, "error": "unauthorized"}), 403

    update = request.get_json(silent=True) or {}
    update_id = update.get("update_id")
    if update_id is not None:
        bot.last_update_id = update_id

    callback = update.get("callback_query")
    if callback:
        bot.answer_callback_query(callback.get("id"))
        chat_id = (callback.get("message") or {}).get("chat", {}).get("id")
        data = callback.get("data", "")
        if data.startswith("/"):
            bot.handle_command(data, chat_id=chat_id)
        return jsonify({"ok": True})

    message = update.get("message") or update.get("edited_message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    text = (message.get("text") or "").strip()
    if text.startswith("/"):
        bot.handle_command(text, chat_id=chat_id)

    return jsonify({"ok": True})


if __name__ == "__main__":
    port = _env_int("PORT", 10000)
    app.run(host="0.0.0.0", port=port)
