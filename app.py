# -*- coding: utf-8 -*-
"""
SPX Momentum & Liquidity Trading Bot (Simulation Mode)
Integrated with Real Macro / News Sentiment & Event Window Guard + Telegram Control
"""
import io
import os
import json
import time
import hashlib
import logging
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

try:
    import matplotlib.pyplot as plt
    HAS_MATPLOTLIB = True
except Exception:
    HAS_MATPLOTLIB = False

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("SPXMomentumBot")

# --- Paths & Timezone ---
STATE_FILE = os.getenv("STATE_FILE", "/tmp/spx_bot_state.json")
EOD_TIMEZONE = os.getenv("EOD_TIMEZONE", "Asia/Riyadh")
EOD_REPORT_TIME = os.getenv("EOD_REPORT_TIME", "16:05")

# --- Telegram ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")

# --- Capital & Strategy ---
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "100000.0"))
SIMULATION_MODE = True
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "0.75"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.75"))
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "5"))

RSI_LONG_MIN = float(os.getenv("RSI_LONG_MIN", "40.0"))
RSI_LONG_MAX = float(os.getenv("RSI_LONG_MAX", "75.0"))
RSI_SHORT_MIN = float(os.getenv("RSI_SHORT_MIN", "25.0"))
RSI_SHORT_MAX = float(os.getenv("RSI_SHORT_MAX", "60.0"))
PULLBACK_TOLERANCE_PCT = float(os.getenv("PULLBACK_TOLERANCE_PCT", "0.15"))

# --- Smart Scaling & Trailing Stop ---
ENABLE_SMART_SCALING = os.getenv("ENABLE_SMART_SCALING", "true").lower() == "true"
BASE_POSITION_PCT = float(os.getenv("BASE_POSITION_PCT", "0.40"))
SCALE_IN_STEP_PCT = float(os.getenv("SCALE_IN_STEP_PCT", "0.20"))
MAX_SCALE_LEVELS = int(os.getenv("MAX_SCALE_LEVELS", "3"))
SCALE_IN_TRIGGER_PCT = float(os.getenv("SCALE_IN_TRIGGER_PCT", "0.35"))
MAX_TOTAL_EXPOSURE_PCT = float(os.getenv("MAX_TOTAL_EXPOSURE_PCT", "0.80"))

ENABLE_TRAILING_STOP = os.getenv("ENABLE_TRAILING_STOP", "true").lower() == "true"
TRAILING_ACTIVATION_PCT = float(os.getenv("TRAILING_ACTIVATION_PCT", "0.40"))
TRAILING_CALLBACK_PCT = float(os.getenv("TRAILING_CALLBACK_PCT", "0.25"))
ATR_TRAILING_MULTIPLIER = float(os.getenv("ATR_TRAILING_MULTIPLIER", "1.5"))

# --- Risk Management ---
BASE_MAX_DAILY_TRADES = int(os.getenv("BASE_MAX_DAILY_TRADES", "6"))
HIGH_LIQUIDITY_MAX_DAILY_TRADES = int(os.getenv("HIGH_LIQUIDITY_MAX_DAILY_TRADES", "12"))
HIGH_LIQUIDITY_VOLUME_RATIO = float(os.getenv("HIGH_LIQUIDITY_VOLUME_RATIO", "1.3"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "2.5"))

# --- Macro / News Sentiment Config ---
ENABLE_MACRO_FILTER = os.getenv("ENABLE_MACRO_FILTER", "true").lower() == "true"
BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS = os.getenv("BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS", "true").lower() == "true"
NEWS_CACHE_TTL_SECONDS = int(os.getenv("NEWS_CACHE_TTL_SECONDS", "900"))  # 15 min
NEWS_EVENT_BUFFER_MINUTES = int(os.getenv("NEWS_EVENT_BUFFER_MINUTES", "30"))
# Comma-separated RSS/XML URLs (optional; falls back cleanly to neutral if unreachable)
NEWS_FEED_URLS = [
    u.strip()
    for u in os.getenv(
        "NEWS_FEED_URLS",
        "https://nfs.faireconomy.media/ff_calendar_thisweek.xml",
    ).split(",")
    if u.strip()
]
# Optional manual high-impact times in EOD_TIMEZONE (HH:MM), e.g. "16:30,18:30"
MANUAL_HIGH_IMPACT_TIMES = [
    t.strip()
    for t in os.getenv("MANUAL_HIGH_IMPACT_TIMES", "").split(",")
    if t.strip()
]

# --- Derayah Global / IBKR Gateway ---
DATA_SOURCE = os.getenv("DATA_SOURCE", "derayah").lower()
DERAYAH_GATEWAY_URL = os.getenv("DERAYAH_GATEWAY_URL", "https://localhost:5000/v1/api").rstrip("/")
DERAYAH_VERIFY_SSL = os.getenv("DERAYAH_VERIFY_SSL", "false").lower() == "true"
SPX_CONID = os.getenv("SPX_CONID", "416904")
DERAYAH_BAR_SIZE = os.getenv("DERAYAH_BAR_SIZE", "5min")
DERAYAH_HISTORY_PERIOD = os.getenv("DERAYAH_HISTORY_PERIOD", "1d")

BOT_COMMANDS = [
    {"command": "start", "description": "بدء التداول وعرض أزرار التحكم"},
    {"command": "status", "description": "عرض حالة السوق والصفقات المفتوحة"},
    {"command": "macro", "description": "عرض تحليل الأخبار والاتجاه الاقتصادي"},
    {"command": "balance", "description": "عرض الرصيد الحالي للحساب"},
    {"command": "pnl", "description": "حساب مجموع الأرباح والخسائر الحالية"},
    {"command": "forecast", "description": "عرض توقع الربح للصفقة والحساب"},
    {"command": "stop", "description": "إيقاف جميع الصفقات فوراً وإيقاف التداول"},
]


class MacroSentimentAnalyzer:
    """
    Fetches economic calendar/news XML feeds, scores real macro sentiment for SPX,
    detects upcoming high-impact release windows, and caches results with TTL.
    """

    HIGH_IMPACT_KEYWORDS = {
        "pce": 1.2,
        "cpi": 1.2,
        "non-farm": 1.2,
        "nfp": 1.2,
        "fomc": 1.4,
        "fed": 1.1,
        "interest rate": 1.3,
        "gdp": 1.0,
        "unemployment": 0.9,
        "core inflation": 1.2,
    }

    BULLISH_HINTS = (
        "cooling inflation", "lower than expected", "beats forecast", "stronger than expected",
        "rate cut", "dovish", "soft landing", "rebound", "rally", "eases",
    )
    BEARISH_HINTS = (
        "hotter than expected", "above forecast", "misses forecast", "hawkish",
        "rate hike", "tariff", "contraction", "recession", "surge in inflation", "selloff",
    )

    def __init__(self, feed_urls, tz_name="Asia/Riyadh", ttl_seconds=900, buffer_minutes=30):
        self.feed_urls = feed_urls
        self.tz = ZoneInfo(tz_name)
        self.ttl_seconds = ttl_seconds
        self.buffer_minutes = buffer_minutes
        self._cache_ts = 0.0
        self._cached_result = self._neutral_result("لم يتم الجلب بعد", source="none")

    def _neutral_result(self, reason, source="fallback", score=0.0, headlines=None, near_event=False):
        return {
            "regime": "محايد",
            "bias": 0,  # 1 = bullish, -1 = bearish, 0 = neutral
            "score": round(float(score), 2),
            "reason": reason,
            "source": source,
            "near_high_impact_event": bool(near_event),
            "headlines": headlines or [],
            "updated_at": datetime.now(self.tz).isoformat(),
        }

    def _is_manual_event_window(self, now_dt):
        for raw in MANUAL_HIGH_IMPACT_TIMES:
            try:
                hh, mm = [int(x) for x in raw.split(":")[:2]]
                ev = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if abs((now_dt - ev).total_seconds()) <= self.buffer_minutes * 60:
                    return True, raw
            except Exception:
                continue
        return False, None

    def _parse_ff_xml(self, xml_text, now_dt):
        root = ET.fromstring(xml_text)
        score = 0.0
        near_event = False
        matched = []

        for ev in root.findall(".//event"):
            country = (ev.findtext("country") or "").strip().upper()
            if country and country != "USD":
                continue

            title = (ev.findtext("title") or "").strip()
            impact = (ev.findtext("impact") or "").strip().lower()
            forecast = (ev.findtext("forecast") or "").strip()
            previous = (ev.findtext("previous") or "").strip()
            date_str = (ev.findtext("date") or "").strip()
            time_str = (ev.findtext("time") or "").strip()

            weight = 1.0 if impact == "high" else (0.4 if impact == "medium" else 0.1)
            t_low = title.lower()
            for kw, mult in self.HIGH_IMPACT_KEYWORDS.items():
                if kw in t_low:
                    weight = max(weight, mult)

            # Check event proximity if parsable
            ev_dt = self._parse_event_dt(date_str, time_str)
            if ev_dt is not None:
                diff_min = abs((now_dt - ev_dt).total_seconds()) / 60.0
                if impact == "high" and diff_min <= self.buffer_minutes:
                    near_event = True

            # Numeric surprise heuristic (forecast vs previous)
            delta = self._numeric_surprise(t_low, forecast, previous) * weight
            score += delta

            if impact in ("high", "medium") and title:
                matched.append(f"[{impact.upper()}] {title} ({time_str or date_str})")

        return score, near_event, matched[:6]

    def _parse_event_dt(self, date_str, time_str):
        if not date_str or not time_str or "tentative" in time_str.lower() or "all day" in time_str.lower():
            return None
        for fmt in ("%m-%d-%Y %I:%M%p", "%m-%d-%Y %I:%M %p"):
            try:
                dt = datetime.strptime(f"{date_str} {time_str}", fmt).replace(tzinfo=ZoneInfo("America/New_York"))
                return dt.astimezone(self.tz)
            except Exception:
                continue
        return None

    @staticmethod
    def _to_float(val):
        if not val:
            return None
        cleaned = "".join(ch for ch in val if ch.isdigit() or ch in ".-")
        try:
            return float(cleaned)
        except Exception:
            return None

    def _numeric_surprise(self, title_low, forecast, previous):
        f_val = self._to_float(forecast)
        p_val = self._to_float(previous)
        if f_val is None or p_val is None:
            return 0.0
        diff = f_val - p_val
        if diff == 0:
            return 0.0
        # For inflation/unemployment/claims, higher forecast than previous often pressures equities
        if any(k in title_low for k in ("cpi", "pce", "inflation", "unemployment", "claims")):
            return -0.6 if diff > 0 else 0.6
        return 0.6 if diff > 0 else -0.6

    def _parse_rss_headlines(self, xml_text):
        root = ET.fromstring(xml_text)
        score = 0.0
        headlines = []
        for item in root.findall(".//item")[:25]:
            title = (item.findtext("title") or "").strip()
            desc = (item.findtext("description") or "").strip()
            combined = f"{title} {desc}".lower()
            item_score = 0.0
            for phrase in self.BULLISH_HINTS:
                if phrase in combined:
                    item_score += 0.5
            for phrase in self.BEARISH_HINTS:
                if phrase in combined:
                    item_score -= 0.5
            score += item_score
            if title and item_score != 0:
                headlines.append(f"{'+' if item_score > 0 else '-'} {title}")
        return score, headlines[:6]

    def analyze(self, force=False):
        now_mono = time.monotonic()
        if not force and (now_mono - self._cache_ts) < self.ttl_seconds:
            return self._cached_result

        now_dt = datetime.now(self.tz)
        manual_near, manual_time = self._is_manual_event_window(now_dt)

        total_score = 0.0
        near_event = manual_near
        collected_headlines = []
        sources_ok = []

        for url in self.feed_urls:
            try:
                resp = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
                resp.raise_for_status()
                text = resp.text.strip()
                if "<weeklyevents" in text or "<event>" in text:
                    s, ev_near, items = self._parse_ff_xml(text, now_dt)
                    total_score += s
                    near_event = near_event or ev_near
                    collected_headlines.extend(items)
                    sources_ok.append(url)
                elif "<rss" in text or "<feed" in text:
                    s, items = self._parse_rss_headlines(text)
                    total_score += s
                    collected_headlines.extend(items)
                    sources_ok.append(url)
            except Exception as e:
                logger.warning("Macro feed fetch failed (%s): %s", url, e)

        if not sources_ok and not manual_near:
            res = self._neutral_result("تعذر جلب أخبار حية؛ البقاء على الحياد لحماية الحساب", source="cache_fallback")
            self._cached_result = res
            self._cache_ts = now_mono
            return res

        if near_event:
            regime = "محايد"
            bias = 0
            reason = f"نافذة خبر عالي التأثير ({manual_time or 'قريب'}) — تجنب التذبذب"
        elif total_score >= 0.8:
            regime = "إيجابي"
            bias = 1
            reason = "معطيات اقتصادية/أخبار داعمة للاتجاه الصاعد"
        elif total_score <= -0.8:
            regime = "سلبي"
            bias = -1
            reason = "معطيات اقتصادية/أخبار ضاغطة على السوق"
        else:
            regime = "محايد"
            bias = 0
            reason = "إشارة اقتصادية غير حاسمة أو تذبذب"

        digest = hashlib.sha256(f"{regime}:{total_score:.2f}".encode()).hexdigest()[:8]
        res = {
            "regime": regime,
            "bias": bias,
            "score": round(total_score, 2),
            "reason": reason,
            "source": ",".join(sources_ok) if sources_ok else "manual_window",
            "near_high_impact_event": near_event,
            "headlines": collected_headlines[:6],
            "digest": digest,
            "updated_at": now_dt.isoformat(),
        }
        self._cached_result = res
        self._cache_ts = now_mono
        return res


class SPXSimulator:
    def __init__(self, initial_capital=100000.0):
        self.capital = initial_capital
        self.cash = initial_capital
        self.positions = 0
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
        self.highest_price = 0.0
        self.lowest_price = 0.0
        self.trailing_stop_price = 0.0
        self.trailing_active = False

        self.macro_analyzer = MacroSentimentAnalyzer(
            feed_urls=NEWS_FEED_URLS,
            tz_name=EOD_TIMEZONE,
            ttl_seconds=NEWS_CACHE_TTL_SECONDS,
            buffer_minutes=NEWS_EVENT_BUFFER_MINUTES,
        )
        self.macro_state = self.macro_analyzer.analyze(force=True)

        restored = self.load_state()
        if restored:
            logger.info("Restored SPX Simulator state from %s | Cash: $%.2f", STATE_FILE, self.cash)
        else:
            logger.info("Initialized fresh SPX Simulator with capital: $%.2f", self.capital)
            self.save_state()

        self.register_telegram_commands()
        status_note = "تم استعادة الرصيد وسجل الصفقات المحفوظة." if restored else "تم بدء جلسة جديدة."
        self.send_telegram_alert(
            "🚀 *SPX Bot Started Successfully!*\n"
            f"{status_note}\n"
            f"حالة السوق الاقتصادية: *{self.macro_state['regime']}*\n"
            f"الرصيد النقدي: *${self.cash:,.2f}* | الصفقات المسجلة: *{len(self.trade_history)}*"
        )

    def get_now_eod(self):
        try:
            return datetime.now(ZoneInfo(EOD_TIMEZONE))
        except Exception:
            return datetime.now()

    def get_today_str(self):
        return self.get_now_eod().strftime("%Y-%m-%d")

    def load_state(self):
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
            self.highest_price = float(data.get("highest_price", 0.0))
            self.lowest_price = float(data.get("lowest_price", 0.0))
            self.trailing_stop_price = float(data.get("trailing_stop_price", 0.0))
            self.trailing_active = bool(data.get("trailing_active", False))
            if data.get("macro_state"):
                self.macro_state = data["macro_state"]
            return True
        except Exception as e:
            logger.error("Failed to load state from %s: %s", STATE_FILE, e)
            return False

    def save_state(self):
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
            "highest_price": self.highest_price,
            "lowest_price": self.lowest_price,
            "trailing_stop_price": self.trailing_stop_price,
            "trailing_active": self.trailing_active,
            "macro_state": self.macro_state,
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
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands",
                json={"commands": BOT_COMMANDS},
                timeout=5,
            )
        except Exception as e:
            logger.error("Failed to register Telegram commands: %s", e)

    def fetch_derayah_spx_data(self):
        if not DERAYAH_VERIFY_SSL:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        resp = requests.get(
            f"{DERAYAH_GATEWAY_URL}/iserver/marketdata/history",
            params={"conid": SPX_CONID, "bar": DERAYAH_BAR_SIZE, "period": DERAYAH_HISTORY_PERIOD},
            verify=DERAYAH_VERIFY_SSL,
            timeout=10,
        )
        resp.raise_for_status()
        bars = resp.json().get("data", [])
        if not bars or len(bars) < 22:
            raise ValueError(f"Insufficient bars: {len(bars)}")
        return pd.DataFrame({
            "timestamp": pd.to_datetime([b["t"] for b in bars], unit="ms"),
            "open": [float(b["o"]) for b in bars],
            "high": [float(b["h"]) for b in bars],
            "low": [float(b["l"]) for b in bars],
            "close": [float(b["c"]) for b in bars],
            "volume": [float(b.get("v", 0)) for b in bars],
        })

    def fetch_spx_data(self):
        if DATA_SOURCE == "derayah":
            try:
                return self.fetch_derayah_spx_data()
            except Exception as e:
                logger.warning("Derayah fetch failed (%s); falling back to mock.", e)
        np.random.seed(int(time.time()) % 1000)
        base_price = self.current_price or 5850.0
        dates = pd.date_range(end=datetime.now(), periods=100, freq="5min")
        prices = base_price * np.cumprod(1 + np.random.normal(0.0001, 0.0012, 100))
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
        self.highest_price = 0.0
        self.lowest_price = 0.0
        self.trailing_stop_price = 0.0
        self.trailing_active = False

    def get_effective_daily_trade_cap(self, volume_ratio):
        if volume_ratio and not np.isnan(volume_ratio) and volume_ratio >= HIGH_LIQUIDITY_VOLUME_RATIO:
            return HIGH_LIQUIDITY_MAX_DAILY_TRADES
        return BASE_MAX_DAILY_TRADES

    def get_unrealized_pnl(self):
        if self.positions == 0 or self.entry_price <= 0:
            return 0.0, 0.0
        pnl_pct = (self.current_price - self.entry_price) / self.entry_price * self.positions * 100
        exposure = self.position_exposure_pct if self.position_exposure_pct > 0 else 1.0
        return self.cash * exposure * (pnl_pct / 100.0), pnl_pct

    def get_equity(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        return self.cash + unrealized_usd

    def is_daily_risk_ok(self):
        base_equity = self.daily_start_equity if self.daily_start_equity > 0 else self.capital
        day_pnl_pct = (self.get_equity() - base_equity) / base_equity * 100.0
        return day_pnl_pct > -MAX_DAILY_LOSS_PCT

    def get_control_keyboard(self):
        return {
            "inline_keyboard": [
                [{"text": "💰 الرصيد", "callback_data": "/balance"}, {"text": "📊 PnL", "callback_data": "/pnl"}],
                [{"text": "📈 الحالة", "callback_data": "/status"}, {"text": "📰 الأخبار", "callback_data": "/macro"}],
                [{"text": "🛑 إيقاف فوري", "callback_data": "/stop"}, {"text": "▶️ تشغيل", "callback_data": "/start"}],
            ]
        }

    def send_telegram_alert(self, message, reply_markup=None):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            logger.info("[Telegram Mock]: %s", message)
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": message,
                    "parse_mode": "Markdown",
                    "reply_markup": reply_markup or self.get_control_keyboard(),
                },
                timeout=5,
            )
        except Exception as e:
            logger.error("Telegram error: %s", e)

    def cmd_macro(self):
        self.macro_state = self.macro_analyzer.analyze(force=True)
        m = self.macro_state
        lines = "\n".join(f"• {h}" for h in m.get("headlines", [])) or "• لا توجد عناوين بارزة متاحة حالياً"
        return (
            "📰 *تحليل الأخبار والاتجاه الاقتصادي (SPX)*\n"
            f"حالة السوق: *{m['regime']}*\n"
            f"الدرجة: *{m['score']:+.2f}* | نافذة خبر خطير: *{'نعم' if m['near_high_impact_event'] else 'لا'}*\n"
            f"السبب: {m['reason']}\n\n"
            f"*أبرز العناوين/الأحداث:*\n{lines}"
        )

    def cmd_status(self):
        state = "نشط 🟢" if self.is_trading_active else "متوقف 🔴"
        m = self.macro_state or {}
        ind = self.last_indicators or {}
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        return (
            "📊 *حالة السوق والصفقات (SPX)*\n"
            f"حالة البوت: *{state}*\n"
            f"اتجاه الأخبار/الاقتصاد: *{m.get('regime', 'محايد')}* ({m.get('score', 0):+.2f})\n"
            f"السعر الحالي: *{self.current_price:.2f}* | RSI: *{ind.get('rsi', 0):.2f}*\n"
            f"الربح/الخسارة العائمة: *${pnl_usd:+,.2f} ({pnl_pct:+.2f}%)*"
        )

    def cmd_balance(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        return (
            "💰 *الرصيد الحالي*\n"
            f"النقد: *${self.cash:,.2f}* | القيمة: *${self.get_equity():,.2f}*\n"
            f"محقق: *${self.realized_pnl:+,.2f}* | عائم: *${unrealized_usd:+,.2f}*"
        )

    def cmd_pnl(self):
        unrealized_usd, unrealized_pct = self.get_unrealized_pnl()
        total = self.realized_pnl + unrealized_usd
        return f"📊 *PnL الكلي:* *${total:+,.2f}* (عائم: {unrealized_pct:+.2f}%)"

    def cmd_forecast(self):
        return f"📈 هدف الصفقة: *+{TAKE_PROFIT_PCT:.2f}%* | الصفقات المغلقة: *{len(self.trade_history)}*"

    def cmd_start(self):
        self.is_trading_active = True
        return "▶️ تم تفعيل التداول التلقائي."

    def cmd_stop(self):
        self.is_trading_active = False
        return "🛑 تم إيقاف التداول التلقائي."

    def handle_command(self, raw_text):
        cmd = (raw_text or "").strip().split()[0].lower().split("@")[0]
        mapping = {
            "/start": self.cmd_start,
            "/status": self.cmd_status,
            "/macro": self.cmd_macro,
            "/balance": self.cmd_balance,
            "/pnl": self.cmd_pnl,
            "/forecast": self.cmd_forecast,
            "/stop": self.cmd_stop,
        }
        fn = mapping.get(cmd)
        if fn:
            reply = fn()
            self.save_state()
            self.send_telegram_alert(reply)
            return reply
        return None

    def poll_telegram_commands(self):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            return
        params = {"timeout": 1}
        if self.last_update_id is not None:
            params["offset"] = self.last_update_id + 1
        try:
            resp = requests.get(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates", params=params, timeout=5).json()
            for upd in resp.get("result", []):
                self.last_update_id = upd["update_id"]
                if upd.get("callback_query"):
                    data = upd["callback_query"].get("data", "")
                    if data.startswith("/"):
                        self.handle_command(data)
                else:
                    txt = upd.get("message", {}).get("text", "")
                    if txt.startswith("/"):
                        self.handle_command(txt)
        except Exception as e:
            logger.error("Telegram polling error: %s", e)

    def run_strategy_cycle(self):
        if ENABLE_MACRO_FILTER:
            prev_regime = (self.macro_state or {}).get("regime")
            self.macro_state = self.macro_analyzer.analyze(force=False)
            new_regime = self.macro_state.get("regime")
            if prev_regime and prev_regime != new_regime:
                self.send_telegram_alert(
                    f"🧭 *تغير حالة السوق الاقتصادية*\n"
                    f"من *{prev_regime}* إلى *{new_regime}* ({self.macro_state.get('score', 0):+.2f})\n"
                    f"السبب: {self.macro_state.get('reason', '')}"
                )
                self.save_state()

        df = self.calculate_indicators(self.fetch_spx_data())
        latest, prev = df.iloc[-1], df.iloc[-2]
        self.current_price = float(latest["close"])
        rsi = float(latest["rsi"])
        ema9, ema21 = float(latest["ema_9"]), float(latest["ema_21"])
        macd, macd_signal = float(latest["macd"]), float(latest["macd_signal"])
        volume_ratio = float(latest["volume_ratio"]) if not np.isnan(latest["volume_ratio"]) else 1.0
        self.effective_daily_cap = self.get_effective_daily_trade_cap(volume_ratio)

        self.last_indicators = {
            "rsi": rsi, "ema_9": ema9, "ema_21": ema21,
            "macd": macd, "macd_signal": macd_signal,
            "volume_ratio": volume_ratio,
            "support": float(latest["support"]), "resistance": float(latest["resistance"]),
        }

        if not self.is_trading_active:
            return

        macro = self.macro_state or {"bias": 0, "regime": "محايد", "near_high_impact_event": False}
        if BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS and macro.get("near_high_impact_event"):
            logger.info("Skipping new entry due to high-impact news window.")
            return

        if self.positions == 0:
            if not self.is_daily_risk_ok() or self.daily_trades_count >= self.effective_daily_cap:
                return

            bull_cross = ema9 > ema21 and prev["ema_9"] <= prev["ema_21"]
            bear_cross = ema9 < ema21 and prev["ema_9"] >= prev["ema_21"]

            # Require macro alignment when macro regime is clearly bullish/bearish; allow neutral only if RSI is strict
            macro_allows_long = macro.get("bias", 0) >= 0
            macro_allows_short = macro.get("bias", 0) <= 0

            if bull_cross and macro_allows_long and RSI_LONG_MIN < rsi < RSI_LONG_MAX:
                self.positions = 1
                self.entry_price = self.current_price
                self.position_exposure_pct = BASE_POSITION_PCT
                self.daily_trades_count += 1
                self.save_state()
                self.send_telegram_alert(
                    f"🚀 *SPX BUY* عند *{self.entry_price:.2f}* | حالة السوق: *{macro.get('regime')}*"
                )
            elif bear_cross and macro_allows_short and RSI_SHORT_MIN < rsi < RSI_SHORT_MAX:
                self.positions = -1
                self.entry_price = self.current_price
                self.position_exposure_pct = BASE_POSITION_PCT
                self.daily_trades_count += 1
                self.save_state()
                self.send_telegram_alert(
                    f"📉 *SPX SHORT* عند *{self.entry_price:.2f}* | حالة السوق: *{macro.get('regime')}*"
                )
        else:
            pnl_usd, pnl_pct = self.get_unrealized_pnl()
            if pnl_pct >= TAKE_PROFIT_PCT or pnl_pct <= -STOP_LOSS_PCT:
                self.cash += pnl_usd
                self.realized_pnl += pnl_usd
                self.trade_history.append({
                    "entry": self.entry_price,
                    "exit": self.current_price,
                    "pnl_usd": pnl_usd,
                    "pnl_pct": pnl_pct,
                    "macro_regime": macro.get("regime"),
                    "closed_at": self.get_now_eod().isoformat(),
                })
                self.reset_position_tracking()
                self.save_state()
                self.send_telegram_alert(f"🔔 إغلاق صفقة: *${pnl_usd:+,.2f} ({pnl_pct:+.2f}%)*")


if __name__ == "__main__":
    bot = SPXSimulator(initial_capital=INITIAL_CAPITAL)
    for _ in range(3):
        bot.poll_telegram_commands()
        bot.run_strategy_cycle()
        time.sleep(POLL_INTERVAL_SECONDS)
