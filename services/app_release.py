"""
services/app_release.py - the latest Android app, for "Download app" buttons
and the app's own "new version available" notice.

The GitHub workflow (frontend repo, .github/workflows/android-apk.yml)
publishes every signed APK as a GitHub Release "v1.0.<build>" with the file
ShopManagement.apk. This module asks GitHub which release is the latest and
caches the answer (15 minutes, 2 minutes after a failure), so thousands of
page loads make one GitHub call - well inside GitHub's 60-calls-an-hour
limit for anonymous use - and the browser never talks to GitHub directly.

Nothing here raises: if GitHub cannot be reached the buttons simply hide.
"""

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

from core.logger import get_logger

logger = get_logger("app")

APK_NAME = "ShopManagement.apk"
OK_TTL, FAIL_TTL = 15 * 60, 2 * 60
_lock = threading.Lock()
_cache = {}            # repo -> (expires_at, result)


def _http(url: str) -> tuple:
    """(status, parsed json or None). Replaced by a fake in tests."""
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "shopmanagement-server"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace") or "null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


def _parse(repo: str, data: dict) -> dict:
    tag = str(data.get("tag_name") or "").strip()
    version = tag[1:] if tag[:1] in ("v", "V") else tag
    asset = next((a for a in data.get("assets") or [] if a.get("name") == APK_NAME), None) or \
        next((a for a in data.get("assets") or [] if str(a.get("name", "")).endswith(".apk")), None)
    if not version or not asset:
        return {"available": False, "reason": "The latest release has no APK"}
    return {
        "available": True,
        "version": version,
        "url": asset.get("browser_download_url"),
        "size_mb": round(int(asset.get("size") or 0) / (1024 * 1024), 1),
        "published_at": data.get("published_at"),
        "page_url": data.get("html_url") or f"https://github.com/{repo}/releases/latest",
    }


def latest(repo: Optional[str]) -> dict:
    repo = str(repo or "").strip()
    if not repo:
        return {"available": False, "reason": "Not configured"}
    now = time.time()
    with _lock:
        hit = _cache.get(repo)
        if hit and hit[0] > now:
            return hit[1]
    try:
        status, data = _http(f"https://api.github.com/repos/{repo}/releases/latest")
        if status == 200 and isinstance(data, dict):
            result = _parse(repo, data)
        elif status == 404:
            result = {"available": False, "reason": "No release published yet"}
        else:
            result = {"available": False, "reason": f"GitHub answered {status}"}
    except Exception as exc:                                       # network
        logger.warning("Checking the latest Android app failed: %s", exc)
        result = {"available": False, "reason": "GitHub could not be reached"}
    with _lock:
        prev = _cache.get(repo)
        if not result["available"] and prev and prev[1].get("available"):
            result = prev[1]                       # keep the last good answer through a GitHub hiccup
        _cache[repo] = (now + (OK_TTL if result["available"] else FAIL_TTL), result)
    return result


def clear_cache() -> None:
    with _lock:
        _cache.clear()
