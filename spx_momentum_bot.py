import os
import time
import urllib.error
import urllib.parse
import urllib.request

TELEGRAM_BOT_TOKEN = os.environ.get(
    "TELEGRAM_BOT_TOKEN",
    "8716578802:AAFzB3Hw1KznAZoYabA5APMiMHb-zoZ580U",
).strip()

# استبدلي القيمة الافتراضية برقم Chat ID الخاص بك (أو ضعيه في Render Environment Variables)
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID").strip()


def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID or TELEGRAM_CHAT_ID == "YOUR_CHAT_ID":
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
    }).encode("utf-8")

    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except urllib.error.URLError as exc:
        print(f"Telegram error: {exc}")
        return False


def main() -> None:
    print("Iris Ultra bot starting...")
    send_telegram_message("Iris Ultra bot is online on Render.")

    while True:
        # ضعي هنا منطق المراقبة أو التنبيهات الخاص بـ SPX
        time.sleep(60)


if __name__ == "__main__":
    main()
