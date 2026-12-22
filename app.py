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

# منع الخمول (اختياري؛ الأفضل دمجه مع UptimeRobot كل 5 دقائق)
KEEP_ALIVE_ENABLED = os.getenv("KEEP_ALIVE_ENABLED", "true").lower() == "true"
SELF_PING_URL = (os.getenv("SELF_PING_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
KEEP_ALIVE_INTERVAL_SEC = int(os.getenv("KEEP_ALIVE_INTERVAL_SEC", "600"))

# حارس أوقات السوق (9:30 - 16:00 بتوقيت نيويورك)
ENFORCE_MARKET_HOURS = os.getenv("ENFORCE_MARKET_HOURS", "true").lower() == "true"
ALLOW_SIM_AFTER_HOURS = os.getenv("ALLOW_SIM_AFTER_HOURS", "false").lower() == "true"

# مسار حفظ الحالة الدائم (يفضّل ربط Render Disk على /data)
STATE_FILE = os.getenv("STATE_FILE", "bot_state.json")

# إعدادات رأس المال والمخاطر
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "100000.0"))
COMMISSION_PER_SIDE = float(os.getenv("COMMISSION_PER_SIDE", "2.50"))  # $2.50 دخول + $2.50 خروج = $5
SLIPPAGE_USD = float(os.getenv("SLIPPAGE_USD", "0.06"))
MOCK_MAX_STEP_POINTS = float(os.getenv("MOCK_MAX_STEP_POINTS", "1.8"))

# استراتيجية القنص والوقف
HARD_SL_PCT = float(os.getenv("HARD_SL_PCT", "0.28"))        # -28%
SL_CONFIRM_BARS = int(os.getenv("SL_CONFIRM_BARS", "2"))     # تأكيد الوقف بـ 2 قراءات/شموع
FAST_TP_PCT = float(os.getenv("FAST_TP_PCT", "0.35"))        # تفعيل الوقف المتحرك عند +35%
TRAIL_STEP_PCT = float(os.getenv("TRAIL_STEP_PCT", "0.12"))  # مسافة ملاحقة الربح 12%
MIN_HOLD_SECONDS = int(os.getenv("MIN_HOLD_SECONDS", "60"))

NY_TZ = ZoneInfo("America/New_York")
RIYADH_TZ = ZoneInfo("Asia/Riyadh")

app = Flask(__name__)
state_lock = threading.Lock()


# ==========================================
# إدارة الحالة الدائمة (Persistence)
# ==========================================
def default_state():
    today_ny = datetime.now(NY_TZ).strftime("%Y-%m-%d")
    return {
        "running": True,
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
        "sl_breach_count": 0,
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
        save_state()


# ==========================================
# التحقق من أوقات السوق (SPX Regular Hours)
# ==========================================
def is_market_open():
    now_ny = datetime.now(NY_TZ)
    if now_ny.weekday() >= 5:
        return False
    mins = now_ny.hour * 60 + now_ny.minute
    return (9 * 60 + 30) <= mins < (16 * 60)


def can_trade_now():
    if not state.get("running", False):
        return False
    if ENFORCE_MARKET_HOURS and not is_market_open():
        if SIMULATION_MODE and ALLOW_SIM_AFTER_HOURS:
            return True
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
    draw.text((55, 108), f"Mode: {mode_label}   |   Contract: SPX {strike} {option_type} x{qty}", fill=(226, 232, 240), font=font_md)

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
        f"📌 صفقات اليوم: {trades} (ربح: {wins} | خسارة: {losses})\n"
        f"🎯 نسبة النجاح: {win_rate:.1f}%\n"
        f"💵 صافي اليوم: {sign}${dpnl:,.2f}\n"
        f"🧾 العمولات: ${comm:,.2f}\n"
        f"💰 الرصيد النقدي (Cash): ${state['cash']:,.2f}\n"
        f"━━━━━━━━━━━━━━\n"
        f"مصدر السعر: {state['data_feed_status']}"
    )
    send_telegram_text(msg)
    state["last_eod_sent"] = report_date
    save_state()


# ==========================================
# جلب سعر SPX (دراية/IBKR Gateway أو محاكاة مقيّدة)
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


def calc_ema(values, period):
    if len(values) < period:
        return values[-1] if values else 0.0
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def calc_unrealized_pnl(pos, current_opt_price):
    qty = pos["qty"]
    entry = pos["entry_price"]
    exit_est = max(0.05, current_opt_price - SLIPPAGE_USD)
    gross = (current_opt_price - entry) * 100.0 * qty
    round_comm = COMMISSION_PER_SIDE * 2 * qty
    net = (exit_est - entry) * 100.0 * qty - round_comm
    return round(gross, 2), round(net, 2), round(round_comm, 2)


# ==========================================
# حلقة التداول الرئيسية (Sniper Loop)
# ==========================================
def trading_loop():
    while True:
        try:
            with state_lock:
                check_daily_rollover()
                spx = fetch_spx_price()
                state["last_spx"] = spx
                state["prices"].append(spx)
                if len(state["prices"]) > 120:
                    state["prices"] = state["prices"][-120:]

                pos = state["position"]

                if pos is not None:
                    delta_spx = spx - pos["entry_spx"]
                    if pos["type"] == "PUT":
                        delta_spx = -delta_spx
                    cur_opt = round(max(0.10, pos["entry_price"] + delta_spx * 0.45), 2)
                    pos["current_price"] = cur_opt
                    if cur_opt > pos.get("peak_price", cur_opt):
                        pos["peak_price"] = cur_opt

                    _, net, round_comm = calc_unrealized_pnl(pos, cur_opt)
                    pct = (cur_opt - pos["entry_price"]) / pos["entry_price"]
                    held_sec = time.time() - pos["entry_ts"]

                    if pct >= FAST_TP_PCT:
                        pos["trailing_active"] = True
                        new_stop = round(pos["peak_price"] * (1.0 - TRAIL_STEP_PCT), 2)
                        if new_stop > pos.get("stop_price", 0.0):
                            pos["stop_price"] = new_stop

                    close_reason = None
                    if pos.get("trailing_active") and cur_opt <= pos.get("stop_price", 0.0):
                        close_reason = "TRAILING TP/SL"
                    elif pct <= -HARD_SL_PCT and held_sec >= MIN_HOLD_SECONDS:
                        state["sl_breach_count"] = state.get("sl_breach_count", 0) + 1
                        if state["sl_breach_count"] >= SL_CONFIRM_BARS:
                            close_reason = "HARD SL (Confirmed)"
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

                        state["trade_history"].append({
                            "date": state["daily_date"],
                            "type": pos["type"],
                            "strike": pos["strike"],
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
                            f"🔔 SELL {pos['type']} ({pos['strike']}) | {close_reason}\n"
                            f"Entry: ${pos['entry_price']:.2f} → Exit: ${cur_opt:.2f}\n"
                            f"Net PnL: {sign}${net:.2f} | Comm: ${round_comm:.2f}\n"
                            f"Cash: ${state['cash']:,.2f}"
                        )
                        send_telegram_photo(card, caption)
                        state["position"] = None
                        state["sl_breach_count"] = 0
                        save_state()

                elif can_trade_now() and len(state["prices"]) >= 25:
                    ema9 = calc_ema(state["prices"], 9)
                    ema21 = calc_ema(state["prices"], 21)
                    prev_spx = state["prices"][-2]
                    diff = abs(spx - prev_spx)

                    if diff >= 0.45 and abs(ema9 - ema21) >= 0.35:
                        opt_type = "CALL" if ema9 > ema21 else "PUT"
                        strike = int(round(spx))
                        entry_price = 2.40
                        qty = 1
                        state["position"] = {
                            "type": opt_type,
                            "strike": strike,
                            "qty": qty,
                            "entry_price": entry_price,
                            "current_price": entry_price,
                            "peak_price": entry_price,
                            "stop_price": round(entry_price * (1.0 - HARD_SL_PCT), 2),
                            "trailing_active": False,
                            "entry_spx": spx,
                            "entry_ts": time.time(),
                        }
                        state["sl_breach_count"] = 0
                        save_state()

                        card = generate_trade_card(
                            "BUY", opt_type, strike, qty,
                            entry_price, entry_price, spx, 0.0, COMMISSION_PER_SIDE,
                            note="EMA 9/21 Momentum Sniper",
                        )
                        mode_txt = "محاكاة" if SIMULATION_MODE else "حقيقي"
                        caption = (
                            f"🚀 SPX {opt_type} BUY ({mode_txt})\n"
                            f"العقد: {opt_type} {strike} | الكمية: {qty}\n"
                            f"سعر الدخول: ${entry_price:.2f} | SPX: {spx:.2f}"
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
                        mkt = "مفتوح ✅" if is_market_open() else "مغلق 🌙"
                        run = "نشط 🟢" if state["running"] else "متوقف 🔴"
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
                            f"SPX: {state['last_spx']:.2f}\n"
                            f"مصدر السعر: {state['data_feed_status']}\n"
                            f"صفقات اليوم: {state['daily_trades']} (صافي: ${state['daily_pnl']:+.2f})\n"
                            f"العقد: {pos_txt}"
                        )
                    elif text in ("🌙 ملخص اليوم", "/eod"):
                        send_eod_report()
                    elif text in ("▶️ تشغيل", "/start"):
                        state["running"] = True
                        save_state()
                        send_telegram_text("▶️ تم تشغيل البوت بنجاح.")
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
        "market_open": is_market_open(),
        "endpoints": ["/", "/health", "/status"],
    })


@app.route("/health")
def health():
    return jsonify({"ok": True, "running": state["running"], "market_open": is_market_open()})


@app.route("/status")
def status():
    return jsonify({
        "running": state["running"],
        "simulation_mode": SIMULATION_MODE,
        "market_open": is_market_open(),
        "data_feed_status": state["data_feed_status"],
        "gateway_ok": state["gateway_ok"],
        "cash": state["cash"],
        "daily_date": state["daily_date"],
        "daily_pnl": state["daily_pnl"],
        "daily_trades": state["daily_trades"],
        "has_open_position": state["position"] is not None,
    })


# تشغيل الخيوط في الخلفية
threading.Thread(target=trading_loop, daemon=True).start()
threading.Thread(target=telegram_polling_loop, daemon=True).start()
threading.Thread(target=keep_alive_loop, daemon=True).start()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
