# -*- coding: utf-8 -*-
"""
SPX Momentum & Liquidity Trading Bot (Simulation Mode)
Standalone Render Web Service + Background Loop + Macro Scenarios & High-Contrast Card Generator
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

# --- Paths & Timezone ---
STATE_FILE = os.getenv("STATE_FILE", "/tmp/spx_bot_state.json")
EOD_TIMEZONE = os.getenv("EOD_TIMEZONE", "Asia/Riyadh")
BOT_BRAND_NAME = os.getenv("BOT_BRAND_NAME", "Iris Ultra bot")
ARABIC_FONT_PATH = os.getenv("ARABIC_FONT_PATH", "")

# --- Telegram ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")

# --- Capital & Strategy ---
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "100000.0"))
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "0.75"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.75"))
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "15"))

RSI_LONG_MIN = float(os.getenv("RSI_LONG_MIN", "40.0"))
RSI_LONG_MAX = float(os.getenv("RSI_LONG_MAX", "75.0"))
RSI_SHORT_MIN = float(os.getenv("RSI_SHORT_MIN", "25.0"))
RSI_SHORT_MAX = float(os.getenv("RSI_SHORT_MAX", "60.0"))
BASE_POSITION_PCT = float(os.getenv("BASE_POSITION_PCT", "0.40"))

# --- Risk Management ---
BASE_MAX_DAILY_TRADES = int(os.getenv("BASE_MAX_DAILY_TRADES", "6"))
HIGH_LIQUIDITY_MAX_DAILY_TRADES = int(os.getenv("HIGH_LIQUIDITY_MAX_DAILY_TRADES", "12"))
HIGH_LIQUIDITY_VOLUME_RATIO = float(os.getenv("HIGH_LIQUIDITY_VOLUME_RATIO", "1.3"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "2.5"))

# --- Macro / News Sentiment Config ---
ENABLE_MACRO_FILTER = os.getenv("ENABLE_MACRO_FILTER", "true").lower() == "true"
BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS = os.getenv("BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS", "true").lower() == "true"
NEWS_CACHE_TTL_SECONDS = int(os.getenv("NEWS_CACHE_TTL_SECONDS", "900"))
NEWS_EVENT_BUFFER_MINUTES = int(os.getenv("NEWS_EVENT_BUFFER_MINUTES", "30"))
SEND_MACRO_CARD_ON_COMMAND = os.getenv("SEND_MACRO_CARD_ON_COMMAND", "true").lower() == "true"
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
    {"command": "pnl", "description": "حساب مجموع الأرباح والخسائر الحالية"},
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
}


def build_event_scenario(title, time_label="16:30 KSA", impact_label="أولوية مرتفعة"):
    low = (title or "").lower()
    for key, play in EVENT_PLAYBOOKS.items():
        if key in low or play["title_ar"].lower() in low:
            return {
                "title": play["title_ar"],
                "time": time_label,
                "impact": impact_label or play["impact"],
                "bull_case": play["bull_case"],
                "bear_case": play["bear_case"],
            }
    return {
        "title": title or "حدث اقتصادي أمريكي",
        "time": time_label,
        "impact": impact_label,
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
    """Clean, high-contrast economic brief card with highlighted title, impact, scenarios, and bot brand."""
    if not HAS_PIL:
        return None
    try:
        width, height = 1080, 640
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
            }
            card_title = title_map.get(raw_title, raw_title)
            card_impact = "HIGH PRIORITY" if macro_state.get("near_high_impact_event") else "ECONOMIC WATCH"
            bull_head = "BULLISH / POSITIVE IMPACT"
            bear_head = "BEARISH / NEGATIVE IMPACT"
            bull_txt = "Lower inflation / balanced growth eases yields and supports SPX upside."
            bear_txt = "Hotter inflation / sharp surprise lifts yields and pressures SPX."
            note_txt = "Avoid impulsive entries inside the high-impact news window; wait for confirmation."
        else:
            card_title = _format_ar_text(raw_title)
            card_impact = _format_ar_text(str(primary.get("impact", "أولوية مرتفعة")))
            bull_head = _format_ar_text("السيناريو الإيجابي (داعم للصعود)")
            bear_head = _format_ar_text("السيناريو السلبي (ضاغط على السوق)")
            bull_txt = _format_ar_text(str(primary.get("bull_case", "")))
            bear_txt = _format_ar_text(str(primary.get("bear_case", "")))
            note_txt = _format_ar_text(str(macro_state.get("reason", "")))

        # --- Header ---
        draw.rectangle([0, 0, width, 96], fill=(16, 29, 54))
        draw.rectangle([0, 92, width, 96], fill=regime_color)
        draw.text((42, 22), "ECONOMIC BRIEF  |  SPX MACRO RADAR", fill=(241, 245, 249), font=f_brand)
        draw.text((42, 54), f"{now_str}   |   Score: {score:+.2f}", fill=(148, 163, 184), font=f_sub)

        # Regime pill on header right
        draw.rounded_rectangle([width - 220, 26, width - 42, 70], radius=22, fill=regime_color)
        draw.text((width - 190, 36), regime_label, fill=(10, 18, 34), font=f_badge)

        # --- Highlight Event Card ---
        draw.rounded_rectangle([40, 122, width - 40, 260], radius=16, fill=(20, 36, 66), outline=(56, 189, 248), width=2)
        time_label = str(primary.get("time", "16:30 KSA"))
        draw.rounded_rectangle([64, 142, 232, 178], radius=10, fill=(14, 116, 144))
        draw.text((80, 149), time_label, fill=(248, 250, 252), font=f_badge)

        draw.rounded_rectangle([248, 142, 490, 178], radius=10, fill=(180, 83, 9))
        draw.text((266, 149), card_impact, fill=(255, 251, 235), font=f_badge)

        draw.text((64, 194), card_title, fill=(255, 255, 255), font=f_title)

        # --- Bullish & Bearish Scenario Boxes ---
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

        # --- Guard Note Bar ---
        draw.rounded_rectangle([40, 496, width - 40, 554], radius=12, fill=(30, 41, 59), outline=(245, 158, 11), width=1)
        draw.text((62, 514), note_txt[:96], fill=(253, 224, 71), font=f_sub)

        # --- Footer with Bot Brand ---
        draw.rectangle([0, height - 66, width, height], fill=(15, 23, 42))
        draw.line([(0, height - 66), (width, height - 66)], fill=(56, 189, 248), width=2)
        draw.rounded_rectangle([40, height - 52, 320, height - 14], radius=19, fill=(14, 165, 233))
        draw.text((62, height - 45), BOT_BRAND_NAME, fill=(10, 18, 34), font=f_badge)
        draw.text((width - 330, height - 42), "SPX Automated News Guard", fill=(148, 163, 184), font=f_sub)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf.getvalue()
    except Exception as e:
        logger.error("Failed to render macro card image: %s", e)
        return None


class MacroSentimentAnalyzer:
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

    def _default_events_for_window(self, window_label):
        if "16:30" in window_label:
            return [
                build_event_scenario("GDP", time_label=window_label, impact_label="أولوية مرتفعة"),
                build_event_scenario("PCE", time_label=window_label, impact_label="أولوية مرتفعة"),
            ]
        return [build_event_scenario("بيانات اقتصادية أمريكية", time_label=window_label, impact_label="أولوية مرتفعة")]

    def _build_fallback_result(self, reason, now_dt=None, near_event=False, active_window=None, score=0.0):
        now_dt = now_dt or datetime.now(self.tz)
        events = self._default_events_for_window(active_window or "16:30 KSA") if near_event else []
        return {
            "regime": "محايد",
            "bias": 0,
            "score": round(float(score), 2),
            "reason": reason,
            "source": "fallback_playbook",
            "near_high_impact_event": bool(near_event),
            "active_window": active_window,
            "events": events,
            "headlines": [f"{e['title']} ({e['time']}) — {e['impact']}" for e in events],
            "updated_at": now_dt.isoformat(),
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

    def _numeric_surprise(self, title_low, forecast, previous):
        f_val = self._to_float(forecast)
        p_val = self._to_float(previous)
        if f_val is None or p_val is None:
            return 0.0
        diff = f_val - p_val
        if diff == 0:
            return 0.0
        if any(k in title_low for k in ("cpi", "pce", "inflation", "unemployment", "claims")):
            return -0.6 if diff > 0 else 0.6
        return 0.6 if diff > 0 else -0.6

    def _parse_ff_xml(self, xml_text, now_dt):
        root = ET.fromstring(xml_text)
        score = 0.0
        near_event = False
        active_window = None
        events = []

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

            ev_dt = self._parse_event_dt(date_str, time_str)
            local_time_label = ev_dt.strftime("%H:%M KSA") if ev_dt else (time_str or date_str)
            if ev_dt is not None:
                diff_min = abs((now_dt - ev_dt).total_seconds()) / 60.0
                if impact == "high" and diff_min <= self.buffer_minutes:
                    near_event = True
                    active_window = local_time_label

            score += self._numeric_surprise(t_low, forecast, previous) * weight
            if impact in ("high", "medium") and title:
                prio = "أولوية مرتفعة" if impact == "high" else "أولوية متوسطة"
                events.append(build_event_scenario(title, time_label=local_time_label, impact_label=prio))

        return score, near_event, active_window, events[:6]

    def _parse_rss_headlines(self, xml_text):
        root = ET.fromstring(xml_text)
        score = 0.0
        events = []
        for item in root.findall(".//item")[:20]:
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
                prio = "إيجابي متوقع" if item_score > 0 else "سلبي متوقع"
                events.append(build_event_scenario(title, time_label="RSS", impact_label=prio))
        return score, events[:5]

    def analyze(self, force=False):
        now_mono = time.monotonic()
        if not force and (now_mono - self._cache_ts) < self.ttl_seconds:
            return self._cached_result

        now_dt = datetime.now(self.tz)
        manual_near, manual_window = self._manual_event_window(now_dt)

        total_score = 0.0
        near_event = manual_near
        active_window = manual_window
        collected_events = []
        sources_ok = []

        for url in self.feed_urls:
            try:
                resp = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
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
            reason = (
                f"نافذة خبر عالي التأثير ({manual_window}) — تجنب التذبذب"
                if manual_near
                else "تعذر جلب تغذية حية؛ الاعتماد على سيناريوهات المخاطر"
            )
            res = self._build_fallback_result(
                reason, now_dt=now_dt, near_event=manual_near, active_window=manual_window, score=0.0
            )
            self._cached_result = res
            self._cache_ts = now_mono
            return res

        if not collected_events and near_event:
            collected_events = self._default_events_for_window(active_window or "16:30 KSA")

        if near_event:
            regime, bias = "محايد", 0
            reason = f"نافذة خبر عالي التأثير ({active_window or 'قريب'}) — تجنب التذبذب"
        elif total_score >= 0.8:
            regime, bias = "إيجابي", 1
            reason = "معطيات اقتصادية/أخبار داعمة للاتجاه الصاعد"
        elif total_score <= -0.8:
            regime, bias = "سلبي", -1
            reason = "معطيات اقتصادية/أخبار ضاغطة على السوق"
        else:
            regime, bias = "محايد", 0
            reason = "إشارة اقتصادية غير حاسمة أو تذبذب"

        digest = hashlib.sha256(f"{regime}:{total_score:.2f}".encode()).hexdigest()[:8]
        res = {
            "regime": regime,
            "bias": bias,
            "score": round(total_score, 2),
            "reason": reason,
            "source": ",".join(sources_ok),
            "near_high_impact_event": near_event,
            "active_window": active_window,
            "events": collected_events[:5],
            "headlines": [f"{e['title']} ({e['time']}) — {e['impact']}" for e in collected_events[:5]],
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
        self.daily_start_equity = initial_capital
        self.daily_date = self.get_today_str()
        self.daily_trades_count = 0
        self.effective_daily_cap = BASE_MAX_DAILY_TRADES
        self.position_exposure_pct = 0.0

        self.macro_analyzer = MacroSentimentAnalyzer(
            feed_urls=NEWS_FEED_URLS,
            tz_name=EOD_TIMEZONE,
            ttl_seconds=NEWS_CACHE_TTL_SECONDS,
            buffer_minutes=NEWS_EVENT_BUFFER_MINUTES,
        )
        self.macro_state = self.macro_analyzer.analyze(force=True)

        restored = self.load_state()
        if not restored:
            self.save_state()

        self.register_telegram_commands()
        self.send_telegram_alert(
            f"🚀 *{BOT_BRAND_NAME} Started (Standalone Simulation)*\n"
            f"وضع البيانات: *{DATA_SOURCE}* (بدون ربط دراية)\n"
            f"حالة السوق الاقتصادية: *{self.macro_state['regime']}*\n"
            f"الرصيد النقدي: *${self.cash:,.2f}*"
        )

    def get_now_eod(self):
        return datetime.now(ZoneInfo(EOD_TIMEZONE))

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
            "daily_start_equity": self.daily_start_equity,
            "daily_date": self.daily_date,
            "daily_trades_count": self.daily_trades_count,
            "position_exposure_pct": self.position_exposure_pct,
            "macro_state": self.macro_state,
            "saved_at": self.get_now_eod().isoformat(),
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
                timeout=5,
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
        delta = df["close"].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
        rs = gain / loss
        df["rsi"] = 100 - (100 / (1 + rs))
        df["volume_avg_20"] = df["volume"].rolling(window=20).mean()
        df["volume_ratio"] = df["volume"] / df["volume_avg_20"].replace(0, np.nan)
        return df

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

    def send_telegram_photo(self, image_bytes, caption, reply_markup=None):
        if not image_bytes or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            self.send_telegram_alert(caption, reply_markup=reply_markup)
            return
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
                data={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "caption": caption,
                    "parse_mode": "Markdown",
                    "reply_markup": json.dumps(reply_markup or self.get_control_keyboard()),
                },
                files={"photo": ("macro_brief.png", image_bytes, "image/png")},
                timeout=15,
            )
            if not resp.ok:
                self.send_telegram_alert(caption, reply_markup=reply_markup)
        except Exception as e:
            logger.error("Telegram photo error: %s", e)
            self.send_telegram_alert(caption, reply_markup=reply_markup)

    def cmd_macro(self):
        self.macro_state = self.macro_analyzer.analyze(force=True)
        m = self.macro_state
        events = m.get("events") or []
        if events:
            blocks = []
            for ev in events[:3]:
                blocks.append(
                    f"🔔 *{ev['title']}* ({ev['time']}) — _{ev['impact']}_\n"
                    f"  • إيجابي: {ev['bull_case']}\n"
                    f"  • سلبي: {ev['bear_case']}"
                )
            details = "\n\n".join(blocks)
        else:
            details = "• لا توجد أحداث بارزة مسجلة حالياً"

        text = (
            "📰 *تحليل الأخبار والاتجاه الاقتصادي (SPX)*\n"
            f"حالة السوق: *{m['regime']}* ({m['score']:+.2f})\n"
            f"نافذة خبر خطير: *{'نعم' if m['near_high_impact_event'] else 'لا'}*\n"
            f"السبب: {m['reason']}\n\n"
            f"{details}\n\n"
            f"_{BOT_BRAND_NAME}_"
        )
        if SEND_MACRO_CARD_ON_COMMAND:
            img = render_macro_card_image(m, self.get_now_eod().strftime("%Y-%m-%d %H:%M KSA"))
            if img:
                self.send_telegram_photo(img, text)
                return text
        self.send_telegram_alert(text)
        return text

    def cmd_status(self):
        state = "نشط 🟢" if self.is_trading_active else "متوقف 🔴"
        m = self.macro_state or {}
        ind = self.last_indicators or {}
        pnl_usd, pnl_pct = self.get_unrealized_pnl()
        msg = (
            "📊 *حالة السوق والصفقات (SPX)*\n"
            f"وضع البيانات: *{DATA_SOURCE}* | البوت: *{state}*\n"
            f"اتجاه الأخبار/الاقتصاد: *{m.get('regime', 'محايد')}* ({m.get('score', 0):+.2f})\n"
            f"السعر الحالي: *{self.current_price:.2f}* | RSI: *{ind.get('rsi', 0):.2f}*\n"
            f"الربح/الخسارة العائمة: *${pnl_usd:+,.2f} ({pnl_pct:+.2f}%)*"
        )
        self.send_telegram_alert(msg)
        return msg

    def cmd_balance(self):
        unrealized_usd, _ = self.get_unrealized_pnl()
        msg = (
            "💰 *الرصيد الحالي*\n"
            f"النقد: *${self.cash:,.2f}* | القيمة: *${self.get_equity():,.2f}*\n"
            f"محقق: *${self.realized_pnl:+,.2f}* | عائم: *${unrealized_usd:+,.2f}*"
        )
        self.send_telegram_alert(msg)
        return msg

    def cmd_pnl(self):
        unrealized_usd, unrealized_pct = self.get_unrealized_pnl()
        total = self.realized_pnl + unrealized_usd
        msg = f"📊 *PnL الكلي:* *${total:+,.2f}* (عائم: {unrealized_pct:+.2f}%)"
        self.send_telegram_alert(msg)
        return msg

    def cmd_forecast(self):
        msg = f"📈 هدف الصفقة: *+{TAKE_PROFIT_PCT:.2f}%* | الصفقات المغلقة: *{len(self.trade_history)}*"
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
        today = self.get_today_str()
        if today != self.daily_date:
            self.daily_date = today
            self.daily_start_equity = self.get_equity()
            self.daily_trades_count = 0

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
        rsi = float(latest["rsi"]) if not np.isnan(latest["rsi"]) else 50.0
        ema9, ema21 = float(latest["ema_9"]), float(latest["ema_21"])
        volume_ratio = float(latest["volume_ratio"]) if not np.isnan(latest["volume_ratio"]) else 1.0
        self.effective_daily_cap = (
            HIGH_LIQUIDITY_MAX_DAILY_TRADES if volume_ratio >= HIGH_LIQUIDITY_VOLUME_RATIO else BASE_MAX_DAILY_TRADES
        )
        self.last_indicators = {"rsi": rsi, "ema_9": ema9, "ema_21": ema21, "volume_ratio": volume_ratio}

        if not self.is_trading_active:
            return

        macro = self.macro_state or {"bias": 0, "regime": "محايد", "near_high_impact_event": False}
        if BLOCK_ENTRIES_ON_HIGH_IMPACT_NEWS and macro.get("near_high_impact_event"):
            return

        if self.positions == 0:
            if not self.is_daily_risk_ok() or self.daily_trades_count >= self.effective_daily_cap:
                return
            bull_cross = ema9 > ema21 and prev["ema_9"] <= prev["ema_21"]
            bear_cross = ema9 < ema21 and prev["ema_9"] >= prev["ema_21"]
            if bull_cross and macro.get("bias", 0) >= 0 and RSI_LONG_MIN < rsi < RSI_LONG_MAX:
                self.positions = 1
                self.entry_price = self.current_price
                self.position_exposure_pct = BASE_POSITION_PCT
                self.daily_trades_count += 1
                self.save_state()
                self.send_telegram_alert(f"🚀 *SPX BUY* عند *{self.entry_price:.2f}* | *{macro.get('regime')}*")
            elif bear_cross and macro.get("bias", 0) <= 0 and RSI_SHORT_MIN < rsi < RSI_SHORT_MAX:
                self.positions = -1
                self.entry_price = self.current_price
                self.position_exposure_pct = BASE_POSITION_PCT
                self.daily_trades_count += 1
                self.save_state()
                self.send_telegram_alert(f"📉 *SPX SHORT* عند *{self.entry_price:.2f}* | *{macro.get('regime')}*")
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
                self.positions = 0
                self.entry_price = 0.0
                self.position_exposure_pct = 0.0
                self.save_state()
                self.send_telegram_alert(f"🔔 إغلاق صفقة: *${pnl_usd:+,.2f} ({pnl_pct:+.2f}%)*")


# --- Flask Health Server + Background Worker ---
app = Flask(__name__)
bot_instance = None
worker_started = False
worker_lock = threading.Lock()


def background_loop():
    global bot_instance
    bot_instance = SPXSimulator(initial_capital=INITIAL_CAPITAL)
    while True:
        try:
            bot_instance.poll_telegram_commands()
            bot_instance.run_strategy_cycle()
        except Exception as e:
            logger.exception("Unhandled error in background loop: %s", e)
        time.sleep(max(3, POLL_INTERVAL_SECONDS))


def ensure_worker_started():
    global worker_started
    with worker_lock:
        if not worker_started:
            t = threading.Thread(target=background_loop, name="spx-worker", daemon=True)
            t.start()
            worker_started = True


@app.route("/")
@app.route("/health")
def health():
    ensure_worker_started()
    regime = bot_instance.macro_state.get("regime") if bot_instance else "initializing"
    return jsonify({"status": "ok", "data_source": DATA_SOURCE, "macro_regime": regime}), 200


if __name__ == "__main__":
    ensure_worker_started()
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
