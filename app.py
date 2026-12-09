"""বটের প্রবেশ-বিন্দু। চালান: python app.py

- Telegram long-polling (Render-এ webhook-এর চেয়ে সহজ ও নির্ভরযোগ্য, শিডিউলার একই প্রসেসে)
- /health ছোট HTTP সার্ভার (Render পোর্ট চায়; UptimeRobot দিয়ে পিং করা যায়)
"""
import asyncio
import logging
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import config  # সবার আগে: cwd ঠিক করে (pyquotex-এর জন্য)

from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

import bot as handlers
from db import Database
from trader import TradeEngine

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# এই দুই লাইব্রেরি URL-এ বট টোকেন লগ করে ফেলে, তাই চুপ রাখি
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("app")


class _Health(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b"OK"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_HEAD = do_GET  # noqa: N815

    def log_message(self, *args):  # চুপ থাকুক
        pass


def start_health_server() -> None:
    server = HTTPServer(("0.0.0.0", config.PORT), _Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("হেলথ সার্ভার চালু, পোর্ট %s", config.PORT)


async def self_ping_loop() -> None:
    """Render ফ্রি প্ল্যানে ঘুম ঠেকাতে ১০ মিনিটে একবার নিজের /health-এ অনুরোধ পাঠায়।"""
    if not config.SELF_PING_URL:
        return
    url = config.SELF_PING_URL.rstrip("/") + "/health"

    def _hit() -> None:
        with urllib.request.urlopen(url, timeout=15) as resp:  # noqa: S310
            resp.read(2)

    while True:
        await asyncio.sleep(600)
        try:
            await asyncio.to_thread(_hit)
        except Exception as exc:
            log.warning("self-ping failed: %s", type(exc).__name__)


def build_application() -> Application:
    db = Database()

    async def notify(user_id: int, text: str) -> None:
        try:
            await application.bot.send_message(user_id, text)
        except Exception as exc:
            log.warning("notify failed for %s: %s", user_id, type(exc).__name__)

    engine = TradeEngine(db, notify)

    async def post_init(app: Application) -> None:
        interrupted_signals, interrupted_trades = db.recover_after_restart()
        if interrupted_signals or interrupted_trades:
            log.warning("রিস্টার্টে থেমে যাওয়া: সিগন্যাল %s, ট্রেড %s",
                        interrupted_signals, interrupted_trades)
        app.bot_data["scheduler_task"] = asyncio.create_task(engine.scheduler_loop())
        app.bot_data["ping_task"] = asyncio.create_task(self_ping_loop())

    async def post_shutdown(app: Application) -> None:
        for key in ("scheduler_task", "ping_task"):
            task = app.bot_data.get(key)
            if task:
                task.cancel()
        await engine.shutdown()

    application = (
        Application.builder()
        .token(config.TELEGRAM_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["db"] = db
    application.bot_data["engine"] = engine

    add = application.add_handler
    add(CommandHandler("id", handlers.cmd_id))
    add(CommandHandler(["start", "help"], handlers.cmd_start))
    add(CommandHandler("login", handlers.cmd_login))
    add(CommandHandler("cancelflow", handlers.cmd_cancelflow))
    add(CommandHandler("logout", handlers.cmd_logout))
    add(CommandHandler("balance", handlers.cmd_balance))
    add(CommandHandler("account", handlers.cmd_account))
    add(CommandHandler("settings", handlers.cmd_settings))
    for name in handlers.SETTINGS:
        add(CommandHandler(name, handlers._make_setting_handler(name)))
    add(CommandHandler("duration", handlers.cmd_duration))
    add(CommandHandler("martingale", handlers.cmd_martingale))
    add(CommandHandler("pause", handlers.cmd_pause))
    add(CommandHandler("resume", handlers.cmd_resume))
    add(CommandHandler("list", handlers.cmd_list))
    add(CommandHandler("cancel", handlers.cmd_cancel))
    add(CommandHandler("stats", handlers.cmd_stats))
    add(CommandHandler("trade", handlers.cmd_trade))
    add(CallbackQueryHandler(handlers.on_callback))
    add(MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.on_text))
    application.add_error_handler(handlers.on_error)
    return application


def main() -> None:
    if not config.TELEGRAM_TOKEN:
        sys.exit("TELEGRAM_TOKEN সেট করা নেই (Render → Environment)")
    if not config.ALLOWED_USER_IDS:
        log.warning("ALLOWED_USER_IDS খালি! কেউই বট ব্যবহার করতে পারবে না। "
                    "বটে /id পাঠিয়ে নিজের আইডি জেনে Environment-এ দিন।")
    start_health_server()
    if config.WARP_ENABLE and not config.QX_PROXY:
        import warp
        if warp.start():
            config.QX_PROXY = warp.SOCKS_URL
    application = build_application()
    log.info("বট চালু হচ্ছে (টাইমজোন %s)", config.TIMEZONE_NAME)
    application.run_polling(drop_pending_updates=True, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
