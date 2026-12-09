"""বিনামূল্যে Cloudflare WARP প্রক্সি (wgcf + wireproxy), যাতে Quotex-এর Cloudflare ব্লক এড়ানো যায়।

- root লাগে না; ফোল্ডার DATA_DIR/warp
- ব্যর্থ হলে বট সরাসরি সংযোগেই চলে (কিছু ভাঙে না)
- প্রাইভেট কী কখনো লগে ছাপা হয় না
"""
import atexit
import io
import logging
import os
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

_proc: subprocess.Popen | None = None


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=90) as resp:  # noqa: S310 (নির্দিষ্ট GitHub URL)
        return resp.read()


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=cwd, check=True, timeout=90,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _port_open() -> bool:
    try:
        with socket.create_connection((SOCKS_HOST, SOCKS_PORT), timeout=1):
            return True
    except OSError:
        return False


def start() -> bool:
    """WARP প্রক্সি চালু করে। সফল হলে True।"""
    global _proc
    try:
        base = config.DATA_DIR / "warp"
        base.mkdir(parents=True, exist_ok=True)
        wgcf, wireproxy = base / "wgcf", base / "wireproxy"

        if not wgcf.exists():
            wgcf.write_bytes(_fetch(WGCF_URL))
            wgcf.chmod(0o700)
        if not wireproxy.exists():
            with tarfile.open(fileobj=io.BytesIO(_fetch(WIREPROXY_URL)), mode="r:gz") as tar:
                member = tar.getmember("wireproxy")
                wireproxy.write_bytes(tar.extractfile(member).read())  # type: ignore[union-attr]
            wireproxy.chmod(0o700)

        profile = base / "wgcf-profile.conf"
        if not profile.exists():
            _run([str(wgcf), "register", "--accept-tos"], base)
            _run([str(wgcf), "generate"], base)

        conf = base / "wireproxy.conf"
        conf.write_text(profile.read_text(encoding="utf-8")
                        + f"\n[Socks5]\nBindAddress = {SOCKS_HOST}:{SOCKS_PORT}\n", encoding="utf-8")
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
        log.warning("WARP চালু করা যায়নি: %s", type(exc).__name__)
        stop()
        return False


def _check() -> None:
    """প্রক্সি সত্যিই WARP দিয়ে যাচ্ছে কিনা লগে দেখায়।"""
    try:
        from curl_cffi import requests as cr
        r = cr.get("https://www.cloudflare.com/cdn-cgi/trace", timeout=20,
                   proxies={"http": SOCKS_URL, "https": SOCKS_URL})
        warp = [ln for ln in r.text.splitlines() if ln.startswith("warp=")]
        log.info("WARP পরীক্ষা: %s", warp[0] if warp else "অজানা")
    except Exception as exc:
        log.warning("WARP পরীক্ষা ব্যর্থ: %s", type(exc).__name__)


def stop() -> None:
    global _proc
    if _proc and _proc.poll() is None:
        _proc.terminate()
    _proc = None
