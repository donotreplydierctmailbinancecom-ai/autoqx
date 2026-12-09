"""বিনামূল্যে Cloudflare WARP প্রক্সি (wgcf + wireproxy), যাতে Quotex-এর Cloudflare ব্লক এড়ানো যায়।

- root লাগে না; ফোল্ডার DATA_DIR/warp
- ব্যর্থ হলে বট সরাসরি সংযোগেই চলে (কিছু ভাঙে না)
- প্রাইভেট কী কখনো লগে ছাপা হয় না
- প্রোফাইল পাওয়ার ক্রম:
  1) Render Secret File: /etc/secrets/wgcf-profile.conf (নিজের পিসিতে বানানো)
  2) আগে তৈরি করা DATA_DIR/warp/wgcf-profile.conf
  3) wgcf দিয়ে সার্ভারেই নতুন রেজিস্ট্রেশন (Render-এর আইপি থেকে ব্লক হতে পারে)
"""
import atexit
import io
import logging
import socket
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

import config

log = logging.getLogger("warp")

WGCF_URL = "https://github.com/ViRb3/wgcf/releases/download/v2.2.29/wgcf_2.2.29_linux_amd64"
WIREPROXY_URL = "https://github.com/pufferffish/wireproxy/releases/download/v1.0.9/wireproxy_linux_amd64.tar.gz"
SOCKS_HOST, SOCKS_PORT = "127.0.0.1", 25344
SOCKS_URL = f"socks5://{SOCKS_HOST}:{SOCKS_PORT}"
SECRET_PROFILE = Path("/etc/secrets/wgcf-profile.conf")

_proc: subprocess.Popen | None = None


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=90) as resp:  # noqa: S310 (নির্দিষ্ট GitHub URL)
        return resp.read()


def _safe_tail(text: str, max_lines: int = 6, max_chars: int = 400) -> str:
    """আউটপুটের শেষ কয়েক লাইন, কী/টোকেন জাতীয় লাইন বাদ দিয়ে।"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    lines = [ln for ln in lines if not any(w in ln.lower() for w in ("key", "token", "secret"))]
    return " | ".join(lines[-max_lines:])[:max_chars] or "(কোনো আউটপুট নেই)"


def _run(cmd: list[str], cwd: Path) -> None:
    result = subprocess.run(cmd, cwd=cwd, timeout=90, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"{Path(cmd[0]).name} {cmd[1]} ব্যর্থ (কোড {result.returncode}): "
            f"{_safe_tail(result.stdout + chr(10) + result.stderr)}"
        )


def _port_open() -> bool:
    try:
        with socket.create_connection((SOCKS_HOST, SOCKS_PORT), timeout=1):
            return True
    except OSError:
        return False


def _load_profile(base: Path, wgcf: Path) -> str:
    """WARP প্রোফাইলের লেখা ফেরত দেয় (ওপরের ক্রম অনুযায়ী)।"""
    if SECRET_PROFILE.exists():
        log.info("WARP প্রোফাইল: Render Secret File থেকে")
        return SECRET_PROFILE.read_text(encoding="utf-8")

    profile = base / "wgcf-profile.conf"
    if profile.exists():
        log.info("WARP প্রোফাইল: আগের সংরক্ষিত ফাইল থেকে")
        return profile.read_text(encoding="utf-8")

    log.info("WARP প্রোফাইল: সার্ভারে নতুন রেজিস্ট্রেশন")
    _run([str(wgcf), "register", "--accept-tos"], base)
    _run([str(wgcf), "generate"], base)
    return profile.read_text(encoding="utf-8")


def start() -> bool:
    """WARP প্রক্সি চালু করে। সফল হলে True।"""
    global _proc
    try:
        base = config.DATA_DIR / "warp"
        base.mkdir(parents=True, exist_ok=True)
        wgcf, wireproxy = base / "wgcf", base / "wireproxy"

        # সিক্রেট ফাইল থাকলে wgcf-এর দরকারই নেই
        if not SECRET_PROFILE.exists() and not wgcf.exists():
            wgcf.write_bytes(_fetch(WGCF_URL))
            wgcf.chmod(0o700)
        if not wireproxy.exists():
            with tarfile.open(fileobj=io.BytesIO(_fetch(WIREPROXY_URL)), mode="r:gz") as tar:
                member = tar.getmember("wireproxy")
                wireproxy.write_bytes(tar.extractfile(member).read())  # type: ignore[union-attr]
            wireproxy.chmod(0o700)

        profile_text = _load_profile(base, wgcf)

        conf = base / "wireproxy.conf"
        conf.write_text(profile_text + f"\n[Socks5]\nBindAddress = {SOCKS_HOST}:{SOCKS_PORT}\n",
                        encoding="utf-8")
        conf.chmod(0o600)

        _proc = subprocess.Popen([str(wireproxy), "-c", str(conf)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        atexit.register(stop)
        for _ in range(20):
            if _port_open():
                break
            time.sleep(0.5)
        else:
            log.warning("WARP প্রক্সি চালু হয়নি (পোর্ট খোলেনি)")
            stop()
            return False
        log.info("WARP প্রক্সি চালু (%s)", SOCKS_URL)
        _check()
        return True
    except Exception as exc:
        log.warning("WARP চালু করা যায়নি: %s: %s", type(exc).__name__, str(exc)[:400])
        stop()
        return False


QUOTEX_TEST_URL = "https://quotex.com/en/sign-in/modal/"


def _probe(label: str, proxies: dict | None) -> None:
    """Quotex লগইন পেজ খুলতে পারে কিনা শুধু HTTP কোড লগে দেখায় (কোনো তথ্য পাঠায় না)।"""
    try:
        from curl_cffi import requests as cr
        r = cr.get(QUOTEX_TEST_URL, timeout=20, impersonate="chrome", proxies=proxies)
        log.info("Quotex পরীক্ষা (%s): HTTP %s", label, r.status_code)
    except Exception as exc:
        log.warning("Quotex পরীক্ষা (%s) ব্যর্থ: %s", label, type(exc).__name__)


def _check() -> None:
    """প্রক্সি সত্যিই WARP দিয়ে যাচ্ছে কিনা এবং Quotex পেজ খোলে কিনা লগে দেখায়।"""
    proxies = {"http": SOCKS_URL, "https": SOCKS_URL}
    try:
        from curl_cffi import requests as cr
        r = cr.get("https://www.cloudflare.com/cdn-cgi/trace", timeout=20, proxies=proxies)
        warp = [ln for ln in r.text.splitlines() if ln.startswith("warp=")]
        log.info("WARP পরীক্ষা: %s", warp[0] if warp else "অজানা")
    except Exception as exc:
        log.warning("WARP পরীক্ষা ব্যর্থ: %s", type(exc).__name__)
    _probe("WARP দিয়ে", proxies)
    _probe("সরাসরি", None)


def stop() -> None:
    global _proc
    if _proc and _proc.poll() is None:
        _proc.terminate()
    _proc = None
