"""Telegram বটের কমান্ড ও বার্তা হ্যান্ডলার। (ইউজারকে দেখানো সব লেখা বাংলায়)"""
import asyncio
import logging
import re
import time
import uuid
from datetime import datetime
from functools import wraps
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import config
from db import Database
from signal_parser import parse_signals
from trader import ConnectError, TradeEngine, fmt_money, fmt_time

log = logging.getLogger("bot")

PIN_TIMEOUT = 180
PREVIEW_TTL = 600
MAX_SIGNALS_PER_PASTE = 200

HELP_TEXT = f"""🤖 Quotex অটো-ট্রেড বট

১) শুরু করুন
/login — Quotex ইমেইল ও পাসওয়ার্ড যুক্ত করুন (প্রয়োজনে ইমেইলে আসা PIN দিন)
/account — ডেমো / রিয়াল বেছে নিন (ডিফল্ট: ডেমো)
/balance — ব্যালেন্স দেখুন

২) সিগন্যাল দিন
সিগন্যাল লিস্ট সরাসরি এখানে পেস্ট করুন, যেমন:
14:30 EURUSD CALL
14:35 GBPUSD_otc PUT M5
সময় সবসময় {config.TIMEZONE_NAME} (বাংলাদেশ) সময়। প্রিভিউ দেখে ✅ চাপলে শিডিউল হবে।
/list — অপেক্ষমাণ সিগন্যাল | /cancel <নম্বর> বা /cancel all

৩) সেটিং (প্রতিটি ঝুঁকি-সীমা নিজে ঠিক করুন)
/amount 1 — প্রতি ট্রেডে ডলার
/duration 60 — ডিফল্ট সেকেন্ড (সিগন্যালে M5 থাকলে সেটাই চলবে)
/maxtrades 20 — দিনে সর্বোচ্চ ট্রেড (0 = সীমাহীন)
/stoploss 10 — দিনে এত ডলার হারলে আজ বন্ধ (0 = বন্ধ)
/takeprofit 20 — দিনে এত ডলার জিতলে আজ বন্ধ (0 = বন্ধ)
/minpayout 80 — পেআউট এর নিচে হলে বাদ (0 = বন্ধ)
/martingale 2 2.0 — হারলে সর্বোচ্চ কয়বার, কত গুণ (0 = বন্ধ, সর্বোচ্চ ৩)
/settings — সব সেটিং দেখুন

৪) নিয়ন্ত্রণ
/pause — নতুন ট্রেড বন্ধ | /resume — আবার চালু
/stats — আজকের ফলাফল ও শেষ ট্রেড
/trade EURUSD call 60 — এখনই একটা ট্রেড
/logout — অ্যাকাউন্ট ও পাসওয়ার্ড মুছুন
/cancelflow — চলমান লগইন বাতিল
/id — আপনার Telegram আইডি"""

# সেটিং কমান্ড: নাম -> (ডাটাবেস কলাম, টাইপ, ন্যূনতম, সর্বোচ্চ, বাংলা নাম)
SETTINGS = {
    "amount": ("amount", float, 1.0, config.HARD_MAX_AMOUNT, "ট্রেডের পরিমাণ ($)"),
    "maxtrades": ("daily_max_trades", int, 0, 500, "দৈনিক সর্বোচ্চ ট্রেড"),
    "stoploss": ("daily_stop_loss", float, 0, 100000, "দৈনিক স্টপ-লস ($)"),
    "takeprofit": ("daily_take_profit", float, 0, 100000, "দৈনিক টেক-প্রফিট ($)"),
    "minpayout": ("min_payout", int, 0, 95, "ন্যূনতম পেআউট (%)"),
}


# ----------------------------------------------------------------- সহায়ক
def _engine(context: ContextTypes.DEFAULT_TYPE) -> TradeEngine:
    return context.application.bot_data["engine"]


def _db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


def _flows(context: ContextTypes.DEFAULT_TYPE) -> dict[int, dict[str, Any]]:
    return context.application.bot_data.setdefault("flows", {})


def _previews(context: ContextTypes.DEFAULT_TYPE) -> dict[str, dict[str, Any]]:
    return context.application.bot_data.setdefault("previews", {})


def allowed(func):
    """শুধু ALLOWED_USER_IDS-এর ব্যবহারকারীরা চালাতে পারবে; প্রাইভেট চ্যাটে।"""
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        chat = update.effective_chat
        if user is None or chat is None:
            return
        if chat.type != "private":
            return
        if user.id not in config.ALLOWED_USER_IDS:
            await context.bot.send_message(
                chat.id,
                "⛔ আপনার এই বট ব্যবহারের অনুমতি নেই।\n"
                f"আপনার আইডি: {user.id}\nএটি বটের মালিককে দিন।")
            return
        return await func(update, context)
    return wrapper


async def _reply(update: Update, text: str, **kwargs: Any) -> None:
    if update.effective_chat:
        await update.get_bot().send_message(update.effective_chat.id, text, **kwargs)


# ----------------------------------------------------------------- কমান্ড
async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user:
        await _reply(update, f"আপনার Telegram আইডি: {update.effective_user.id}")


@allowed
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _db(context).get_user(update.effective_user.id)
    await _reply(update, HELP_TEXT)


@allowed
async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    _flows(context)[uid] = {"state": "email", "ts": time.time()}
    await _reply(update, "📧 আপনার Quotex ইমেইল পাঠান।\n(বাতিল করতে /cancelflow)")


@allowed
async def cmd_cancelflow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    flow = _flows(context).pop(uid, None)
    if flow and flow.get("future") and not flow["future"].done():
        flow["future"].cancel()
    await _reply(update, "বাতিল করা হয়েছে।")


@allowed
async def cmd_logout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _engine(context).logout(update.effective_user.id)
    await _reply(update, "🔒 অ্যাকাউন্ট ও সংরক্ষিত পাসওয়ার্ড মুছে ফেলা হয়েছে। অপেক্ষমাণ সিগন্যালও বাতিল।")


@allowed
async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    user = _db(context).get_user(uid)
    await _reply(update, "⏳ ব্যালেন্স আনছি...")
    try:
        bal = await asyncio.wait_for(_engine(context).balance(uid), timeout=60)
    except ConnectError as exc:
        await _reply(update, f"❌ {exc}")
        return
    except Exception as exc:
        log.exception("balance")
        await _reply(update, f"❌ ব্যালেন্স আনা যায়নি ({type(exc).__name__})")
        return
    acc = "🧪 ডেমো" if user["account"] == "PRACTICE" else "💰 রিয়াল"
    await _reply(update, f"{acc} ব্যালেন্স: {bal:.2f}$")


@allowed
async def cmd_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = _db(context).get_user(update.effective_user.id)
    now = "ডেমো" if user["account"] == "PRACTICE" else "রিয়াল"
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🧪 ডেমো", callback_data="acct:PRACTICE"),
        InlineKeyboardButton("💰 রিয়াল", callback_data="acct:REAL"),
    ]])
    await _reply(update, f"এখন সক্রিয়: {now}\nকোনটাতে ট্রেড হবে?", reply_markup=kb)


@allowed
async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = _db(context).get_user(update.effective_user.id)
    acc = "ডেমো" if u["account"] == "PRACTICE" else "রিয়াল"
    mtg = "বন্ধ" if not u["mtg_steps"] else f"{u['mtg_steps']} ধাপ × {u['mtg_mult']}"
    off = lambda v, unit="": "বন্ধ" if not v else f"{v}{unit}"  # noqa: E731
    await _reply(update, (
        "⚙️ আপনার সেটিং\n"
        f"অ্যাকাউন্ট: {acc}\n"
        f"লগইন: {u['email'] or 'নেই'}\n"
        f"পরিমাণ: {u['amount']}$ | ডিফল্ট সময়: {u['duration']}s\n"
        f"দৈনিক সর্বোচ্চ ট্রেড: {off(u['daily_max_trades'])}\n"
        f"দৈনিক স্টপ-লস: {off(u['daily_stop_loss'], '$')}\n"
        f"দৈনিক টেক-প্রফিট: {off(u['daily_take_profit'], '$')}\n"
        f"ন্যূনতম পেআউট: {off(u['min_payout'], '%')}\n"
        f"মার্টিনগেল: {mtg}\n"
        f"অটো-ট্রেড: {'⏸️ বিরতি' if u['paused'] else '▶️ চালু'}"))


def _make_setting_handler(cmd: str):
    col, typ, lo, hi, label = SETTINGS[cmd]

    @allowed
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not context.args:
            await _reply(update, f"ব্যবহার: /{cmd} <সংখ্যা>  ({lo} থেকে {hi})")
            return
        try:
            value = typ(context.args[0].replace(",", "."))
        except ValueError:
            await _reply(update, "❌ সংখ্যা দিন।")
            return
        if not (lo <= value <= hi):
            await _reply(update, f"❌ মান {lo} থেকে {hi}-এর মধ্যে হতে হবে।")
            return
        _db(context).update_user(update.effective_user.id, **{col: value})
        await _reply(update, f"✅ {label}: {value}")
    return handler


@allowed
async def cmd_duration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    allowed_txt = ", ".join(str(d) for d in config.ALLOWED_DURATIONS)
    try:
        value = int(context.args[0])
    except (IndexError, ValueError):
        await _reply(update, f"ব্যবহার: /duration <সেকেন্ড>\nসমর্থিত: {allowed_txt}")
        return
    if value not in config.ALLOWED_DURATIONS:
        await _reply(update, f"❌ সমর্থিত: {allowed_txt}")
        return
    _db(context).update_user(update.effective_user.id, duration=value)
    await _reply(update, f"✅ ডিফল্ট সময়: {value} সেকেন্ড")


@allowed
async def cmd_martingale(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        steps = int(context.args[0])
        mult = float(context.args[1].replace(",", ".")) if len(context.args) > 1 else 2.0
    except (IndexError, ValueError):
        await _reply(update, "ব্যবহার: /martingale <ধাপ 0-3> <গুণক 1.1-3>\nউদাহরণ: /martingale 2 2.0")
        return
    if not (0 <= steps <= 3 and 1.1 <= mult <= 3.0):
        await _reply(update, "❌ ধাপ 0-3 এবং গুণক 1.1-3.0 হতে হবে।")
        return
    _db(context).update_user(update.effective_user.id, mtg_steps=steps, mtg_mult=mult)
    if steps == 0:
        await _reply(update, "✅ মার্টিনগেল বন্ধ।")
    else:
        await _reply(update, f"✅ মার্টিনগেল: হারলে সর্বোচ্চ {steps} বার, প্রতিবার {mult} গুণ।\n"
                             "⚠️ এটি ঝুঁকি দ্রুত বাড়ায়। /stoploss অবশ্যই সেট করুন।")


@allowed
async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _db(context).update_user(update.effective_user.id, paused=1)
    await _reply(update, "⏸️ নতুন ট্রেড বন্ধ। (চলমান ট্রেড শেষ হবে) আবার চালাতে /resume")


@allowed
async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _db(context).update_user(update.effective_user.id, paused=0)
    await _reply(update, "▶️ অটো-ট্রেড চালু।")


@allowed
async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    rows = _db(context).pending_signals(uid, 60)
    if not rows:
        await _reply(update, "কোনো অপেক্ষমাণ সিগন্যাল নেই।")
        return
    lines = [f"#{r['id']}  {fmt_time(r['run_at'], True)}  {r['asset']} {r['direction'].upper()} {r['duration']}s"
             for r in rows]
    await _reply(update, "📋 অপেক্ষমাণ সিগন্যাল:\n" + "\n".join(lines) +
                 "\n\nবাতিল: /cancel <নম্বর> বা /cancel all")


@allowed
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not context.args:
        await _reply(update, "ব্যবহার: /cancel <নম্বর> অথবা /cancel all")
        return
    arg = context.args[0].lstrip("#").lower()
    if arg == "all":
        n = _db(context).cancel_all_pending(uid)
        await _reply(update, f"🗑️ {n}টি সিগন্যাল বাতিল।")
    elif arg.isdigit():
        ok = _db(context).cancel_signal(uid, int(arg))
        await _reply(update, "🗑️ বাতিল হয়েছে।" if ok else "❌ এই নম্বর অপেক্ষমাণ নেই।")
    else:
        await _reply(update, "ব্যবহার: /cancel <নম্বর> অথবা /cancel all")


@allowed
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    s = _db(context).day_stats(uid)
    rows = _db(context).recent_trades(uid, 8)
    lines = [f"📊 আজকের ফলাফল ({config.TIMEZONE_NAME})",
             f"ট্রেড: {int(s['trades'])} | জিত: {int(s['wins'])} | হার: {int(s['losses'])}",
             f"নিট: {fmt_money(s['net'])}"]
    if rows:
        lines.append("\nশেষ ট্রেড:")
        for r in rows:
            lines.append(f"{fmt_time(r['opened_at'])} {r['asset']} {r['direction'].upper()} "
                         f"{r['amount']}$ → {r['status']} {fmt_money(r['profit'])}")
    await _reply(update, "\n".join(lines))


@allowed
async def cmd_trade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    args = context.args
    if len(args) < 2 or args[1].lower() not in ("call", "put"):
        await _reply(update, "ব্যবহার: /trade EURUSD call 60\n(পরিমাণ /amount থেকে নেওয়া হয়)")
        return
    user = _db(context).get_user(uid)
    try:
        duration = int(args[2]) if len(args) > 2 else int(user["duration"])
    except ValueError:
        await _reply(update, "❌ সেকেন্ড সংখ্যা হতে হবে।")
        return
    if duration not in config.ALLOWED_DURATIONS:
        await _reply(update, "❌ এই সময় সমর্থিত নয়। /duration দেখুন।")
        return
    asset = re.sub(r"[^A-Za-z0-9_]", "", args[0]).upper().replace("_OTC", "_otc")
    if not asset:
        await _reply(update, "❌ অ্যাসেটের নাম ভুল।")
        return
    run_at = int(time.time()) + 3
    added, _dup = _db(context).add_signals(
        uid, [{"asset": asset, "direction": args[1].lower(), "run_at": run_at, "duration": duration}])
    await _reply(update, "⏳ ট্রেড পাঠানো হচ্ছে..." if added else "❌ একই ট্রেড ইতিমধ্যে আছে।")


# ----------------------------------------------------- লগইন ধাপ ও সিগন্যাল পেস্ট
@allowed
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if msg is None or not msg.text:
        return
    uid = update.effective_user.id
    flows = _flows(context)
    flow = flows.get(uid)
    text = msg.text.strip()

    if flow and time.time() - flow.get("ts", 0) > 900:
        flows.pop(uid, None)
        flow = None

    if flow:
        state = flow["state"]
        if state == "email":
            if "@" not in text or " " in text or len(text) > 120:
                await _reply(update, "❌ ইমেইল ঠিক মনে হচ্ছে না। আবার পাঠান (বাতিল: /cancelflow)।")
                return
            flow.update(state="password", email=text, ts=time.time())
            await _reply(update, "🔑 এবার Quotex পাসওয়ার্ড পাঠান।\n"
                                 "(নিরাপত্তার জন্য পাঠানোর পরই আমি মেসেজটি মুছে দেব)")
            return
        if state == "password":
            try:
                await msg.delete()
            except Exception:
                await _reply(update, "⚠️ পাসওয়ার্ড মেসেজ মুছতে পারিনি, নিজে মুছে ফেলুন।")
            email, password = flow["email"], text
            flow.update(state="logging_in", ts=time.time())
            await _reply(update, "⏳ লগইন করছি... ইমেইলে PIN এলে এখানে পাঠাবেন।")
            context.application.create_task(_do_login(context, uid, email, password))
            return
        if state == "pin":
            digits = re.sub(r"\D", "", text)
            if not digits:
                await _reply(update, "❌ শুধু PIN-এর সংখ্যা পাঠান।")
                return
            fut: asyncio.Future = flow["future"]
            if not fut.done():
                fut.set_result(digits)
            try:
                await msg.delete()
            except Exception:
                pass
            flow["state"] = "logging_in"
            return
        if state == "logging_in":
            await _reply(update, "⏳ লগইন চলছে, একটু অপেক্ষা করুন।")
            return

    # সাধারণ লেখা => সিগন্যাল লিস্ট হিসেবে পার্স
    await _handle_signal_paste(update, context, text)


async def _do_login(context: ContextTypes.DEFAULT_TYPE, uid: int, email: str, password: str) -> None:
    bot = context.application.bot
    flows = _flows(context)

    async def ask_pin(_prompt: str) -> str:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        flows[uid] = {"state": "pin", "future": fut, "ts": time.time()}
        await bot.send_message(
            uid, "📨 Quotex আপনার ইমেইলে একটি PIN পাঠিয়েছে।\n"
                 f"ওই সংখ্যাটা এখানে পাঠান ({PIN_TIMEOUT // 60} মিনিটের মধ্যে)।")
        return await asyncio.wait_for(fut, timeout=PIN_TIMEOUT)

    try:
        ok, reason = await _engine(context).login(uid, email, password, ask_pin)
    except Exception as exc:  # শেষ ভরসা
        log.exception("login crashed")
        ok, reason = False, type(exc).__name__
    finally:
        flows.pop(uid, None)
    if ok:
        await bot.send_message(uid, "✅ লগইন সফল! এখন সিগন্যাল লিস্ট পেস্ট করতে পারেন।\n"
                                    "প্রথমে ডেমোতে পরীক্ষা করুন। /account দিয়ে অ্যাকাউন্ট দেখুন।")
    else:
        await bot.send_message(uid, f"❌ লগইন হয়নি: {reason}\nআবার চেষ্টা করতে /login")


async def _handle_signal_paste(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    uid = update.effective_user.id
    user = _db(context).get_user(uid)
    good, bad = parse_signals(text)
    if not good and not bad:
        await _reply(update, "সিগন্যাল বুঝতে পারিনি। উদাহরণ:\n14:30 EURUSD CALL\n/help দেখুন।")
        return
    if not good:
        lines = [f"• {b.line[:50]} — {b.reason}" for b in bad[:15]]
        await _reply(update, "❌ কোনো সিগন্যাল নেওয়া যায়নি:\n" + "\n".join(lines))
        return
    if len(good) > MAX_SIGNALS_PER_PASTE:
        await _reply(update, f"❌ একবারে সর্বোচ্চ {MAX_SIGNALS_PER_PASTE}টি সিগন্যাল দিন।")
        return

    items = [{"asset": s.asset, "direction": s.direction, "run_at": int(s.run_at.timestamp()),
              "duration": s.duration or int(user["duration"])} for s in good]
    token = uuid.uuid4().hex[:10]
    previews = _previews(context)
    now = time.time()
    for k in [k for k, v in previews.items() if now - v["ts"] > PREVIEW_TTL]:
        previews.pop(k, None)
    previews[token] = {"uid": uid, "items": items, "ts": now}

    acc = "🧪 ডেমো" if user["account"] == "PRACTICE" else "💰 রিয়াল"
    lines = [f"📋 {len(items)}টি সিগন্যাল পেয়েছি | অ্যাকাউন্ট: {acc} | প্রতি ট্রেড: {user['amount']}$"]
    for it in items[:40]:
        lines.append(f"{fmt_time(it['run_at'], True)}  {it['asset']} {it['direction'].upper()} {it['duration']}s")
    if len(items) > 40:
        lines.append(f"... আরও {len(items) - 40}টি")
    if bad:
        lines.append(f"\n⚠️ {len(bad)}টি লাইন বাদ:")
        lines += [f"• {b.line[:40]} — {b.reason}" for b in bad[:8]]
    if not user["email"]:
        lines.append("\n⚠️ আপনি এখনো লগইন করেননি (/login)।")
    if user["account"] == "REAL":
        lines.append("\n⚠️ রিয়াল অ্যাকাউন্টে আসল টাকা ট্রেড হবে!")
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ শিডিউল করুন", callback_data=f"sig:ok:{token}"),
        InlineKeyboardButton("❌ বাতিল", callback_data=f"sig:no:{token}"),
    ]])
    await _reply(update, "\n".join(lines), reply_markup=kb)


# ----------------------------------------------------------------- বাটন
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q is None or q.data is None or q.from_user is None:
        return
    uid = q.from_user.id
    if uid not in config.ALLOWED_USER_IDS:
        await q.answer("অনুমতি নেই", show_alert=True)
        return
    parts = q.data.split(":")
    await q.answer()

    if parts[0] == "sig" and len(parts) == 3:
        pv = _previews(context).pop(parts[2], None)
        if pv is None or pv["uid"] != uid:
            await q.edit_message_text("⌛ এই প্রিভিউয়ের মেয়াদ শেষ। লিস্ট আবার পাঠান।")
            return
        if parts[1] == "no":
            await q.edit_message_text("❌ বাতিল করা হয়েছে।")
            return
        # পেস্ট আর নিশ্চিত করার মাঝে সময় পার হয়ে থাকলে সেগুলো বাদ
        fresh = [i for i in pv["items"] if i["run_at"] >= time.time() - 1]
        added, dup = _db(context).add_signals(uid, fresh)
        skipped = len(pv["items"]) - len(fresh)
        extra = f", ডুপ্লিকেট {dup}" if dup else ""
        extra += f", সময় পার {skipped}" if skipped else ""
        await q.edit_message_text(
            f"✅ {added}টি সিগন্যাল শিডিউল হয়েছে{extra}।\nদেখতে /list")
        return

    if parts[0] == "acct" and len(parts) >= 2:
        mode = parts[1]
        if mode == "PRACTICE":
            await _engine(context).set_account(uid, "PRACTICE")
            await q.edit_message_text("🧪 এখন থেকে ডেমো অ্যাকাউন্টে ট্রেড হবে।")
        elif mode == "REAL" and len(parts) == 2:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("⚠️ হ্যাঁ, রিয়ালে চালু করুন", callback_data="acct:REAL:ok"),
                InlineKeyboardButton("না", callback_data="acct:PRACTICE"),
            ]])
            await q.edit_message_text(
                "⚠️ রিয়াল অ্যাকাউন্টে আসল টাকা ট্রেড হবে এবং হারানোর ঝুঁকি আছে।\n"
                "আগে ডেমোতে ভালোভাবে পরীক্ষা করেছেন তো? নিশ্চিত?", reply_markup=kb)
        elif mode == "REAL" and parts[2:] == ["ok"]:
            await _engine(context).set_account(uid, "REAL")
            await q.edit_message_text("💰 এখন থেকে রিয়াল অ্যাকাউন্টে ট্রেড হবে। /stoploss সেট করে নিন।")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # পাসওয়ার্ড যেন লগে না যায়: আপডেটের লেখা প্রিন্ট করি না
    log.error("Telegram handler error: %s", type(context.error).__name__, exc_info=context.error)
