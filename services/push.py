"""
services/push.py - phone notifications through Firebase Cloud Messaging (FCM).

The Android app registers its FCM token with the server after login
(POST /api/me/devices, routers/inbox.py). notify() queues one
notification_log row per user with channel "push"; send_to_user() below
delivers it to every phone that user has the app on.

Credentials: the admin pastes the Firebase *service account* JSON in
Notifications -> Phone setup (setting notify.push_service_account). From it we
sign a short JWT, swap it for a 1-hour Google access token (cached here),
and call the FCM HTTP v1 API. Nothing else is needed on the server - no
Firebase SDK, no extra Python package.

Like services/fast2sms.py, nothing here raises into the caller: every
outcome is a Result, so Firebase being down can never break a bill.
"""

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

TIMEOUT_SECONDS = 15
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


@dataclass
class Result:
    ok: bool
    error: Optional[str] = None
    retriable: bool = False
    unregistered: bool = False        # the phone uninstalled the app / token expired: forget it
    message_id: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


def service_account(cfg: dict) -> Optional[dict]:
    raw = str(cfg.get("notify.push_service_account") or "").strip()
    if not raw:
        return None
    try:
        sa = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(sa, dict) or not all(sa.get(k) for k in ("project_id", "client_email", "private_key")):
        return None
    return sa


def ready(cfg: dict) -> bool:
    """Push is switched on AND a usable Firebase key is saved."""
    return bool(cfg.get("notify.push_enabled")) and service_account(cfg) is not None


def _http(method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple:
    """(status_code, parsed_json_or_text). Replaced by a fake in tests."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            text = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace") if exc.fp else ""
        status = exc.code
    try:
        return status, json.loads(text) if text else {}
    except ValueError:
        return status, text


_token_lock = threading.Lock()
_token_cache: Dict[str, tuple] = {}     # client_email -> (access_token, expires_at_epoch)


def _access_token(sa: dict) -> str:
    """Google OAuth access token for the service account (cached ~55 min)."""
    key = sa["client_email"]
    with _token_lock:
        hit = _token_cache.get(key)
        if hit and hit[1] > time.time() + 60:
            return hit[0]
    from jose import jwt                     # python-jose[cryptography], already a dependency
    now = int(time.time())
    assertion = jwt.encode(
        {"iss": sa["client_email"], "scope": SCOPE, "aud": sa.get("token_uri") or TOKEN_URL,
         "iat": now, "exp": now + 3600},
        sa["private_key"], algorithm="RS256",
        headers={"kid": sa["private_key_id"]} if sa.get("private_key_id") else None,
    )
    body = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion,
    }).encode()
    status, data = _http("POST", sa.get("token_uri") or TOKEN_URL,
                         {"Content-Type": "application/x-www-form-urlencoded"}, body)
    if status != 200 or not isinstance(data, dict) or not data.get("access_token"):
        detail = data.get("error_description") or data.get("error") if isinstance(data, dict) else str(data)[:200]
        raise PermissionError(f"Google rejected the Firebase key ({status}): {detail}")
    with _token_lock:
        _token_cache[key] = (data["access_token"], now + int(data.get("expires_in") or 3600))
    return data["access_token"]


def clear_token_cache() -> None:
    with _token_lock:
        _token_cache.clear()


def send(cfg: dict, token: str, title: str, body: str, data: Optional[Dict[str, Any]] = None) -> Result:
    """Send one notification to one phone."""
    sa = service_account(cfg)
    if sa is None:
        return Result(ok=False, error="Firebase key is not set (Notifications -> Phone setup)")
    try:
        access = _access_token(sa)
    except PermissionError as exc:
        return Result(ok=False, error=str(exc))
    except Exception as exc:                                     # network, bad key format ...
        return Result(ok=False, error=f"Could not sign in to Firebase: {exc}", retriable=isinstance(exc, OSError))
    message = {
        "token": token,
        "notification": {"title": title[:200], "body": (body or "")[:1000]},
        "data": {str(k): str(v) for k, v in (data or {}).items() if v is not None},
        # "general" is the channel the app creates (mobile/src/app-shell.js);
        # an older app without it falls back to Android's default channel.
        "android": {"priority": "HIGH", "notification": {"default_sound": True, "channel_id": "general"}},
    }
    url = f"https://fcm.googleapis.com/v1/projects/{sa['project_id']}/messages:send"
    try:
        status, resp = _http("POST", url, {"Authorization": f"Bearer {access}",
                                           "Content-Type": "application/json; charset=utf-8"},
                             json.dumps({"message": message}).encode("utf-8"))
    except OSError as exc:
        return Result(ok=False, error=f"Network error talking to Firebase: {exc}", retriable=True)
    if status == 200 and isinstance(resp, dict):
        return Result(ok=True, message_id=resp.get("name"), raw=resp)
    err = resp.get("error", {}) if isinstance(resp, dict) else {}
    code = ""
    for d in err.get("details", []) or []:
        code = d.get("errorCode") or code
    msg = err.get("message") or (str(resp)[:200] if resp else f"HTTP {status}")
    if status == 401:
        clear_token_cache()
    unregistered = status == 404 or code in ("UNREGISTERED",) or \
        (status == 400 and code == "INVALID_ARGUMENT" and "token" in msg.lower())
    return Result(ok=False, error=f"Firebase {status} {code}: {msg}".strip(), unregistered=unregistered,
                  retriable=status in (429, 500, 502, 503, 504) or code in ("UNAVAILABLE", "INTERNAL", "QUOTA_EXCEEDED"),
                  raw=resp if isinstance(resp, dict) else {})


def send_many(cfg: dict, tokens: List[str], title: str, body: str, data: Optional[dict] = None) -> List[Result]:
    return [send(cfg, t, title, body, data) for t in tokens]
