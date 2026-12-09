"""Quotex ট্রেডিং ইঞ্জিন: লগইন, সংযোগ ধরে রাখা, সিগন্যাল শিডিউল, ট্রেড ও রেজাল্ট।"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

import config
import crypto
from db import Database

log = logging.getLogger("trader")

Notify = Callable[[int, str], Awaitable[None]]
AskPin = Callable[[str], Awaitable[str]]

PREP_SEC = 8          # সিগন্যালের কত সেকেন্ড আগে প্রস্তুতি (সংযোগ যাচাই) শুরু
WARMUP_SEC = 120      # কত সেকেন্ড আগে থেকে সংযোগ গরম রাখা শুরু


def _patch_curl_response() -> None:
    """pyquotex-এর লগইন কোড httpx-এর `reason_phrase` চায়, কিন্তু এখন curl_cffi ব্যবহার হয়
    (সেখানে নাম `reason`)। Quotex পেজ খুলতে ব্যর্থ হলে এই নামের অভাবে AttributeError হতো।
    এখানে নামটা যোগ করে দিলে আসল ত্রুটির কারণ দেখা যায়।"""
    from curl_cffi.requests import Response

    if not hasattr(Response, "reason_phrase"):
        Response.reason_phrase = property(  # type: ignore[attr-defined]
            lambda self: (getattr(self, "reason", "") or f"HTTP {self.status_code}"))


def friendly_error(exc: BaseException) -> str:
    """ত্রুটির বার্তা ইউজারের জন্য সহজ করে। পাসওয়ার্ড/প্রক্সির তথ্য কখনো দেখায় না।"""
    text = str(exc).replace("\n", " ")
    if "Cloudflare" in text or "HTTP 403" in text:
        return ("Quotex এই সার্ভারের আইপি আটকে দিয়েছে (Cloudflare)। "
                "কিছুক্ষণ পরে আবার চেষ্টা করুন, নয়তো অন্য আইপি/প্রক্সি দিয়ে বট চালান")
    return f"ত্রুটি: {type(exc).__name__}" + (f" - {text[:200]}" if text else "")


class PinRequired(Exception):
    """ইমেইল PIN লাগবে কিন্তু বট এখন ব্যবহারকারীকে জিজ্ঞেস করতে পারছে না।"""


class ConnectError(Exception):
    pass


def fmt_time(ts: float, with_date: bool = False) -> str:
    dt = datetime.fromtimestamp(ts, config.TIMEZONE)
    return dt.strftime("%d/%m %H:%M:%S" if with_date else "%H:%M:%S")


def fmt_money(value: float) -> str:
    return f"{value:+.2f}$" if value else "0.00$"


@dataclass
class UserSession:
    client: Any = None
    connect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    buy_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class TradeEngine:
    def __init__(self, db: Database, notify: Notify):
        self.db = db
        self.notify = notify
        self.sessions: dict[int, UserSession] = {}
        self._tasks: set[asyncio.Task] = set()
        self._warming: set[int] = set()
        self._stopping = False

    # ------------------------------------------------------------------ সেশন
    def _session(self, user_id: int) -> UserSession:
        if user_id not in self.sessions:
            self.sessions[user_id] = UserSession()
        return self.sessions[user_id]

    def _new_client(self, user_id: int, email: str, password: str,
                    account: str, on_otp: Callable | None):
        # pyquotex দেরিতে ইম্পোর্ট: config আগে cwd ঠিক করে নেয়
        from pyquotex.stable_api import Quotex
        _patch_curl_response()

        root = config.SESSIONS_DIR / str(user_id)
        root.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = dict(
            email=email, password=password, lang="en",
            root_path=str(root), user_data_dir=str(root / "browser"),
            on_otp_callback=on_otp,
        )
        if config.QX_HOST:
            kwargs["host"] = config.QX_HOST
        if config.QX_PROXY:
            kwargs["proxies"] = config.QX_PROXY
        client = Quotex(**kwargs)
        client.set_account_mode(account)
        return client

    @staticmethod
    async def _safe_close(client: Any) -> None:
        try:
            if client is not None:
                await asyncio.wait_for(client.close(), timeout=10)
        except Exception:
            pass

    async def login(self, user_id: int, email: str, password: str,
                    ask_pin: AskPin | None) -> tuple[bool, str]:
        """নতুন ইমেইল/পাসওয়ার্ড দিয়ে লগইন। সফল হলে এনক্রিপ্ট করে সেভ হয়।"""
        sess = self._session(user_id)
        async with sess.connect_lock:
            await self._safe_close(sess.client)
            sess.client = None
            user = self.db.get_user(user_id)

            async def on_otp(prompt: str) -> str:
                if ask_pin is None:
                    raise PinRequired()
                return await ask_pin(prompt)

            client = self._new_client(user_id, email, password, user["account"], on_otp)
            try:
                ok, reason = await client.connect()
            except PinRequired:
                await self._safe_close(client)
                return False, "PIN লাগবে"
            except asyncio.TimeoutError:
                await self._safe_close(client)
                return False, "PIN দিতে দেরি হয়েছে, আবার /login দিন"
            except Exception as exc:
                log.exception("login error")
                await self._safe_close(client)
                return False, friendly_error(exc)
            if not ok:
                await self._safe_close(client)
                return False, str(reason)
            sess.client = client
            self.db.set_credentials(user_id, email, crypto.encrypt(password))
            return True, "সফল"

    async def logout(self, user_id: int) -> None:
        sess = self._session(user_id)
        async with sess.connect_lock:
            await self._safe_close(sess.client)
            sess.client = None
        self.db.clear_credentials(user_id)
        self.db.cancel_all_pending(user_id)

    async def ensure_connected(self, user_id: int, ask_pin: AskPin | None = None) -> Any:
        sess = self._session(user_id)
        async with sess.connect_lock:
            if sess.client is not None:
                try:
                    if await sess.client.check_connect():
                        return sess.client
                except Exception:
                    pass
            user = self.db.get_user(user_id)
            if not user["email"] or not user["password_enc"]:
                raise ConnectError("আগে /login দিয়ে Quotex অ্যাকাউন্ট যুক্ত করুন")
            password = crypto.decrypt(user["password_enc"])
            if password is None:
                raise ConnectError("সংরক্ষিত পাসওয়ার্ড পড়া যায়নি, আবার /login দিন")

            async def on_otp(prompt: str) -> str:
                if ask_pin is None:
                    raise PinRequired()
                return await ask_pin(prompt)

            last = "অজানা কারণ"
            # প্রথমবার সেভ করা টোকেনে চেষ্টা; ব্যর্থ হলে pyquotex টোকেন মুছে দেয়,
            # দ্বিতীয়বার নতুন করে লগইন হয়।
            for _ in range(2):
                await self._safe_close(sess.client)
                sess.client = None
                client = self._new_client(user_id, user["email"], password,
                                          user["account"], on_otp)
                try:
                    ok, reason = await client.connect()
                except PinRequired:
                    await self._safe_close(client)
                    raise ConnectError(
                        "Quotex আবার ইমেইল PIN চাইছে। /login দিয়ে নতুন করে লগইন করুন")
                except Exception as exc:
                    ok, reason = False, friendly_error(exc)
                if ok:
                    sess.client = client
                    return client
                last = str(reason)
                await self._safe_close(client)
                await asyncio.sleep(1.5)
            raise ConnectError(f"Quotex সংযোগ ব্যর্থ: {last}")

    async def set_account(self, user_id: int, mode: str) -> None:
        mode = mode.upper()
        self.db.update_user(user_id, account=mode)
        sess = self._session(user_id)
        if sess.client is not None:
            try:
                await sess.client.change_account(mode)
            except Exception:
                log.exception("account switch failed")

    async def balance(self, user_id: int) -> float:
        client = await self.ensure_connected(user_id)
        await self._sync_account(user_id, client)
        return await client.get_balance()

    async def _sync_account(self, user_id: int, client: Any) -> None:
        """ব্যবহারকারী যে অ্যাকাউন্ট বেছেছে, ক্লায়েন্ট ঠিক সেটাতেই আছে কিনা নিশ্চিত করে।"""
        from pyquotex.utils.account_type import AccountType
        want = self.db.get_user(user_id)["account"]
        want_type = AccountType.REAL if want == "REAL" else AccountType.DEMO
        if client.account_is_demo != want_type:
            await client.change_account(want)
            await asyncio.sleep(1)

    # ------------------------------------------------------------- শিডিউলার
    async def scheduler_loop(self) -> None:
        log.info("শিডিউলার চালু")
        last_warm = 0.0
        while not self._stopping:
            try:
                now = time.time()
                for row in self.db.due_signals(now + PREP_SEC):
                    if self.db.claim_signal(row["id"]):
                        self._spawn(self._run_signal(row))
                if now - last_warm >= 20:
                    last_warm = now
                    self._warm_connections(now)
            except Exception:
                log.exception("শিডিউলার ত্রুটি")
            await asyncio.sleep(0.5)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _warm_connections(self, now: float) -> None:
        """আসন্ন সিগন্যাল থাকলে আগেভাগে সংযোগ ঠিক রাখে, যাতে এন্ট্রিতে দেরি না হয়।"""
        users = {r["user_id"] for r in self.db.due_signals(now + WARMUP_SEC)}
        for uid in users:
            if uid in self._warming:
                continue
            self._warming.add(uid)
            self._spawn(self._warm_one(uid))

    async def _warm_one(self, user_id: int) -> None:
        try:
            await self.ensure_connected(user_id)
        except Exception as exc:
            log.warning("warm-up failed for %s: %s", user_id, exc)
        finally:
            self._warming.discard(user_id)

    async def shutdown(self) -> None:
        self._stopping = True
        for t in list(self._tasks):
            t.cancel()
        for sess in self.sessions.values():
            await self._safe_close(sess.client)

    # ------------------------------------------------------------ সিগন্যাল চালানো
    async def _run_signal(self, sig: Any) -> None:
        uid, sid = sig["user_id"], sig["id"]
        asset, direction, duration = sig["asset"], sig["direction"], sig["duration"]
        label = f"{asset} {direction.upper()} {duration}s @ {fmt_time(sig['run_at'])}"
        try:
            try:
                client = await self.ensure_connected(uid)
            except ConnectError as exc:
                self.db.finish_signal(sid, "error", str(exc))
                await self.notify(uid, f"❌ ট্রেড হয়নি ({label})\n{exc}")
                return

            await self._sync_account(uid, client)

            # ১) অ্যাসেট খোলা আছে কিনা (OTC-তে নিজে নিজে বদলাই না)
            asset_name, info = await client.get_available_asset(asset, force_open=False)
            if not info or not info[2]:
                self.db.finish_signal(sid, "skipped", "অ্যাসেট বন্ধ/অনুপস্থিত")
                await self.notify(uid, f"⏭️ বাদ ({label})\nএই অ্যাসেট এখন বন্ধ বা Quotex-এ নেই।")
                return

            # ২) ন্যূনতম পেআউট
            user = self.db.get_user(uid)
            if user["min_payout"]:
                try:
                    key = "1" if duration < 300 else "5"
                    payout = client.get_payout_by_asset(asset_name, key)
                except Exception:
                    payout = None
                if payout is not None and float(payout) < user["min_payout"]:
                    self.db.finish_signal(sid, "skipped", f"পেআউট {payout}%")
                    await self.notify(uid, f"⏭️ বাদ ({label})\nপেআউট {payout}% < {user['min_payout']}%")
                    return

            # ৩) ঠিক সময় পর্যন্ত অপেক্ষা
            wait = sig["run_at"] - config.ENTRY_LEAD_MS / 1000 - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            if time.time() > sig["run_at"] + config.MAX_LATE_SEC:
                self.db.finish_signal(sid, "missed", "দেরি হয়ে গেছে")
                await self.notify(uid, f"⌛ মিস ({label})\nসময় পার হয়ে যাওয়ায় ট্রেড নেওয়া হয়নি (দামে ঝুঁকি এড়াতে)।")
                return

            await self._trade_with_martingale(client, sig, asset_name)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("signal failed")
            self.db.finish_signal(sid, "error", f"{type(exc).__name__}: {exc}")
            await self.notify(uid, f"❌ ত্রুটি ({label})\n{type(exc).__name__}")

    async def _trade_with_martingale(self, client: Any, sig: Any, asset_name: str) -> None:
        uid, sid = sig["user_id"], sig["id"]
        user = self.db.get_user(uid)
        base = float(user["amount"])
        steps = max(0, min(int(user["mtg_steps"]), 3))
        mult = float(user["mtg_mult"])
        account = user["account"]
        direction, duration = sig["direction"], sig["duration"]
        total_net = 0.0
        final_status = "done"
        note = ""

        for step in range(steps + 1):
            amount = round(base * (mult ** step), 2)
            trade_id, reason = self.db.reserve_trade(
                uid, sid, asset_name, direction, amount, duration, account, step)
            if trade_id is None:
                final_status, note = ("skipped" if step == 0 else "done"), reason
                await self.notify(uid, f"⏭️ ট্রেড নেওয়া হয়নি ({asset_name})\n{reason}")
                break

            async with self._session(uid).buy_lock:
                status, buy_info = await client.buy(amount, asset_name, direction, duration)
            if not status or not isinstance(buy_info, dict) or "id" not in buy_info:
                self.db.close_trade(trade_id, "error", 0)
                final_status, note = "error", f"অর্ডার ব্যর্থ: {buy_info}"
                await self.notify(uid, f"❌ অর্ডার ব্যর্থ ({asset_name})\n{buy_info}")
                break

            order_id = str(buy_info["id"])
            self.db.set_trade_order(trade_id, order_id)
            acc_txt = "🧪 ডেমো" if account == "PRACTICE" else "💰 রিয়াল"
            step_txt = f" (মার্টিনগেল {step})" if step else ""
            await self.notify(
                uid,
                f"📈 ট্রেড খুলেছে{step_txt}\n{acc_txt} | {asset_name} {direction.upper()}\n"
                f"পরিমাণ: {amount}$ | সময়: {duration}s | ID: {order_id}")

            result, profit = await self._await_result(client, order_id, duration)
            if result == "unknown":
                self.db.close_trade(trade_id, "unknown", 0)
                final_status, note = "error", "ফলাফল নিশ্চিত হয়নি"
                await self.notify(
                    uid, f"❓ ফলাফল নিশ্চিত হয়নি (ID {order_id})\nQuotex-এ নিজে দেখে নিন। মার্টিনগেল বন্ধ করা হলো।")
                break
            if result == "win":
                net = profit
            else:
                net = profit if profit < 0 else -amount   # Quotex লসে profit 0 দেয়
            total_net += net
            self.db.close_trade(trade_id, result, net)
            icon = "✅ জিত" if result == "win" else "🔻 হার"
            await self.notify(uid, f"{icon} | {asset_name} {direction.upper()}\nলাভ/ক্ষতি: {fmt_money(net)}")
            if result == "win":
                break

        stats = self.db.day_stats(uid)
        self.db.finish_signal(sid, final_status, note or f"net {total_net:+.2f}")
        if final_status == "done":
            await self.notify(
                uid, f"📊 আজ এ পর্যন্ত: জিত {int(stats['wins'])} | হার {int(stats['losses'])} "
                     f"| নিট {fmt_money(stats['net'])}")

    async def _await_result(self, client: Any, order_id: str, duration: int) -> tuple[str, float]:
        """ফেরত: ("win"|"loss"|"unknown", profit)।"""
        if duration <= 240:
            started = time.time()
            try:
                win, profit = await asyncio.wait_for(
                    client.check_win(order_id, duration), timeout=duration + 45)
                if win == "win" or profit < 0:
                    return win, float(profit)
                # "loss" + profit 0: Quotex হারলে profit 0 দেয়। pyquotex নিজের ৩০০ সেকেন্ডের
                # টাইমআউটেও "loss" ফেরত দেয়। তাই দেরি না হলে এটা আসল হার; খুব দেরি হলে হিস্ট্রিতে যাচাই।
                if time.time() - started < 280:
                    return "loss", 0.0
            except asyncio.TimeoutError:
                pass
            except Exception:
                log.exception("check_win failed")
        else:
            await asyncio.sleep(duration + 3)

        for _ in range(12):
            try:
                status, item = await client.get_result(order_id)
                if status is not None and isinstance(item, dict):
                    return status, float(item.get("profitAmount", 0) or 0)
            except Exception:
                log.exception("get_result failed")
            await asyncio.sleep(4)
        return "unknown", 0.0
