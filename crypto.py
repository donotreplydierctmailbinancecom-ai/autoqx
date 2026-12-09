"""পাসওয়ার্ড এনক্রিপ্ট/ডিক্রিপ্ট (Fernet)। পাসওয়ার্ড কখনো প্লেইন টেক্সটে ডাটাবেসে থাকে না।"""
import base64
import hashlib
import os
import stat

from cryptography.fernet import Fernet, InvalidToken

import config

_fernet: Fernet | None = None


def _load_key() -> bytes:
    raw = config.ENCRYPTION_KEY
    if raw:
        try:
            Fernet(raw.encode())
            return raw.encode()
        except Exception:
            # যেকোনো সাধারণ পাসফ্রেজ থেকে বৈধ কী বানাই
            return base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest())

    key_file = config.DATA_DIR / ".secret_key"
    if key_file.exists():
        return key_file.read_bytes().strip()
    key = Fernet.generate_key()
    key_file.write_bytes(key)
    try:
        os.chmod(key_file, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return key


def _get() -> Fernet:
    global _fernet
    if _fernet is None:
        _fernet = Fernet(_load_key())
    return _fernet


def encrypt(text: str) -> str:
    return _get().encrypt(text.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str | None:
    """ভুল কী বা নষ্ট ডেটা হলে None ফেরত দেয় (ক্র্যাশ করে না)।"""
    try:
        return _get().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None
