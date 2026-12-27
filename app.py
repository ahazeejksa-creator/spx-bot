# -*- coding: utf-8 -*-
"""
Iris Ultra - app.py
- Render Web Service health endpoint (/) so deployment stays alive
- Connects to IB Gateway via ib_insync (local or VPS host/port)
- Telegram notifications + /status, /eod, /weekly, /monthly commands
- Safe default: LIVE_TRADING_ENABLED=false until ready for live orders
"""

import asyncio
import datetime
import json
import os
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

# Python 3.14 compatibility: ensure MainThread has an event loop before importing ib_insync/eventkit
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
            print(f"[TG-SKIPPED] {text}")
            return
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, timeout=15) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        print(f"[TG-ERROR] {resp.status}: {body}")
        except Exception as exc:
            print(f"[TG-EXCEPTION] {exc}")

    async def poll_commands(self, bot: "IrisUltraBot") -> None:
        if not self.enabled:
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
                print(f"[TG-POLL-ERR] {exc}")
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
            print(f"[STATE-LOAD-ERR] {exc}")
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
            print(f"[IB-CONNECT-ERR] {exc}")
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
        print("[IB] Disconnected from Gateway.")
        asyncio.create_task(
            self.tg.send("⚠️ <b>انقطع الاتصال مع IB Gateway</b> — جاري إعادة المحاولة...")
        )

    def _on_ib_error(self, reqId, errorCode, errorString, contract) -> None:
        if errorCode in (2104, 2106, 2158):
            return
        msg = f"[IB-ERR {errorCode}] reqId={reqId}: {errorString}"
        print(msg)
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
        pnl_today = self.state.daily_pnl.get
