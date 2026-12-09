"""Telegram-এ পেস্ট করা সিগন্যাল লিস্ট থেকে ট্রেড বের করে।

সমর্থিত লাইনের নমুনা (সময় সবসময় বটের টাইমজোনে, ডিফল্ট Asia/Dhaka):
    14:30 EURUSD CALL
    14:30 EUR/USD PUT M5
    EURUSD_otc;14:30;CALL
    M1;EURUSD-OTC;14:30;PUT
    2026-12-10 09:05:00 GBPUSD 🟢
    10/12 09:05 USDJPY (OTC) SELL 5m
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import config

CALL_WORDS = {"call", "buy", "up", "higher", "long", "green", "high", "বাই", "কল"}
PUT_WORDS = {"put", "sell", "down", "lower", "short", "red", "low", "সেল", "পুট"}
CALL_EMOJI = ("🟢", "⬆", "🔼", "📈", "🔺", "🟩")
PUT_EMOJI = ("🔴", "⬇", "🔽", "📉", "🔻", "🟥")

NOISE = {
    "signal", "signals", "trade", "pair", "entry", "time", "expiry", "exp", "otc",
    "m", "min", "mins", "minute", "minutes", "sec", "secs", "s", "at", "for", "in",
    "mtg", "martingale", "level", "step", "gale", "utc", "gmt", "bdt", "today", "binary",
    "future", "list", "forex", "quotex", "and", "the", "to",
}

_TIME_RE = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?![\d:])")
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
_DM_DATE_RE = re.compile(r"(?<![\d.:/])(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?(?![\d:/])")
# M5 / m1 / S30 / 5m / 5min / 30s / 30sec / 60 sec
_DUR_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9])([MmSs])(\d{1,4})(?![A-Za-z0-9])")
_DUR_SUFFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d{1,4})\s*(minutes?|mins?|m|seconds?|secs?|s)(?![A-Za-z0-9])",
    re.IGNORECASE)
_OTC_RE = re.compile(r"(?<![A-Za-z])otc(?![A-Za-z])|[_\-\s(]otc\b", re.IGNORECASE)


@dataclass
class ParsedSignal:
    asset: str
    direction: str          # "call" | "put"
    run_at: datetime        # টাইমজোন-সহ
    duration: int | None    # সেকেন্ড; None মানে ব্যবহারকারীর ডিফল্ট
    raw: str


@dataclass
class Rejected:
    line: str
    reason: str


def _detect_direction(line: str) -> str | None:
    lowered = line.lower()
    words = set(re.findall(r"[a-z\u0980-\u09ff]+", lowered))
    is_call = bool(words & CALL_WORDS) or any(e in line for e in CALL_EMOJI)
    is_put = bool(words & PUT_WORDS) or any(e in line for e in PUT_EMOJI)
    if is_call and not is_put:
        return "call"
    if is_put and not is_call:
        return "put"
    return None


def _strip_direction(text: str) -> str:
    for e in CALL_EMOJI + PUT_EMOJI:
        text = text.replace(e, " ")
    return re.sub(
        r"(?<![A-Za-z])(" + "|".join(sorted(CALL_WORDS | PUT_WORDS)) + r")(?![A-Za-z])",
        " ", text, flags=re.IGNORECASE)


def _extract_duration(text: str) -> tuple[int | None, str, str | None]:
    """(সেকেন্ড, বাকি টেক্সট, ত্রুটি)।"""
    m = _DUR_PREFIX_RE.search(text)
    if m:
        unit, num = m.group(1).lower(), int(m.group(2))
        seconds = num * 60 if unit == "m" else num
        return seconds, text[:m.start()] + " " + text[m.end():], None
    m = _DUR_SUFFIX_RE.search(text)
    if m:
        num, unit = int(m.group(1)), m.group(2).lower()
        seconds = num * 60 if unit.startswith("m") else num
        return seconds, text[:m.start()] + " " + text[m.end():], None
    return None, text, None


def _extract_asset(text: str) -> str | None:
    cleaned = re.sub(r"[^\x00-\x7f]", " ", text)           # ইমোজি/বাংলা বাদ
    cleaned = _OTC_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("(", " ").replace(")", " ")
    tokens = [t for t in re.split(r"[\s,;|:\[\]#]+", cleaned) if t]
    cand: list[str] = []
    for t in tokens:
        norm = re.sub(r"[/\-_.]", "", t).upper()
        if not norm or norm.lower() in NOISE or not norm.isalnum():
            continue
        if len(norm) < 3 or len(norm) > 10:
            continue
        cand.append(norm)
    for c in cand:
        if len(c) == 6 and c.isalpha():
            return c
    # "EUR USD" - দুটো আলাদা ৩-অক্ষরের টুকরো
    for a, b in zip(cand, cand[1:]):
        if len(a) == 3 and len(b) == 3 and a.isalpha() and b.isalpha():
            return a + b
    return cand[0] if cand else None


def parse_line(line: str, now: datetime, tz: ZoneInfo) -> ParsedSignal | Rejected | None:
    """None = সিগন্যাল-জাতীয় লাইন নয় (হেডার/মন্তব্য), চুপচাপ বাদ।"""
    original = line.strip()
    if not original:
        return None

    work = original
    has_time = _TIME_RE.search(work)
    direction = _detect_direction(work)
    if not has_time and direction is None:
        return None
    if not has_time:
        return Rejected(original, "সময় (HH:MM) পাইনি")
    if direction is None:
        return Rejected(original, "দিক (CALL/PUT) পাইনি")

    # তারিখ
    date_obj = None
    m = _ISO_DATE_RE.search(work)
    if m:
        try:
            date_obj = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
        except ValueError:
            return Rejected(original, "তারিখ ভুল")
        work = work[:m.start()] + " " + work[m.end():]
    else:
        m = _DM_DATE_RE.search(work)
        if m:
            year = now.year
            if m.group(3):
                year = int(m.group(3))
                year += 2000 if year < 100 else 0
            try:
                date_obj = datetime(year, int(m.group(2)), int(m.group(1))).date()
            except ValueError:
                return Rejected(original, "তারিখ ভুল")
            work = work[:m.start()] + " " + work[m.end():]

    tm = _TIME_RE.search(work)
    assert tm is not None
    hh, mm, ss = int(tm.group(1)), int(tm.group(2)), int(tm.group(3) or 0)
    work = work[:tm.start()] + " " + work[tm.end():]

    duration, work, _ = _extract_duration(work)
    if duration is not None and duration not in config.ALLOWED_DURATIONS:
        return Rejected(original, f"এক্সপায়ারি {duration} সেকেন্ড সমর্থিত নয়")

    otc = bool(_OTC_RE.search(original))
    work = _strip_direction(work)
    asset = _extract_asset(work)
    if not asset:
        return Rejected(original, "অ্যাসেটের নাম পাইনি")
    if otc:
        asset += "_otc"

    base_date = date_obj or now.astimezone(tz).date()
    run_at = datetime(base_date.year, base_date.month, base_date.day, hh, mm, ss, tzinfo=tz)
    if run_at < now - timedelta(seconds=1):
        return Rejected(original, "সময় পার হয়ে গেছে")
    return ParsedSignal(asset=asset, direction=direction, run_at=run_at,
                        duration=duration, raw=original)


def parse_signals(text: str, now: datetime | None = None,
                  tz: ZoneInfo | None = None) -> tuple[list[ParsedSignal], list[Rejected]]:
    tz = tz or config.TIMEZONE
    now = (now or datetime.now(tz)).astimezone(tz)
    good: list[ParsedSignal] = []
    bad: list[Rejected] = []
    for line in text.splitlines():
        res = parse_line(line, now, tz)
        if isinstance(res, ParsedSignal):
            good.append(res)
        elif isinstance(res, Rejected):
            bad.append(res)
    good.sort(key=lambda s: s.run_at)
    return good, bad
