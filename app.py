import os
import io
import json
import time
import random
import threading
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify
from PIL import Image, ImageDraw, ImageFont

# ==========================================
# الإعدادات ومتغيرات البيئة (Render Env Vars)
# ==========================================
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("IrisUltraBot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

SIMULATION_MODE = os.getenv("SIMULATION_MODE", "true").lower() == "true"
DATA_SOURCE = os.getenv("DATA_SOURCE", "derayah").lower()  # derayah | mock
DERAYAH_GATEWAY_URL = os.getenv("DERAYAH_GATEWAY_URL", "").rstrip("/")
DERAYAH_VERIFY_SSL = os.getenv("DERAYAH_VERIFY_SSL", "false").lower() == "true"
SPX_CONID = os.getenv("SPX_CONID", "416904")

# منع الخمول
KEEP_ALIVE_ENABLED = os.getenv("KEEP_ALIVE_ENABLED", "true").lower() == "true"
SELF_PING_URL = (os.getenv("SELF_PING_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
KEEP_ALIVE_INTERVAL_SEC = int(os.getenv("KEEP_ALIVE_INTERVAL_SEC", "600"))

# حارس أوقات السوق (9:30 - 16:00 بتوقيت نيويورك)
ENFORCE_MARKET_HOURS = os.getenv("ENFORCE_MARKET_HOURS", "true").lower() == "true"
ALLOW_SIM_AFTER_HOURS = os.getenv("ALLOW_SIM_AFTER_HOURS", "false").lower() == "true"

# مسار حفظ الحالة الدائم
STATE_FILE = os.getenv("STATE_FILE", "bot_state.json")

# إعدادات رأس المال والمخاطر
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "100000.0"))
COMMISSION_PER_SIDE = float(os.getenv("COMMISSION_PER_SIDE", "2.50"))
SLIPPAGE_USD = float(os.getenv("SLIPPAGE_USD", "0.06"))
MOCK_MAX_STEP_POINTS = float(os.getenv("MOCK_MAX_STEP_POINTS", "1.8"))

# نمط إدارة المخاطرة: normal | trend | fed_day
RISK_PROFILE = os.getenv("RISK_PROFILE", "normal").lower()
MAX_DAILY_LOSS = float(os.getenv("MAX_DAILY_LOSS", "3000.0"))

# تقنين الصفقات والتوسع الذكي (Pyramiding)
MAX_DAILY_TRADES = int(os.getenv("MAX_DAILY_TRADES", "35"))
FED_MAX_DAILY_TRADES = int(os.getenv("FED_MAX_DAILY_TRADES", "15"))
BASE_CONTRACTS = int(os.getenv("BASE_CONTRACTS", "1"))
MAX_CONTRACTS = int(os.getenv("MAX_CONTRACTS", "6"))
SCALE_IN_TRIGGER_PCT = float(os.getenv("SCALE_IN_TRIGGER_PCT", "0.22"))
SCALE_IN_STEP_CONTRACTS = int(os.getenv("SCALE_IN_STEP_CONTRACTS", "1"))

# وضع الهيرو زيرو (آخر 10 دقائق من السوق: 15:50 - 16:00 NY)
HERO_ZERO_WINDOW_MINS = int(os.getenv("HERO_ZERO_WINDOW_MINS", "10"))
HERO_ZERO_MAX_CONTRACTS = int(os.getenv("HERO_ZERO_MAX_CONTRACTS", "4"))
HERO_ZERO_TRAIL_GAP_PCT = float(os.getenv("HERO_ZERO_TRAIL_GAP_PCT", "0.10"))
HERO_ZERO_HARD_SL_PCT = float(os.getenv("HERO_ZERO_HARD_SL_PCT", "0.35"))

# تقنين الدخول والخروج وكشف الاتجاه اللحظي
MAX_CHOP_FOR_ENTRY = float(os.getenv("MAX_CHOP_FOR_ENTRY", "3.2"))
REGIME_CHOP_CEILING = float(os.getenv("REGIME_CHOP_CEILING", "3.4"))
REGIME_MIN_EMA_SPREAD = float(os.getenv("REGIME_MIN_EMA_SPREAD", "0.35"))
SL_COOLDOWN_CYCLES = int(os.getenv("SL_COOLDOWN_CYCLES", "1"))

# مستويات الجلسة (اختيارية لتقريب منهجية المحلل)
def _opt_float(name):
    val = os.getenv(name, "").strip()
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None

PIVOT_LEVEL = _opt_float("PIVOT_LEVEL")
SUPPORT_LEVEL = _opt_float("SUPPORT_LEVEL")
RESISTANCE_LEVEL = _opt_float("RESISTANCE_LEVEL")
INVALIDATION_LEVEL = _opt_float("INVALIDATION_LEVEL")

# فلاتر الزخم والتشبع
RSI_PERIOD = int(os.getenv("RSI_PERIOD", "14"))
RSI_OVERBOUGHT = float(os.getenv("RSI_OVERBOUGHT", "72.0"))
RSI_OVERSOLD = float(os.getenv("RSI_OVERSOLD", "28.0"))
ADX_PERIOD = int(os.getenv("ADX_PERIOD", "14"))
MIN_ADX = float(os.getenv("MIN_ADX", "22.0"))

# معاملات افتراضية قبل تطبيق النمط
BASE_HARD_SL_PCT = float(os.getenv("HARD_SL_PCT", "0.28"))
BASE_SL_CONFIRM_BARS = int(os.getenv("SL_CONFIRM_BARS", "2"))
BASE_FAST_TP_PCT = float(os.getenv("FAST_TP_PCT", "0.35"))
BASE_TRAIL_STEP_PCT = float(os.getenv("TRAIL_STEP_PCT", "0.12"))
MIN_HOLD_SECONDS = int(os.getenv("MIN_HOLD_SECONDS", "60"))


NY_TZ = ZoneInfo("America/New_York")
RIYADH_TZ = ZoneInfo("Asia/Riyadh")


def is_hero_zero_window():
    now_ny = datetime.now(NY_TZ)
    if now_ny.weekday() >= 5:
        return False
    mins = now_ny.hour * 60 + now_ny.minute
    return (16 * 60 - HERO_ZERO_WINDOW_MINS) <= mins < (16 * 60)


def get_risk_params():
    hero_zero = is_hero_zero_window()
    if RISK_PROFILE == "fed_day":
        params = {
            "hard_sl_pct": max(BASE_HARD_SL_PCT, 0.45),
            "sl_confirm_bars": max(BASE_SL_CONFIRM_BARS, 3),
            "fast_tp_pct": 0.40,
            "trail_step_pct": 0.18,
            "min_adx": min(MIN_ADX, 18.0),
            "max_daily_trades": FED_MAX_DAILY_TRADES,
            "max_contracts": min(MAX_CONTRACTS, 4),
        }
    elif RISK_PROFILE == "trend":
        params = {
            "hard_sl_pct": min(BASE_HARD_SL_PCT, 0.25),
            "sl_confirm_bars": BASE_SL_CONFIRM_BARS,
            "fast_tp_pct": 0.30,
            "trail_step_pct": 0.10,
            "min_adx": max(MIN_ADX, 25.0),
            "max_daily_trades": max(MAX_DAILY_TRADES, 40),
            "max_contracts": MAX_CONTRACTS,
        }
    else:
        params = {
            "hard_sl_pct": BASE_HARD_SL_PCT,
            "sl_confirm_bars": BASE_SL_CONFIRM_BARS,
            "fast_tp_pct": BASE_FAST_TP_PCT,
            "trail_step_pct": BASE_TRAIL_STEP_PCT,
            "min_adx": MIN_ADX,
            "max_daily_trades": MAX_DAILY_TRADES,
            "max_contracts": MAX_CONTRACTS,
        }

    if hero_zero:
        params["hard_sl_pct"] = HERO_ZERO_HARD_SL_PCT
        params["fast_tp_pct"] = min(params["fast_tp_pct"], 0.18)
        params["trail_step_pct"] = HERO_ZERO_TRAIL_GAP_PCT
        params["min_adx"] = min(params["min_adx"], 18.0)
        params["max_contracts"] = min(MAX_CONTRACTS, HERO_ZERO_MAX_CONTRACTS)
    return params


app = Flask(__name__)
state_lock = threading.Lock()


# ==========================================
# إدارة الحالة الدائمة (Persistence)
# ==========================================
def default_state():
    today_ny = datetime.now(NY_TZ).strftime("%Y-%m-%d")
    return {
        "running": True,
        "daily_guard_tripped": False,
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "realized_pnl": 0.0,
        "daily_date": today_ny,
        "daily_pnl": 0.0,
        "daily_commissions": 0.0,
        "daily_trades": 0,
        "daily_wins": 0,
        "daily_losses": 0,
        "trade_history": [],
        "position": None,
        "last_spx": 5853.50,
        "prices": [],
        "live_regime": "CHOP",
        "sl_breach_count": 0,
        "cooldown_cycles": 0,
        "last_eod_sent": "",
        "data_feed_status": "no_feed_configured",
        "gateway_ok": False,
        "last_update_offset": 0,
    }


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            base = default_state()
            base.update(data)
            return base
        except Exception as e:
            logger.error(f"فشل تحميل الحالة من {STATE_FILE}: {e}")
    return default_state()


def save_state():
    try:
        folder = os.path.dirname(STATE_FILE)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = f"{STATE_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        logger.error(f"فشل حفظ الحالة في {STATE_FILE}: {e}")


state = load_state()


def check_daily_rollover():
    today_ny = datetime.now(NY_TZ).strftime("%Y-%m-%d")
    if state.get("daily_date") != today_ny:
        if state.get("daily_trades", 0) > 0 and state.get("last_eod_sent") != state.get("daily_date"):
            send_eod_report(report_date=state.get("daily_date"))
        state["daily_date"] = today_ny
        state["daily_pnl"] = 0.0
        state["daily_commissions"] = 0.0
        state["daily_trades"] = 0
        state["daily_wins"] = 0
        state["daily_losses"] = 0
        state["daily_guard_tripped"] = False
        state["cooldown_cycles"] = 0
        save_state()


# ==========================================
# التحقق من أوقات السوق وحارس الخسارة اليومي
# ==========================================
def is_market_open():
    now_ny = datetime.now(NY_TZ)
    if now_ny.weekday() >= 5:
        return False
    mins = now_ny.hour * 60 + now_ny.minute
    return (9 * 60 + 30) <= mins < (16 * 60)


def can_trade_now():
    rp = get_risk_params()
    if not state.get("running", False):
        return False
    if state.get("daily_guard_tripped", False):
        return False
    if state.get("daily_pnl", 0.0) <= -abs(MAX_DAILY_LOSS):
        state["daily_guard_tripped"] = True
        save_state()
        send_telegram_text(f"🛡️ تم تفعيل حارس الخسارة اليومي عند {state['daily_pnl']:,.2f}$ — إيقاف فتح صفقات جديدة.")
        return False
    if state.get("daily_trades", 0) >= rp["max_daily_trades"]:
        return False
    if ENFORCE_MARKET_HOURS and not is_market_open():
        if SIMULATION_MODE and ALLOW_SIM_AFTER_HOURS:
            return True
        return False
    return True


# ==========================================
# المؤشرات والفلاتر (EMA, RSI, ADX, Chop, Levels, Live Regime)
# ==========================================
def calc_ema(values, period):
    if len(values) < period:
        return values[-1] if values else 0.0
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def calc_rsi(values, period=14):
    if len(values) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(values)):
        d = values[i] - values[i - 1]
        gains.append(max(0.0, d))
        losses.append(max(0.0, -d))
    avg_g = sum(gains[-period:]) / period
    avg_l = sum(losses[-period:]) / period
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def calc_adx_proxy(values, period=14):
    if len(values) < period + 2:
        return 0.0
    moves = [abs(values[i] - values[i - 1]) for i in range(1, len(values))]
    recent = moves[-period:]
    avg_move = sum(recent) / period
    net_move = abs(values[-1] - values[-1 - period])
    if avg_move * period == 0:
        return 0.0
    efficiency = min(1.0, net_move / (avg_move * period))
    return round(efficiency * 100.0, 2)


def calc_chop_ratio(prices, window=10):
    if len(prices) < window + 1:
        return 1.0
    seg = prices[-window:]
    path = sum(abs(seg[i] - seg[i - 1]) for i in range(1, len(seg)))
    net = abs(seg[-1] - seg[0])
    if net <= 0.05:
        return 10.0
    return round(min(10.0, path / net), 2)


def detect_live_regime(prices, ema9, ema21, adx, chop, min_adx, hero_zero=False):
    """يكشف اتجاه السوق لحظياً بدون أي تحيز ثابت: BULLISH | BEARISH | CHOP"""
    if len(prices) < 25:
        return "CHOP"
    spread = ema9 - ema21
    min_spread = REGIME_MIN_EMA_SPREAD * (0.6 if hero_zero else 1.0)
    chop_limit = REGIME_CHOP_CEILING * (1.15 if hero_zero else 1.0)

    if chop > chop_limit or adx < min_adx:
        return "CHOP"
    if spread >= min_spread and prices[-1] >= ema21:
        return "BULLISH"
    if spread <= -min_spread and prices[-1] <= ema21:
        return "BEARISH"
    return "CHOP"


def passes_level_filters(spx, opt_type):
    if INVALIDATION_LEVEL is not None:
        if opt_type == "CALL" and spx <= INVALIDATION_LEVEL:
            return False
        if opt_type == "PUT" and spx >= INVALIDATION_LEVEL:
            return False
    if opt_type == "CALL" and RESISTANCE_LEVEL is not None and spx > RESISTANCE_LEVEL:
        return False
    if opt_type == "PUT" and SUPPORT_LEVEL is not None and spx < SUPPORT_LEVEL:
        return False
    if PIVOT_LEVEL is not None:
        if opt_type == "CALL" and spx < PIVOT_LEVEL - 2.0:
            return False
        if opt_type == "PUT" and spx > PIVOT_LEVEL + 2.0:
            return False
    return True


# ==========================================
# رسم بطاقة العقد (PNG Card) باستخدام Pillow
# ==========================================
def generate_trade_card(action, option_type, strike, qty, entry_price, current_price, spx_price, net_pnl, comm, note=""):
    w, h = 900, 520
    bg = (15, 23, 42)
    card_bg = (30, 41, 59)
    accent = (16, 185, 129) if net_pnl >= 0 else (239, 68, 68)
    if action == "BUY":
        accent = (59, 130, 246)

    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle([24, 24, w - 24, h - 24], radius=24, fill=card_bg, outline=accent, width=4)

    try:
        font_lg = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 38)
        font_md = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 26)
        font_sm = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 22)
    except Exception:
        font_lg = ImageFont.load_default()
        font_md = ImageFont.load_default()
        font_sm = ImageFont.load_default()

    mode_label = "SIMULATION" if SIMULATION_MODE else "LIVE"
    draw.text((55, 52), f"IRIS ULTRA SNIPER  |  {action} {option_type}", fill=accent, font=font_lg)
    draw.text((55, 108), f"Mode: {mode_label} ({RISK_PROFILE}) | SPX {strike} {option_type} x{qty}", fill=(226, 232, 240), font=font_md)

    draw.line([(55, 160), (w - 55, 160)], fill=(71, 85, 105), width=2)

    draw.text((55, 188), f"Entry Price:   ${entry_price:.2f}", fill=(241, 245, 249), font=font_md)
    draw.text((55, 232), f"Current/Exit:  ${current_price:.2f}", fill=(241, 245, 249), font=font_md)
    draw.text((55, 276), f"SPX Index:     {spx_price:.2f}", fill=(148, 163, 184), font=font_md)
    draw.text((55, 320), f"Commission:    ${comm:.2f}", fill=(148, 163, 184), font=font_md)

    pnl_sign = "+" if net_pnl >= 0 else ""
    draw.text((480, 210), "Net PnL", fill=(148, 163, 184), font=font_md)
    draw.text((480, 250), f"{pnl_sign}${net_pnl:.2f}", fill=accent, font=font_lg)

    draw.line([(55, 390), (w - 55, 390)], fill=(71, 85, 105), width=2)
    ts = datetime.now(RIYADH_TZ).strftime("%Y-%m-%d %H:%M:%S Riyadh")
    draw.text((55, 415), f"Note: {note}", fill=(203, 213, 225), font=font_sm)
    draw.text((55, 450), f"Cash: ${state['cash']:,.2f}   |   {ts}", fill=(148, 163, 184), font=font_sm)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


# ==========================================
# تيليغرام (رسائل + صور + أزرار تحكم)
# ==========================================
def get_keyboard():
    return {
        "keyboard": [
            [{"text": "💰 الرصيد"}, {"text": "📊 الأرباح/الخسائر"}],
            [{"text": "📈 الحالة"}, {"text": "🌙 ملخص اليوم"}],
            [{"text": "▶️ تشغيل"}, {"text": "🛑 إيقاف الكل"}],
        ],
        "resize_keyboard": True,
    }


def send_telegram_text(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.info(f"[TG TEXT] {text}")
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        r = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "reply_markup": get_keyboard()},
            timeout=10,
        )
        if r.status_code != 200:
            logger.error(f"Telegram sendMessage HTTP {r.status_code}: {r.text}")
    except Exception as e:
        logger.error(f"Telegram sendMessage error: {e}")


def send_telegram_photo(png_buf, caption):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.info(f"[TG PHOTO] {caption}")
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
        files = {"photo": ("trade_card.png", png_buf.getvalue(), "image/png")}
        data = {
            "chat_id": TELEGRAM_CHAT_ID,
            "caption": caption,
            "reply_markup": json.dumps(get_keyboard()),
        }
        r = requests.post(url, data=data, files=files, timeout=15)
        if r.status_code != 200:
            logger.error(f"Telegram sendPhoto HTTP {r.status_code}: {r.text}")
    except Exception as e:
        logger.error(f"Telegram sendPhoto error: {e}")


def send_eod_report(report_date=None):
    rp = get_risk_params()
    if report_date is None:
        report_date = state.get("daily_date", datetime.now(NY_TZ).strftime("%Y-%m-%d"))
    trades = state.get("daily_trades", 0)
    wins = state.get("daily_wins", 0)
    losses = state.get("daily_losses", 0)
    win_rate = (wins / trades * 100.0) if trades > 0 else 0.0
    dpnl = state.get("daily_pnl", 0.0)
    comm = state.get("daily_commissions", 0.0)
    sign = "+" if dpnl >= 0 else ""

    msg = (
        f"🌙 ملخص اليوم ({report_date})\n"
        f"━━━━━━━━━━━━━━\n"
        f"📌 صفقات اليوم: {trades}/{rp['max_daily_trades']} (ربح: {wins} | خسارة: {losses})\n"
        f"🎯 نسبة النجاح: {win_rate:.1f}%\n"
        f"💵 صافي اليوم: {sign}${dpnl:,.2f}\n"
        f"🧾 العمولات: ${comm:,.2f}\n"
        f"💰 الرصيد النقدي (Cash): ${state['cash']:,.2f}\n"
        f"🛡️ النمط: {RISK_PROFILE} | الاتجاه اللحظي: {state.get('live_regime', 'CHOP')}\n"
        f"حارس اليوم: {'مفعّل' if state.get('daily_guard_tripped') else 'آمن'}\n"
        f"مصدر السعر: {state['data_feed_status']}"
    )
    send_telegram_text(msg)
    state["last_eod_sent"] = report_date
    save_state()


# ==========================================
# جلب سعر SPX
# ==========================================
def fetch_spx_price():
    if DATA_SOURCE == "derayah" and DERAYAH_GATEWAY_URL and "localhost" not in DERAYAH_GATEWAY_URL:
        try:
            url = f"{DERAYAH_GATEWAY_URL}/iserver/marketdata/snapshot"
            r = requests.get(
                url,
                params={"conids": SPX_CONID, "fields": "31"},
                verify=DERAYAH_VERIFY_SSL,
                timeout=6,
            )
            if r.status_code == 200:
                arr = r.json()
                if isinstance(arr, list) and arr and "31" in arr[0]:
                    price = float(str(arr[0]["31"]).replace("C", "").replace("H", ""))
                    state["gateway_ok"] = True
                    state["data_feed_status"] = "derayah_live"
                    return price
            state["gateway_ok"] = False
            state["data_feed_status"] = f"gateway_http_{r.status_code}"
        except Exception:
            state["gateway_ok"] = False
            state["data_feed_status"] = "gateway_unreachable"
    else:
        state["gateway_ok"] = False
        state["data_feed_status"] = "no_feed_configured"

    step = random.uniform(-MOCK_MAX_STEP_POINTS, MOCK_MAX_STEP_POINTS)
    return round(max(1000.0, state["last_spx"] + step), 2)


def calc_unrealized_pnl(pos, current_opt_price):
    qty = pos["qty"]
    entry = pos["entry_price"]
    exit_est = max(0.05, current_opt_price - SLIPPAGE_USD)
    gross = (current_opt_price - entry) * 100.0 * qty
    round_comm = COMMISSION_PER_SIDE * 2 * qty
    net = (exit_est - entry) * 100.0 * qty - round_comm
    return round(gross, 2), round(net, 2), round(round_comm, 2)


# ==========================================
# حلقة التداول الرئيسية (تحليل لحظي + Pyramiding + Hero Zero)
# ==========================================
def trading_loop():
    while True:
        try:
            rp = get_risk_params()
            hero_zero = is_hero_zero_window()
            mode_tag = "HERO_ZERO" if hero_zero else RISK_PROFILE

            with state_lock:
                check_daily_rollover()
                spx = fetch_spx_price()
                state["last_spx"] = spx
                state["prices"].append(spx)
                if len(state["prices"]) > 120:
                    state["prices"] = state["prices"][-120:]

                chop = calc_chop_ratio(state["prices"], window=10)
                ema9 = calc_ema(state["prices"], 9)
                ema21 = calc_ema(state["prices"], 21)
                rsi = calc_rsi(state["prices"], RSI_PERIOD)
                adx = calc_adx_proxy(state["prices"], ADX_PERIOD)

                prev_regime = state.get("live_regime", "CHOP")
                regime = detect_live_regime(state["prices"], ema9, ema21, adx, chop, rp["min_adx"], hero_zero)
                state["live_regime"] = regime
                if regime != prev_regime and len(state["prices"]) >= 25:
                    logger.info(f"Live regime shift: {prev_regime} -> {regime} (ADX={adx}, Chop={chop})")

                pos = state["position"]

                if pos is not None:
                    delta_spx = spx - pos["entry_spx"]
                    if pos["type"] == "PUT":
                        delta_spx = -delta_spx
                    multiplier = 0.65 if hero_zero else 0.45
                    cur_opt = round(max(0.10, pos["entry_price"] + delta_spx * multiplier), 2)
                    pos["current_price"] = cur_opt
                    pos["peak_price"] = max(pos.get("peak_price", cur_opt), cur_opt)

                    _, net, round_comm = calc_unrealized_pnl(pos, cur_opt)
                    pct = (cur_opt - pos["entry_price"]) / pos["entry_price"]
                    peak_gain_pct = (pos["peak_price"] - pos["entry_price"]) / pos["entry_price"]
                    held_sec = time.time() - pos["entry_ts"]

                    # تعزيز ذكي (Pyramiding) فقط عندما يبقى الاتجاه اللحظي موافقاً للعقد
                    regime_matches_pos = (pos["type"] == "CALL" and regime == "BULLISH") or (
                        pos["type"] == "PUT" and regime == "BEARISH"
                    )
                    scale_step = pos.get("scale_step", 1)
                    max_qty = rp["max_contracts"]
                    scale_trigger = (SCALE_IN_TRIGGER_PCT * 0.65) if hero_zero else SCALE_IN_TRIGGER_PCT
                    if (
                        regime_matches_pos
                        and pos["qty"] < max_qty
                        and chop <= (MAX_CHOP_FOR_ENTRY if hero_zero else 2.8)
                        and pct >= scale_trigger * scale_step
                        and not state.get("daily_guard_tripped", False)
                    ):
                        add_qty = min(SCALE_IN_STEP_CONTRACTS, max_qty - pos["qty"])
                        if add_qty > 0:
                            old_qty = pos["qty"]
                            new_qty = old_qty + add_qty
                            pos["entry_price"] = round(
                                ((pos["entry_price"] * old_qty) + (cur_opt * add_qty)) / new_qty, 2
                            )
                            pos["qty"] = new_qty
                            pos["scale_step"] = scale_step + 1
                            pos["entry_spx"] = spx
                            pos["stop_price"] = max(pos.get("stop_price", 0.0), round(pos["entry_price"] * 0.94, 2))
                            pos["trailing_active"] = True
                            save_state()
                            send_telegram_text(
                                f"➕ تعزيز ({mode_tag} | {regime}) {pos['type']} {pos['strike']}\n"
                                f"الكمية: {old_qty} → {new_qty} | متوسط: ${pos['entry_price']:.2f}"
                            )

                    # ملاحقة القمة
                    trail_start = 0.12 if hero_zero else 0.20
                    trail_gap = rp["trail_step_pct"] if hero_zero else max(rp["trail_step_pct"], 0.14)
                    if peak_gain_pct >= trail_start or pct >= rp["fast_tp_pct"]:
                        pos["trailing_active"] = True
                        new_stop = round(pos["peak_price"] * (1.0 - trail_gap), 2)
                        if new_stop > pos.get("stop_price", 0.0):
                            pos["stop_price"] = new_stop

                    close_reason = None
                    min_hold = 15 if hero_zero else MIN_HOLD_SECONDS
                    if pos.get("trailing_active") and cur_opt <= pos.get("stop_price", 0.0):
                        close_reason = f"TRAILING ({mode_tag})"
                    elif pct <= -rp["hard_sl_pct"] and held_sec >= min_hold:
                        state["sl_breach_count"] = state.get("sl_breach_count", 0) + 1
                        needed_bars = 1 if hero_zero else rp["sl_confirm_bars"]
                        if state["sl_breach_count"] >= needed_bars:
                            close_reason = f"HARD SL ({mode_tag})"
                    else:
                        state["sl_breach_count"] = 0

                    if close_reason:
                        state["cash"] = round(state["cash"] + net, 2)
                        state["realized_pnl"] = round(state["realized_pnl"] + net, 2)
                        state["daily_pnl"] = round(state["daily_pnl"] + net, 2)
                        state["daily_commissions"] = round(state["daily_commissions"] + round_comm, 2)
                        state["daily_trades"] += 1
                        if net >= 0:
                            state["daily_wins"] += 1
                        else:
                            state["daily_losses"] += 1
                            if "HARD SL" in close_reason:
                                state["cooldown_cycles"] = SL_COOLDOWN_CYCLES

                        state["trade_history"].append({
                            "date": state["daily_date"],
                            "type": pos["type"],
                            "strike": pos["strike"],
                            "qty": pos["qty"],
                            "entry": pos["entry_price"],
                            "exit": cur_opt,
                            "net_pnl": net,
                            "comm": round_comm,
                            "reason": close_reason,
                        })
                        if len(state["trade_history"]) > 200:
                            state["trade_history"] = state["trade_history"][-200:]

                        card = generate_trade_card(
                            "SELL", pos["type"], pos["strike"], pos["qty"],
                            pos["entry_price"], cur_opt, spx, net, round_comm,
                            note=close_reason,
                        )
                        sign = "+" if net >= 0 else ""
                        caption = (
                            f"🔔 SELL {pos['type']} ({pos['strike']}) x{pos['qty']} | {close_reason}\n"
                            f"Entry: ${pos['entry_price']:.2f} → Exit: ${cur_opt:.2f}\n"
                            f"Net PnL: {sign}${net:.2f} | Comm: ${round_comm:.2f}\n"
                            f"Cash: ${state['cash']:,.2f}"
                        )
                        send_telegram_photo(card, caption)
                        state["position"] = None
                        state["sl_breach_count"] = 0
                        save_state()

                elif can_trade_now() and len(state["prices"]) >= 25:
                    if state.get("cooldown_cycles", 0) > 0:
                        state["cooldown_cycles"] -= 1
                        save_state()
                    elif regime in ("BULLISH", "BEARISH"):
                        prev_spx = state["prices"][-2]
                        diff = abs(spx - prev_spx)
                        opt_type = "CALL" if regime == "BULLISH" else "PUT"
                        rsi_ok = (opt_type == "CALL" and rsi < RSI_OVERBOUGHT) or (opt_type == "PUT" and rsi > RSI_OVERSOLD)

                        min_diff = 0.25 if hero_zero else 0.45
                        min_ema_gap = 0.20 if hero_zero else 0.35

                        if (
                            chop <= MAX_CHOP_FOR_ENTRY
                            and diff >= min_diff
                            and abs(ema9 - ema21) >= min_ema_gap
                            and adx >= rp["min_adx"]
                            and rsi_ok
                            and passes_level_filters(spx, opt_type)
                        ):
                            strike = int(round(spx))
                            entry_price = 1.65 if hero_zero else 2.40
                            qty = max(1, min(BASE_CONTRACTS, rp["max_contracts"]))
                            state["position"] = {
                                "type": opt_type,
                                "strike": strike,
                                "qty": qty,
                                "scale_step": 1,
                                "entry_price": entry_price,
                                "current_price": entry_price,
                                "peak_price": entry_price,
                                "stop_price": round(entry_price * (1.0 - rp["hard_sl_pct"]), 2),
                                "trailing_active": False,
                                "entry_spx": spx,
                                "entry_ts": time.time(),
                            }
                            state["sl_breach_count"] = 0
                            save_state()

                            card = generate_trade_card(
                                "BUY", opt_type, strike, qty,
                                entry_price, entry_price, spx, 0.0, COMMISSION_PER_SIDE * qty,
                                note=f"{mode_tag} | {regime} | RSI {rsi} | ADX {adx} | Chop {chop}",
                            )
                            mode_txt = "محاكاة" if SIMULATION_MODE else "حقيقي"
                            caption = (
                                f"🚀 SPX {opt_type} BUY ({mode_txt} - {mode_tag})\n"
                                f"العقد: {opt_type} {strike} x{qty} | الاتجاه اللحظي: {regime}\n"
                                f"RSI: {rsi} | ADX: {adx} | سعر الدخول: ${entry_price:.2f} | SPX: {spx:.2f}"
                            )
                            send_telegram_photo(card, caption)

                save_state()
        except Exception as e:
            logger.error(f"Trading loop error: {e}")
        time.sleep(15)


# ==========================================
# استقبال أوامر وأزرار تيليغرام (Polling)
# ==========================================
def telegram_polling_loop():
    if not TELEGRAM_BOT_TOKEN:
        logger.warning("TELEGRAM_BOT_TOKEN is missing; polling disabled.")
        return

    try:
        r = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/deleteWebhook",
            params={"drop_pending_updates": False},
            timeout=10,
        )
        logger.info(f"deleteWebhook response: {r.status_code} {r.text}")
    except Exception as e:
        logger.error(f"deleteWebhook error: {e}")

    logger.info("Telegram polling started.")

    while True:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
            r = requests.get(
                url,
                params={"offset": state.get("last_update_offset", 0) + 1, "timeout": 20},
                timeout=25,
            )
            if r.status_code != 200:
                logger.error(f"Telegram getUpdates HTTP {r.status_code}: {r.text}")
                time.sleep(5)
                continue

            data = r.json()
            if not data.get("ok", False):
                logger.error(f"Telegram getUpdates not ok: {data}")
                time.sleep(5)
                continue

            for upd in data.get("result", []):
                upd_id = upd["update_id"]
                with state_lock:
                    state["last_update_offset"] = upd_id
                    msg = upd.get("message") or upd.get("edited_message") or {}
                    chat_id = str(msg.get("chat", {}).get("id", ""))
                    text = (msg.get("text") or "").strip()

                    if TELEGRAM_CHAT_ID and chat_id and chat_id != TELEGRAM_CHAT_ID:
                        logger.warning(f"Ignored message from unauthorized chat_id={chat_id}")
                        save_state()
                        continue

                    if text in ("💰 الرصيد", "/balance"):
                        sign = "+" if state["realized_pnl"] >= 0 else ""
                        send_telegram_text(
                            f"💰 الرصيد الحالي للحساب\n"
                            f"رأس المال المبدئي: ${state['initial_capital']:,.2f}\n"
                            f"الرصيد النقدي (Cash): ${state['cash']:,.2f}\n"
                            f"الأرباح المحققة الكلية: {sign}${state['realized_pnl']:,.2f}\n"
                            f"صافي اليوم ({state['daily_date']}): ${state['daily_pnl']:,.2f}"
                        )
                    elif text in ("📊 الأرباح/الخسائر", "/pnl"):
                        pos = state["position"]
                        unr_txt = "لا توجد صفقة مفتوحة"
                        if pos:
                            gross, net, _ = calc_unrealized_pnl(pos, pos["current_price"])
                            unr_txt = f"قبل الخصم: ${gross:+.2f} | صافي بعد العمولة/الانزلاق: ${net:+.2f}"
                        send_telegram_text(
                            f"📊 الأرباح والخسائر (PnL)\n"
                            f"المحققة الكلية: ${state['realized_pnl']:+,.2f}\n"
                            f"العائمة الآن: {unr_txt}"
                        )
                    elif text in ("📈 الحالة", "/status"):
                        rp = get_risk_params()
                        hero_txt = "مفعّل ⚡" if is_hero_zero_window() else "غير مفعّل"
                        mkt = "مفتوح ✅" if is_market_open() else "مغلق 🌙"
                        run = "نشط 🟢" if state["running"] else "متوقف 🔴"
                        guard = "مفعّل 🛡️" if state.get("daily_guard_tripped") else "آمن"
                        pos = state["position"]
                        pos_txt = "لا توجد صفقة مفتوحة"
                        if pos:
                            gross, net, _ = calc_unrealized_pnl(pos, pos["current_price"])
                            pos_txt = (
                                f"{pos['type']} {pos['strike']} (x{pos['qty']}) | "
                                f"الدخول: ${pos['entry_price']:.2f} | الحالي: ${pos['current_price']:.2f}\n"
                                f"الربح الخام: ${gross:+.2f} | الصافي التقديري: ${net:+.2f}"
                            )
                        send_telegram_text(
                            f"📈 حالة البوت\n"
                            f"الحالة: {run} | السوق: {mkt}\n"
                            f"النمط: {RISK_PROFILE} | الاتجاه اللحظي: {state.get('live_regime', 'CHOP')}\n"
                            f"هيرو زيرو: {hero_txt} | حارس اليوم: {guard}\n"
                            f"SPX: {state['last_spx']:.2f} | مصدر السعر: {state['data_feed_status']}\n"
                            f"صفقات اليوم: {state['daily_trades']}/{rp['max_daily_trades']} (صافي: ${state['daily_pnl']:+.2f})\n"
                            f"العقد: {pos_txt}"
                        )
                    elif text in ("🌙 ملخص اليوم", "/eod"):
                        send_eod_report()
                    elif text in ("▶️ تشغيل", "/start"):
                        state["running"] = True
                        state["daily_guard_tripped"] = False
                        state["cooldown_cycles"] = 0
                        save_state()
                        send_telegram_text("▶️ تم تشغيل البوت وتصفير حارس اليوم والتهدئة.")
                    elif text in ("🛑 إيقاف الكل", "/stop"):
                        state["running"] = False
                        save_state()
                        send_telegram_text("🛑 تم إيقاف فتح الصفقات الجديدة.")
                    save_state()
        except Exception as e:
            logger.error(f"Telegram polling error: {e}")
            time.sleep(3)
        time.sleep(2)


# ==========================================
# إبقاء الخدمة مستيقظة (Keep-Alive Loop)
# ==========================================
def keep_alive_loop():
    if not KEEP_ALIVE_ENABLED or not SELF_PING_URL:
        return
    ping_url = f"{SELF_PING_URL}/health"
    time.sleep(30)
    while True:
        try:
            r = requests.get(ping_url, timeout=10)
            logger.debug(f"Keep-alive ping {ping_url} -> {r.status_code}")
        except Exception as e:
            logger.warning(f"Keep-alive ping failed: {e}")
        time.sleep(max(60, KEEP_ALIVE_INTERVAL_SEC))


# ==========================================
# نقاط نهاية الويب (Render Health & Status)
# ==========================================
@app.route("/")
def index():
    return jsonify({
        "service": "Iris Ultra Sniper Bot",
        "ok": True,
        "running": state["running"],
        "risk_profile": RISK_PROFILE,
        "live_regime": state.get("live_regime", "CHOP"),
        "hero_zero_window": is_hero_zero_window(),
        "market_open": is_market_open(),
        "endpoints": ["/", "/health", "/status"],
    })


@app.route("/health")
def health():
    return jsonify({"ok": True, "running": state["running"], "market_open": is_market_open()})


@app.route("/status")
def status():
    rp = get_risk_params()
    return jsonify({
        "running": state["running"],
        "risk_profile": RISK_PROFILE,
        "live_regime": state.get("live_regime", "CHOP"),
        "hero_zero_window": is_hero_zero_window(),
        "daily_guard_tripped": state.get("daily_guard_tripped", False),
        "simulation_mode": SIMULATION_MODE,
        "market_open": is_market_open(),
        "data_feed_status": state["data_feed_status"],
        "gateway_ok": state["gateway_ok"],
        "cash": state["cash"],
        "daily_date": state["daily_date"],
        "daily_pnl": state["daily_pnl"],
        "daily_trades": state["daily_trades"],
        "max_daily_trades": rp["max_daily_trades"],
        "has_open_position": state["position"] is not None,
    })


# تشغيل الخيوط في الخلفية
threading.Thread(target=trading_loop, daemon=True).start()
threading.Thread(target=telegram_polling_loop, daemon=True).start()
threading.Thread(target=keep_alive_loop, daemon=True).start()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
