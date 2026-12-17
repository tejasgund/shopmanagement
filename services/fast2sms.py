"""
services/fast2sms.py - the only module that talks to Fast2SMS.

WhatsApp uses Fast2SMS's Meta-format API, which addresses an approved
template by NAME (+ language) - the same names GET .../message_templates
returns, so the admin screen can offer approved templates in a dropdown:

    POST https://www.fast2sms.com/dev/whatsapp/{ver}/{phone_number_id}/messages
    GET  https://www.fast2sms.com/dev/whatsapp/{ver}/{waba_id}/message_templates
    POST https://www.fast2sms.com/dev/wallet
    GET  https://www.fast2sms.com/dev/bulkV2?route=dlt&...      (SMS, DLT)

Auth is the API key in the `Authorization` header (no "Bearer").

Deliberately stdlib-only (urllib) and exception-free: every call returns a
Result, so a Fast2SMS outage can never break a bill or a payment - callers
just record the error in notification_log. Tests replace `_http` with a fake.
"""

import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

BASE = "https://www.fast2sms.com/dev"
TIMEOUT_SECONDS = 20


@dataclass
class Result:
    ok: bool
    request_id: Optional[str] = None
    error: Optional[str] = None
    retriable: bool = False          # network trouble / 5xx: worth trying again
    data: Any = None
    raw: Dict[str, Any] = field(default_factory=dict)


class Fast2SMSConfigError(Exception):
    pass


def _http(method: str, url: str, api_key: str, body: Optional[dict] = None) -> tuple:
    """(status_code, parsed_json_or_text). Replaced by a fake in tests."""
    data = None
    headers = {"Authorization": api_key, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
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


def _call(method: str, url: str, api_key: str, body: Optional[dict] = None) -> tuple:
    try:
        return _http(method, url, api_key, body), None
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
        return None, f"Could not reach Fast2SMS: {exc}"


def _error_text(payload: Any, status: int) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            msg = err.get("error_user_msg") or err.get("message") or json.dumps(err)[:300]
            return f"{msg} (HTTP {status})"
        for key in ("message", "error", "status_description"):
            val = payload.get(key)
            if val:
                if isinstance(val, list):
                    val = "; ".join(str(v) for v in val)
                return f"{val} (HTTP {status})"
    return f"Fast2SMS returned HTTP {status}: {str(payload)[:300]}"


def _require(cfg: dict, *keys: str) -> Optional[str]:
    names = {
        "notify.fast2sms_api_key": "Fast2SMS API key",
        "notify.wa_phone_number_id": "WhatsApp Phone Number ID",
        "notify.wa_waba_id": "WABA ID",
        "notify.sms_sender_id": "SMS sender ID",
    }
    missing = [names.get(k, k) for k in keys if not str(cfg.get(k) or "").strip()]
    return f"Not set up yet: {', '.join(missing)}" if missing else None


def clean_param(value: Any) -> str:
    """
    WhatsApp rejects template parameters containing new lines, tabs or more
    than four spaces in a row, and empty parameters.
    """
    s = " ".join(str("" if value is None else value).split())
    return s[:500] if s else "-"


# ══════════════════════════════════════════════════════════════════════════
# WhatsApp
# ══════════════════════════════════════════════════════════════════════════

def send_whatsapp(cfg: dict, to_number: str, template_name: str, language: str,
                  body_params: List[Any], document_url: Optional[str] = None,
                  document_filename: Optional[str] = None) -> Result:
    missing = _require(cfg, "notify.fast2sms_api_key", "notify.wa_phone_number_id")
    if missing:
        return Result(ok=False, error=missing)
    components = []
    if document_url:
        components.append({"type": "header", "parameters": [{
            "type": "document",
            "document": {"link": document_url, "filename": document_filename or "receipt.pdf"},
        }]})
    if body_params:
        components.append({"type": "body", "parameters": [
            {"type": "text", "text": clean_param(v)} for v in body_params
        ]})
    body = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": f"91{to_number}",
        "type": "template",
        "template": {"name": template_name, "language": {"code": language or "en"},
                     "components": components},
    }
    ver = str(cfg.get("notify.wa_api_version") or "v26.0").strip()
    url = f"{BASE}/whatsapp/{ver}/{urllib.parse.quote(str(cfg['notify.wa_phone_number_id']).strip())}/messages"
    got, net_err = _call("POST", url, str(cfg["notify.fast2sms_api_key"]).strip(), body)
    if net_err:
        return Result(ok=False, error=net_err, retriable=True)
    status, payload = got
    if 200 <= status < 300 and isinstance(payload, dict) and (
        payload.get("request_id") or payload.get("messages")
    ) and payload.get("status") is not False:
        rid = payload.get("request_id")
        if not rid and payload.get("messages"):
            rid = payload["messages"][0].get("id")
        return Result(ok=True, request_id=str(rid) if rid else None, raw=payload)
    return Result(ok=False, error=_error_text(payload, status), retriable=status >= 500 or status == 429,
                  raw=payload if isinstance(payload, dict) else {})


def list_templates(cfg: dict, max_pages: int = 8) -> Result:
    """Approved-or-not templates: name, language, status, category, body text, {{n}} count, header."""
    missing = _require(cfg, "notify.fast2sms_api_key", "notify.wa_waba_id")
    if missing:
        return Result(ok=False, error=missing)
    ver = str(cfg.get("notify.wa_api_version") or "v26.0").strip()
    base = f"{BASE}/whatsapp/{ver}/{urllib.parse.quote(str(cfg['notify.wa_waba_id']).strip())}/message_templates"
    out, after = [], None
    for _ in range(max_pages):
        url = base + "?limit=100" + (f"&after={urllib.parse.quote(after)}" if after else "")
        got, net_err = _call("GET", url, str(cfg["notify.fast2sms_api_key"]).strip())
        if net_err:
            return Result(ok=False, error=net_err, retriable=True)
        status, payload = got
        if not (200 <= status < 300 and isinstance(payload, dict) and "data" in payload):
            return Result(ok=False, error=_error_text(payload, status))
        for t in payload.get("data") or []:
            body_text, header = "", None
            for c in t.get("components") or []:
                ctype = str(c.get("type", "")).upper()
                if ctype == "BODY":
                    body_text = c.get("text") or ""
                elif ctype == "HEADER":
                    header = str(c.get("format") or "TEXT").upper()
            nums = [int(n) for n in re.findall(r"\{\{\s*(\d+)\s*\}\}", body_text)]
            out.append({
                "id": t.get("id"), "name": t.get("name"), "language": t.get("language"),
                "status": t.get("status"), "category": t.get("category"),
                "body": body_text, "variable_count": max(nums) if nums else 0,
                "header": header,
            })
        after = ((payload.get("paging") or {}).get("cursors") or {}).get("after")
        if not after or not payload.get("data"):
            break
    return Result(ok=True, data=out)


def wallet_balance(cfg: dict) -> Result:
    missing = _require(cfg, "notify.fast2sms_api_key")
    if missing:
        return Result(ok=False, error=missing)
    got, net_err = _call("POST", f"{BASE}/wallet", str(cfg["notify.fast2sms_api_key"]).strip(), {})
    if net_err:
        return Result(ok=False, error=net_err, retriable=True)
    status, payload = got
    if 200 <= status < 300 and isinstance(payload, dict) and "wallet" in payload:
        try:
            return Result(ok=True, data=float(payload.get("wallet")), raw=payload)
        except (TypeError, ValueError):
            pass
    return Result(ok=False, error=_error_text(payload, status))


# ══════════════════════════════════════════════════════════════════════════
# SMS (DLT route) - for later, once DLT registration is done
# ══════════════════════════════════════════════════════════════════════════

def send_sms_dlt(cfg: dict, to_number: str, message_id: str, variables: List[Any]) -> Result:
    missing = _require(cfg, "notify.fast2sms_api_key", "notify.sms_sender_id")
    if missing:
        return Result(ok=False, error=missing)
    qs = urllib.parse.urlencode({
        "route": "dlt",
        "sender_id": str(cfg["notify.sms_sender_id"]).strip(),
        "message": str(message_id).strip(),
        "variables_values": "|".join(clean_param(v).replace("|", "/") for v in variables),
        "numbers": to_number,
    })
    got, net_err = _call("GET", f"{BASE}/bulkV2?{qs}", str(cfg["notify.fast2sms_api_key"]).strip())
    if net_err:
        return Result(ok=False, error=net_err, retriable=True)
    status, payload = got
    if 200 <= status < 300 and isinstance(payload, dict) and payload.get("return") in (True, "true"):
        return Result(ok=True, request_id=str(payload.get("request_id") or ""), raw=payload)
    return Result(ok=False, error=_error_text(payload, status), retriable=status >= 500)
