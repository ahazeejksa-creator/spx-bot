# -*- coding: utf-8 -*-
"""
SPX Momentum & Liquidity Trading Bot (Simulation Mode) with Telegram Integration
-----------------------------------------------------------------------------
Supported Telegram Commands:
- /start    : Start/resume automated trading & show welcome menu
- /status   : Show current market status (price, RSI, EMAs, S/R) & open trades
- /balance  : Show current balance, cash, realized/unrealized PnL & equity
- /pnl      : Calculate total current profits & losses (realized + unrealized)
- /forecast : Show expected profit forecast based on open position & history
- /stop     : Close all open trades immediately & stop automated trading
"""
import os
import io
import json
import time
import logging
import tempfile
import requests
import numpy as np
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    HAS_MATPLOTLIB = True
except Exception:
    HAS_MATPLOTLIB = False

# Logging setup
logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("SPXMomentumBot")

# Configuration (Simulation / Paper Trading)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "100000.0"))  # USD
USD_TO_SAR = 3.75  # Fixed USD to SAR exchange rate
COMMISSION_PER_CONTRACT_USD = float(os.getenv("COMMISSION_PER_CONTRACT_USD", "1.99"))  # Derayah Global Pro options commission per contract per side
SIMULATION_MODE = True

# Persistence & EOD Report Configuration
STATE_FILE = os.getenv("STATE_FILE", "data/spx_bot_state.json")
EOD_TIMEZONE = os.getenv("EOD_TIMEZONE", "America/New_York")
EOD_REPORT_TIME = os.getenv("EOD_REPORT_TIME", "16:05")

# Multi-Strike Entry Configuration
ENABLE_MULTI_STRIKE = os.getenv("ENABLE_MULTI_STRIKE", "true").lower() == "true"
STRIKE_STEP = float(os.getenv("STRIKE_STEP", "5.0"))
MAX_MULTI_STRIKES = int(os.getenv("MAX_MULTI_STRIKES", "3"))
TAKE_PROFIT_PCT = 0.75  # Target profit (%)
STOP_LOSS_PCT = 0.75    # Stop loss (%)
POLL_INTERVAL_SECONDS = 5

# Flexible Entry Configuration
RSI_LONG_MIN = float(os.getenv("RSI_LONG_MIN", "40.0"))
RSI_LONG_MAX = float(os.getenv("RSI_LONG_MAX", "75.0"))
RSI_SHORT_MIN = float(os.getenv("RSI_SHORT_MIN", "25.0"))
RSI_SHORT_MAX = float(os.getenv("RSI_SHORT_MAX", "60.0"))
PULLBACK_TOLERANCE_PCT = float(os.getenv("PULLBACK_TOLERANCE_PCT", "0.15"))  # Trend pullback buffer (%)

# Smart Scaling with the Trend (Pyramiding)
ENABLE_SMART_SCALING = os.getenv("ENABLE_SMART_SCALING", "true").lower() == "true"
BASE_POSITION_PCT = float(os.getenv("BASE_POSITION_PCT", "0.40"))          # Initial entry size (40% of cash)
SCALE_IN_STEP_PCT = float(os.getenv("SCALE_IN_STEP_PCT", "0.20"))          # Additional tranche size (20% of cash)
MAX_SCALE_LEVELS = int(os.getenv("MAX_SCALE_LEVELS", "3"))                 # Max total entries per trend wave
SCALE_IN_TRIGGER_PCT = float(os.getenv("SCALE_IN_TRIGGER_PCT", "0.35"))    # Min profit (%) before scaling in
MAX_TOTAL_EXPOSURE_PCT = float(os.getenv("MAX_TOTAL_EXPOSURE_PCT", "0.80")) # Max total exposure cap

# Flexible Trailing Stop Configuration
ENABLE_TRAILING_STOP = os.getenv("ENABLE_TRAILING_STOP", "true").lower() == "true"
TRAILING_ACTIVATION_PCT = float(os.getenv("TRAILING_ACTIVATION_PCT", "0.40"))  # Activate trailing stop at +0.40%
TRAILING_CALLBACK_PCT = float(os.getenv("TRAILING_CALLBACK_PCT", "0.25"))      # Flexible pullback distance (%)
ATR_TRAILING_MULTIPLIER = float(os.getenv("ATR_TRAILING_MULTIPLIER", "1.5"))   # Dynamic ATR multiplier

# Dynamic Daily Trade Cap & Risk Management
BASE_MAX_DAILY_TRADES = int(os.getenv("BASE_MAX_DAILY_TRADES", "6"))
HIGH_LIQUIDITY_MAX_DAILY_TRADES = int(os.getenv("HIGH_LIQUIDITY_MAX_DAILY_TRADES", "12"))
HIGH_LIQUIDITY_VOLUME_RATIO = float(os.getenv("HIGH_LIQUIDITY_VOLUME_RATIO", "1.3"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "2.5"))             # Daily loss circuit breaker (%)

# Derayah Global (Interactive Brokers Gateway) Configuration
DATA_SOURCE = os.getenv("DATA_SOURCE", "mock").lower()  # "derayah" or "mock"
DERAYAH_GATEWAY_URL = os.getenv("DERAYAH_GATEWAY_URL", "https://localhost:5000/v1/api").rstrip("/")
DERAYAH_VERIFY_SSL = os.getenv("DERAYAH_VERIFY_SSL", "false").lower() == "true"
SPX_CONID = os.getenv("SPX_CONID", "416904")  # SPX Index (CBOE) default conid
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
        self.capital = initial_capital
        self.cash = initial_capital
        self.positions = 0  # 1 = LONG, -1 = SHORT, 0 = FLAT
        self.entry_price = 0.0
        self.current_price = 5850.0
        self.last_indicators = {}
        self.realized_pnl = 0.0
        self.trade_history = []
        self.is_trading_active = True
        self.last_update_id = None
        self.last_eod_report_date = None
        self.daily_start_equity = initial_capital
        self.daily_date = self.get_today_str()
        self.daily_trades_count = 0
        self.effective_daily_cap = BASE_MAX_DAILY_TRADES
        self.scale_level = 0
        self.position_exposure_pct = 0.0
        self.position_cost_usd = 0.0
        self.open_strikes = []
        self.highest_price = 0.0
        self.lowest_price = 0.0
        self.trailing_stop_price = 0.0
        self.trailing_active = False

        # Restore persisted balance & trade history so Render redeploys never reset state
        restored = self.load_state()
        if restored:
            logger.info(
                "Restored SPX Simulator state from %s | Cash: $%.2f | Trades: %d | Position: %d",
                STATE_FILE, self.cash, len(self.trade_history), self.positions,
            )
        else:
            logger.info("Initialized fresh SPX Simulator with capital: $%.2f", self.capital)
            self.save_state()

        self.register_telegram_commands()
        status_note = "تم استعادة الرصيد وسجل الصفقات المحفوظة." if restored else "تم بدء جلسة جديدة."
        self.send_telegram_alert(
            "🚀 *SPX Bot Started Successfully!*\n"
            f"{status_note}\n"
            f"الرصيد النقدي: *${self.cash:,.2f}* | الصفقات المسجلة: *{len(self.trade_history)}*\n"
            "استخدم /status لحالة السوق أو /balance للرصيد أو /eod للتقرير اليومي."
        )

    def get_now_eod(self):
        try:
            return datetime.now(ZoneInfo(EOD_TIMEZONE))
        except Exception:
            return datetime.now()

    def get_today_str(self):
        return self.get_now_eod().strftime("%Y-%m-%d")

    def is_market_open(self):
        """Check if US stock market (S&P 500 / CBOE / NYSE) is currently open on regular hours and not on a holiday."""
        try:
            now_ny = self.get_now_eod()
            # 1. Check weekend (Saturday = 5, Sunday = 6)
            if now_ny.weekday() >= 5:
                return False
            # 2. Check trading hours (Regular Session: 09:30 AM to 04:00 PM Eastern Time)
            current_time = now_ny.time()
            market_open_time = datetime.strptime("09:30", "%H:%M").time()
            market_close_time = datetime.strptime("16:00", "%H:%M").time()
            if not (market_open_time <= current_time <= market_close_time):
                return False
            # 3. Check US Market Holidays
            year = now_ny.year

            def nth_weekday(yr, m, wd, n):
                count = 0
                for d in range(1, 32):
                    try:
                        dt = datetime(yr, m, d)
                        if dt.weekday() == wd:
                            count += 1
                            if count == n:
                                return datetime(yr, m, d, tzinfo=ZoneInfo(EOD_TIMEZONE)).strftime("%Y-%m-%d")
                    except Exception:
                        break
                return ""

            def last_weekday(yr, m, wd):
                last_d = ""
                for d in range(25, 32):
                    try:
                        dt = datetime(yr, m, d)
                        if dt.weekday() == wd:
                            last_d = datetime(yr, m, d, tzinfo=ZoneInfo(EOD_TIMEZONE)).strftime("%Y-%m-%d")
                    except Exception:
                        break
                return last_d

            holidays = {
                f"{year}-01-01",
                nth_weekday(year, 1, 0, 3),
                nth_weekday(year, 2, 0, 3),
                last_weekday(year, 5, 0),
                f"{year}-06-19",
                f"{year}-07-04",
                nth_weekday(year, 9, 0, 1),
                nth_weekday(year, 10, 0, 2),
                f"{year}-11-11",
                nth_weekday(year, 11, 3, 4),
                f"{year}-12-25",
            }
            for m, d in [(1, 1), (6, 19), (7, 4), (11, 11), (12, 25)]:
                try:
                    dt = datetime(year, m, d)
                    w = dt.weekday()
                    if w == 5:
                        holidays.add(datetime(year, m, d - 1).strftime("%Y-%m-%d"))
                    elif w == 6:
                        holidays.add(datetime(year, m, d + 1).strftime("%Y-%m-%d"))
                except Exception:
                    pass
            if now_ny.strftime("%Y-%m-%d") in holidays:
                return False
            return True
        except Exception as e:
            logger.error("Error in is_market_open check: %s", e)
            return True

    def to_sar(self, amount_usd):
        return float(amount_usd) * USD_TO_SAR

    def calculate_commission(self, contracts_count=1, round_trip=True):
        sides = 2 if round_trip else 1
        return float(contracts_count) * COMMISSION_PER_CONTRACT_USD * sides

    def is_clear_trend(self, direction, ema9, ema21, macd, macd_signal, rsi):
        if direction > 0:
            return ema9 > ema21 and macd > macd_signal and rsi > 55.0
        return ema9 < ema21 and macd < macd_signal and rsi < 45.0

    def select_multi_strikes(self, price, direction, ema9, ema21, macd, macd_signal, rsi):
        atm = round(price / STRIKE_STEP) * STRIKE_STEP
        opt_type = "CALL" if direction > 0 else "PUT"
        if ENABLE_MULTI_STRIKE and self.is_clear_trend(direction, ema9, ema21, macd, macd_signal, rsi):
            return [f"{atm + (i * STRIKE_STEP * direction):.0f} {opt_type}" for i in range(MAX_MULTI_STRIKES)]
        return [f"{atm:.0f} {opt_type}"]

    def get_performance_stats(self, trades=None):
        records = self.trade_history if trades is None else trades
        total_trades = len(records)
        wins = [t for t in records if float(t.get("pnl_usd", 0.0)) > 0]
        losses = [t for t in records if float(t.get("pnl_usd", 0.0)) < 0]
        win_rate = (len(wins) / total_trades * 100.0) if total_trades > 0 else 0.0
        total_cost_usd = sum(float(t.get("cost_usd", 0.0)) for t in records)
        total_commission_usd = sum(float(t.get("commission_usd", 0.0)) for t in records)
        gross_profit_usd = sum(float(t.get("pnl_usd", 0.0)) for t in wins)
        gross_loss_usd = sum(float(t.get("pnl_usd", 0.0)) for t in losses)
        net_profit_usd = gross_profit_usd + gross_loss_usd
        return {
            "total_trades": total_trades,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": win_rate,
            "total_cost_usd": total_cost_usd,
            "total_cost_sar": self.to_sar(total_cost_usd),
            "total_commission_usd": total_commission_usd,
            "total_commission_sar": self.to_sar(total_commission_usd),
            "gross_profit_usd": gross_profit_usd,
            "gross_profit_sar": self.to_sar(gross_profit_usd),
            "gross_loss_usd": gross_loss_usd,
            "gross_loss_sar": self.to_sar(gross_loss_usd),
            "net_profit_usd": net_profit_usd,
            "net_profit_sar": self.to_sar(net_profit_usd),
        }

    def load_state(self):
        """Load balance, open position, trade history, and EOD tracking from external JSON file."""
        if not os.path.exists(STATE_FILE):
            return False
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.capital = float(data.get("capital", self.capital))
            self.cash = float(data.get("cash", self.cash))
            self.positions = int(data.get("positions", 0))
            self.entry_price = float(data.get("entry_price", 0.0))
            self.current_price = float(data.get("current_price", self.current_price))
            self.last_indicators = data.get("last_indicators", {}) or {}
            self.realized_pnl = float(data.get("realized_pnl", 0.0))
            self.trade_history = data.get("trade_history", []) or []
            self.is_trading_active = bool(data.get("is_trading_active", True))
            self.last_update_id = data.get("last_update_id", None)
            self.last_eod_report_date = data.get("last_eod_report_date", None)
            self.daily_start_equity = float(data.get("daily_start_equity", self.get_equity()))
            self.daily_date = data.get("daily_date", self.get_today_str())
            self.daily_trades_count = int(data.get("daily_trades_count", 0))
            self.effective_daily_cap = int(data.get("effective_daily_cap", BASE_MAX_DAILY_TRADES))
            self.scale_level = int(data.get("scale_level", 0))
            self.position_exposure_pct = float(data.get("position_exposure_pct", 0.0))
            self.position_cost_usd = float(data.get("position_cost_usd", 0.0))
            self.open_strikes = data.get("open_strikes", []) or []
            self.highest_price = float(data.get("highest_price", 0.0))
            self.lowest_price = float(data.get("lowest_price", 0.0))
            self.trailing_stop_price = float(data.get("trailing_stop_price", 0.0))
            self.trailing_active = bool(data.get("trailing_active", False))
            return True
        except Exception as e:
            logger.error("Failed to load state from %s: %s", STATE_FILE, e)
            return False

    def save_state(self):
        """Atomically persist bot state to external JSON file so it survives Render updates."""
        state_dir = os.path.dirname(os.path.abspath(STATE_FILE))
        os.makedirs(state_dir, exist_ok=True)
        payload = {
            "capital": self.capital,
            "cash": self.cash,
            "positions": self.positions,
            "entry_price": self.entry_price,
            "current_price": self.current_price,
            "last_indicators": self.last_indicators,
            "realized_pnl": self.realized_pnl,
            "trade_history": self.trade_history,
            "is_trading_active": self.is_trading_active,
            "last_update_id": self.last_update_id,
            "last_eod_report_date": self.last_eod_report_date,
            "daily_start_equity": self.daily_start_equity,
            "daily_date": self.daily_date,
            "daily_trades_count": self.daily_trades_count,
            "effective_daily_cap": self.effective_daily_cap,
            "scale_level": self.scale_level,
            "position_exposure_pct": self.position_exposure_pct,
            "position_cost_usd": self.position_cost_usd,
            "open_strikes": self.open_strikes,
            "highest_price": self.highest_price,
            "lowest_price": self.lowest_price,
            "trailing_stop_price": self.trailing_stop_price,
            "trailing_active": self.trailing_active,
            "saved_at": self.get_now_eod().isoformat(),
        }
        try:
            fd, tmp_path = tempfile.mkstemp(dir=state_dir, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, STATE_FILE)
        except Exception as e:
            logger.error("Failed to save state to %s: %s", STATE_FILE, e)

    def register_telegram_commands(self):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            logger.info("[Telegram Mock] Registered commands: %s", [c["command"] for c in BOT_COMMANDS])
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands"
        try:
            requests.post(url, json={"commands": BOT_COMMANDS}, timeout=5)
        except Exception as e:
            logger.error("Failed to register Telegram commands: %s", e)

    def fetch_derayah_spx_data(self):
        """Fetch live SPX intraday OHLCV data from Derayah Global via IBKR Client Portal Gateway."""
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
        df = pd.DataFrame({
            "timestamp": pd.to_datetime([b["t"] for b in bars], unit="ms"),
            "open": [float(b["o"]) for b in bars],
            "high": [float(b["h"]) for b in bars],
            "low": [float(b["l"]) for b in bars],
            "close": [float(b["c"]) for b in bars],
            "volume": [float(b.get("v", 0)) for b in bars],
        })
        return df

    def _resolve_derayah_spx_conid(self):
        """Return configured SPX conid or search IBKR gateway for SPX index."""
        if SPX_CONID:
            return SPX_CONID
        search_url = f"{DERAYAH_GATEWAY_URL}/iserver/secdef/search"
        resp = requests.get(search_url, params={"symbol": "SPX", "secType": "IND"}, verify=DERAYAH_VERIFY_SSL, timeout=10)
        resp.raise_for_status()
        results = resp.json()
        for item in results:
            if item.get("symbol") == "SPX" and item.get("conid"):
                return str(item["conid"])
        raise ValueError("Could not resolve SPX conid from Derayah Global gateway.")

    def fetch_spx_data(self):
        """Fetch SPX data from Derayah Global with safe fallback to mock data."""
        if DATA_SOURCE == "derayah":
            try:
                return self.fetch_derayah_spx_data()
            except Exception as e:
                logger.warning("Derayah Global data fetch failed (%s). Falling back to mock data.", e)
        return self.get_mock_spx_data()

    def get_mock_spx_data(self):
        np.random.seed(int(time.time()) % 1000)
        base_price = self.current_price or 5850.0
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
        rs = gain / loss
        df["rsi"] = 100 - (100 / (1 + rs))
        df["support"] = df["low"].rolling(window=20).min()
        df["resistance"] = df["high"].rolling(window=20).max()
        prev_close = df["close"].shift(1)
        tr = pd.concat([
            (df["high"] - df["low"]).abs(),
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ], axis=1).max(axis=1)
        df["atr"] = tr.rolling(window=14).mean()
        df["volume_avg_20"] = df["volume"].rolling(window=20).mean()
        df["volume_ratio"] = df["volume"] / df["volume_avg_20"].replace(0, np.nan)
        return df

    def reset_position_tracking(self):
        self.positions = 0
        self.entry_price = 0.0
        self.scale_level = 0
        self.position_exposure_pct = 0.0
        self.position_cost_usd = 0.0
        self.open_strikes = []
        self.highest_price = 0.0
        self.lowest_price = 0.0
        self.trailing_stop_price = 0.0
        self.trailing_active = False

    def get_effective_daily_trade_cap(self, volume_ratio):
        if volume_ratio and not np.isnan(volume_ratio) and volume_ratio >= HIGH_LIQUIDITY_VOLUME_RATIO:
            return HIGH_LIQUIDITY_MAX_DAILY_TRADES
        return BASE_MAX_DAILY_TRADES

    def is_daily_risk_ok(self):
        base_equity = self.daily_start_equity if self.daily_start_equity > 0 else self.capital
        if base_equity <= 0:
            return True
        day_pnl_pct = (self.get_equity() - base_equity) / base_equity * 100.0
        return day_pnl_pct > -MAX_DAILY_LOSS_PCT

    def update_trailing_stop(self, atr):
        if not ENABLE_TRAILING_STOP or self.positions == 0 or self.entry_price <= 0:
            return
        pnl_pct = (self.current_price - self.entry_price) / self.entry_price * self.positions * 100.0
        if self.positions > 0:
            self.highest_price = max(self.highest_price or self.entry_price, self.current_price)
            if pnl_pct >= TRAILING_ACTIVATION_PCT:
                self.trailing_active = True
                pct_dist = self.highest_price * (TRAILING_CALLBACK_PCT / 100.0)
                atr_dist = (atr * ATR_TRAILING_MULTIPLIER) if (atr and not np.isnan(atr) and atr > 0) else pct_dist
                candidate = self.highest_price - max(pct_dist, atr_dist)
                if self.trailing_stop_price <= 0 or candidate > self.trailing_stop_price:
                    self.trailing_stop_price = candidate
        else:
            self.lowest_price = min(self.lowest_price or self.entry_price, self.current_price)
            if pnl_pct >= TRAILING_ACTIVATION_PCT:
                self.trailing_active = True
                pct_dist = self.lowest_price * (TRAILING_CALLBACK_PCT / 100.0)
                atr_dist = (atr * ATR_TRAILING_MULTIPLIER) if (atr and not np.isnan(atr) and atr > 0) else pct_dist
                candidate = self.lowest_price + max(pct_dist, atr_dist)
                if self.trailing_stop_price <= 0 or candidate < self.trailing_stop_price:
                    self.trailing_stop_price = candidate

    def get_unrealized_pnl(self):
        if self.positions == 0 or self.entry_price <= 0:
            return 0.0, 0.0
        pnl_pct = (self.current_price - self.entry_price) / self.entry_price * self.positions * 100
        exposure = self.position_exposure_pct if self.position_exposure_pct > 0 else 1.0
        pnl_usd = self.cash * exposure * (pnl_pct / 100.0)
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
                    {"text": "💰 الرصيد الحالي", "callback_data": "/balance"},
                    {"text": "📊 الأرباح والخسائر", "callback_data": "/pnl"},
                ],
                [
                    {"text": "📈 حالة السوق", "callback_data": "/status"},
                    {"text": "🧾 التقرير اليومي EOD", "callback_data": "/eod"},
                ],
                [
                    {"text": "🎯 توقع الربح", "callback_data": "/forecast"},
                    {"text": "🛑 إيقاف الصفقات فوراً", "callback_data": "/stop"},
                ],
                [
                    {"text": "▶️ بدء / استئناف التداول", "callback_data": "/start"},
                ],
            ]
        }

    def close_all_positions_immediately(self, reason="EMERGENCY STOP"):
        if self.positions == 0 or self.entry_price <= 0:
            return {"closed": False, "action": None, "pnl_usd": 0.0, "pnl_pct": 0.0}
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        action = "CLOSE LONG" if self.positions > 0 else "CLOSE SHORT"
        entry_price = self.entry_price
        exit_price = self.current_price
        cost_usd = self.position_cost_usd
        cost_sar = self.to_sar(cost_usd)
        strikes_used = list(self.open_strikes)
        contracts_count = len(strikes_used) if strikes_used else 1
        commission_usd = self.calculate_commission(contracts_count, round_trip=True)
        commission_sar = self.to_sar(commission_usd)
        net_pnl_usd = pnl_usd - commission_usd
        net_pnl_sar = self.to_sar(net_pnl_usd)
        self.cash += net_pnl_usd
        self.realized_pnl += net_pnl_usd
        self.trade_history.append({
            "action": f"{action} ({reason})",
            "entry": entry_price,
            "exit": exit_price,
            "strikes": strikes_used,
            "contracts_count": contracts_count,
            "cost_usd": cost_usd,
            "cost_sar": cost_sar,
            "gross_pnl_usd": pnl_usd,
            "commission_usd": commission_usd,
            "commission_sar": commission_sar,
            "pnl_usd": net_pnl_usd,
            "pnl_sar": net_pnl_sar,
            "pnl_pct": pnl_pct,
            "closed_at": self.get_now_eod().isoformat(),
        })
        stats = self.get_performance_stats()
        self.reset_position_tracking()
        self.save_state()
        caption = (
            f"🔔 *{action} ({reason})*\n"
            f"الدخول: *{entry_price:.2f}* | الخروج: *{exit_price:.2f}*\n"
            f"العقود: *{', '.join(strikes_used) if strikes_used else 'SPX'}*\n"
            f"التكلفة: *${cost_usd:,.2f}* (*{cost_sar:,.2f} ر.س*)\n"
            f"العمولة (Derayah Pro): *${commission_usd:,.2f}* (*{commission_sar:,.2f} ر.س*)\n"
            f"النتيجة: *${net_pnl_usd:+,.2f}* (*{net_pnl_sar:+,.2f} ر.س*) ({pnl_pct:+.2f}%)\n"
            f"نسبة النجاح: *{stats['win_rate']:.1f}%* | صافي الربح: *${stats['net_profit_usd']:+,.2f}* (*{stats['net_profit_sar']:+,.2f} ر.س*)\n"
            f"الرصيد النقدي: *${self.cash:,.2f}* (*{self.to_sar(self.cash):,.2f} ر.س*)"
        )
        img_bytes = self.generate_contract_image(
            signal_type=f"{action} ({reason})",
            entry_price=entry_price,
            exit_price=exit_price,
            pnl_usd=net_pnl_usd,
            pnl_pct=pnl_pct,
        )
        self.send_telegram_photo(img_bytes, caption)
        return {"closed": True, "action": action, "pnl_usd": net_pnl_usd, "pnl_pct": pnl_pct}

    def generate_contract_image(
        self,
        signal_type,
        entry_price,
        exit_price=None,
        target_price=None,
        stop_price=None,
        pnl_usd=None,
        pnl_pct=None,
        df=None,
        contract_symbol="SPX",
    ):
        """Render a dark-themed PNG summary card for a contract execution."""
        if not HAS_MATPLOTLIB:
            logger.warning("matplotlib is not installed; skipping contract image generation.")
            return None
        try:
            is_bull = "BUY" in signal_type or (pnl_usd is not None and pnl_usd >= 0)
            accent = "#22c55e" if is_bull else "#ef4444"
            fig = plt.figure(figsize=(8, 4.8), dpi=140, facecolor="#0f172a")
            if df is not None and len(df) >= 10:
                ax_info = fig.add_axes([0.04, 0.08, 0.42, 0.84], facecolor="#1e293b")
                ax_chart = fig.add_axes([0.50, 0.12, 0.46, 0.76], facecolor="#1e293b")
                tail = df.tail(30).reset_index(drop=True)
                ax_chart.plot(tail.index, tail["close"], color="#e2e8f0", linewidth=1.8, label="Price")
                if "ema_9" in tail:
                    ax_chart.plot(tail.index, tail["ema_9"], color="#38bdf8", linewidth=1.1, label="EMA 9")
                if "ema_21" in tail:
                    ax_chart.plot(tail.index, tail["ema_21"], color="#f59e0b", linewidth=1.1, label="EMA 21")
                ax_chart.axhline(entry_price, color=accent, linestyle="--", linewidth=1.0, alpha=0.8)
                ax_chart.scatter([len(tail) - 1], [tail["close"].iloc[-1]], color=accent, s=45, zorder=5)
                ax_chart.tick_params(colors="#94a3b8", labelsize=7)
                for spine in ax_chart.spines.values():
                    spine.set_color("#334155")
                ax_chart.set_title(f"{contract_symbol} Recent Price Action", color="#e2e8f0", fontsize=10, pad=8)
                ax_chart.legend(loc="upper left", fontsize=7, facecolor="#0f172a", edgecolor="#334155", labelcolor="#e2e8f0")
            else:
                ax_info = fig.add_axes([0.04, 0.08, 0.92, 0.84], facecolor="#1e293b")
            ax_info.set_xticks([])
            ax_info.set_yticks([])
            for spine in ax_info.spines.values():
                spine.set_color(accent)
                spine.set_linewidth(2)
            now_str = self.get_now_eod().strftime("%Y-%m-%d %H:%M %Z")
            ax_info.text(0.06, 0.89, signal_type, color=accent, fontsize=14, fontweight="bold", transform=ax_info.transAxes)
            ax_info.text(0.06, 0.81, f"Contract: {contract_symbol} | {now_str}", color="#94a3b8", fontsize=8.5, transform=ax_info.transAxes)
            lines = [f"Entry Price:  {entry_price:,.2f}"]
            if exit_price is not None:
                lines.append(f"Exit Price:   {exit_price:,.2f}")
            if target_price is not None:
                lines.append(f"Take Profit:  {target_price:,.2f} (+{TAKE_PROFIT_PCT:.2f}%)")
            if stop_price is not None:
                lines.append(f"Stop Loss:    {stop_price:,.2f} (-{STOP_LOSS_PCT:.2f}%)")
            if pnl_usd is not None and pnl_pct is not None:
                lines.append(f"Result (PnL): ${pnl_usd:+,.2f} ({pnl_pct:+.2f}%)")
            lines.append(f"Cash Balance: ${self.cash:,.2f}")
            ind = self.last_indicators or {}
            lines.append("")
            lines.append(f"RSI (14): {ind.get('rsi', 0):.2f}")
            lines.append(f"EMA 9 / 21: {ind.get('ema_9', 0):.2f} / {ind.get('ema_21', 0):.2f}")
            lines.append(f"S / R: {ind.get('support', 0):.2f} / {ind.get('resistance', 0):.2f}")
            y = 0.70
            for line in lines:
                color = "#f8fafc" if "Result" not in line else accent
                weight = "bold" if "Result" in line or "Cash" in line else "normal"
                ax_info.text(0.06, y, line, color=color, fontsize=9.5, fontweight=weight, transform=ax_info.transAxes, family="monospace")
                y -= 0.072
            buf = io.BytesIO()
            fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
            plt.close(fig)
            buf.seek(0)
            return buf.getvalue()
        except Exception as e:
            logger.error("Failed to generate contract image: %s", e)
            return None

    def send_telegram_photo(self, image_bytes, caption, reply_markup=None):
        """Send a contract execution image to Telegram, falling back to text alert."""
        if not image_bytes or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            self.send_telegram_alert(caption, reply_markup=reply_markup)
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
        data = {
            "chat_id": TELEGRAM_CHAT_ID,
            "caption": caption,
            "parse_mode": "Markdown",
            "reply_markup": json.dumps(reply_markup if reply_markup is not None else self.get_control_keyboard()),
        }
        files = {"photo": ("contract_execution.png", image_bytes, "image/png")}
        try:
            resp = requests.post(url, data=data, files=files, timeout=15)
            if not resp.ok:
                logger.error("Telegram sendPhoto failed (%s): %s", resp.status_code, resp.text)
                self.send_telegram_alert(caption, reply_markup=reply_markup)
        except Exception as e:
            logger.error("Telegram sendPhoto error: %s", e)
            self.send_telegram_alert(caption, reply_markup=reply_markup)

    def send_telegram_alert(self, message, reply_markup=None):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            logger.info("[Telegram Mock]: %s", message)
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "Markdown",
            "reply_markup": reply_markup if reply_markup is not None else self.get_control_keyboard(),
        }
        try:
            requests.post(url, json=payload, timeout=5)
        except Exception as e:
            logger.error("Telegram error: %s", e)

    def answer_callback_query(self, callback_query_id):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE" or not callback_query_id:
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery"
        try:
            requests.post(url, json={"callback_query_id": callback_query_id}, timeout=5)
        except Exception as e:
            logger.error("Telegram callback ack error: %s", e)

    # --- Telegram Command Handlers ---
    def cmd_start(self):
        self.is_trading_active = True
        mode = "محاكاة (Simulation)" if SIMULATION_MODE else "تداول فعلي"
        return (
            "🚀 *تم بدء/استئناف عمل البوت (SPX Bot)*\n"
            f"الوضع: {mode}\nالحالة: *نشط*\n\n"
            "الأوامر المتاحة:\n"
            "• /start - بدء أو استئناف التداول\n"
            "• /status - حالة السوق والصفقات المفتوحة\n"
            "• /balance - الرصيد الحالي والأرباح/الخسائر\n"
            "• /forecast - توقع الربح\n"
            "• /stop - إيقاف التداول مؤقتاً"
        )

    def cmd_status(self):
        state = "نشط 🟢" if self.is_trading_active else "متوقف 🔴"
        pos_label = "شراء (LONG) 📈" if self.positions == 1 else ("بيع (SHORT) 📉" if self.positions == -1 else "لا توجد صفقة مفتوحة ⚪")
        market_status = "مفتوح 🟢" if self.is_market_open() else "مغلق / إجازة 🔴"
        ind = self.last_indicators
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        return (
            "📊 *حالة السوق والصفقات (SPX)*\n"
            f"حالة البوت: *{state}*\n"
            f"جلسة السوق: *{market_status}*\n"
            f"السعر الحالي: *{self.current_price:.2f}*\n"
            f"RSI (14): *{ind.get('rsi', 0):.2f}*\n"
            f"EMA 9 / 21: *{ind.get('ema_9', 0):.2f}* / *{ind.get('ema_21', 0):.2f}*\n"
            f"الدعم / المقاومة: *{ind.get('support', 0):.2f}* / *{ind.get('resistance', 0):.2f}*\n\n"
            f"الصفقة الحالية: *{pos_label}*\n"
            f"سعر الدخول: *{self.entry_price:.2f}*\n"
            f"الربح/الخسارة العائمة: *${pnl_usd:.2f} ({pnl_pct:+.2f}%)*"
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
            f"إجمالي القيمة (Equity): *${equity:,.2f}*\n"
            f"عدد الصفقات المغلقة: *{len(self.trade_history)}*"
        )

    def cmd_forecast(self):
        if self.positions != 0 and self.entry_price > 0:
            target_price = self.entry_price * (1 + (TAKE_PROFIT_PCT / 100.0 * self.positions))
            expected_usd = self.cash * (TAKE_PROFIT_PCT / 100.0)
            return (
                "📈 *توقع الربح للصفقة المفتوحة*\n"
                f"هدف جني الربح: *+{TAKE_PROFIT_PCT:.2f}%*\n"
                f"السعر المستهدف: *{target_price:.2f}*\n"
                f"الربح المتوقع: *+${expected_usd:,.2f}*\n"
                f"الرصيد المتوقع عند الإغلاق: *${self.cash + expected_usd:,.2f}*"
            )
        avg_pct = sum(t["pnl_pct"] for t in self.trade_history) / len(self.trade_history) if self.trade_history else TAKE_PROFIT_PCT
        projected_usd = self.cash * (avg_pct / 100.0)
        return (
            "📈 *توقع الربح*\n"
            "لا توجد صفقة مفتوحة حالياً.\n"
            f"متوسط العائد المتوقع لكل صفقة: *{avg_pct:+.2f}%*\n"
            f"الربح المتوقع للصفقة القادمة: *${projected_usd:+,.2f}*\n"
            f"توقع 5 صفقات ناجحة: *${projected_usd * 5:+,.2f}*"
        )

    def cmd_pnl(self):
        pnl = self.get_total_pnl()
        stats = self.get_performance_stats()
        open_label = "توجد صفقة مفتوحة" if self.positions != 0 else "لا توجد صفقات مفتوحة"
        return (
            "📊 *مجموع الأرباح والخسائر الحالية (PnL)*\n"
            f"سعر الصرف الثابت: *1 USD = {USD_TO_SAR:.2f} SAR*\n"
            f"الأرباح المحققة: *${stats['gross_profit_usd']:+,.2f}* (*{stats['gross_profit_sar']:+,.2f} ر.س*)\n"
            f"الخسائر المحققة: *${stats['gross_loss_usd']:+,.2f}* (*{stats['gross_loss_sar']:+,.2f} ر.س*)\n"
            f"التكلفة الإجمالية: *${stats['total_cost_usd']:,.2f}* (*{stats['total_cost_sar']:,.2f} ر.س*)\n"
            f"إجمالي العمولات المخصومة: *${stats['total_commission_usd']:,.2f}* (*{stats['total_commission_sar']:,.2f} ر.س*)\n"
            f"صافي الربح المحقق: *${stats['net_profit_usd']:+,.2f}* (*{stats['net_profit_sar']:+,.2f} ر.س*)\n"
            f"الأرباح/الخسائر غير المحققة: *${pnl['unrealized_usd']:+,.2f}* (*{self.to_sar(pnl['unrealized_usd']):+,.2f} ر.س*) ({pnl['unrealized_pct']:+.2f}%)\n"
            f"الإجمالي الكلي: *${pnl['total_usd']:+,.2f}* (*{self.to_sar(pnl['total_usd']):+,.2f} ر.س*) ({pnl['total_pct']:+.2f}%)\n"
            f"نسبة النجاح: *{stats['win_rate']:.1f}%* (رابحة: *{stats['wins']}* | خاسرة: *{stats['losses']}*)\n"
            f"عدد الصفقات المغلقة: *{stats['total_trades']}*\n"
            f"الصفقات المفتوحة: *{open_label}*"
        )

    def cmd_stop(self):
        self.is_trading_active = False
        closed_info = self.close_all_positions_immediately(reason="STOP ALL")
        if closed_info["closed"]:
            return (
                "🛑 *تم إيقاف جميع الصفقات فوراً وإيقاف التداول*\n"
                f"تم إغلاق الصفقة: *{closed_info['action']}*\n"
                f"نتيجة الصفقة: *${closed_info['pnl_usd']:+,.2f} ({closed_info['pnl_pct']:+.2f}%)*\n"
                f"الرصيد النقدي بعد الإغلاق: *${self.cash:,.2f}*\n"
                "لن يفتح البوت صفقات جديدة حتى تضغط على زر بدء/استئناف التداول أو ترسل /start."
            )
        return (
            "🛑 *تم إيقاف التداول التلقائي فوراً*\n"
            "لا توجد صفقات مفتوحة لإغلاقها حالياً.\n"
            "لن يفتح البوت صفقات جديدة حتى تضغط على زر بدء/استئناف التداول أو ترسل /start."
        )

    def build_eod_report(self, report_date=None):
        """Build an accurate End-of-Day (EOD) profit & loss summary for the given date."""
        target_date = report_date or self.get_today_str()
        today_trades = [
            t for t in self.trade_history
            if str(t.get("closed_at", "")).startswith(target_date)
        ]
        wins = [t for t in today_trades if t.get("pnl_usd", 0.0) > 0]
        losses = [t for t in today_trades if t.get("pnl_usd", 0.0) < 0]
        total_trades = len(today_trades)
        win_rate = (len(wins) / total_trades * 100.0) if total_trades > 0 else 0.0
        day_realized_usd = sum(float(t.get("pnl_usd", 0.0)) for t in today_trades)
        base_equity = self.daily_start_equity if self.daily_start_equity > 0 else self.capital
        day_realized_pct = (day_realized_usd / base_equity * 100.0) if base_equity > 0 else 0.0
        best_trade = max((float(t.get("pnl_usd", 0.0)) for t in today_trades), default=0.0)
        worst_trade = min((float(t.get("pnl_usd", 0.0)) for t in today_trades), default=0.0)
        unrealized_usd, unrealized_pct = self.get_unrealized_pnl()
        equity = self.get_equity()
        return (
            f"🧾 *التقرير اليومي للأرباح والخسائر (EOD - {target_date})*\n"
            f"رأس مال بداية اليوم: *${base_equity:,.2f}*\n"
            f"إجمالي القيمة الحالي (Equity): *${equity:,.2f}*\n\n"
            f"عدد الصفقات المغلقة اليوم: *{total_trades}*\n"
            f"رابحة: *{len(wins)}* ✅ | خاسرة: *{len(losses)}* ❌\n"
            f"نسبة النجاح: *{win_rate:.1f}%*\n\n"
            f"صافي ربح/خسارة اليوم (المحققة): *${day_realized_usd:+,.2f} ({day_realized_pct:+.2f}%)*\n"
            f"أكبر ربح: *${best_trade:+,.2f}* | أكبر خسارة: *${worst_trade:+,.2f}*\n"
            f"الربح/الخسارة العائمة (المفتوحة): *${unrealized_usd:+,.2f} ({unrealized_pct:+.2f}%)*\n\n"
            f"إجمالي الربح/الخسارة التراكمية: *${self.realized_pnl:+,.2f}*\n"
            f"الرصيد النقدي المتاح: *${self.cash:,.2f}*"
        )

    def cmd_eod(self):
        return self.build_eod_report()

    def maybe_send_eod_report(self):
        """Send the EOD report once per day after EOD_REPORT_TIME and roll daily equity."""
        now_eod = self.get_now_eod()
        today_str = now_eod.strftime("%Y-%m-%d")
        # Handle new trading day rollover
        if self.daily_date != today_str:
            self.daily_date = today_str
            self.daily_start_equity = self.get_equity()
            self.daily_trades_count = 0
            self.effective_daily_cap = BASE_MAX_DAILY_TRADES
            self.save_state()
        if self.last_eod_report_date == today_str:
            return
        try:
            target_hour, target_minute = [int(x) for x in EOD_REPORT_TIME.split(":")[:2]]
        except Exception:
            target_hour, target_minute = 16, 5
        if (now_eod.hour, now_eod.minute) >= (target_hour, target_minute):
            report = self.build_eod_report(report_date=today_str)
            self.send_telegram_alert(report, reply_markup=self.get_control_keyboard())
            self.last_eod_report_date = today_str
            self.save_state()
            logger.info("Sent automatic EOD report for %s", today_str)

    def handle_command(self, raw_text):
        cmd = (raw_text or "").strip().split()[0].lower().split("@")[0]
        handlers = {
            "/start": self.cmd_start,
            "/status": self.cmd_status,
            "/balance": self.cmd_balance,
            "/pnl": self.cmd_pnl,
            "/eod": self.cmd_eod,
            "/report": self.cmd_eod,
            "/forecast": self.cmd_forecast,
            "/profit": self.cmd_forecast,
            "/stop": self.cmd_stop,
            "/stop_all": self.cmd_stop,
        }
        handler = handlers.get(cmd)
        if handler:
            reply = handler()
            if cmd in ("/start", "/stop", "/stop_all"):
                self.save_state()
            self.send_telegram_alert(reply, reply_markup=self.get_control_keyboard())
            return reply
        return None

    def poll_telegram_commands(self):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
        params = {"timeout": 1}
        if self.last_update_id is not None:
            params["offset"] = self.last_update_id + 1
        try:
            resp = requests.get(url, params=params, timeout=5).json()
            for update in resp.get("result", []):
                self.last_update_id = update["update_id"]
                callback = update.get("callback_query")
                if callback:
                    self.answer_callback_query(callback.get("id"))
                    data = callback.get("data", "")
                    if data.startswith("/"):
                        self.handle_command(data)
                    continue
                text = update.get("message", {}).get("text", "")
                if text.startswith("/"):
                    self.handle_command(text)
        except Exception as e:
            logger.error("Telegram polling error: %s", e)

    # --- Trading Strategy Loop ---
    def run_strategy_cycle(self):
        df = self.calculate_indicators(self.fetch_spx_data())
        latest, prev = df.iloc[-1], df.iloc[-2]
        self.current_price = float(latest["close"])
        rsi = float(latest["rsi"])
        ema9, ema21 = float(latest["ema_9"]), float(latest["ema_21"])
        macd = float(latest["macd"])
        macd_signal = float(latest["macd_signal"])
        atr = float(latest["atr"]) if not np.isnan(latest["atr"]) else 0.0
        volume_ratio = float(latest["volume_ratio"]) if not np.isnan(latest["volume_ratio"]) else 1.0
        self.effective_daily_cap = self.get_effective_daily_trade_cap(volume_ratio)
        self.last_indicators = {
            "rsi": rsi, "ema_9": ema9, "ema_21": ema21,
            "macd": macd, "macd_signal": macd_signal,
            "atr": atr, "volume_ratio": volume_ratio,
            "support": float(latest["support"]), "resistance": float(latest["resistance"]),
        }

        # Check and send automated daily End-of-Day (EOD) report after market close
        self.maybe_send_eod_report()

        if not self.is_trading_active:
            logger.info("Trading is paused (/stop). Skipping strategy execution.")
            return

        # Check market open status (regular trading hours & holidays check) before opening any new position
        if self.positions == 0 and not self.is_market_open():
            logger.info("Market is currently closed or today is a holiday. Skipping new entries.")
            return

        if self.positions == 0:
            if not self.is_daily_risk_ok():
                logger.warning("Daily loss limit (-%.2f%%) reached. Skipping new entries.", MAX_DAILY_LOSS_PCT)
                return
            if self.daily_trades_count >= self.effective_daily_cap:
                logger.info(
                    "Daily trade cap reached (%d/%d | VolRatio: %.2fx).",
                    self.daily_trades_count, self.effective_daily_cap, volume_ratio,
                )
                return

            # Flexible Entry: EMA Crossover OR Trend-Continuation Pullback + MACD confirmation
            bull_cross = ema9 > ema21 and prev["ema_9"] <= prev["ema_21"]
            bear_cross = ema9 < ema21 and prev["ema_9"] >= prev["ema_21"]
            bull_pullback = (
                ema9 > ema21
                and macd >= macd_signal
                and self.current_price >= ema21 * (1 - PULLBACK_TOLERANCE_PCT / 100.0)
                and float(prev["low"]) <= ema9 * (1 + PULLBACK_TOLERANCE_PCT / 100.0)
            )
            bear_pullback = (
                ema9 < ema21
                and macd <= macd_signal
                and self.current_price <= ema21 * (1 + PULLBACK_TOLERANCE_PCT / 100.0)
                and float(prev["high"]) >= ema9 * (1 - PULLBACK_TOLERANCE_PCT / 100.0)
            )

            if (bull_cross or bull_pullback) and RSI_LONG_MIN < rsi < RSI_LONG_MAX:
                entry_reason = "CROSSOVER" if bull_cross else "PULLBACK"
                self.positions = 1
                self.entry_price = self.current_price
                self.scale_level = 1
                self.position_exposure_pct = BASE_POSITION_PCT
                self.open_strikes = self.select_multi_strikes(self.entry_price, 1, ema9, ema21, macd, macd_signal, rsi)
                self.position_cost_usd = self.cash * self.position_exposure_pct
                self.highest_price = self.entry_price
                self.lowest_price = self.entry_price
                self.trailing_stop_price = 0.0
                self.trailing_active = False
                self.daily_trades_count += 1
                target_price = self.entry_price * (1 + TAKE_PROFIT_PCT / 100.0)
                stop_price = self.entry_price * (1 - STOP_LOSS_PCT / 100.0)
                self.save_state()
                caption = (
                    f"🚀 *SPX BUY SIGNAL ({entry_reason})*\n"
                    f"الدخول: *{self.entry_price:.2f}* | الهدف: *{target_price:.2f}* | الوقف: *{stop_price:.2f}*\n"
                    f"حجم المركز: *{self.position_exposure_pct * 100:.0f}%* | مستوى التوسع: *{self.scale_level}/{MAX_SCALE_LEVELS}*\n"
                    f"صفقات اليوم: *{self.daily_trades_count}/{self.effective_daily_cap}* (سيولة {volume_ratio:.2f}x)"
                )
                img_bytes = self.generate_contract_image(
                    signal_type=f"SPX BUY SIGNAL ({entry_reason})",
                    entry_price=self.entry_price,
                    target_price=target_price,
                    stop_price=stop_price,
                    df=df,
                )
                self.send_telegram_photo(img_bytes, caption)

            elif (bear_cross or bear_pullback) and RSI_SHORT_MIN < rsi < RSI_SHORT_MAX:
                entry_reason = "CROSSOVER" if bear_cross else "PULLBACK"
                self.positions = -1
                self.entry_price = self.current_price
                self.scale_level = 1
                self.position_exposure_pct = BASE_POSITION_PCT
                self.open_strikes = self.select_multi_strikes(self.entry_price, -1, ema9, ema21, macd, macd_signal, rsi)
                self.position_cost_usd = self.cash * self.position_exposure_pct
                self.highest_price = self.entry_price
                self.lowest_price = self.entry_price
                self.trailing_stop_price = 0.0
                self.trailing_active = False
                self.daily_trades_count += 1
                target_price = self.entry_price * (1 - TAKE_PROFIT_PCT / 100.0)
                stop_price = self.entry_price * (1 + STOP_LOSS_PCT / 100.0)
                self.save_state()
                caption = (
                    f"📉 *SPX SHORT SIGNAL ({entry_reason})*\n"
                    f"الدخول: *{self.entry_price:.2f}* | الهدف: *{target_price:.2f}* | الوقف: *{stop_price:.2f}*\n"
                    f"حجم المركز: *{self.position_exposure_pct * 100:.0f}%* | مستوى التوسع: *{self.scale_level}/{MAX_SCALE_LEVELS}*\n"
                    f"صفقات اليوم: *{self.daily_trades_count}/{self.effective_daily_cap}* (سيولة {volume_ratio:.2f}x)"
                )
                img_bytes = self.generate_contract_image(
                    signal_type=f"SPX SHORT SIGNAL ({entry_reason})",
                    entry_price=self.entry_price,
                    target_price=target_price,
                    stop_price=stop_price,
                    df=df,
                )
                self.send_telegram_photo(img_bytes, caption)
        else:
            pnl_usd, pnl_pct = self.get_unrealized_pnl()
            self.update_trailing_stop(atr)

            # Smart Scaling with the Trend (Pyramiding)
            if (
                ENABLE_SMART_SCALING
                and self.scale_level < MAX_SCALE_LEVELS
                and self.position_exposure_pct + SCALE_IN_STEP_PCT <= MAX_TOTAL_EXPOSURE_PCT
                and pnl_pct >= SCALE_IN_TRIGGER_PCT * self.scale_level
                and self.is_daily_risk_ok()
            ):
                trend_ok = (
                    (self.positions > 0 and ema9 > ema21 and macd >= macd_signal)
                    or (self.positions < 0 and ema9 < ema21 and macd <= macd_signal)
                )
                if trend_ok:
                    old_exp = self.position_exposure_pct if self.position_exposure_pct > 0 else BASE_POSITION_PCT
                    new_exp = min(MAX_TOTAL_EXPOSURE_PCT, old_exp + SCALE_IN_STEP_PCT)
                    added_exp = new_exp - old_exp
                    if added_exp > 0:
                        self.entry_price = ((self.entry_price * old_exp) + (self.current_price * added_exp)) / new_exp
                        self.position_exposure_pct = new_exp
                        self.scale_level += 1
                        # Protect combined profit at breakeven after scaling in
                        if self.positions > 0:
                            self.trailing_stop_price = max(self.trailing_stop_price, self.entry_price * 1.0005)
                        else:
                            if self.trailing_stop_price <= 0:
                                self.trailing_stop_price = self.entry_price * 0.9995
                            else:
                                self.trailing_stop_price = min(self.trailing_stop_price, self.entry_price * 0.9995)
                        self.trailing_active = True
                        self.save_state()
                        self.send_telegram_alert(
                            f"➕ *SPX SMART SCALE-IN (Level {self.scale_level}/{MAX_SCALE_LEVELS})*\n"
                            f"متوسط الدخول الجديد: *{self.entry_price:.2f}*\n"
                            f"إجمالي التعرض: *{self.position_exposure_pct * 100:.0f}%* | الوقف المتحرك: *{self.trailing_stop_price:.2f}*"
                        )

            # Exit conditions: Trailing Stop OR Take Profit OR Hard Stop Loss
            trailing_hit = False
            if self.trailing_active and self.trailing_stop_price > 0:
                if self.positions > 0 and self.current_price <= self.trailing_stop_price:
                    trailing_hit = True
                elif self.positions < 0 and self.current_price >= self.trailing_stop_price:
                    trailing_hit = True

            if trailing_hit or pnl_pct >= TAKE_PROFIT_PCT or pnl_pct <= -STOP_LOSS_PCT:
                exit_reason = "TRAILING STOP" if trailing_hit else ("TAKE PROFIT" if pnl_pct >= TAKE_PROFIT_PCT else "STOP LOSS")
                action = "CLOSE LONG" if self.positions > 0 else "CLOSE SHORT"
                entry_price = self.entry_price
                exit_price = self.current_price
                exposure = self.position_exposure_pct if self.position_exposure_pct > 0 else 1.0
                scale_used = self.scale_level
                cost_usd = self.position_cost_usd if self.position_cost_usd > 0 else self.cash * exposure
                cost_sar = self.to_sar(cost_usd)
                strikes_used = list(self.open_strikes)
                contracts_count = len(strikes_used) if strikes_used else 1
                commission_usd = self.calculate_commission(contracts_count, round_trip=True)
                commission_sar = self.to_sar(commission_usd)
                net_pnl_usd = pnl_usd - commission_usd
                net_pnl_sar = self.to_sar(net_pnl_usd)
                self.cash += net_pnl_usd
                self.realized_pnl += net_pnl_usd
                self.trade_history.append({
                    "action": f"{action} ({exit_reason})",
                    "entry": entry_price,
                    "exit": exit_price,
                    "strikes": strikes_used,
                    "contracts_count": contracts_count,
                    "exposure_pct": exposure,
                    "scale_level": scale_used,
                    "cost_usd": cost_usd,
                    "cost_sar": cost_sar,
                    "gross_pnl_usd": pnl_usd,
                    "commission_usd": commission_usd,
                    "commission_sar": commission_sar,
                    "pnl_usd": net_pnl_usd,
                    "pnl_sar": net_pnl_sar,
                    "pnl_pct": pnl_pct,
                    "closed_at": self.get_now_eod().isoformat(),
                })
                self.reset_position_tracking()
                self.save_state()
                caption = (
                    f"🔔 *{action} ({exit_reason})*\n"
                    f"الدخول: *{entry_price:.2f}* | الخروج: *{exit_price:.2f}*\n"
                    f"العمولة (Derayah Pro): *${commission_usd:,.2f} ({commission_sar:,.2f} ر.س)*\n"
                    f"النتيجة: *${net_pnl_usd:+,.2f} ({net_pnl_sar:+,.2f} ر.س) ({pnl_pct:+.2f}%)*\n"
                    f"مستوى التوسع: *{scale_used}* | الرصيد النقدي: *${self.cash:,.2f}*"
                )
                img_bytes = self.generate_contract_image(
                    signal_type=f"{action} ({exit_reason})",
                    entry_price=entry_price,
                    exit_price=exit_price,
                    pnl_usd=net_pnl_usd,
                    pnl_pct=pnl_pct,
                    df=df,
                )
                self.send_telegram_photo(img_bytes, caption)


if __name__ == "__main__":
    bot = SPXSimulator(initial_capital=INITIAL_CAPITAL)
    while True:
        bot.poll_telegram_commands()
        bot.run_strategy_cycle()
        time.sleep(POLL_INTERVAL_SECONDS)
