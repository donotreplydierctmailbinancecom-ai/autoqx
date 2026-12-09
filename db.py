"""SQLite ডাটাবেস। সব লেখা একটা লকের ভেতরে ও ট্রানজ্যাকশনে হয়, সব কোয়েরি prepared (? প্যারামিটার)।"""
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any, Iterable

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id          INTEGER PRIMARY KEY,
    email            TEXT,
    password_enc     TEXT,
    account          TEXT    NOT NULL DEFAULT 'PRACTICE',
    amount           REAL    NOT NULL DEFAULT 1,
    duration         INTEGER NOT NULL DEFAULT 60,
    daily_max_trades INTEGER NOT NULL DEFAULT 20,
    daily_stop_loss  REAL    NOT NULL DEFAULT 0,
    daily_take_profit REAL   NOT NULL DEFAULT 0,
    mtg_steps        INTEGER NOT NULL DEFAULT 0,
    mtg_mult         REAL    NOT NULL DEFAULT 2.0,
    min_payout       INTEGER NOT NULL DEFAULT 0,
    paused           INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS signals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    asset       TEXT    NOT NULL,
    direction   TEXT    NOT NULL,
    run_at      INTEGER NOT NULL,
    duration    INTEGER NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'pending',
    note        TEXT,
    created_at  INTEGER NOT NULL,
    UNIQUE (user_id, asset, direction, run_at)
);
CREATE INDEX IF NOT EXISTS idx_signals_due ON signals (status, run_at);
CREATE TABLE IF NOT EXISTS trades (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    signal_id  INTEGER,
    asset      TEXT    NOT NULL,
    direction  TEXT    NOT NULL,
    amount     REAL    NOT NULL,
    duration   INTEGER NOT NULL,
    account    TEXT    NOT NULL,
    step       INTEGER NOT NULL DEFAULT 0,
    order_id   TEXT,
    status     TEXT    NOT NULL DEFAULT 'opening',
    profit     REAL    NOT NULL DEFAULT 0,
    day        TEXT    NOT NULL,
    opened_at  INTEGER NOT NULL,
    closed_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_trades_day ON trades (user_id, day);
"""

USER_FIELDS = {
    "account", "amount", "duration", "daily_max_trades", "daily_stop_loss",
    "daily_take_profit", "mtg_steps", "mtg_mult", "min_payout", "paused",
}


def today_str(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), config.TIMEZONE)
    return dt.strftime("%Y-%m-%d")


class Database:
    def __init__(self, path: str | None = None):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(path or config.DB_PATH), check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)

    # ---- নিচের স্তরের সহায়ক ----
    def _one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def _run(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).rowcount

    # ---- ব্যবহারকারী ----
    def get_user(self, user_id: int) -> sqlite3.Row:
        with self._lock:
            row = self._one("SELECT * FROM users WHERE user_id = ?", (user_id,))
            if row is None:
                self._run(
                    "INSERT INTO users (user_id, created_at) VALUES (?, ?)",
                    (user_id, int(time.time())),
                )
                row = self._one("SELECT * FROM users WHERE user_id = ?", (user_id,))
            return row  # type: ignore[return-value]

    def update_user(self, user_id: int, **fields: Any) -> None:
        self.get_user(user_id)
        bad = set(fields) - USER_FIELDS
        if bad:
            raise ValueError(f"অনুমোদিত নয় এমন ফিল্ড: {bad}")
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)  # কলামের নাম হোয়াইটলিস্ট করা
        self._run(f"UPDATE users SET {cols} WHERE user_id = ?", (*fields.values(), user_id))

    def set_credentials(self, user_id: int, email: str, password_enc: str) -> None:
        self.get_user(user_id)
        self._run(
            "UPDATE users SET email = ?, password_enc = ? WHERE user_id = ?",
            (email, password_enc, user_id),
        )

    def clear_credentials(self, user_id: int) -> None:
        self._run(
            "UPDATE users SET email = NULL, password_enc = NULL WHERE user_id = ?",
            (user_id,),
        )

    def users_with_credentials(self) -> list[int]:
        return [r["user_id"] for r in self._all(
            "SELECT user_id FROM users WHERE email IS NOT NULL AND password_enc IS NOT NULL")]

    # ---- সিগন্যাল ----
    def add_signals(self, user_id: int, items: list[dict[str, Any]]) -> tuple[int, int]:
        """(যোগ হয়েছে, ডুপ্লিকেট) ফেরত দেয়।"""
        added = dup = 0
        now = int(time.time())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for it in items:
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO signals "
                        "(user_id, asset, direction, run_at, duration, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (user_id, it["asset"], it["direction"], int(it["run_at"]),
                         int(it["duration"]), now),
                    )
                    if cur.rowcount:
                        added += 1
                    else:
                        dup += 1
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return added, dup

    def due_signals(self, until_ts: float) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM signals WHERE status = 'pending' AND run_at <= ? ORDER BY run_at",
            (int(until_ts),),
        )

    def claim_signal(self, signal_id: int) -> bool:
        """একই সিগন্যাল দুবার চালানো ঠেকায়: শুধু একজনই 'pending' → 'running' করতে পারবে।"""
        return self._run(
            "UPDATE signals SET status = 'running' WHERE id = ? AND status = 'pending'",
            (signal_id,),
        ) == 1

    def finish_signal(self, signal_id: int, status: str, note: str = "") -> None:
        self._run("UPDATE signals SET status = ?, note = ? WHERE id = ?",
                  (status, note[:500], signal_id))

    def pending_signals(self, user_id: int, limit: int = 50) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM signals WHERE user_id = ? AND status = 'pending' "
            "ORDER BY run_at LIMIT ?", (user_id, limit))

    def cancel_signal(self, user_id: int, signal_id: int) -> bool:
        return self._run(
            "UPDATE signals SET status = 'cancelled' "
            "WHERE id = ? AND user_id = ? AND status = 'pending'",
            (signal_id, user_id)) == 1

    def cancel_all_pending(self, user_id: int) -> int:
        return self._run(
            "UPDATE signals SET status = 'cancelled' WHERE user_id = ? AND status = 'pending'",
            (user_id,))

    def get_signal(self, signal_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM signals WHERE id = ?", (signal_id,))

    # ---- ট্রেড ও ঝুঁকি-নিয়ন্ত্রণ ----
    def day_stats(self, user_id: int, day: str | None = None) -> dict[str, float]:
        day = day or today_str()
        row = self._one(
            "SELECT "
            " SUM(CASE WHEN step = 0 THEN 1 ELSE 0 END) AS entries,"
            " COUNT(*) AS trades,"
            " SUM(CASE WHEN status = 'win' THEN 1 ELSE 0 END) AS wins,"
            " SUM(CASE WHEN status = 'loss' THEN 1 ELSE 0 END) AS losses,"
            " SUM(CASE WHEN status = 'draw' THEN 1 ELSE 0 END) AS draws,"
            " COALESCE(SUM(CASE WHEN status IN ('win','loss','draw') THEN profit ELSE 0 END), 0)"
            "   AS net "
            "FROM trades WHERE user_id = ? AND day = ?", (user_id, day))
        assert row is not None
        return {k: (row[k] or 0) for k in row.keys()}

    def reserve_trade(self, user_id: int, signal_id: int | None, asset: str,
                      direction: str, amount: float, duration: int, account: str,
                      step: int) -> tuple[int | None, str]:
        """ঝুঁকির সীমা যাচাই করে ট্রেডের রেকর্ড বানায়; একই লকের ভেতরে, তাই রেস নেই।

        ফেরত: (trade_id, "") অথবা (None, কারণ)
        """
        now = time.time()
        day = today_str(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                user = self._one("SELECT * FROM users WHERE user_id = ?", (user_id,))
                if user is None:
                    self._conn.execute("ROLLBACK")
                    return None, "ব্যবহারকারী পাওয়া যায়নি"
                if user["paused"]:
                    self._conn.execute("ROLLBACK")
                    return None, "অটো-ট্রেড বিরতিতে আছে (/resume দিন)"
                if amount <= 0 or amount > config.HARD_MAX_AMOUNT:
                    self._conn.execute("ROLLBACK")
                    return None, f"পরিমাণ সীমার বাইরে (সর্বোচ্চ {config.HARD_MAX_AMOUNT}$)"
                stats = self.day_stats(user_id, day)
                if step == 0 and user["daily_max_trades"] and \
                        stats["entries"] >= user["daily_max_trades"]:
                    self._conn.execute("ROLLBACK")
                    return None, f"আজকের সর্বোচ্চ ট্রেড সংখ্যা ({user['daily_max_trades']}) শেষ"
                if user["daily_stop_loss"] and stats["net"] <= -user["daily_stop_loss"]:
                    self._conn.execute("ROLLBACK")
                    return None, f"দৈনিক স্টপ-লস ({user['daily_stop_loss']}$) ছুঁয়েছে"
                if user["daily_take_profit"] and stats["net"] >= user["daily_take_profit"]:
                    self._conn.execute("ROLLBACK")
                    return None, f"দৈনিক টেক-প্রফিট ({user['daily_take_profit']}$) ছুঁয়েছে"
                cur = self._conn.execute(
                    "INSERT INTO trades (user_id, signal_id, asset, direction, amount, "
                    "duration, account, step, day, opened_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (user_id, signal_id, asset, direction, amount, duration, account,
                     step, day, int(now)))
                trade_id = cur.lastrowid
                self._conn.execute("COMMIT")
                return trade_id, ""
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def set_trade_order(self, trade_id: int, order_id: str) -> None:
        self._run("UPDATE trades SET order_id = ?, status = 'open' WHERE id = ?",
                  (str(order_id), trade_id))

    def close_trade(self, trade_id: int, status: str, profit: float) -> None:
        self._run("UPDATE trades SET status = ?, profit = ?, closed_at = ? WHERE id = ?",
                  (status, float(profit), int(time.time()), trade_id))

    def recent_trades(self, user_id: int, limit: int = 10) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM trades WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit))

    # ---- রিস্টার্টের পর পরিষ্কার ----
    def recover_after_restart(self) -> tuple[int, int]:
        """বট বন্ধ হওয়ার সময় আধাখেঁচড়া থাকা সিগন্যাল/ট্রেড চিহ্নিত করে।"""
        a = self._run(
            "UPDATE signals SET status = 'error', note = 'বট রিস্টার্ট হওয়ায় থেমে গেছে' "
            "WHERE status = 'running'")
        b = self._run(
            "UPDATE trades SET status = 'unknown' WHERE status IN ('opening', 'open')")
        return a, b
