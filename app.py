# -*- coding: utf-8 -*-
"""
Iris Ultra - app.py
- Render Web Service health endpoint (/) so deployment stays alive
- Immediate crash & traceback logging (faulthandler + sys/threading excepthook)
- Connects to IB Gateway via ib_insync (local or VPS host/port)
- Telegram notifications + /status, /eod, /weekly, /monthly commands
"""

import asyncio
import atexit
import datetime
import faulthandler
import json
import os
import sys
import threading
import traceback
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

# Immediate unbuffered logs so Render never hides early exits
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

faulthandler.enable(all_threads=True)


def _log_excepthook(exc_type, exc_value, exc_tb):
    print("[FATAL-UNCAUGHT]", flush=True)
    traceback.print_exception(exc_type, exc_value, exc_tb, file=sys.stderr)


def _thread_excepthook(args):
    print(f"[FATAL-THREAD {args.thread.name}]", flush=True)
    traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback, file=sys.stderr)


def _on_exit():
    print("[PROCESS-EXIT] app.py is shutting down.", flush=True)


sys.excepthook = _log_excepthook
threading.excepthook = _thread_excepthook
atexit.register(_on_exit)

# Ensure MainThread has an event loop before importing ib_insync/eventkit
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import aiohttp
from flask import Flask, jsonify
from ib_insync import IB, Index, LimitOrder, MarketOrder, Option, util

# =========================
# Configuration
# =========================
PORT = int(os.getenv("PORT", "10000"))

ENABLE_IB_CONNECT = os.getenv("ENABLE_IB_CONNECT", "true").lower() == "true"
IB_HOST = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT = int(os.getenv("IB_PORT", "7496"))
IB_CLIENT_ID = int(os.getenv("IB_CLIENT_ID", "11"))

LIVE_TRADING_ENABLED = os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "true"

INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "10000.0"))
COMMISSION_PER_SIDE = float(os.getenv("COMMISSION_PER_SIDE", "1.99"))
DAILY_LOSS_LIMIT_PCT = float(os.getenv("DAILY_LOSS_LIMIT_PCT", "2.5"))
MIN_BALANCE_FOR_TRADES = float(os.getenv("MIN_BALANCE_FOR_TRADES", "300.0"))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

STATE_FILE = os.getenv("IRIS_STATE_FILE", "iris_ultra_state.json")
NY_TZ = ZoneInfo("America/New_York")
RIYADH_TZ = ZoneInfo("Asia/Riyadh")

US_HOLIDAYS = {
    datetime.date(2026, 1, 1),
    datetime.date(2026, 1, 19),
    datetime.date(2026, 2, 16),
    datetime.date(2026, 4, 3),
    datetime.date(2026, 5, 25),
    datetime.date(2026, 6, 19),
    datetime.date(2026, 7, 3),
    datetime.date(2026, 9, 7),
    datetime.date(2026, 11, 26),
    datetime.date(2026, 12, 25),
}


@dataclass
class TradeRecord:
    timestamp: str
    symbol: str
    side: str
    qty: int
    price: float
    commission: float
    realized_pnl: float = 0.0
    mode: str = "DRY_RUN"


@dataclass
class BotState:
    daily_pnl: Dict[str, float] = field(default_factory=dict)
    trades: List[TradeRecord] = field(default_factory=list)
    last_eod_sent: str = ""
    last_weekly_sent: str = ""
    last_monthly_sent: str = ""


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.token = token.strip()
        self.chat_id = chat_id.strip()
        self._offset: Optional[int] = None

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    async def send(self, text: str) -> None:
        if not self.enabled:
            print(f"[TG-SKIPPED] {text}", flush=True)
            return
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, timeout=15) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        print(f"[TG-ERROR] {resp.status}: {body}", flush=True)
        except Exception as exc:
            print(f"[TG-EXCEPTION] {exc}", flush=True)

    async def poll_commands(self, bot: "IrisUltraBot") -> None:
        if not self.enabled:
            print("[TG-POLL] Disabled (missing token or chat_id).", flush=True)
            return
        url = f"https://api.telegram.org/bot{self.token}/getUpdates"
        while True:
            try:
                params = {"timeout": 20}
                if self._offset is not None:
                    params["offset"] = self._offset
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, params=params, timeout=30) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            for upd in data.get("result", []):
                                self._offset = upd["update_id"] + 1
                                msg = upd.get("message", {})
                                chat_id = str(msg.get("chat", {}).get("id", ""))
                                text = (msg.get("text") or "").strip().lower()
                                if chat_id != self.chat_id:
                                    continue
                                await bot.handle_command(text)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"[TG-POLL-ERR] {exc}", flush=True)
                await asyncio.sleep(5)


class IrisUltraBot:
    def __init__(self):
        self.ib = IB()
        self.tg = TelegramNotifier(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
        self.state = self._load_state()
        self.account_id: str = ""
        self.net_liq: float = 0.0
        self.buying_power: float = 0.0
        self.halted_today: bool = False
        self._last_connected_state: Optional[bool] = None
        self._last_connect_err_tg: float = 0.0

    def _load_state(self) -> BotState:
        if not os.path.exists(STATE_FILE):
            return BotState()
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            trades = [TradeRecord(**t) for t in raw.get("trades", [])]
            return BotState(
                daily_pnl=raw.get("daily_pnl", {}),
                trades=trades,
                last_eod_sent=raw.get("last_eod_sent", ""),
                last_weekly_sent=raw.get("last_weekly_sent", ""),
                last_monthly_sent=raw.get("last_monthly_sent", ""),
            )
        except Exception as exc:
            print(f"[STATE-LOAD-ERR] {exc}", flush=True)
            return BotState()

    def _save_state(self) -> None:
        payload = {
            "daily_pnl": self.state.daily_pnl,
            "trades": [t.__dict__ for t in self.state.trades[-500:]],
            "last_eod_sent": self.state.last_eod_sent,
            "last_weekly_sent": self.state.last_weekly_sent,
            "last_monthly_sent": self.state.last_monthly_sent,
        }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    @staticmethod
    def is_market_open(now_ny: Optional[datetime.datetime] = None) -> bool:
        now_ny = now_ny or datetime.datetime.now(NY_TZ)
        if now_ny.weekday() >= 5 or now_ny.date() in US_HOLIDAYS:
            return False
        market_open = now_ny.replace(hour=9, minute=30, second=0, microsecond=0)
        market_close = now_ny.replace(hour=16, minute=0, second=0, microsecond=0)
        return market_open <= now_ny <= market_close

    async def connect_ib(self) -> bool:
        if not ENABLE_IB_CONNECT:
            return False
        if self.ib.isConnected():
            return True
        try:
            await self.ib.connectAsync(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID, timeout=12)
            accounts = self.ib.managedAccounts()
            self.account_id = accounts[0] if accounts else "UNKNOWN"
            await self.refresh_account_metrics()
            self.ib.disconnectedEvent += self._on_ib_disconnected
            self.ib.errorEvent += self._on_ib_error
            if self._last_connected_state is not True:
                self._last_connected_state = True
                mode_label = "LIVE ORDERS ON" if LIVE_TRADING_ENABLED else "SAFE / READ-ONLY (ORDERS OFF)"
                await self.tg.send(
                    f"✅ <b>Iris Ultra متصل بـ IB Gateway</b>\n"
                    f"الحساب: <code>{self.account_id}</code>\n"
                    f"العنوان: <code>{IB_HOST}:{IB_PORT}</code>\n"
                    f"الوضع: <b>{mode_label}</b>\n"
                    f"الرصيد (NetLiq): <b>${self.net_liq:,.2f}</b>"
                )
            return True
        except Exception as exc:
            self._last_connected_state = False
            print(f"[IB-CONNECT-ERR] {exc}", flush=True)
            now_ts = datetime.datetime.now().timestamp()
            if now_ts - self._last_connect_err_tg > 900:
                self._last_connect_err_tg = now_ts
                await self.tg.send(
                    f"⚠️ <b>تعذر الاتصال بـ IB Gateway</b> (<code>{IB_HOST}:{IB_PORT}</code>)\n"
                    f"إذا كنتِ على Render، تأكدي أن IB_HOST يشير إلى VPS شغال."
                )
            return False

    def _on_ib_disconnected(self) -> None:
        self._last_connected_state = False
        print("[IB] Disconnected from Gateway.", flush=True)
        asyncio.create_task(
            self.tg.send("⚠️ <b>انقطع الاتصال مع IB Gateway</b> — جاري إعادة المحاولة...")
        )

    def _on_ib_error(self, reqId, errorCode, errorString, contract) -> None:
        if errorCode in (2104, 2106, 2158):
            return
        msg = f"[IB-ERR {errorCode}] reqId={reqId}: {errorString}"
        print(msg, flush=True)
        if errorCode in (201, 202, 110, 135, 321, 502, 504):
            asyncio.create_task(self.tg.send(f"🛑 <b>تنبيه IBKR</b>\n<code>{msg}</code>"))

    async def refresh_account_metrics(self) -> None:
        if not self.ib.isConnected():
            return
        summary = await self.ib.accountSummaryAsync()
        for item in summary:
            if item.currency == "USD":
                if item.tag == "NetLiquidation":
                    self.net_liq = float(item.value)
                elif item.tag == "BuyingPower":
                    self.buying_power = float(item.value)

    async def get_spx_spot(self) -> Optional[float]:
        if not self.ib.isConnected():
            return None
        spx = Index("SPX", "CBOE")
        await self.ib.qualifyContractsAsync(spx)
        ticker = self.ib.reqMktData(spx, "", False, False)
        await asyncio.sleep(2.0)
        price = ticker.marketPrice()
        self.ib.cancelMktData(spx)
        if price and price == price and price > 0:
            return float(price)
        return None

    def _daily_loss_breached(self) -> bool:
        today = datetime.datetime.now(NY_TZ).strftime("%Y-%m-%d")
        pnl_today = self.state.daily_pnl.get(today, 0.0)
        base_capital = self.net_liq if self.net_liq > 0 else INITIAL_CAPITAL
        max_loss = -abs(base_capital * (DAILY_LOSS_LIMIT_PCT / 100.0))
        return pnl_today <= max_loss

    async def execute_option_order(
        self,
        expiry_yyyymmdd: str,
        strike: float,
        right: str,
        action: str,
        qty: int,
        limit_price: Optional[float] = None,
    ) -> None:
        await self.refresh_account_metrics()
        today = datetime.datetime.now(NY_TZ).strftime("%Y-%m-%d")

        if self._daily_loss_breached():
            self.halted_today = True
            await self.tg.send(f"🛑 تم إيقاف التداول اليومي بسبب بلوغ حد الخسارة ({DAILY_LOSS_LIMIT_PCT}%).")
            return

        if self.net_liq < MIN_BALANCE_FOR_TRADES:
            await self.tg.send(
                f"⚠️ <b>الرصيد غير كافٍ للتنفيذ</b>\n"
                f"الرصيد الحالي: <b>${self.net_liq:,.2f}</b> (الحد المطلوب: ${MIN_BALANCE_FOR_TRADES:,.2f})"
            )
            return

        commission_est = qty * COMMISSION_PER_SIDE

        if not LIVE_TRADING_ENABLED:
            rec = TradeRecord(
                timestamp=datetime.datetime.now(RIYADH_TZ).isoformat(),
                symbol=f"SPX {expiry_yyyymmdd} {strike}{right}",
                side=action,
                qty=qty,
                price=limit_price or 0.0,
                commission=commission_est,
                mode="DRY_RUN",
            )
            self.state.trades.append(rec)
            self._save_state()
            await self.tg.send(
                f"🧪 <b>إشارة محفوظة (وضع الأمان - بدون تنفيذ حي)</b>\n"
                f"{action} {qty}x <code>{rec.symbol}</code> @ {limit_price or 'MKT'}\n"
                f"عمولة تقديرية: ${commission_est:.2f}"
            )
            return

        contract = Option("SPX", expiry_yyyymmdd, strike, right, "SMART")
        await self.ib.qualifyContractsAsync(contract)
        order = LimitOrder(action, qty, limit_price) if limit_price else MarketOrder(action, qty)
        trade = self.ib.placeOrder(contract, order)
        await asyncio.sleep(1.5)

        fill_price = trade.orderStatus.avgFillPrice or (limit_price or 0.0)
        rec = TradeRecord(
            timestamp=datetime.datetime.now(RIYADH_TZ).isoformat(),
            symbol=f"SPX {expiry_yyyymmdd} {strike}{right}",
            side=action,
            qty=qty,
            price=float(fill_price),
            commission=commission_est,
            mode="LIVE",
        )
        self.state.trades.append(rec)
        self.state.daily_pnl[today] = self.state.daily_pnl.get(today, 0.0) - commission_est
        self._save_state()
        await self.tg.send(
            f"🚀 <b>تم إرسال أمر حقيقي</b>\n"
            f"{action} {qty}x <code>{rec.symbol}</code>\n"
            f"الحالة: <code>{trade.orderStatus.status}</code>"
        )

    def _build_report(self, period: str) -> str:
        now_ny = datetime.datetime.now(NY_TZ)
        today_str = now_ny.strftime("%Y-%m-%d")

        if period == "eod":
            total = self.state.daily_pnl.get(today_str, 0.0)
            title = f"📊 تقرير نهاية اليوم ({today_str})"
        elif period == "weekly":
            cutoff = (now_ny - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
            total = sum(v for d, v in self.state.daily_pnl.items() if d >= cutoff)
            title = "📈 التقرير الأسبوعي (آخر 7 أيام)"
        else:
            prefix = now_ny.strftime("%Y-%m")
            total = sum(v for d, v in self.state.daily_pnl.items() if d.startswith(prefix))
            title = f"🗓️ التقرير الشهري ({prefix})"

        return (
            f"{title}\n"
            f"الحساب: <code>{self.account_id or 'N/A'}</code>\n"
            f"الرصيد الحالي: <b>${self.net_liq:,.2f}</b>\n"
            f"صافي PnL المسجل: <b>${total:,.2f}</b>"
        )

    async def handle_command(self, cmd: str) -> None:
        if cmd == "/status":
            connected = self.ib.isConnected()
            await self.refresh_account_metrics()
            spot = await self.get_spx_spot() if connected else None
            await self.tg.send(
                f"📡 <b>حالة البوت</b>\n"
                f"الاتصال بـ Gateway: <b>{'متصل ✅' if connected else 'غير متصل ❌'}</b>\n"
                f"التداول الحي: <b>{'مفعّل' if LIVE_TRADING_ENABLED else 'معطّل (أمان)'}</b>\n"
                f"الرصيد: <b>${self.net_liq:,.2f}</b>\n"
                f"SPX Spot: <b>{spot if spot else 'غير متاح'}</b>"
            )
        elif cmd == "/eod":
            await self.tg.send(self._build_report("eod"))
        elif cmd == "/weekly":
            await self.tg.send(self._build_report("weekly"))
        elif cmd == "/monthly":
            await self.tg.send(self._build_report("monthly"))

    async def _scheduled_reports_loop(self) -> None:
        while True:
            now_ny = datetime.datetime.now(NY_TZ)
            today_str = now_ny.strftime("%Y-%m-%d")
            month_str = now_ny.strftime("%Y-%m")

            if now_ny.hour == 16 and now_ny.minute >= 15 and self.state.last_eod_sent != today_str:
                await self.refresh_account_metrics()
                await self.tg.send(self._build_report("eod"))
                self.state.last_eod_sent = today_str
                self._save_state()

                if now_ny.weekday() == 4 and self.state.last_weekly_sent != today_str:
                    await self.tg.send(self._build_report("weekly"))
                    self.state.last_weekly_sent = today_str
                    self._save_state()

                if self.state.last_monthly_sent != month_str:
                    await self.tg.send(self._build_report("monthly"))
                    self.state.last_monthly_sent = month_str
                    self._save_state()

            await asyncio.sleep(30)

    async def run(self) -> None:
        print("[BOT-LOOP] Starting Telegram poller and scheduled reports...", flush=True)
        poll_task = asyncio.create_task(self.tg.poll_commands(self))
        report_task = asyncio.create_task(self._scheduled_reports_loop())
        try:
            while True:
                if ENABLE_IB_CONNECT:
                    ok = await self.connect_ib()
                    if ok:
                        await self.refresh_account_metrics()
                        if self.is_market_open() and not self.halted_today:
                            pass
                await asyncio.sleep(30)
        except Exception as exc:
            print(f"[BOT-LOOP-ERROR] {exc}", flush=True)
            traceback.print_exc()
        finally:
            poll_task.cancel()
            report_task.cancel()
            if self.ib.isConnected():
                self.ib.disconnect()


bot = IrisUltraBot()
web_app = Flask(__name__)


@web_app.route("/")
@web_app.route("/health")
def health():
    return jsonify(
        {
            "status": "ok",
            "ib_enabled": ENABLE_IB_CONNECT,
            "ib_connected": bot.ib.isConnected(),
            "live_trading_enabled": LIVE_TRADING_ENABLED,
            "net_liq": bot.net_liq,
        }
    )


def _start_bot_thread() -> None:
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        util.patchAsyncio()
        loop.run_until_complete(bot.run())
    except Exception as exc:
        print(f"[BOT-THREAD-FATAL] {exc}", flush=True)
        traceback.print_exc()


if __name__ == "__main__":
    print(f"[BOOT] Starting Flask on 0.0.0.0:{PORT} | IB_HOST={IB_HOST}:{IB_PORT}", flush=True)
    threading.Thread(target=_start_bot_thread, name="IrisBotThread", daemon=True).start()
    try:
        web_app.run(host="0.0.0.0", port=PORT, use_reloader=False)
    except Exception as exc:
        print(f"[FLASK-FATAL] {exc}", flush=True)
        traceback.print_exc()
        sys.exit(1)
