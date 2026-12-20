import os
import threading
from datetime import datetime, timezone
from flask import Flask
import requests

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

app = Flask(__name__)


def send_telegram(text: str, chat_id: str | None = None) -> None:
    target_chat = chat_id or CHAT_ID
    if not BOT_TOKEN or not target_chat:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={"chat_id": target_chat, "text": text}, timeout=15)
        if not r.ok:
            print("Telegram error:", r.status_code, r.text)
    except Exception as exc:
        print("Telegram exception:", exc)


def poll_telegram_updates() -> None:
    if not BOT_TOKEN:
        return
    offset = None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates"
    while True:
        try:
            params = {"timeout": 30}
            if offset is not None:
                params["offset"] = offset
            r = requests.get(url, params=params, timeout=40)
            if not r.ok:
                continue
            data = r.json()
            for item in data.get("result", []):
                offset = item["update_id"] + 1
                msg = item.get("message") or item.get("edited_message") or {}
                text = (msg.get("text") or "").strip()
                chat_id = (msg.get("chat") or {}).get("id")
                if not chat_id:
                    continue
                if text in ("/start", "/status"):
                    send_telegram("البوت شغال ومستعد على Render.", chat_id=str(chat_id))
        except Exception as exc:
            print("Polling error:", exc)


@app.get("/")
def health():
    return "Bot is running", 200


def startup_notify() -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    send_telegram(f"تم تشغيل البوت وتسجيل الدخول بنجاح ({now}).")
    threading.Thread(target=poll_telegram_updates, daemon=True).start()


startup_notify()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
