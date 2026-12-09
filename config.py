"""সব সেটিংস এক জায়গায়। মান আসে Environment Variables থেকে (Render Dashboard)।

গুরুত্বপূর্ণ: এই ফাইল ইম্পোর্ট হলেই কাজের ফোল্ডার (cwd) DATA_DIR-এ বদলে যায়,
কারণ pyquotex তার session.json ফাইল cwd-তে রাখে। তাই pyquotex ইম্পোর্টের আগে
এই ফাইল ইম্পোর্ট করতে হবে।
"""
import os
from pathlib import Path
from zoneinfo import ZoneInfo


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int_set(value: str) -> set[int]:
    result: set[int] = set()
    for part in value.replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            result.add(int(part))
    return result


TELEGRAM_TOKEN: str = _env("TELEGRAM_TOKEN")

# যাদের বট ব্যবহারের অনুমতি আছে (Telegram numeric ID, কমা দিয়ে আলাদা)।
# খালি থাকলে কেউই বট চালাতে পারবে না (শুধু /id কাজ করবে)।
ALLOWED_USER_IDS: set[int] = _int_set(_env("ALLOWED_USER_IDS"))

# পাসওয়ার্ড এনক্রিপশনের গোপন কী। না দিলে DATA_DIR-এ নিজে তৈরি হবে।
ENCRYPTION_KEY: str = _env("ENCRYPTION_KEY")

DATA_DIR: Path = Path(_env("DATA_DIR", "./data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
SESSIONS_DIR: Path = DATA_DIR / "sessions"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH: Path = DATA_DIR / "bot.sqlite3"

# pyquotex বর্তমান ফোল্ডারে session.json লেখে, তাই cwd স্থায়ী ফোল্ডারে নিয়ে যাই।
os.chdir(DATA_DIR)

TIMEZONE_NAME: str = _env("BOT_TIMEZONE", "Asia/Dhaka")
TIMEZONE = ZoneInfo(TIMEZONE_NAME)

# Quotex ডোমেইন বদলাতে হলে (যেমন qxbroker.com)। খালি থাকলে লাইব্রেরির ডিফল্ট।
QX_HOST: str = _env("QX_HOST")

# Cloudflare 403 এড়াতে ঐচ্ছিক প্রক্সি (যেমন http://user:pass@host:port বা socks5://host:port)।
# খালি থাকলে সরাসরি সংযোগ। এটি গোপন তথ্য — শুধু Render Environment-এ দিন, GitHub-এ নয়।
QX_PROXY: str = _env("QX_PROXY")

# 1 দিলে বিনামূল্যে Cloudflare WARP প্রক্সি নিজে চালু হবে (QX_PROXY খালি থাকলে)।
WARP_ENABLE: bool = _env("WARP_ENABLE", "0").lower() in ("1", "true", "yes")

# Render ফ্রি প্ল্যানে ১৫ মিনিট ট্রাফিক না থাকলে সার্ভার ঘুমায়। Render নিজে এই URL দেয়;
# বট নিজেকে নিজে পিং করে জাগিয়ে রাখে।
SELF_PING_URL: str = _env("RENDER_EXTERNAL_URL")

# সিগন্যালের কত মিলিসেকেন্ড আগে অর্ডার পাঠানো শুরু হবে (নেটওয়ার্ক/প্রস্তুতির দেরি পুষিয়ে নিতে)।
ENTRY_LEAD_MS: int = int(_env("ENTRY_LEAD_MS", "1000") or 1000)
# সিগন্যালের সময়ের চেয়ে এত সেকেন্ডের বেশি দেরি হলে ট্রেড বাতিল (পুরনো দামে ঢোকা ঠেকাতে)।
MAX_LATE_SEC: int = int(_env("MAX_LATE_SEC", "15") or 15)

# Render স্বয়ংক্রিয়ভাবে PORT দেয়। হেলথ-চেক সার্ভারের জন্য।
PORT: int = int(_env("PORT", "10000") or 10000)
LOG_LEVEL: str = _env("LOG_LEVEL", "INFO").upper()

# ডেমো অ্যাকাউন্টে ট্রেডের হার্ড সীমা (সুরক্ষা): প্রতি ট্রেডে সর্বোচ্চ কত ডলার
HARD_MAX_AMOUNT: float = float(_env("HARD_MAX_AMOUNT", "100") or 100)

ALLOWED_DURATIONS: tuple[int, ...] = (
    5, 10, 15, 30, 60, 120, 180, 240, 300, 600, 900, 1800, 3600,
)
