# -*- coding: utf-8 -*-
"""
SPX Momentum & Liquidity Trading Bot (Simulation Mode)
Standalone Render Web Service + Fast Telegram + Trade Cards (Green/Red) + Market Hours Guard
"""
import os
import io
import json
import time
import hashlib
import logging
import tempfile
import threading
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
from flask import Flask, jsonify

try:
    from PIL import Image, ImageDraw, ImageFont
    HAS_PIL = True
except Exception:
    HAS_PIL = False

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("SPXMomentumBot")

# --- Currency & Commission Constants ---
USD_TO_SAR = float(os.getenv("USD_TO_SAR", "3.75"))
COMMISSION_RATE = float(os.getenv("COMMISSION_RATE", "0.05"))

# --- Paths & Timezone ---
STATE_FILE = os.getenv("STATE_FILE", "/tmp/spx_bot_state.json")
EOD_TIMEZONE = os.getenv("EOD_TIMEZONE", "Asia/Riyadh")
BOT_BRAND_NAME = os.getenv("BOT_BRAND_NAME", "Iris Ultra bot")
ARABIC_FONT_PATH = os.getenv("ARABIC_FONT_PATH", "")

# --- Telegram ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")

# --- Keep-Alive (Optional) ---
KEEPALIVE_PING_URL = os.getenv("KEEPALIVE_PING_URL", "").strip()
KEEPALIVE_INTERVAL_SECONDS = int(os.getenv("KEEPALIVE_INTERVAL_SECONDS", "240"))

# --- Capital & Strategy (Realistic / Derayah-like defaults) ---
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "10000.0"))
MOCK_INITIAL_SPX = float(os.getenv("MOCK_INITIAL_SPX", "6200.0"))
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "0.75"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.75"))
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "8"))

# --- Options Contract Sizing (Dynamic Per-Trade Derayah-like Pricing) ---
OPTION_CONTRACT_MIN = float(os.getenv("OPTION_CONTRACT_MIN", "1.80"))
OPTION_CONTRACT_MAX = float(os.getenv("OPTION_CONTRACT_MAX", "3.40"))
OPTION_CONTRACTS = int(os.getenv("OPTION_CONTRACTS", "1"))
OPTION_MULTIPLIER = float(os.getenv("OPTION_MULTIPLIER", "100.0"))
OPTION_LEVERAGE = float(os.getenv("OPTION_LEVERAGE", "18.0"))
EXIT_TARGET_CONTRACT_PCT = float(os.getenv("EXIT_TARGET_CONTRACT_PCT", "25.0"))
EXIT_STOP_CONTRACT_PCT = float(os.getenv("EXIT_STOP_CONTRACT_PCT", "22.0"))

# --- Multi-Contract Scaling (Pyramid on confirmed trend) ---
ENABLE_MULTI_CONTRACT_SCALING = os.getenv("ENABLE_MULTI_CONTRACT_SCALING", "true").lower() == "true"
MAX_TOTAL_CONTRACTS = int(os.getenv("MAX_TOTAL_CONTRACTS", "5"))
PYRAMID_STEP_1_PCT = float(os.getenv("PYRAMID_STEP_1_PCT", "0.40"))   # +0.40% تحرك لصالح الصفقة
PYRAMID_STEP_1_ADD = int(os.getenv("PYRAMID_STEP_1_ADD", "1"))
PYRAMID_STEP_2_PCT = float(os.getenv("PYRAMID_STEP_2_PCT", "0.90"))   # +0.90% تحرك لصالح الصفقة
PYRAMID_STEP_2_ADD = int(os.getenv("PYRAMID_STEP_2_ADD", "2"))

# --- Market Hours & Direction Guards ---
MARKET_HOURS_ONLY = os.getenv("MARKET_HOURS_ONLY", "true").lower() == "true"
DIRECTION_MODE = os.getenv("DIRECTION_MODE", "long_only").lower()  # "long_only" | "both" | "short_only"
REQUIRE_TREND_BIAS = os.getenv("REQUIRE_TREND_BIAS", "false").lower() == "true"
MIN_EMA_SPREAD_PCT = float(os.getenv("MIN_EMA_SPREAD_PCT", "0.03"))
TRADE_COOLDOWN_SECONDS = int(os.getenv("TRADE_COOLDOWN_SECONDS", "180"))

RSI_LONG_MIN = float(os.getenv("RSI_LONG_MIN", "38.0"))
RSI_LONG_MAX = float(os.getenv("RSI_LONG_MAX", "78.0"))
RSI_SHORT_MIN = float(os.getenv("RSI_SHORT_MIN", "22.0"))
RSI_SHORT_MAX = float(os.getenv("RSI_SHORT_MAX", "62.0"))
BASE_POSITION_PCT = float(os.getenv("BASE_POSITION_PCT", "0.05"))

# --- Risk Management ---
BASE_MAX_DAILY_TRADES = int(os.getenv("BASE_MAX_DAILY_TRADES", "6"))
HIGH_LIQUIDITY_MAX_DAILY_TRADES = int(os.getenv("HIGH_LIQUIDITY_MAX_DAILY_TRADES", "12"))
HIGH_LIQUIDITY_VOLUME_RATIO = float(os.getenv("HIGH_LIQUIDITY_VOLUME_RATIO", "1.3"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "2.5"))

# --- Macro / News Sentiment Config (Live Polling) ---
ENABLE_MACRO_FILTER = os.getenv("ENABLE_MACRO_FILTER", "true").lower() == "true"
BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS = os.getenv("BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS", "true").lower() == "true"
NEWS_CACHE_TTL_SECONDS = int(os.getenv("NEWS_CACHE_TTL_SECONDS", "1800"))
NEWS_EVENT_BUFFER_MINUTES = int(os.getenv("NEWS_EVENT_BUFFER_MINUTES", "20"))
SEND_MACRO_CARD_ON_COMMAND = os.getenv("SEND_MACRO_CARD_ON_COMMAND", "true").lower() == "true"
AUTO_SEND_MACRO_ALERTS = os.getenv("AUTO_SEND_MACRO_ALERTS", "true").lower() == "true"
SEND_TRADE_CARDS = os.getenv("SEND_TRADE_CARDS", "true").lower() == "true"
NEWS_FEED_URLS = [
    u.strip()
    for u in os.getenv(
        "NEWS_FEED_URLS",
        "https://nfs.faireconomy.media/ff_calendar_thisweek.xml",
    ).split(",")
    if u.strip()
]
MANUAL_HIGH_IMPACT_TIMES = [
    t.strip()
    for t in os.getenv("MANUAL_HIGH_IMPACT_TIMES", "16:30,18:30,20:00").split(",")
    if t.strip()
]

# --- Data Source (Default to mock until Derayah Gateway is ready) ---
DATA_SOURCE = os.getenv("DATA_SOURCE", "mock").lower()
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
    {"command": "pnl", "description": "حساب مجموع الأرباح والخسائر والعمولة (USD/SAR)"},
    {"command": "forecast", "description": "عرض توقع الربح للصفقة والحساب"},
    {"command": "stop", "description": "إيقاف جميع الصفقات فوراً وإيقاف التداول"},
]

EVENT_PLAYBOOKS = {
    "pce": {
        "title_ar": "إنفاق وتضخم PCE",
        "impact": "أولوية مرتفعة",
        "bull_case": "قراءة أقل من المتوقع قد تدعم SPX إذا تراجعت العوائد.",
        "bear_case": "تضخم أعلى من المتوقع قد يضغط على SPX إذا ارتفعت العوائد.",
    },
    "gdp": {
        "title_ar": "الناتج المحلي GDP",
        "impact": "أولوية مرتفعة",
        "bull_case": "نمو أقوى من المتوقع يدعم الأرباح ما لم يرفع توقعات الفائدة بقوة.",
        "bear_case": "تباطؤ حاد أو انكماش قد يزيد الضغط على المخاطرة.",
    },
    "cpi": {
        "title_ar": "مؤشر أسعار المستهلك CPI",
        "impact": "أولوية مرتفعة",
        "bull_case": "تباطؤ التضخم يعزز شهية المخاطرة ويدعم SPX.",
        "bear_case": "قراءة أعلى من المتوقع ترفع العوائد وتضغط على الأسهم.",
    },
    "fomc": {
        "title_ar": "قرار الفائدة / الفيدرالي FOMC",
        "impact": "أولوية مرتفعة",
        "bull_case": "لهجة تميل للتيسير أو خفض الفائدة تدعم SPX.",
        "bear_case": "لهجة متشددة أو إبقاء الفائدة مرتفعة طويلاً يضغط على المؤشر.",
    },
    "nfp": {
        "title_ar": "الوظائف غير الزراعية NFP",
        "impact": "أولوية مرتفعة",
        "bull_case": "بيانات متوازنة تدعم النمو دون إشعال التضخم.",
        "bear_case": "مفاجأة حادة في الأجور أو البطالة قد تسبب انعكاساً سريعاً.",
    },
    "durable": {
        "title_ar": "طلبات السلع المعمرة",
        "impact": "على رادار المتابعة",
        "bull_case": "تحسن الطلب دون ضغط تضخمي قد يدعم النشاط الصناعي.",
        "bear_case": "تراجع حاد قد يعكس فتور الاستثمار وتقلب المؤشر.",
    },
}


def to_sar(usd_amount):
    return round(float(usd_amount) * USD_TO_SAR, 2)


def sample_contract_price():
    low = max(0.20, min(OPTION_CONTRACT_MIN, OPTION_CONTRACT_MAX))
    high = max(low, max(OPTION_CONTRACT_MIN, OPTION_CONTRACT_MAX))
    return round(float(np.random.uniform(low, high)), 2)


def build_event_scenario(
    title,
    time_label="16:30 KSA",
    impact_label="أولوية مرتفعة",
    actual="",
    forecast="",
    previous="",
):
    low = (title or "").lower()
    play = None
    for key, item in EVENT_PLAYBOOKS.items():
        if key in low or item["title_ar"].lower() in low:
            play = item
            break

    lens_ar = "لا اتجاه واضح — يتضح الأثر مع حركة SPX وعوائد السندات بعد الخبر."
    if actual and forecast:
        try:
            a_val = float("".join(ch for ch in actual if ch.isdigit() or ch in ".-"))
            f_val = float("".join(ch for ch in forecast if ch.isdigit() or ch in ".-"))
            if abs(a_val - f_val) < 1e-9:
                lens_ar = "مطابق للتوقعات — ترقب حركة SPX والعوائد لتأكيد الاتجاه."
            elif any(k in low for k in ("cpi", "pce", "inflation")):
                lens_ar = "أقل من المتوقع (داعم مبدئياً)" if a_val < f_val else "أعلى من المتوقع (ضاغط مبدئياً)"
            else:
                lens_ar = "أفضل من المتوقع (داعم مبدئياً)" if a_val > f_val else "أضعف من المتوقع (ضاغط مبدئياً)"
        except Exception:
            pass

    if play:
        return {
            "title": play["title_ar"],
            "time": time_label,
            "impact": impact_label or play["impact"],
            "actual": actual or "-",
            "forecast": forecast or "-",
            "previous": previous or "-",
            "lens": lens_ar,
            "bull_case": play["bull_case"],
            "bear_case": play["bear_case"],
        }
    return {
        "title": title or "حدث اقتصادي أمريكي",
        "time": time_label,
        "impact": impact_label,
        "actual": actual or "-",
        "forecast": forecast or "-",
        "previous": previous or "-",
        "lens": lens_ar,
        "bull_case": "إيجابي على SPX إذا جاءت القراءة أفضل من التوقعات دون رفع العوائد.",
        "bear_case": "سلبي على SPX إذا جاءت القراءة أضعف أو أشعلت قلق التضخم/الفائدة.",
    }


def _load_card_font(size, bold=False):
    candidates = [
        ARABIC_FONT_PATH,
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _has_arabic_shaping():
    try:
        import arabic_reshaper  # noqa: F401
        import bidi  # noqa: F401
        return True
    except Exception:
        return False


def _format_ar_text(text):
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


def _wrap_text(text, max_chars=58):
    words = (text or "").split()
    lines, cur = [], ""
    for w in words:
        if len(cur) + len(w) + 1 <= max_chars:
            cur = f"{cur} {w}".strip()
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines or [""]


def render_macro_card_image(macro_state, now_str):
    if not HAS_PIL:
        return None
    try:
        width, height = 1080, 660
        img = Image.new("RGB", (width, height), (10, 18, 34))
        draw = ImageDraw.Draw(img)

        f_brand = _load_card_font(22, bold=True)
        f_title = _load_card_font(34, bold=True)
        f_sub = _load_card_font(20, bold=False)
        f_badge = _load_card_font(18, bold=True)
        f_body = _load_card_font(20, bold=False)

        regime = macro_state.get("regime", "محايد")
        score = macro_state.get("score", 0.0)
        events = macro_state.get("events") or []
        primary = events[0] if events else build_event_scenario(
            "GDP / PCE",
            time_label=macro_state.get("active_window") or "16:30 KSA",
            impact_label="HIGH IMPACT" if macro_state.get("near_high_impact_event") else "MEDIUM",
        )

        has_ar_shaping = _has_arabic_shaping()
        if regime == "إيجابي":
            regime_label, regime_color = ("إيجابي" if has_ar_shaping else "BULLISH"), (34, 197, 94)
        elif regime == "سلبي":
            regime_label, regime_color = ("سلبي" if has_ar_shaping else "BEARISH"), (239, 68, 68)
        else:
            regime_label, regime_color = ("محايد" if has_ar_shaping else "NEUTRAL"), (245, 158, 11)

        raw_title = str(primary.get("title", "Economic Release"))
        if not has_ar_shaping:
            title_map = {
                "إنفاق وتضخم PCE": "PCE Inflation & Spending",
                "الناتج المحلي GDP": "US GDP Growth Rate",
                "مؤشر أسعار المستهلك CPI": "CPI Inflation Report",
                "قرار الفائدة / الفيدرالي FOMC": "FOMC Rate Decision",
                "الوظائف غير الزراعية NFP": "US Non-Farm Payrolls (NFP)",
                "طلبات السلع المعمرة": "Durable Goods Orders",
            }
            card_title = title_map.get(raw_title, raw_title)
            card_impact = "HIGH PRIORITY" if macro_state.get("near_high_impact_event") else "ECONOMIC WATCH"
            bull_head = "BULLISH / POSITIVE IMPACT"
            bear_head = "BEARISH / NEGATIVE IMPACT"
            bull_txt = "Lower inflation / balanced growth eases yields and supports SPX upside."
            bear_txt = "Hotter inflation / sharp surprise lifts yields and pressures SPX."
            note_txt = f"Actual: {primary.get('actual','-')} | Forecast: {primary.get('forecast','-')} | Prev: {primary.get('previous','-')}"
        else:
            card_title = _format_ar_text(raw_title)
            card_impact = _format_ar_text(str(primary.get("impact", "أولوية مرتفعة")))
            bull_head = _format_ar_text("السيناريو الإيجابي (داعم للصعود)")
            bear_head = _format_ar_text("السيناريو السلبي (ضاغط على السوق)")
            bull_txt = _format_ar_text(str(primary.get("bull_case", "")))
            bear_txt = _format_ar_text(str(primary.get("bear_case", "")))
            note_txt = _format_ar_text(
                f"الفعلي: {primary.get('actual','-')} | التقدير: {primary.get('forecast','-')} | السابق: {primary.get('previous','-')}"
            )

        draw.rectangle([0, 0, width, 96], fill=(16, 29, 54))
        draw.rectangle([0, 92, width, 96], fill=regime_color)
        draw.text((42, 22), "ECONOMIC BRIEF  |  SPX MACRO RADAR", fill=(241, 245, 249), font=f_brand)
        draw.text((42, 54), f"{now_str}   |   Score: {score:+.2f}", fill=(148, 163, 184), font=f_sub)

        draw.rounded_rectangle([width - 220, 26, width - 42, 70], radius=22, fill=regime_color)
        draw.text((width - 190, 36), regime_label, fill=(10, 18, 34), font=f_badge)

        draw.rounded_rectangle([40, 122, width - 40, 260], radius=16, fill=(20, 36, 66), outline=(56, 189, 248), width=2)
        time_label = str(primary.get("time", "16:30 KSA"))
        draw.rounded_rectangle([64, 142, 232, 178], radius=10, fill=(14, 116, 144))
        draw.text((80, 149), time_label, fill=(248, 250, 252), font=f_badge)

        draw.rounded_rectangle([248, 142, 510, 178], radius=10, fill=(180, 83, 9))
        draw.text((266, 149), card_impact, fill=(255, 251, 235), font=f_badge)

        draw.text((64, 194), card_title, fill=(255, 255, 255), font=f_title)

        box_top, box_bot = 284, 474
        mid_x = width // 2

        draw.rounded_rectangle([40, box_top, mid_x - 14, box_bot], radius=14, fill=(16, 42, 34), outline=(34, 197, 94), width=2)
        draw.rectangle([40, box_top, mid_x - 14, box_top + 46], fill=(20, 83, 45))
        draw.text((62, box_top + 12), bull_head, fill=(187, 247, 208), font=f_badge)
        y = box_top + 68
        for line in _wrap_text(bull_txt, max_chars=42)[:4]:
            draw.text((62, y), line, fill=(226, 232, 240), font=f_body)
            y += 28

        draw.rounded_rectangle([mid_x + 14, box_top, width - 40, box_bot], radius=14, fill=(46, 20, 26), outline=(239, 68, 68), width=2)
        draw.rectangle([mid_x + 14, box_top, width - 40, box_top + 46], fill=(127, 29, 29))
        draw.text((mid_x + 36, box_top + 12), bear_head, fill=(254, 202, 202), font=f_badge)
        y = box_top + 68
        for line in _wrap_text(bear_txt, max_chars=42)[:4]:
            draw.text((mid_x + 36, y), line, fill=(226, 232, 240), font=f_body)
            y += 28

        draw.rounded_rectangle([40, 496, width - 40, 566], radius=12, fill=(30, 41, 59), outline=(245, 158, 11), width=1)
        draw.text((62, 518), note_txt[:104], fill=(253, 224, 71), font=f_sub)

        draw.rectangle([0, height - 66, width, height], fill=(15, 23, 42))
        draw.line([(0, height - 66), (width, height - 66)], fill=(56, 189, 248), width=2)
        draw.rounded_rectangle([40, height - 52, 320, height - 14], radius=19, fill=(14, 165, 233))
        draw.text((62, height - 45), BOT_BRAND_NAME, fill=(10, 18, 34), font=f_badge)
        draw.text((width - 330, height - 42), "SPX Live News Guard", fill=(148, 163, 184), font=f_sub)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf.getvalue()
    except Exception as e:
        logger.error("Failed to render macro card image: %s", e)
        return None


def render_trade_card_image(
    action,
    contract_type,
    entry_price,
    entry_contract_px,
    exit_price=None,
    exit_contract_px=None,
    pnl_usd=None,
    pnl_pct=None,
    regime="محايد",
    mode_label="MOCK",
    now_str="",
    contracts_qty=None,
):
    if not HAS_PIL:
        return None
    try:
        qty = int(contracts_qty if contracts_qty is not None else OPTION_CONTRACTS)
        width, height = 1040, 520
        is_close = exit_price is not None and pnl_usd is not None
        if is_close:
            is_win = float(pnl_usd) >= 0
            accent = (34, 197, 94) if is_win else (239, 68, 68)
            header_bg = (20, 83, 45) if is_win else (127, 29, 29)
            box_bg = (16, 42, 34) if is_win else (46, 20, 26)
            status_en = "WIN / PROFIT" if is_win else "LOSS / STOP"
        else:
            accent = (34, 197, 94) if contract_type == "CALL" else (245, 158, 11)
            header_bg = (16, 29, 54)
            box_bg = (20, 36, 66)
            status_en = f"OPEN {contract_type}"

        img = Image.new("RGB", (width, height), (10, 18, 34))
        draw = ImageDraw.Draw(img)

        f_brand = _load_card_font(22, bold=True)
        f_title = _load_card_font(36, bold=True)
        f_big = _load_card_font(32, bold=True)
        f_sub = _load_card_font(20, bold=False)
        f_badge = _load_card_font(18, bold=True)

        draw.rectangle([0, 0, width, 92], fill=header_bg)
        draw.rectangle([0, 88, width, 92], fill=accent)
        draw.text((38, 20), f"SPX {contract_type}  |  {action}", fill=(255, 255, 255), font=f_title)
        draw.text((38, 58), f"{now_str}  |  Mode: {mode_label}", fill=(226, 232, 240), font=f_sub)

        draw.rounded_rectangle([width - 250, 24, width - 38, 68], radius=20, fill=accent)
        draw.text((width - 225, 34), status_en, fill=(10, 18, 34), font=f_badge)

        draw.rounded_rectangle([38, 122, 505, 265], radius=14, fill=box_bg, outline=accent, width=2)
        draw.text((62, 144), "ENTRY (سعر المؤشر / العقد)", fill=(148, 163, 184), font=f_sub)
        draw.text((62, 184), f"{float(entry_price):,.2f}", fill=(255, 255, 255), font=f_big)
        draw.text((62, 224), f"Contract: ${float(entry_contract_px):.2f} x{qty}", fill=accent, font=f_badge)

        draw.rounded_rectangle([535, 122, width - 38, 265], radius=14, fill=box_bg, outline=accent, width=2)
        if is_close:
            ex_c = float(exit_contract_px if exit_contract_px is not None else entry_contract_px)
            draw.text((560, 144), "EXIT (سعر المؤشر / العقد)", fill=(148, 163, 184), font=f_sub)
            draw.text((560, 184), f"{float(exit_price):,.2f}", fill=(255, 255, 255), font=f_big)
            draw.text((560, 224), f"Contract: ${ex_c:.2f} x{qty}", fill=accent, font=f_badge)
        else:
            draw.text((560, 144), "CONTRACT / REGIME", fill=(148, 163, 184), font=f_sub)
            draw.text((560, 188), f"${float(entry_contract_px):.2f} x{qty} | {regime}", fill=(255, 255, 255), font=f_badge)

        draw.rounded_rectangle([38, 292, width - 38, 412], radius=14, fill=(18, 30, 52), outline=accent, width=2)
        if is_close:
            pct_str = f"{float(pnl_pct):+.2f}%" if pnl_pct is not None else ""
            draw.text((64, 315), f"P&L: {float(pnl_usd):+,.2f} USD  ({pct_str})", fill=accent, font=f_big)
            note = f"Cost: ${float(entry_contract_px)*qty*OPTION_MULTIPLIER:,.0f}  |  Regime: {regime}"
            draw.text((64, 366), note, fill=(148, 163, 184), font=f_sub)
        else:
            draw.text((64, 318), f"Target: +{EXIT_TARGET_CONTRACT_PCT:.0f}%  |  Stop: -{EXIT_STOP_CONTRACT_PCT:.0f}%", fill=(226, 232, 240), font=f_big)
            draw.text((64, 368), f"Contract Cost: ${float(entry_contract_px)*qty*OPTION_MULTIPLIER:,.0f} | {regime}", fill=(148, 163, 184), font=f_sub)

        draw.rectangle([0, height - 64, width, height], fill=(15, 23, 42))
        draw.rounded_rectangle([38, height - 50, 310, height - 14], radius=18, fill=(14, 165, 233))
        draw.text((60, height - 43), BOT_BRAND_NAME, fill=(10, 18, 34), font=f_badge)
        draw.text((width - 280, height - 42), "SPX Trade Card", fill=(148, 163, 184), font=f_brand)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf.getvalue()
    except Exception as e:
        logger.error("Failed to render trade card image: %s", e)
        return None


class MacroSentimentAnalyzer:
    HIGH_IMPACT_KEYWORDS = {
        "pce": 1.2, "cpi": 1.2, "non-farm": 1.2, "nfp": 1.2,
        "fomc": 1.4, "fed": 1.1, "interest rate": 1.3, "gdp": 1.0,
        "unemployment": 0.9, "core inflation": 1.2, "durable": 0.8,
    }
    BULLISH_HINTS = (
        "cooling inflation", "lower than expected", "beats forecast", "stronger than expected",
        "rate cut", "dovish", "soft landing", "rebound", "rally", "eases",
    )
    BEARISH_HINTS = (
        "hotter than expected", "above forecast", "misses forecast", "hawkish",
        "rate hike", "tariff", "contraction", "recession", "surge in inflation", "selloff",
    )

    def __init__(self, feed_urls, tz_name="Asia/Riyadh", ttl_seconds=1800, buffer_minutes=20):
        self.feed_urls = feed_urls
        self.tz = ZoneInfo(tz_name)
        self.ttl_seconds = ttl_seconds
        self.buffer_minutes = buffer_minutes
        self._cache_ts = 0.0
        self._cached_result = self._build_fallback_result("لم يتم الجلب بعد", now_dt=datetime.now(self.tz))

    def _manual_event_window(self, now_dt):
        for raw in MANUAL_HIGH_IMPACT_TIMES:
            try:
                hh, mm = [int(x) for x in raw.split(":")[:2]]
                ev = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if abs((now_dt - ev).total_seconds()) <= self.buffer_minutes * 60:
                    return True, f"{raw} KSA"
            except Exception:
                continue
        return False, None

    def _is_post_release_window(self, now_dt):
        for raw in MANUAL_HIGH_IMPACT_TIMES:
            try:
                hh, mm = [int(x) for x in raw.split(":")[:2]]
                ev_mins = hh * 60 + mm
                now_mins = now_dt.hour * 60 + now_dt.minute
                if 1 <= (now_mins - ev_mins) <= 10:
                    return True, f"{raw} KSA"
            except Exception:
                continue
        return False, None

    def _default_events_for_window(self, window_label):
        if "16:30" in window_label:
            return [
                build_event_scenario("PCE", time_label=window_label, impact_label="أولوية مرتفعة"),
                build_event_scenario("GDP", time_label=window_label, impact_label="أولوية مرتفعة"),
                build_event_scenario("durable", time_label=window_label, impact_label="على رادار المتابعة"),
            ]
        return [build_event_scenario("بيانات اقتصادية أمريكية", time_label=window_label, impact_label="أولوية مرتفعة")]

    def _build_fallback_result(self, reason, now_dt=None, near_event=False, active_window=None, score=0.0):
        now_dt = now_dt or datetime.now(self.tz)
        events = self._default_events_for_window(active_window or "16:30 KSA") if near_event else []
        post_release, post_win = self._is_post_release_window(now_dt)
        digest = hashlib.sha256(f"{near_event}:{active_window}:{len(events)}".encode()).hexdigest()[:10]
        return {
            "regime": "محايد", "bias": 0, "score": round(float(score), 2), "reason": reason,
            "source": "fallback_playbook", "near_high_impact_event": bool(near_event),
            "post_release_window": post_release, "active_window": active_window or post_win,
            "events": events, "headlines": [f"{e['title']} ({e['time']}) — {e['impact']}" for e in events],
            "digest": digest, "updated_at": now_dt.isoformat(),
        }

    def _parse_event_dt(self, date_str, time_str):
        if not date_str or not time_str or any(k in time_str.lower() for k in ("tentative", "all day")):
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

    def _numeric_surprise(self, title_low, actual, forecast, previous):
        ref = self._to_float(forecast) or self._to_float(previous)
        a_val = self._to_float(actual)
        if a_val is None or ref is None:
            return 0.0
        diff = a_val - ref
        if diff == 0:
            return 0.0
        if any(k in title_low for k in ("cpi", "pce", "inflation", "unemployment", "claims")):
            return -0.6 if diff > 0 else 0.6
        return 0.6 if diff > 0 else -0.6

    def _parse_ff_xml(self, xml_text, now_dt):
        root = ET.fromstring(xml_text)
        score, near_event, active_window, events = 0.0, False, None, []
        for ev in root.findall(".//event"):
            country = (ev.findtext("country") or "").strip().upper()
            if country and country != "USD":
                continue
            title = (ev.findtext("title") or "").strip()
            impact = (ev.findtext("impact") or "").strip().lower()
            actual = (ev.findtext("actual") or "").strip()
            forecast = (ev.findtext("forecast") or "").strip()
            previous = (ev.findtext("previous") or "").strip()
            date_str = (ev.findtext("date") or "").strip()
            time_str = (ev.findtext("time") or "").strip()

            weight = 1.0 if impact == "high" else (0.4 if impact == "medium" else 0.1)
            t_low = title.lower()
            for kw, mult in self.HIGH_IMPACT_KEYWORDS.items():
                if kw in t_low:
                    weight = max(weight, mult)

            ev_dt = self._parse_event_dt(date_str, time_str)
            local_time_label = ev_dt.strftime("%H:%M KSA") if ev_dt else (time_str or date_str)
            if ev_dt is not None and impact == "high":
                if abs((now_dt - ev_dt).total_seconds()) / 60.0 <= self.buffer_minutes:
                    near_event = True
                    active_window = local_time_label

            score += self._numeric_surprise(t_low, actual, forecast, previous) * weight
            if impact in ("high", "medium") and title:
                prio = "أولوية مرتفعة" if impact == "high" else "أولوية متوسطة"
                events.append(build_event_scenario(title, local_time_label, prio, actual, forecast, previous))
        return score, near_event, active_window, events[:6]

    def _parse_rss_headlines(self, xml_text):
        root = ET.fromstring(xml_text)
        score, events = 0.0, []
        for item in root.findall(".//item")[:20]:
            title = (item.findtext("title") or "").strip()
            desc = (item.findtext("description") or "").strip()
            combined = f"{title} {desc}".lower()
            item_score = sum(0.5 for p in self.BULLISH_HINTS if p in combined) - sum(0.5 for p in self.BEARISH_HINTS if p in combined)
            score += item_score
            if title and item_score != 0:
                events.append(build_event_scenario(title, "RSS", "إيجابي متوقع" if item_score > 0 else "سلبي متوقع"))
        return score, events[:5]

    def analyze(self, force=False):
        now_mono = time.monotonic()
        if not force and (now_mono - self._cache_ts) < self.ttl_seconds:
            return self._cached_result

        now_dt = datetime.now(self.tz)
        manual_near, manual_window = self._manual_event_window(now_dt)
        post_release, post_win = self._is_post_release_window(now_dt)

        total_score, near_event = 0.0, manual_near
        active_window = manual_window or post_win
        collected_events, sources_ok = [], []

        for url in self.feed_urls:
            try:
                resp = requests.get(url, timeout=6, headers={"User-Agent": "Mozilla/5.0"})
                resp.raise_for_status()
                text = resp.text.strip()
                if "<weeklyevents" in text or "<event>" in text:
                    s, ev_near, ev_win, ev_list = self._parse_ff_xml(text, now_dt)
                    total_score += s
                    near_event = near_event or ev_near
                    active_window = active_window or ev_win
                    collected_events.extend(ev_list)
                    sources_ok.append(url)
                elif "<rss" in text or "<feed" in text:
                    s, ev_list = self._parse_rss_headlines(text)
                    total_score += s
                    collected_events.extend(ev_list)
                    sources_ok.append(url)
            except Exception as e:
                logger.warning("Macro feed fetch failed (%s): %s", url, e)

        if not sources_ok:
            if self._cache_ts > 0 and self._cached_result:
                cached = dict(self._cached_result)
                cached["near_high_impact_event"] = bool(manual_near)
                cached["post_release_window"] = bool(post_release)
                cached["active_window"] = active_window or cached.get("active_window")
                cached["updated_at"] = now_dt.isoformat()
                self._cache_ts = now_mono
                return cached
            reason = f"نافذة خبر عالي التأثير ({manual_window}) — تجنب التذبذب" if manual_near else "تعذر جلب تغذية حية؛ الاعتماد على سيناريوهات المخاطر"
            res = self._build_fallback_result(reason, now_dt, manual_near, active_window, 0.0)
            self._cached_result, self._cache_ts = res, now_mono
            return res

        if not collected_events and (near_event or post_release):
            collected_events = self._default_events_for_window(active_window or "16:30 KSA")

        if near_event:
            regime, bias, reason = "محايد", 0, f"نافذة خبر عالي التأثير ({active_window or 'قريب'}) — تجنب التذبذب"
        elif total_score >= 0.8:
            regime, bias, reason = "إيجابي", 1, "معطيات اقتصادية/أخبار داعمة للاتجاه الصاعد"
        elif total_score <= -0.8:
            regime, bias, reason = "سلبي", -1, "معطيات اقتصادية/أخبار ضاغطة على السوق"
        else:
            regime, bias, reason = "محايد", 0, "إشارة اقتصادية غير حاسمة أو تذبذب"

        actuals_sig = "|".join(f"{e['title']}:{e.get('actual','')}" for e in collected_events[:5])
        digest = hashlib.sha256(f"{regime}:{total_score:.2f}:{actuals_sig}".encode()).hexdigest()[:10]
        res = {
            "regime": regime, "bias": bias, "score": round(total_score, 2), "reason": reason,
            "source": ",".join(sources_ok), "near_high_impact_event": near_event,
            "post_release_window": post_release, "active_window": active_window,
            "events": collected_events[:5],
            "headlines": [f"{e['title']} ({e['time']}) — {e['impact']}" for e in collected_events[:5]],
            "digest": digest, "updated_at": now_dt.isoformat(),
        }
        self._cached_result, self._cache_ts = res, now_mono
        return res


class SPXSimulator:
    def __init__(self, initial_capital=10000.0):
        self.capital = initial_capital
        self.cash = initial_capital
        self.positions = 0
        self.entry_price = 0.0
        self.entry_contract_price = 0.0
        self.position_legs = []  # [{"entry_spot": ..., "contract_price": ..., "contracts": ..., "step": ...}]
        self.applied_pyramid_steps = []
        self.current_price = MOCK_INITIAL_SPX
        self.last_indicators = {}
        self.realized_pnl = 0.0
        self.gross_profit_usd = 0.0
        self.gross_loss_usd = 0.0
        self.wins_count = 0
        self.losses_count = 0
        self.documented_cost_usd = 0.0
        self.trade_history = []
        self.is_trading_active = True
        self.last_update_id = None
        self.last_macro_alert_key = None
        self.last_trade_ts = 0.0
        self.daily_start_equity = initial_capital
        self.daily_date = self.get_today_str()
        self.daily_trades_count = 0
        self.effective_daily_cap = BASE_MAX_DAILY_TRADES
        self.position_exposure_pct = 0.0
        self._state_lock = threading.Lock()

        self.macro_analyzer = MacroSentimentAnalyzer(
            NEWS_FEED_URLS, EOD_TIMEZONE, NEWS_CACHE_TTL_SECONDS, NEWS_EVENT_BUFFER_MINUTES
        )
        self.macro_state = self.macro_analyzer.analyze(force=True)

        if not self.load_state():
            self.save_state()

        self.register_telegram_commands()
        self.send_telegram_alert(
            f"🚀 *{BOT_BRAND_NAME} Started (Dynamic Contract Pricing + Multi-Contract)*\n"
            f"وضع البيانات: *{DATA_SOURCE.upper()}* | الاتجاه: *{DIRECTION_MODE}*\n"
            f"نطاق العقد: *${OPTION_CONTRACT_MIN:.2f} – ${OPTION_CONTRACT_MAX:.2f}* | السقف: *{MAX_TOTAL_CONTRACTS}*\n"
            f"الرصيد النقدي: *${self.cash:,.2f}* ({to_sar(self.cash):,.2f} ر.س)"
        )

    def get_now_eod(self):
        return datetime.now(ZoneInfo(EOD_TIMEZONE))

    def get_today_str(self):
        return self.get_now_eod().strftime("%Y-%m-%d")

    def is_spx_market_open(self):
        if not MARKET_HOURS_ONLY:
            return True
        now_ny = datetime.now(ZoneInfo("America/New_York"))
        if now_ny.weekday() >= 5:
            return False
        minutes_now = now_ny.hour * 60 + now_ny.minute
        return (9 * 60 + 30) <= minutes_now <= (16 * 60)

    def get_open_contracts_count(self):
        if self.position_legs:
            return sum(int(leg.get("contracts", 0)) for leg in self.position_legs)
        return OPTION_CONTRACTS if self.positions != 0 else 0

    def get_open_cost_usd(self):
        if self.position_legs:
            return sum(
                float(leg.get("contract_price", 0.0)) * int(leg.get("contracts", 0)) * OPTION_MULTIPLIER
                for leg in self.position_legs
            )
        return self.entry_contract_price * OPTION_CONTRACTS * OPTION_MULTIPLIER if self.positions != 0 else 0.0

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
            self.entry_contract_price = float(data.get("entry_contract_price", 0.0))
            self.position_legs = data.get("position_legs", []) or []
            self.applied_pyramid_steps = data.get("applied_pyramid_steps", []) or []
            self.current_price = float(data.get("current_price", self.current_price))
            self.last_indicators = data.get("last_indicators", {}) or {}
            self.realized_pnl = float(data.get("realized_pnl", 0.0))
            self.trade_history = data.get("trade_history", []) or []

            # استعادة إحصاءات الربح/الخسارة/النجاح/التكلفة
            self.wins_count = int(data.get("wins_count", sum(1 for t in self.trade_history if float(t.get("pnl_usd", 0)) >= 0)))
            self.losses_count = int(data.get("losses_count", sum(1 for t in self.trade_history if float(t.get("pnl_usd", 0)) < 0)))
            self.gross_profit_usd = float(data.get("gross_profit_usd", sum(float(t.get("pnl_usd", 0)) for t in self.trade_history if float(t.get("pnl_usd", 0)) >= 0)))
            self.gross_loss_usd = float(data.get("gross_loss_usd", sum(abs(float(t.get("pnl_usd", 0))) for t in self.trade_history if float(t.get("pnl_usd", 0)) < 0)))
            self.documented_cost_usd = float(data.get("documented_cost_usd", 0.0))

            if self.positions != 0 and not self.position_legs and self.entry_contract_price > 0:
                self.position_legs = [{
                    "entry_spot": self.entry_price,
                    "contract_price": self.entry_contract_price,
                    "contracts": OPTION_CONTRACTS,
                    "step": "base",
                }]

            self.is_trading_active = bool(data.get("is_trading_active", True))
            self.last_update_id = data.get("last_update_id", None)
            self.last_macro_alert_key = data.get("last_macro_alert_key", None)
            self.daily_start_equity = float(data.get("daily_start_equity", self.get_equity()))
            self.daily_date = data.get("daily_date", self.get_today_str())
            self.daily_trades_count = int(data.get("daily_trades_count", 0))
            self.position_exposure_pct = float(data.get("position_exposure_pct", 0.0))
            if data.get("macro_state"):
                self.macro_state = data["macro_state"]
            return True
        except Exception as e:
            logger.error("Failed to load state: %s", e)
            return False

    def build_performance_summary(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        total_trades = self.wins_count + self.losses_count
        win_rate_pct = (self.wins_count / total_trades * 100.0) if total_trades > 0 else 0.0
        net_realized_usd = self.gross_profit_usd - self.gross_loss_usd
        commission_usd = max(net_realized_usd, 0.0) * COMMISSION_RATE
        net_after_fee_usd = net_realized_usd - commission_usd
        total_with_unrealized_usd = net_after_fee_usd + unrealized_usd

        return {
            "usd_to_sar": USD_TO_SAR,
            "commission_rate": COMMISSION_RATE,
            "total_trades": total_trades,
            "wins": self.wins_count,
            "losses": self.losses_count,
            "win_rate_pct": round(win_rate_pct, 2),
            "documented_cost_usd": round(self.documented_cost_usd, 2),
            "documented_cost_sar": to_sar(self.documented_cost_usd),
            "gross_profit_usd": round(self.gross_profit_usd, 2),
            "gross_profit_sar": to_sar(self.gross_profit_usd),
            "gross_loss_usd": round(-self.gross_loss_usd, 2),
            "gross_loss_sar": to_sar(-self.gross_loss_usd),
            "net_before_fee_usd": round(net_realized_usd, 2),
            "net_before_fee_sar": to_sar(net_realized_usd),
            "commission_5pct_usd": round(-commission_usd, 2),
            "commission_5pct_sar": to_sar(-commission_usd),
            "net_after_fee_usd": round(net_after_fee_usd, 2),
            "net_after_fee_sar": to_sar(net_after_fee_usd),
            "unrealized_usd": round(unrealized_usd, 2),
            "unrealized_sar": to_sar(unrealized_usd),
            "total_with_unrealized_usd": round(total_with_unrealized_usd, 2),
            "total_with_unrealized_sar": to_sar(total_with_unrealized_usd),
        }

    def save_state(self):
        with self._state_lock:
            state_dir = os.path.dirname(os.path.abspath(STATE_FILE))
            os.makedirs(state_dir, exist_ok=True)
            payload = {
                "capital": self.capital, "cash": self.cash, "positions": self.positions,
                "entry_price": self.entry_price, "entry_contract_price": self.entry_contract_price,
                "position_legs": self.position_legs, "applied_pyramid_steps": self.applied_pyramid_steps,
                "current_price": self.current_price,
                "last_indicators": self.last_indicators, "realized_pnl": self.realized_pnl,
                "gross_profit_usd": self.gross_profit_usd, "gross_loss_usd": self.gross_loss_usd,
                "wins_count": self.wins_count, "losses_count": self.losses_count,
                "documented_cost_usd": self.documented_cost_usd,
                "performance_summary": self.build_performance_summary(),
                "trade_history": self.trade_history, "is_trading_active": self.is_trading_active,
                "last_update_id": self.last_update_id, "last_macro_alert_key": self.last_macro_alert_key,
                "daily_start_equity": self.daily_start_equity, "daily_date": self.daily_date,
                "daily_trades_count": self.daily_trades_count, "position_exposure_pct": self.position_exposure_pct,
                "macro_state": self.macro_state, "saved_at": self.get_now_eod().isoformat(),
            }
            try:
                fd, tmp_path = tempfile.mkstemp(dir=state_dir, suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                os.replace(tmp_path, STATE_FILE)
            except Exception as e:
                logger.error("Failed to save state: %s", e)

    def register_telegram_commands(self):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands",
                json={"commands": BOT_COMMANDS},
                timeout=6,
            )
        except Exception as e:
            logger.error("Failed to register commands: %s", e)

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
            "open": [float(b["o"]) for b in bars], "high": [float(b["h"]) for b in bars],
            "low": [float(b["l"]) for b in bars], "close": [float(b["c"]) for b in bars],
            "volume": [float(b.get("v", 0)) for b in bars],
        })

    def fetch_spx_data(self):
        if DATA_SOURCE == "derayah":
            try:
                return self.fetch_derayah_spx_data()
            except Exception as e:
                logger.warning("Derayah fetch failed (%s); falling back to mock.", e)
        base_price = self.current_price if 5000.0 <= self.current_price <= 7500.0 else MOCK_INITIAL_SPX
        dates = pd.date_range(end=datetime.now(), periods=100, freq="5min")
        prices = base_price * np.cumprod(1 + np.random.normal(0.00012, 0.0008, 100))
        return pd.DataFrame({
            "timestamp": dates,
            "open": prices * (1 + np.random.normal(0, 0.0002, 100)),
            "high": prices * (1 + abs(np.random.normal(0.0004, 0.0004, 100))),
            "low": prices * (1 - abs(np.random.normal(0.0004, 0.0004, 100))),
            "close": prices,
            "volume": np.random.randint(10000, 500000, 100),
        })

    def calculate_indicators(self, df):
        df["ema_9"] = df["close"].ewm(span=9, adjust=False).mean()
        df["ema_21"] = df["close"].ewm(span=21, adjust=False).mean()
        delta = df["close"].diff()
        gain = delta.where(delta > 0, 0).rolling(14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
        df["rsi"] = 100 - (100 / (1 + (gain / loss)))
        df["volume_avg_20"] = df["volume"].rolling(20).mean()
        df["volume_ratio"] = df["volume"] / df["volume_avg_20"].replace(0, np.nan)
        return df

    def compute_contract_pnl(self):
        if self.positions == 0 or self.entry_price <= 0:
            return 0.0, 0.0, 0.0, 0.0
        legs = self.position_legs or [{
            "entry_spot": self.entry_price,
            "contract_price": self.entry_contract_price if self.entry_contract_price > 0 else sample_contract_price(),
            "contracts": OPTION_CONTRACTS,
            "step": "base",
        }]
        total_pnl_usd = 0.0
        total_cost_usd = 0.0
        weighted_entry_c = 0.0
        weighted_exit_c = 0.0
        total_qty = 0

        for leg in legs:
            qty = int(leg.get("contracts", 1))
            entry_c = float(leg.get("contract_price", sample_contract_price()))
            entry_spot = float(leg.get("entry_spot", self.entry_price))
            spx_pct = (self.current_price - entry_spot) / max(entry_spot, 1e-6) * self.positions * 100.0
            contract_pct = spx_pct * OPTION_LEVERAGE
            exit_c = max(0.05, round(entry_c * (1.0 + contract_pct / 100.0), 2))
            leg_cost = entry_c * qty * OPTION_MULTIPLIER
            leg_pnl = (exit_c - entry_c) * qty * OPTION_MULTIPLIER
            total_cost_usd += leg_cost
            total_pnl_usd += leg_pnl
            weighted_entry_c += entry_c * qty
            weighted_exit_c += exit_c * qty
            total_qty += qty

        avg_entry_c = (weighted_entry_c / total_qty) if total_qty else 0.0
        avg_exit_c = (weighted_exit_c / total_qty) if total_qty else 0.0
        pnl_pct = (total_pnl_usd / total_cost_usd * 100.0) if total_cost_usd > 0 else 0.0
        return total_pnl_usd, pnl_pct, round(avg_entry_c, 2), round(avg_exit_c, 2)

    def get_unrealized_pnl(self):
        pnl_usd, pnl_pct, _, _ = self.compute_contract_pnl()
        return pnl_usd, pnl_pct

    def get_equity(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        return self.cash + unrealized_usd

    def is_daily_risk_ok(self):
        base_equity = self.daily_start_equity if self.daily_start_equity > 0 else self.capital
        return ((self.get_equity() - base_equity) / base_equity * 100.0) > -MAX_DAILY_LOSS_PCT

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
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown",
                    "reply_markup": reply_markup or self.get_control_keyboard(),
                },
                timeout=6,
            )
        except Exception as e:
            logger.error("Telegram error: %s", e)

    def send_telegram_photo(self, image_bytes, caption, reply_markup=None):
        if not image_bytes or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            self.send_telegram_alert(caption, reply_markup=reply_markup)
            return
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
                data={
                    "chat_id": TELEGRAM_CHAT_ID, "caption": caption, "parse_mode": "Markdown",
                    "reply_markup": json.dumps(reply_markup or self.get_control_keyboard()),
                },
                files={"photo": ("card.png", image_bytes, "image/png")},
                timeout=12,
            )
            if not resp.ok:
                self.send_telegram_alert(caption, reply_markup=reply_markup)
        except Exception as e:
            logger.error("Telegram photo error: %s", e)
            self.send_telegram_alert(caption, reply_markup=reply_markup)

    def _format_macro_message(self, m, prefix=""):
        events = m.get("events") or []
        if events:
            blocks = [
                f"🔔 *{ev['title']}* ({ev['time']}) — _{ev['impact']}_\n"
                f"  • الفعلي: *{ev.get('actual','-')}* | التقدير: *{ev.get('forecast','-')}* | السابق: *{ev.get('previous','-')}*\n"
                f"  • عدسة SPX: {ev.get('lens','')}\n"
                f"  • إيجابي: {ev['bull_case']}\n"
                f"  • سلبي: {ev['bear_case']}"
                for ev in events[:3]
            ]
            details = "\n\n".join(blocks)
        else:
            details = "• لا توجد أحداث بارزة مسجلة حالياً"
        header = f"{prefix}\n" if prefix else ""
        return (
            f"{header}📰 *تحليل الأخبار والاتجاه الاقتصادي (SPX)*\n"
            f"حالة السوق: *{m['regime']}* ({m['score']:+.2f})\n"
            f"نافذة خبر خطير: *{'نعم' if m['near_high_impact_event'] else 'لا'}*\n"
            f"السبب: {m['reason']}\n\n{details}\n\n_{BOT_BRAND_NAME}_"
        )

    def cmd_macro(self):
        self.macro_state = self.macro_analyzer.analyze(force=False)
        text = self._format_macro_message(self.macro_state)
        if SEND_MACRO_CARD_ON_COMMAND:
            img = render_macro_card_image(self.macro_state, self.get_now_eod().strftime("%Y-%m-%d %H:%M KSA"))
            if img:
                self.send_telegram_photo(img, text)
                return text
        self.send_telegram_alert(text)
        return text

    def maybe_send_live_macro_alert(self):
        if not AUTO_SEND_MACRO_ALERTS:
            return
        m = self.macro_state or {}
        today = self.get_today_str()
        window = m.get("active_window") or "live"
        digest = m.get("digest") or "none"
        should_alert = bool(m.get("post_release_window") or (m.get("events") and digest != (self.last_macro_alert_key or "").split("::")[-1]))
        alert_key = f"{today}::{window}::{digest}"
        if not should_alert or alert_key == self.last_macro_alert_key:
            return
        self.last_macro_alert_key = alert_key
        text = self._format_macro_message(m, prefix="⚡ *تحديث أخبار مباشر (تلقائي)*")
        img = render_macro_card_image(m, self.get_now_eod().strftime("%Y-%m-%d %H:%M KSA"))
        if img:
            self.send_telegram_photo(img, text)
        else:
            self.send_telegram_alert(text)
        self.save_state()

    def cmd_status(self):
        state = "نشط 🟢" if self.is_trading_active else "متوقف 🔴"
        mkt = "مفتوح 🟢" if self.is_spx_market_open() else "مغلق ⚪"
        m, ind = self.macro_state or {}, self.last_indicators or {}
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        open_qty = self.get_open_contracts_count()
        msg = (
            "📊 *حالة السوق والصفقات (SPX)*\n"
            f"وضع البيانات: *{DATA_SOURCE.upper()}* | البوت: *{state}*\n"
            f"جلسة SPX: *{mkt}* | الاتجاه: *{DIRECTION_MODE}*\n"
            f"العقود المفتوحة: *{open_qty}* (السقف: *{MAX_TOTAL_CONTRACTS}*)\n"
            f"اتجاه الأخبار/الاقتصاد: *{m.get('regime', 'محايد')}* ({m.get('score', 0):+.2f})\n"
            f"السعر الحالي: *{self.current_price:.2f}* | RSI: *{ind.get('rsi', 0):.2f}*\n"
            f"الربح/الخسارة العائمة: *${pnl_usd:+,.2f} ({pnl_pct:+.2f}%)*"
        )
        self.send_telegram_alert(msg)
        return msg

    def cmd_balance(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        equity = self.get_equity()
        msg = (
            f"💰 *الرصيد الحالي*\n"
            f"النقد: *${self.cash:,.2f}* ({to_sar(self.cash):,.2f} ر.س)\n"
            f"القيمة: *${equity:,.2f}* ({to_sar(equity):,.2f} ر.س)\n"
            f"محقق: *${self.realized_pnl:+,.2f}* | عائم: *${unrealized_usd:+,.2f}*"
        )
        self.send_telegram_alert(msg)
        return msg

    def cmd_pnl(self):
        s = self.build_performance_summary()
        msg = (
            f"📊 *PnL الموحّد (USD / SAR @ {USD_TO_SAR:.2f})*\n"
            f"• الصفقات: *{s['total_trades']}* (ربح: *{s['wins']}* | خسارة: *{s['losses']}*)\n"
            f"• نسبة النجاح: *{s['win_rate_pct']:.2f}%*\n"
            f"• التكلفة الموثقة: *${s['documented_cost_usd']:,.2f}* | *{s['documented_cost_sar']:,.2f} ر.س*\n"
            f"• إجمالي الأرباح: *+${s['gross_profit_usd']:,.2f}* | *+{s['gross_profit_sar']:,.2f} ر.س*\n"
            f"• إجمالي الخسائر: *-${abs(s['gross_loss_usd']):,.2f}* | *-{abs(s['gross_loss_sar']):,.2f} ر.س*\n"
            f"• الصافي قبل العمولة: *${s['net_before_fee_usd']:+,.2f}* | *{s['net_before_fee_sar']:+,.2f} ر.س*\n"
            f"• عمولة 5%: *-${abs(s['commission_5pct_usd']):,.2f}* | *-{abs(s['commission_5pct_sar']):,.2f} ر.س*\n"
            f"• الصافي النهائي: *${s['net_after_fee_usd']:+,.2f}* | *{s['net_after_fee_sar']:+,.2f} ر.س*\n"
            f"• العائم الحالي: *${s['unrealized_usd']:+,.2f}* | *{s['unrealized_sar']:+,.2f} ر.س*"
        )
        self.send_telegram_alert(msg)
        return msg

    def cmd_forecast(self):
        msg = f"📈 هدف العقد: *+{EXIT_TARGET_CONTRACT_PCT:.0f}%* | الصفقات المغلقة: *{len(self.trade_history)}*"
        self.send_telegram_alert(msg)
        return msg

    def cmd_start(self):
        self.is_trading_active = True
        msg = "▶️ تم تفعيل التداول التلقائي."
        self.send_telegram_alert(msg)
        return msg

    def cmd_stop(self):
        self.is_trading_active = False
        msg = "🛑 تم إيقاف التداول التلقائي."
        self.send_telegram_alert(msg)
        return msg

    def handle_command(self, raw_text):
        cmd = (raw_text or "").strip().split()[0].lower().split("@")[0]
        mapping = {
            "/start": self.cmd_start, "/status": self.cmd_status, "/macro": self.cmd_macro,
            "/balance": self.cmd_balance, "/pnl": self.cmd_pnl, "/forecast": self.cmd_forecast,
            "/stop": self.cmd_stop,
        }
        fn = mapping.get(cmd)
        if fn:
            reply = fn()
            self.save_state()
            return reply
        return None

    def poll_telegram_commands(self):
        if TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            return
        params = {"timeout": 8}
        if self.last_update_id is not None:
            params["offset"] = self.last_update_id + 1
        try:
            resp = requests.get(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates", params=params, timeout=12).json()
            for upd in resp.get("result", []):
                self.last_update_id = upd["update_id"]
                cb = upd.get("callback_query")
                if cb:
                    data = cb.get("data", "")
                    if data.startswith("/"):
                        self.handle_command(data)
                    try:
                        requests.post(
                            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery",
                            json={"callback_query_id": cb.get("id")},
                            timeout=4,
                        )
                    except Exception:
                        pass
                else:
                    txt = (upd.get("message") or {}).get("text", "")
                    if txt.startswith("/"):
                        self.handle_command(txt)
        except Exception as e:
            logger.error("Telegram polling error: %s", e)

    def _maybe_scale_in_position(self, spread_pct, macro, now_str, mode_label):
        if not ENABLE_MULTI_CONTRACT_SCALING or self.positions == 0 or self.entry_price <= 0:
            return
        move_pct = (
            ((self.current_price - self.entry_price) / self.entry_price) * 100.0
            if self.positions > 0
            else ((self.entry_price - self.current_price) / self.entry_price) * 100.0
        )
        trend_ok = (spread_pct >= MIN_EMA_SPREAD_PCT) if self.positions > 0 else (spread_pct <= -MIN_EMA_SPREAD_PCT)
        if not trend_ok:
            return

        steps = [
            ("step1", PYRAMID_STEP_1_PCT, PYRAMID_STEP_1_ADD),
            ("step2", PYRAMID_STEP_2_PCT, PYRAMID_STEP_2_ADD),
        ]
        added_any = False
        for step_key, threshold_pct, add_qty in steps:
            if step_key in self.applied_pyramid_steps or move_pct < threshold_pct:
                continue
            current_qty = self.get_open_contracts_count()
            remaining = MAX_TOTAL_CONTRACTS - current_qty
            if remaining <= 0:
                break
            qty = min(max(1, add_qty), remaining)
            px = sample_contract_price()
            self.position_legs.append({
                "entry_spot": self.current_price,
                "contract_price": px,
                "contracts": qty,
                "step": step_key,
            })
            self.applied_pyramid_steps.append(step_key)
            self.documented_cost_usd += px * qty * OPTION_MULTIPLIER
            added_any = True
            ctype = "CALL" if self.positions > 0 else "PUT"
            self.send_telegram_alert(
                f"➕ *تعزيز عقود {ctype} ({mode_label})*\n"
                f"أضيف *{qty}* عقد بسعر *${px:.2f}* (الإجمالي المفتوح: *{self.get_open_contracts_count()}*)\n"
                f"المؤشر: *{self.current_price:,.2f}* | {now_str}"
            )
        if added_any:
            self.save_state()

    def run_strategy_cycle(self):
        today = self.get_today_str()
        if today != self.daily_date:
            self.daily_date, self.daily_start_equity, self.daily_trades_count = today, self.get_equity(), 0

        if ENABLE_MACRO_FILTER:
            prev_regime = (self.macro_state or {}).get("regime")
            self.macro_state = self.macro_analyzer.analyze(force=False)
            new_regime = self.macro_state.get("regime")
            if prev_regime and prev_regime != new_regime:
                self.send_telegram_alert(
                    f"🧭 *تغير حالة السوق الاقتصادية*\nمن *{prev_regime}* إلى *{new_regime}* ({self.macro_state.get('score', 0):+.2f})\nالسبب: {self.macro_state.get('reason', '')}"
                )
                self.save_state()
            self.maybe_send_live_macro_alert()

        df = self.calculate_indicators(self.fetch_spx_data())
        latest = df.iloc[-1]
        self.current_price = float(latest["close"])
        rsi = float(latest["rsi"]) if not np.isnan(latest["rsi"]) else 50.0
        ema9, ema21 = float(latest["ema_9"]), float(latest["ema_21"])
        volume_ratio = float(latest["volume_ratio"]) if not np.isnan(latest["volume_ratio"]) else 1.0
        self.effective_daily_cap = HIGH_LIQUIDITY_MAX_DAILY_TRADES if volume_ratio >= HIGH_LIQUIDITY_VOLUME_RATIO else BASE_MAX_DAILY_TRADES
        self.last_indicators = {"rsi": rsi, "ema_9": ema9, "ema_21": ema21, "volume_ratio": volume_ratio}

        if not self.is_trading_active or not self.is_spx_market_open():
            return

        macro = self.macro_state or {"bias": 0, "regime": "محايد", "near_high_impact_event": False}
        if BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS and macro.get("near_high_impact_event"):
            return

        now_str = self.get_now_eod().strftime("%Y-%m-%d %H:%M KSA")
        mode_label = DATA_SOURCE.upper()
        spread_pct = ((ema9 - ema21) / max(ema21, 1e-6)) * 100.0

        if self.positions == 0:
            if not self.is_daily_risk_ok() or self.daily_trades_count >= self.effective_daily_cap:
                return
            if (time.monotonic() - self.last_trade_ts) < TRADE_COOLDOWN_SECONDS:
                return

            bias = macro.get("bias", 0)
            long_bias_ok = (bias >= 1) if REQUIRE_TREND_BIAS else (bias >= 0)
            short_bias_ok = (bias <= -1) if REQUIRE_TREND_BIAS else (bias <= 0)

            allow_long = DIRECTION_MODE in ("long_only", "both")
            allow_short = DIRECTION_MODE in ("both", "short_only")

            if allow_long and spread_pct >= MIN_EMA_SPREAD_PCT and long_bias_ok and RSI_LONG_MIN < rsi < RSI_LONG_MAX:
                self.positions = 1
                self.entry_price = self.current_price
                self.entry_contract_price = sample_contract_price()
                self.position_legs = [{
                    "entry_spot": self.entry_price,
                    "contract_price": self.entry_contract_price,
                    "contracts": OPTION_CONTRACTS,
                    "step": "base",
                }]
                self.applied_pyramid_steps = []
                self.documented_cost_usd += self.entry_contract_price * OPTION_CONTRACTS * OPTION_MULTIPLIER
                self.position_exposure_pct = BASE_POSITION_PCT
                self.daily_trades_count += 1
                self.last_trade_ts = time.monotonic()
                self.save_state()
                caption = (
                    f"🚀 *دخول عقد CALL (محاكاة {mode_label})*\n"
                    f"المؤشر: *{self.entry_price:,.2f}* | العقد: *${self.entry_contract_price:.2f} × {OPTION_CONTRACTS}*"
                )
                if SEND_TRADE_CARDS:
                    img = render_trade_card_image(
                        "BUY", "CALL", self.entry_price, self.entry_contract_price,
                        regime=macro.get("regime", "محايد"), mode_label=mode_label, now_str=now_str,
                        contracts_qty=OPTION_CONTRACTS,
                    )
                    self.send_telegram_photo(img, caption)
                else:
                    self.send_telegram_alert(caption)
            elif allow_short and spread_pct <= -MIN_EMA_SPREAD_PCT and short_bias_ok and RSI_SHORT_MIN < rsi < RSI_SHORT_MAX:
                self.positions = -1
                self.entry_price = self.current_price
                self.entry_contract_price = sample_contract_price()
                self.position_legs = [{
                    "entry_spot": self.entry_price,
                    "contract_price": self.entry_contract_price,
                    "contracts": OPTION_CONTRACTS,
                    "step": "base",
                }]
                self.applied_pyramid_steps = []
                self.documented_cost_usd += self.entry_contract_price * OPTION_CONTRACTS * OPTION_MULTIPLIER
                self.position_exposure_pct = BASE_POSITION_PCT
                self.daily_trades_count += 1
                self.last_trade_ts = time.monotonic()
                self.save_state()
                caption = (
                    f"📉 *دخول عقد PUT (محاكاة {mode_label})*\n"
                    f"المؤشر: *{self.entry_price:,.2f}* | العقد: *${self.entry_contract_price:.2f} × {OPTION_CONTRACTS}*"
                )
                if SEND_TRADE_CARDS:
                    img = render_trade_card_image(
                        "SELL", "PUT", self.entry_price, self.entry_contract_price,
                        regime=macro.get("regime", "محايد"), mode_label=mode_label, now_str=now_str,
                        contracts_qty=OPTION_CONTRACTS,
                    )
                    self.send_telegram_photo(img, caption)
                else:
                    self.send_telegram_alert(caption)
        else:
            self._maybe_scale_in_position(spread_pct, macro, now_str, mode_label)
            pnl_usd, pnl_pct, entry_c, exit_c = self.compute_contract_pnl()
            if pnl_pct >= EXIT_TARGET_CONTRACT_PCT or pnl_pct <= -EXIT_STOP_CONTRACT_PCT:
                contract_type = "CALL" if self.positions > 0 else "PUT"
                entry_px = self.entry_price
                exit_px = self.current_price
                total_qty = self.get_open_contracts_count()
                self.cash += pnl_usd
                self.realized_pnl += pnl_usd
                if pnl_usd >= 0:
                    self.gross_profit_usd += pnl_usd
                    self.wins_count += 1
                else:
                    self.gross_loss_usd += abs(pnl_usd)
                    self.losses_count += 1

                self.trade_history.append({
                    "contract": contract_type, "entry": entry_px, "exit": exit_px,
                    "entry_contract_price": entry_c, "exit_contract_price": exit_c,
                    "contracts": total_qty, "legs": list(self.position_legs),
                    "pnl_usd": pnl_usd, "pnl_sar": to_sar(pnl_usd), "pnl_pct": pnl_pct,
                    "macro_regime": macro.get("regime"), "closed_at": self.get_now_eod().isoformat(),
                })
                self.positions = 0
                self.entry_price = 0.0
                self.entry_contract_price = 0.0
                self.position_legs = []
                self.applied_pyramid_steps = []
                self.position_exposure_pct = 0.0
                self.last_trade_ts = time.monotonic()
                self.save_state()
                icon = "🟢" if pnl_usd >= 0 else "🔴"
                caption = (
                    f"{icon} *إغلاق عقد {contract_type} (محاكاة {mode_label})*\n"
                    f"العقد: *${entry_c:.2f} → ${exit_c:.2f}* (×{total_qty})\n"
                    f"النتيجة: *${pnl_usd:+,.2f} ({to_sar(pnl_usd):+,.2f} ر.س | {pnl_pct:+.2f}%)*"
                )
                if SEND_TRADE_CARDS:
                    img = render_trade_card_image(
                        "CLOSE", contract_type, entry_px, entry_c,
                        exit_price=exit_px, exit_contract_px=exit_c,
                        pnl_usd=pnl_usd, pnl_pct=pnl_pct, regime=macro.get("regime", "محايد"),
                        mode_label=mode_label, now_str=now_str, contracts_qty=total_qty,
                    )
                    self.send_telegram_photo(img, caption)
                else:
                    self.send_telegram_alert(caption)


# --- Flask Health Server + Dedicated Telegram & Strategy Threads ---
app = Flask(__name__)
bot_instance = None
strategy_thread = None
telegram_thread = None
worker_lock = threading.Lock()
last_ping_ts = 0.0
last_heartbeat_ts = 0.0


def init_bot():
    global bot_instance
    if bot_instance is None:
        bot_instance = SPXSimulator(initial_capital=INITIAL_CAPITAL)
    return bot_instance


def telegram_loop():
    bot = init_bot()
    while True:
        try:
            bot.poll_telegram_commands()
        except Exception as e:
            logger.exception("Telegram loop error: %s", e)
        time.sleep(1)


def strategy_loop():
    global last_ping_ts, last_heartbeat_ts
    bot = init_bot()
    while True:
        try:
            last_heartbeat_ts = time.monotonic()
            bot.run_strategy_cycle()
            if KEEPALIVE_PING_URL and (time.monotonic() - last_ping_ts) >= KEEPALIVE_INTERVAL_SECONDS:
                last_ping_ts = time.monotonic()
                requests.get(KEEPALIVE_PING_URL, timeout=6)
        except Exception as e:
            logger.exception("Strategy loop error: %s", e)
        time.sleep(max(2, POLL_INTERVAL_SECONDS))


def ensure_workers_started():
    global strategy_thread, telegram_thread
    with worker_lock:
        init_bot()
        stale = (last_heartbeat_ts > 0) and ((time.monotonic() - last_heartbeat_ts) > 180)
        if strategy_thread is None or not strategy_thread.is_alive() or stale:
            strategy_thread = threading.Thread(target=strategy_loop, name="spx-strategy", daemon=True)
            strategy_thread.start()
        if telegram_thread is None or not telegram_thread.is_alive():
            telegram_thread = threading.Thread(target=telegram_loop, name="spx-telegram", daemon=True)
            telegram_thread.start()


@app.route("/")
@app.route("/health")
def health():
    ensure_workers_started()
    regime = bot_instance.macro_state.get("regime") if bot_instance else "initializing"
    return jsonify({
        "status": "ok",
        "data_source": DATA_SOURCE,
        "direction_mode": DIRECTION_MODE,
        "market_hours_only": MARKET_HOURS_ONLY,
        "option_contract_range": [OPTION_CONTRACT_MIN, OPTION_CONTRACT_MAX],
        "option_contracts": OPTION_CONTRACTS,
        "max_total_contracts": MAX_TOTAL_CONTRACTS,
        "macro_regime": regime,
        "strategy_alive": bool(strategy_thread and strategy_thread.is_alive()),
        "telegram_alive": bool(telegram_thread and telegram_thread.is_alive()),
    }), 200


@app.route("/macro-json")
def macro_json():
    ensure_workers_started()
    return jsonify(bot_instance.macro_state if bot_instance else {}), 200


@app.route("/pnl-json")
def pnl_json():
    ensure_workers_started()
    return jsonify(bot_instance.build_performance_summary() if bot_instance else {}), 200


if __name__ == "__main__":
    ensure_workers_started()
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
