"""
services/notifications.py - WhatsApp (and, later, SMS) messages to tenants and admins.

HOW A MESSAGE TRAVELS
    1. Something happens (bill created, money received, reading rejected ...)
       and the code that did it calls notify(db, "<event>", ...).
    2. notify() decides - master switch, the event's own switch, tenant
       opt-out, test mode, quiet hours - and writes ONE notification_log row
       (status "queued", or "skipped" with the reason). It never talks to
       Fast2SMS and never raises: a notification can't break a bill or a
       payment.
    3. When that database transaction COMMITS, the queued rows are sent in a
       background thread (after_commit hook below). If the transaction rolls
       back, the rows vanish with it - no message about a bill that was never
       saved.
    4. Cron runs `python -m services.notifications run` (10:00 and 18:00).
       It sends reminders, catches up on bills the cron schedulers created
       with raw SQL, retries network failures and sends anything held back by
       quiet hours.

NEVER TWICE
    notification_log.dedupe_key is UNIQUE ("bill:123", "receipt:45",
    "overdue:7:2026-12-17" ...). Two workers, a cron run and a retry can all
    try - only one row can ever exist, so only one message goes out.

TEMPLATES
    The approved template TEXT lives at Meta/Fast2SMS. Each event here only
    says which approved template to use and which of our fields fill
    {{1}}, {{2}} ... (EVENTS[...]["default_vars"], editable per event on the
    admin WhatsApp screen and stored in notification_templates).
    docs/WHATSAPP_TEMPLATES.md has the text to submit for approval, in the
    same variable order as the defaults below.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
from collections import OrderedDict, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import event as sa_event, func
from sqlalchemy.orm import Session

from core.config import APP_TIMEZONE
from core.logger import get_logger
from models.schema import (
    AppSetting, Bill, Complex, DepositPayment, Meter, MeterReading, NotificationLog,
    NotificationTemplate, Receipt, Shop, User, UserShop,
)
from services import fast2sms
from services import settings as settings_service

logger = get_logger("app")
IST = ZoneInfo(APP_TIMEZONE)

# "thread" in production (send right after commit without blocking the
# request); "sync" in tests (send inline after commit); "off" = only the
# cron runner sends.
DISPATCH_MODE = os.getenv("NOTIFY_DISPATCH", "thread")

ENABLED_AT_KEY = "_notify.enabled_at"      # app_settings row, not a user setting


# ══════════════════════════════════════════════════════════════════════════
# FIELDS that can fill a template's {{n}} - label (en, mr) and a sample value
# ══════════════════════════════════════════════════════════════════════════

FIELDS: Dict[str, Tuple[str, str, str]] = OrderedDict([
    ("tenant_name",      ("Tenant name", "भाडेकरूचे नाव", "Ravi Patil")),
    ("mobile",           ("Tenant mobile", "मोबाईल", "9876543210")),
    ("shop",             ("Shop number(s)", "दुकान क्रमांक", "A-101")),
    ("complex",          ("Complex", "इमारत", "Main Market")),
    ("month",            ("Bill month", "बिलाचा महिना", "Dec 2026")),
    ("bill_type",        ("Bill type", "बिलाचा प्रकार", "Rent")),
    ("bill_types",       ("Bill types (reminder)", "बिलांचे प्रकार", "Rent, Electricity")),
    ("amount",           ("Amount", "रक्कम", "10,000")),
    ("due_date",         ("Due date", "शेवटची तारीख", "10 Dec 2026")),
    ("bill_no",          ("Bill no.", "बिल क्र.", "1234")),
    ("total_due",        ("Total owed now", "एकूण बाकी", "12,240")),
    ("advance",          ("Advance balance", "आगाऊ रक्कम", "5,000")),
    ("receipt_no",       ("Receipt no.", "पावती क्र.", "R-00102")),
    ("date",             ("Date", "दिनांक", "17 Dec 2026")),
    ("method",           ("Payment method", "भरण्याची पद्धत", "UPI")),
    ("months_paid",      ("What the money paid", "कशासाठी भरले", "Aug-Nov Rent")),
    ("original_bill",    ("Bill the late fee is for", "कोणत्या बिलासाठी दंड", "Rent Nov 2026")),
    ("meter_no",         ("Meter number", "मीटर क्रमांक", "MTR-001")),
    ("reading",          ("Meter reading", "रीडिंग", "12,550")),
    ("units",            ("Units used", "युनिट", "100")),
    ("reason",           ("Rejection reason", "नाकारण्याचे कारण", "Photo is blurry")),
    ("deposit_paid",     ("Deposit paid so far", "भरलेली अनामत", "40,000")),
    ("deposit_left",     ("Deposit still to pay", "बाकी अनामत", "10,000")),
    ("title",            ("Document title", "कागदपत्राचे नाव", "Agreement 2026-27")),
    ("end_date",         ("Agreement end date", "करार संपण्याची तारीख", "31 Jan 2027")),
    ("days_left",        ("Days left", "उरलेले दिवस", "30")),
    ("months_unpaid",    ("Months unpaid", "किती महिने बाकी", "2")),
    ("last_date",        ("Last date", "शेवटची तारीख", "10 Dec 2026")),
    ("portal_link",      ("Tenant login link", "लॉगिन लिंक", "https://rent.example.com")),
    ("app_name",         ("Business name", "व्यवसायाचे नाव", "Ledger")),
    ("support_contact",  ("Office contact", "ऑफिस संपर्क", "9876500000")),
    ("received_today",   ("Money received today", "आज मिळालेले पैसे", "45,000")),
    ("receipts_today",   ("Receipts today", "आजच्या पावत्या", "6")),
    ("pending_readings", ("Readings waiting for review", "तपासायचे रीडिंग", "3")),
])

COMMON = ["tenant_name", "mobile", "shop", "complex", "total_due", "advance",
          "portal_link", "app_name", "support_contact"]


def _ev(group, audience, en, mr, fields, default_vars, options=None, pdf=False, desc=""):
    return {"group": group, "audience": audience, "label_en": en, "label_mr": mr,
            "fields": list(dict.fromkeys((COMMON if audience == "tenant" else []) + fields)),
            "default_vars": default_vars, "options": options or {}, "supports_pdf": pdf,
            "description": desc}


# group: instant (sent when it happens) | reminder (cron) | admin
EVENTS: "OrderedDict[str, dict]" = OrderedDict([
    ("bill_rent", _ev("instant", "tenant", "New rent bill", "नवीन भाडे बिल",
        ["month", "bill_type", "amount", "due_date", "bill_no"],
        ["tenant_name", "month", "shop", "amount", "due_date"],
        desc="When a Rent bill is created - by an admin or the monthly rent scheduler.")),
    ("bill_electricity", _ev("instant", "tenant", "New electricity bill", "नवीन वीज बिल",
        ["month", "bill_type", "amount", "due_date", "bill_no", "units", "reading"],
        ["tenant_name", "month", "shop", "amount", "due_date"],
        desc="When an electricity bill is created (meter reading approved, or by hand).")),
    ("bill_other", _ev("instant", "tenant", "Other new bill", "इतर नवीन बिल",
        ["month", "bill_type", "amount", "due_date", "bill_no"],
        ["tenant_name", "bill_type", "shop", "amount", "due_date"],
        desc="Water, maintenance, repair and any other bill type.")),
    ("late_fee", _ev("instant", "tenant", "Late fee added", "उशिराचा दंड लागला",
        ["amount", "original_bill", "due_date", "bill_no"],
        ["tenant_name", "amount", "original_bill", "total_due"],
        desc="When the late-fee scheduler adds a penalty bill.")),
    ("payment_received", _ev("instant", "tenant", "Payment received (receipt)", "पैसे मिळाले (पावती)",
        ["amount", "receipt_no", "date", "method", "months_paid"],
        ["tenant_name", "amount", "receipt_no", "date", "months_paid", "advance"],
        pdf=True, desc="When the office records money received. Can attach the receipt PDF.")),
    ("online_payment", _ev("instant", "tenant", "Online payment successful", "ऑनलाइन पैसे भरले",
        ["amount", "receipt_no", "date", "months_paid"],
        ["tenant_name", "amount", "receipt_no", "months_paid"],
        pdf=True, desc="When the tenant pays online (Razorpay).")),
    ("reading_approved", _ev("instant", "tenant", "Meter reading approved", "रीडिंग मंजूर",
        ["meter_no", "reading", "units", "amount", "month"],
        ["tenant_name", "shop", "reading", "units", "amount"],
        desc="Usually not needed if 'New electricity bill' is on - it covers the same news.")),
    ("reading_rejected", _ev("instant", "tenant", "Meter reading rejected", "रीडिंग नाकारले",
        ["meter_no", "reading", "reason"],
        ["tenant_name", "shop", "reason", "portal_link"],
        desc="Tells the tenant why, so they can send a new photo.")),
    ("refund", _ev("instant", "tenant", "Advance refunded", "आगाऊ रक्कम परत",
        ["amount", "date", "receipt_no", "method"],
        ["tenant_name", "amount", "date", "advance"])),
    ("deposit_received", _ev("instant", "tenant", "Deposit received", "अनामत मिळाली",
        ["amount", "date", "deposit_paid", "deposit_left"],
        ["tenant_name", "amount", "shop", "deposit_left"])),
    ("agreement_uploaded", _ev("instant", "tenant", "Agreement uploaded", "करारपत्र उपलब्ध",
        ["title"],
        ["tenant_name", "shop", "portal_link"])),
    ("welcome", _ev("instant", "tenant", "Welcome (new tenant)", "स्वागत (नवीन भाडेकरू)",
        [],
        ["tenant_name", "shop", "mobile", "portal_link"],
        desc="Once per tenant, when their first shop is assigned. No password is ever sent.")),
    ("due_reminder", _ev("reminder", "tenant", "Due date reminder", "शेवटच्या तारखेची आठवण",
        ["amount", "bill_types", "due_date"],
        ["tenant_name", "amount", "bill_types", "due_date", "portal_link"],
        options={"days_before": 3},
        desc="Once per bill, this many days before its due date.")),
    ("overdue_reminder", _ev("reminder", "tenant", "Overdue reminder", "थकबाकी आठवण",
        ["months_unpaid", "amount"],
        ["tenant_name", "total_due", "shop", "months_unpaid", "portal_link"],
        options={"start_after_days": 1, "repeat_every_days": 7, "max_times": 3},
        desc="After the due date has passed; repeats every N days, at most M times.")),
    ("meter_reminder", _ev("reminder", "tenant", "Meter reading reminder", "मीटर रीडिंग आठवण",
        ["last_date", "meter_no"],
        ["tenant_name", "shop", "last_date", "portal_link"],
        options={"days_before_close": 2},
        desc="When the reading window opens, and again near its last day - only to "
             "tenants who have not sent a reading this month.")),
    ("agreement_expiring", _ev("reminder", "tenant", "Agreement ending soon", "करार संपत आहे",
        ["end_date", "days_left"],
        ["tenant_name", "shop", "end_date", "days_left"],
        options={"days_before": 30})),
    ("admin_online_payment", _ev("admin", "admin", "Admin: online payment received", "Admin: ऑनलाइन पैसे आले",
        ["tenant_name", "shop", "amount", "receipt_no"],
        ["tenant_name", "amount", "shop", "receipt_no"])),
    ("admin_reading_submitted", _ev("admin", "admin", "Admin: reading waiting for review", "Admin: नवीन रीडिंग",
        ["tenant_name", "shop", "reading", "meter_no"],
        ["tenant_name", "shop", "reading"])),
    ("admin_daily_summary", _ev("admin", "admin", "Admin: daily summary", "Admin: रोजचा सारांश",
        ["date", "received_today", "receipts_today", "total_due", "pending_readings"],
        ["date", "received_today", "receipts_today", "total_due", "pending_readings"],
        options={"hour": 18},
        desc="Sent by the evening cron run.")),
])

OPTION_LIMITS = {
    "days_before": (1, 60), "start_after_days": (0, 60), "repeat_every_days": (1, 60),
    "max_times": (1, 20), "days_before_close": (0, 15), "hour": (0, 23),
}


# ══════════════════════════════════════════════════════════════════════════
# Small helpers
# ══════════════════════════════════════════════════════════════════════════

def utcnow() -> datetime:
    """Naive UTC - how every notification_log time is stored."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def ist_now() -> datetime:
    return datetime.now(IST)


def fmt_money(v) -> str:
    """Indian grouping, no paise when whole: 1240.5 -> 1,240.50; 100000 -> 1,00,000."""
    d = Decimal(str(v or 0)).quantize(Decimal("0.01"))
    neg = d < 0
    d = abs(d)
    whole, frac = divmod(d, 1)
    s = str(int(whole))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    out = s if frac == 0 else f"{s}.{int(frac * 100):02d}"
    return f"-{out}" if neg else out


def fmt_date(d) -> str:
    if not d:
        return "-"
    if isinstance(d, datetime):
        d = d.date()
    return d.strftime("%d %b %Y").lstrip("0")


def month_label(d) -> str:
    return d.strftime("%b %Y") if d else "-"


def normalize_number(raw) -> Optional[str]:
    """10-digit Indian mobile number, or None if it isn't one."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "6789":
        return digits
    return None


def _dec(v) -> float:
    return float(v or 0)


def _cfg(db: Session) -> dict:
    return settings_service.get_all(db)


def is_enabled(cfg: dict) -> bool:
    return bool(cfg.get("notify.enabled"))


def _quiet_until(cfg: dict, now_ist: Optional[datetime] = None) -> Optional[datetime]:
    """If now is inside quiet hours, the naive-UTC time they end; else None."""
    start, end = int(cfg.get("notify.quiet_start_hour") or 0), int(cfg.get("notify.quiet_end_hour") or 0)
    if start == end:
        return None
    now = now_ist or ist_now()
    h = now.hour
    inside = (start <= h or h < end) if start > end else (start <= h < end)
    if not inside:
        return None
    resume = now.replace(hour=end, minute=0, second=0, microsecond=0)
    if resume <= now:
        resume += timedelta(days=1)
    return resume.astimezone(timezone.utc).replace(tzinfo=None)


# ══════════════════════════════════════════════════════════════════════════
# Per-event configuration
# ══════════════════════════════════════════════════════════════════════════

def event_config(db: Session, key: str, row: Optional[NotificationTemplate] = None) -> dict:
    spec = EVENTS[key]
    if row is None:
        row = db.query(NotificationTemplate).filter(NotificationTemplate.event_key == key).first()
    def _json(text, default):
        try:
            return json.loads(text) if text else default
        except ValueError:
            return default
    opts = dict(spec["options"])
    opts.update({k: v for k, v in _json(row.options if row else None, {}).items() if k in spec["options"]})
    return {
        "event_key": key,
        "enabled": bool(row.enabled) if row else False,
        "wa_template_name": (row.wa_template_name or "") if row else "",
        "wa_language": (row.wa_language or "") if row else "",
        "wa_variables": _json(row.wa_variables, None) if row and row.wa_variables else list(spec["default_vars"]),
        "wa_template_text": (row.wa_template_text or "") if row else "",
        "attach_pdf": bool(row.attach_pdf) if row and spec["supports_pdf"] else False,
        "sms_message_id": (row.sms_message_id or "") if row else "",
        "sms_variables": _json(row.sms_variables, None) if row and row.sms_variables else list(spec["default_vars"]),
        "options": opts,
        "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
    }


def all_event_configs(db: Session) -> List[dict]:
    rows = {r.event_key: r for r in db.query(NotificationTemplate).all()}
    out = []
    for key, spec in EVENTS.items():
        c = event_config(db, key, rows.get(key))
        c.update({
            "group": spec["group"], "audience": spec["audience"],
            "label_en": spec["label_en"], "label_mr": spec["label_mr"],
            "description": spec["description"], "supports_pdf": spec["supports_pdf"],
            "fields": [{"key": f, "label_en": FIELDS[f][0], "label_mr": FIELDS[f][1], "sample": FIELDS[f][2]}
                       for f in spec["fields"]],
            "option_defaults": spec["options"],
        })
        out.append(c)
    return out


def save_event_config(db: Session, key: str, changes: dict, actor_id: Optional[int]) -> dict:
    if key not in EVENTS:
        raise ValueError("Unknown message type")
    spec = EVENTS[key]
    row = db.query(NotificationTemplate).filter(NotificationTemplate.event_key == key).first()
    if row is None:
        row = NotificationTemplate(event_key=key, enabled=False)
        db.add(row)
    for name in ("wa_variables", "sms_variables"):
        if name in changes and changes[name] is not None:
            vals = list(changes[name])
            bad = [v for v in vals if v not in spec["fields"]]
            if bad:
                raise ValueError(f"Not available for this message: {', '.join(bad)}")
            if len(vals) > 20:
                raise ValueError("At most 20 variables")
            setattr(row, name, json.dumps(vals))
    if "options" in changes and changes["options"] is not None:
        opts = {}
        for k, v in dict(changes["options"]).items():
            if k not in spec["options"]:
                continue
            lo, hi = OPTION_LIMITS.get(k, (0, 365))
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be a whole number")
            if not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo} and {hi}")
            opts[k] = v
        row.options = json.dumps(opts)
    for name in ("wa_template_name", "wa_language", "wa_template_text", "sms_message_id"):
        if name in changes and changes[name] is not None:
            setattr(row, name, str(changes[name]).strip() or None)
    if "attach_pdf" in changes and changes["attach_pdf"] is not None:
        row.attach_pdf = bool(changes["attach_pdf"]) and spec["supports_pdf"]
    if "enabled" in changes and changes["enabled"] is not None:
        row.enabled = bool(changes["enabled"])
    row.updated_by = actor_id
    db.flush()
    cfg = event_config(db, key, row)
    if cfg["enabled"] and not cfg["wa_template_name"] and not cfg["sms_message_id"]:
        raise ValueError("Choose a WhatsApp template before turning this message on.")
    return cfg


# ══════════════════════════════════════════════════════════════════════════
# Context builders - every value a template might need, as display text
# ══════════════════════════════════════════════════════════════════════════

def portal_link(cfg: dict) -> str:
    base = str(cfg.get("notify.public_base_url") or "").strip().rstrip("/")
    return base + "/" if base else "-"


def tenant_context(db: Session, user: User, cfg: Optional[dict] = None) -> dict:
    cfg = cfg or _cfg(db)
    from services import receipts as receipt_service
    rows = (db.query(Shop).join(UserShop, UserShop.shop_id == Shop.id)
            .filter(UserShop.user_id == user.id).order_by(Shop.shop_number).all())
    complexes = {c.id: c.name for c in db.query(Complex).all()}
    total_due = db.query(func.coalesce(func.sum(Bill.pending_amount), 0)).filter(
        Bill.user_id == user.id, Bill.pending_amount > 0).scalar()
    return {
        "tenant_name": user.name,
        "mobile": user.mobile,
        "shop": ", ".join(s.shop_number for s in rows) or "-",
        "complex": ", ".join(sorted({complexes.get(s.complex_id) for s in rows} - {None})) or "-",
        "total_due": fmt_money(total_due),
        "advance": fmt_money(receipt_service.advance_of(db, user.id)),
        "portal_link": portal_link(cfg),
        "app_name": cfg.get("app.name") or "-",
        "support_contact": cfg.get("app.support_contact") or "-",
    }


def bill_event_key(bill: Bill, cfg: dict) -> str:
    if bill.parent_bill_id is not None:
        return "late_fee"
    t = (bill.bill_type or "").strip().lower()
    if t == "rent":
        return "bill_rent"
    if t in {"electricity", str(cfg.get("meter.bill_type_label") or "").strip().lower()}:
        return "bill_electricity"
    if t in {"penalty", "late fee"}:
        return "late_fee"
    return "bill_other"


def bill_context(db: Session, bill: Bill) -> dict:
    from helpers.domain import bill_payable
    shop = db.get(Shop, bill.shop_id)
    ctx = {
        "month": month_label(bill.bill_date),
        "bill_type": bill.bill_type,
        "amount": fmt_money(bill_payable(bill)),
        "due_date": fmt_date(bill.due_date),
        "bill_no": str(bill.id),
    }
    if shop:
        ctx["shop"] = shop.shop_number
    if bill.parent_bill_id:
        parent = db.get(Bill, bill.parent_bill_id)
        if parent:
            ctx["original_bill"] = f"{parent.bill_type} {month_label(parent.bill_date)}"
    reading = db.query(MeterReading).filter(MeterReading.bill_id == bill.id).first()
    if reading:
        ctx["units"] = fmt_money(reading.calculated_units)
        ctx["reading"] = fmt_money(reading.approved_reading or reading.customer_reading)
    return ctx


def months_paid_text(lines: List[dict]) -> str:
    """'Aug-Nov 2026 Rent, Nov 2026 Electricity' from a receipt's lines."""
    by_type: Dict[str, List[str]] = OrderedDict()
    for l in lines:
        if not l.get("period"):
            continue
        by_type.setdefault(l["bill_type"], [])
        if l["period"] not in by_type[l["bill_type"]]:
            by_type[l["bill_type"]].append(l["period"])
    parts = []
    for t, periods in by_type.items():
        periods = sorted(periods)
        def lab(p):
            y, m = p.split("-")
            return datetime(int(y), int(m), 1).strftime("%b %Y")
        if len(periods) == 1:
            parts.append(f"{lab(periods[0])} {t}")
        else:
            a, b = lab(periods[0]), lab(periods[-1])
            if a[-4:] == b[-4:]:
                a = a[:3]
            parts.append(f"{a}-{b} {t}")
    return ", ".join(parts) if parts else "Advance"


def receipt_context(db: Session, receipt: Receipt) -> dict:
    from services import receipts as receipt_service
    d = receipt_service.receipt_dict(db, receipt)
    return {
        "amount": fmt_money(d["amount"]),
        "receipt_no": d["receipt_no"],
        "date": fmt_date(receipt.received_date),
        "method": receipt.payment_method,
        "months_paid": months_paid_text(d["lines"]),
    }


# ══════════════════════════════════════════════════════════════════════════
# Queueing
# ══════════════════════════════════════════════════════════════════════════

def _skip_reason_for_tenant(user: Optional[User]) -> Optional[str]:
    if user is None:
        return "Tenant not found"
    if not user.is_active:
        return "Tenant is inactive"
    if not user.notify_enabled:
        return "WhatsApp turned off for this tenant"
    return None


def _add_row(db: Session, **kw) -> Optional[NotificationLog]:
    """
    Insert one log row; None if the dedupe key already exists (sent before).

    INSERT IGNORE (MySQL) / INSERT OR IGNORE (SQLite) on the UNIQUE
    dedupe_key: if another worker queued the same message a moment ago, this
    insert is simply a no-op - no exception, no savepoint, and the caller's
    transaction (the bill or payment being saved) is never disturbed.
    """
    from sqlalchemy import insert
    db.flush()
    if db.query(NotificationLog.id).filter(NotificationLog.dedupe_key == kw["dedupe_key"]).first():
        return None
    now = utcnow()
    values = {"created_at": now, "updated_at": now, "attempts": 0, "retriable": False,
              "test_mode": False, "manual": False, "channel": "whatsapp", **kw}
    stmt = insert(NotificationLog).values(**values)
    dialect = db.get_bind().dialect.name
    if dialect == "mysql":
        stmt = stmt.prefix_with("IGNORE")
    elif dialect == "sqlite":
        stmt = stmt.prefix_with("OR IGNORE")
    result = db.execute(stmt)
    if not result.rowcount:
        return None
    row = db.get(NotificationLog, result.inserted_primary_key[0])
    if row.status == "queued":
        db.info.setdefault("notify_pending", []).append(row.id)
    return row


def notify(db: Session, event_key: str, *, user: Optional[User] = None, context: Optional[dict] = None,
           dedupe: str, related: Tuple[Optional[str], Optional[int]] = (None, None),
           actor_id: Optional[int] = None, manual: bool = False, pdf_receipt_id: Optional[int] = None,
           ignore_switch: bool = False, numbers: Optional[List[str]] = None) -> List[NotificationLog]:
    """
    Queue a message. Safe to call anywhere: it never raises (a failure is
    logged and swallowed), never sends inside the transaction, and is a no-op
    when notifications are off.
    """
    try:
        return _notify(db, event_key, user=user, context=context or {}, dedupe=dedupe, related=related,
                       actor_id=actor_id, manual=manual, pdf_receipt_id=pdf_receipt_id,
                       ignore_switch=ignore_switch, numbers=numbers)
    except Exception as exc:                                    # pragma: no cover - defensive
        logger.exception("notify(%s) failed - message not queued: %s", event_key, exc)
        return []


def _notify(db, event_key, *, user, context, dedupe, related, actor_id, manual, pdf_receipt_id,
            ignore_switch, numbers):
    cfg = _cfg(db)
    if not is_enabled(cfg) or event_key not in EVENTS:
        return []
    spec = EVENTS[event_key]
    ec = event_config(db, event_key)
    if not ec["enabled"] and not ignore_switch:
        return []

    sms_ready = bool(cfg.get("notify.sms_enabled")) and bool(ec["sms_message_id"]) \
        and bool(str(cfg.get("notify.sms_sender_id") or "").strip())
    channel = "whatsapp" if ec["wa_template_name"] else ("sms" if sms_ready else "whatsapp")

    ctx = dict(context)
    if user is not None and spec["audience"] == "tenant":
        base = tenant_context(db, user, cfg)
        base.update({k: v for k, v in ctx.items() if v is not None})
        ctx = base
    else:
        ctx.setdefault("app_name", cfg.get("app.name") or "-")
        ctx.setdefault("portal_link", portal_link(cfg))
    if pdf_receipt_id and ec["attach_pdf"]:
        ctx["_pdf_receipt_id"] = pdf_receipt_id
    ctx["_lang"] = ec["wa_language"] or str(cfg.get("notify.wa_default_language") or "en")

    var_keys = ec["wa_variables"] if channel == "whatsapp" else ec["sms_variables"]
    variables = [str(ctx.get(k, "-")) for k in var_keys]

    if spec["audience"] == "admin":
        targets = numbers if numbers is not None else [
            n for n in (normalize_number(p) for p in str(cfg.get("notify.admin_numbers") or "").split(",")) if n]
        if not targets:
            return []
        recipients = [(None, n, None) for n in targets]
    else:
        recipients = [(user, None, _skip_reason_for_tenant(user))]

    test_mode = bool(cfg.get("notify.test_mode"))
    test_number = normalize_number(cfg.get("notify.test_number"))
    send_after = utcnow() if manual else (_quiet_until(cfg) or utcnow())

    rows = []
    for u, fixed_number, reason in recipients:
        real = fixed_number or (normalize_number(u.whatsapp_number) or normalize_number(u.mobile) if u else None)
        key = dedupe if fixed_number is None else f"{dedupe}:{fixed_number}"
        status, error, to = "queued", None, real
        if reason:
            status, error = "skipped", reason
        elif not real:
            status, error = "skipped", "No valid 10-digit mobile number"
        elif not ec["wa_template_name"] and channel == "whatsapp":
            status, error = "skipped", "No WhatsApp template chosen for this message"
        if status == "queued" and test_mode:
            if not test_number:
                status, error = "skipped", "Test mode is on but no test number is set"
            else:
                to = test_number
        row = _add_row(
            db, event_key=event_key, channel=channel, user_id=u.id if u else None,
            to_number=to, intended_number=real if test_mode else None,
            template_name=ec["wa_template_name"] if channel == "whatsapp" else ec["sms_message_id"],
            variables=json.dumps(variables, ensure_ascii=False),
            context=json.dumps(ctx, ensure_ascii=False, default=str),
            related_type=related[0], related_id=related[1], status=status, error=error,
            dedupe_key=key[:190], test_mode=test_mode, manual=manual, send_after=send_after,
            created_by=actor_id,
        )
        if row is not None:
            rows.append(row)
    return rows


# ── Event helpers called from routers/services ───────────────────────────

def notify_bill_created(db: Session, bill: Bill, actor_id: Optional[int] = None) -> List[NotificationLog]:
    user = db.get(User, bill.user_id)
    if not user or user.role != "tenant":
        return []
    cfg = _cfg(db)
    return notify(db, bill_event_key(bill, cfg), user=user, context=bill_context(db, bill),
                  dedupe=f"bill:{bill.id}", related=("bill", bill.id), actor_id=actor_id)


def notify_receipt(db: Session, receipt: Receipt, actor_id: Optional[int] = None) -> List[NotificationLog]:
    user = db.get(User, receipt.user_id)
    if not user:
        return []
    if receipt.kind == "refund":
        ctx = receipt_context(db, receipt)
        return notify(db, "refund", user=user, context=ctx, dedupe=f"refund:{receipt.id}",
                      related=("receipt", receipt.id), actor_id=actor_id)
    ctx = receipt_context(db, receipt)
    out = []
    if receipt.source == "online":
        out += notify(db, "online_payment", user=user, context=ctx, dedupe=f"receipt:{receipt.id}",
                      related=("receipt", receipt.id), actor_id=actor_id, pdf_receipt_id=receipt.id)
        tctx = tenant_context(db, user)
        out += notify(db, "admin_online_payment", context={**ctx, "tenant_name": user.name, "shop": tctx["shop"]},
                      dedupe=f"admin_online:{receipt.id}", related=("receipt", receipt.id))
    else:
        out += notify(db, "payment_received", user=user, context=ctx, dedupe=f"receipt:{receipt.id}",
                      related=("receipt", receipt.id), actor_id=actor_id, pdf_receipt_id=receipt.id)
    return out


# ══════════════════════════════════════════════════════════════════════════
# Sending
# ══════════════════════════════════════════════════════════════════════════

def receipt_pdf_url(cfg: dict, receipt_id: int, hours: int = 48) -> Optional[str]:
    base = str(cfg.get("notify.public_base_url") or "").strip().rstrip("/")
    if not base:
        return None
    exp = int((datetime.now(timezone.utc) + timedelta(hours=hours)).timestamp())
    sig = sign_receipt(receipt_id, exp)
    return f"{base}/api/public/receipts/{receipt_id}/{exp}/{sig}/receipt.pdf"


def sign_receipt(receipt_id: int, exp: int) -> str:
    from core.security import JWT_SECRET
    return hmac.new(JWT_SECRET.encode(), f"receipt:{receipt_id}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def verify_receipt_sig(receipt_id: int, exp: int, sig: str) -> bool:
    if exp < int(datetime.now(timezone.utc).timestamp()):
        return False
    return hmac.compare_digest(sign_receipt(receipt_id, exp), str(sig))


def _reminder_count_today(db: Session, user_id: int, exclude_id: int) -> int:
    start_ist = ist_now().replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_ist.astimezone(timezone.utc).replace(tzinfo=None)
    reminder_keys = [k for k, s in EVENTS.items() if s["group"] == "reminder"]
    return db.query(NotificationLog).filter(
        NotificationLog.user_id == user_id, NotificationLog.event_key.in_(reminder_keys),
        NotificationLog.status.in_(["sending", "sent", "delivered", "read"]),
        NotificationLog.id != exclude_id, NotificationLog.manual.is_(False),
        NotificationLog.updated_at >= start_utc,
    ).count()


def send_row(db: Session, row: NotificationLog, cfg: Optional[dict] = None) -> NotificationLog:
    """Send one claimed row (status 'sending') and record the outcome."""
    cfg = cfg or _cfg(db)
    try:
        ctx = json.loads(row.context or "{}")
    except ValueError:
        ctx = {}
    variables = json.loads(row.variables or "[]")
    if row.channel == "sms":
        res = fast2sms.send_sms_dlt(cfg, row.to_number, row.template_name, variables)
    else:
        doc_url = None
        if ctx.get("_pdf_receipt_id"):
            doc_url = receipt_pdf_url(cfg, int(ctx["_pdf_receipt_id"]))
            if not doc_url:
                res = fast2sms.Result(ok=False, error="This template has a PDF header, but 'Public website "
                                                      "address' is not set in WhatsApp settings.")
                return _finish(db, row, res, cfg)
        res = fast2sms.send_whatsapp(
            cfg, row.to_number, row.template_name, ctx.get("_lang") or "en", variables,
            document_url=doc_url,
            document_filename=f"{ctx.get('receipt_no', 'receipt')}.pdf" if doc_url else None,
        )
    return _finish(db, row, res, cfg)


def _finish(db: Session, row: NotificationLog, res, cfg: dict) -> NotificationLog:
    if res.ok:
        row.status = "sent"
        row.provider_request_id = res.request_id
        row.error = None
        row.retriable = False
        row.sent_at = utcnow()
    else:
        row.status = "failed"
        row.error = (res.error or "Unknown error")[:2000]
        row.retriable = bool(res.retriable) and row.attempts < 3
    db.flush()
    if not res.ok and row.channel == "whatsapp" and not row.retriable:
        _sms_fallback(db, row, cfg)
    return row


def _sms_fallback(db: Session, row: NotificationLog, cfg: dict) -> None:
    if not (cfg.get("notify.sms_enabled") and cfg.get("notify.sms_fallback")):
        return
    ec = event_config(db, row.event_key)
    if not ec["sms_message_id"]:
        return
    try:
        ctx = json.loads(row.context or "{}")
    except ValueError:
        return
    _add_row(
        db, event_key=row.event_key, channel="sms", user_id=row.user_id, to_number=row.to_number,
        intended_number=row.intended_number, template_name=ec["sms_message_id"],
        variables=json.dumps([str(ctx.get(k, "-")) for k in ec["sms_variables"]], ensure_ascii=False),
        context=row.context, related_type=row.related_type, related_id=row.related_id, status="queued",
        dedupe_key=f"{row.dedupe_key}:sms"[:190], test_mode=row.test_mode, manual=row.manual,
        send_after=utcnow(), created_by=row.created_by,
    )


def claim(db: Session, log_id: int) -> bool:
    n = db.query(NotificationLog).filter(
        NotificationLog.id == log_id, NotificationLog.status == "queued",
        NotificationLog.send_after <= utcnow(),
    ).update({NotificationLog.status: "sending", NotificationLog.attempts: NotificationLog.attempts + 1,
              NotificationLog.updated_at: utcnow()}, synchronize_session=False)
    db.commit()
    return n == 1


def process_ids(log_ids: Iterable[int]) -> int:
    """Send the given queued rows (each in its own short transaction)."""
    from core.database import SessionLocal
    sent = 0
    db = SessionLocal()
    try:
        cfg = _cfg(db)
        if not is_enabled(cfg):
            return 0
        for log_id in log_ids:
            try:
                if not claim(db, log_id):
                    continue
                row = db.get(NotificationLog, log_id)
                db.refresh(row)
                spec = EVENTS.get(row.event_key, {})
                if spec.get("group") == "reminder" and not row.manual and row.user_id:
                    limit = int(cfg.get("notify.daily_reminder_limit") or 3)
                    if _reminder_count_today(db, row.user_id, row.id) >= limit:
                        row.status = "queued"
                        row.attempts = max(0, row.attempts - 1)
                        row.send_after = (ist_now() + timedelta(days=1)).replace(
                            hour=int(cfg.get("notify.quiet_end_hour") or 9), minute=0, second=0, microsecond=0
                        ).astimezone(timezone.utc).replace(tzinfo=None)
                        row.error = "Held until tomorrow: daily reminder limit reached"
                        db.commit()
                        continue
                send_row(db, row, cfg)
                db.commit()
                sent += 1 if row.status == "sent" else 0
                for extra in db.info.pop("notify_pending", []):      # SMS fallback rows
                    if claim(db, extra):
                        send_row(db, db.get(NotificationLog, extra), cfg)
                        db.commit()
            except Exception as exc:                                  # pragma: no cover - defensive
                db.rollback()
                logger.exception("Sending notification %s failed: %s", log_id, exc)
        return sent
    finally:
        db.close()


def _dispatch(ids: List[int]) -> None:
    if not ids or DISPATCH_MODE == "off":
        return
    if DISPATCH_MODE == "sync":
        process_ids(ids)
        return
    threading.Thread(target=process_ids, args=(list(ids),), daemon=True, name="notify-send").start()


def _after_commit(session) -> None:
    # SQLAlchemy 2.0 also fires after_commit when a SAVEPOINT is released
    # (begin_nested, used by _add_row). Only the real, outermost COMMIT may
    # send - otherwise a later rollback would leave a message already sent
    # about something that was never saved.
    if session.in_nested_transaction():
        return
    ids = session.info.pop("notify_pending", None)
    if ids:
        _dispatch(ids)


def _after_soft_rollback(session, previous_transaction) -> None:
    # A savepoint rollback (duplicate dedupe key) must not drop the messages
    # queued earlier in the same, still-alive outer transaction.
    if previous_transaction is not None and previous_transaction.nested:
        return
    session.info.pop("notify_pending", None)


def install_session_hooks() -> None:
    """Called once at import: send queued messages only after a real COMMIT."""
    from sqlalchemy.orm import Session as _S
    if getattr(install_session_hooks, "_done", False):
        return
    sa_event.listen(_S, "after_commit", _after_commit)
    sa_event.listen(_S, "after_soft_rollback", _after_soft_rollback)
    install_session_hooks._done = True


install_session_hooks()


# ══════════════════════════════════════════════════════════════════════════
# The cron runner
# ══════════════════════════════════════════════════════════════════════════

def enabled_since(db: Session) -> datetime:
    row = db.query(AppSetting).filter(AppSetting.key == ENABLED_AT_KEY).first()
    if row is None:
        row = AppSetting(key=ENABLED_AT_KEY, value=utcnow().isoformat())
        db.add(row)
        db.flush()
    try:
        return datetime.fromisoformat(row.value)
    except ValueError:
        return utcnow()


def mark_enabled_now(db: Session) -> None:
    row = db.query(AppSetting).filter(AppSetting.key == ENABLED_AT_KEY).first()
    if row is None:
        db.add(AppSetting(key=ENABLED_AT_KEY, value=utcnow().isoformat()))
    else:
        row.value = utcnow().isoformat()
    db.flush()


def _tenants(db: Session, ids: Iterable[int]) -> Dict[int, User]:
    ids = list(set(ids))
    if not ids:
        return {}
    return {u.id: u for u in db.query(User).filter(User.id.in_(ids), User.role == "tenant").all()}


def catch_up_bills(db: Session) -> int:
    """Bills written by the cron schedulers (raw SQL) never called notify()."""
    since = max(enabled_since(db), utcnow() - timedelta(hours=48))
    bills = db.query(Bill).filter(Bill.created_at >= since).all()
    if not bills:
        return 0
    done = {k for (k,) in db.query(NotificationLog.dedupe_key).filter(
        NotificationLog.dedupe_key.in_([f"bill:{b.id}" for b in bills])).all()}
    n = 0
    for b in bills:
        if f"bill:{b.id}" not in done:
            n += len(notify_bill_created(db, b))
    return n


def due_reminders(db: Session, today: date) -> int:
    ec = event_config(db, "due_reminder")
    if not ec["enabled"]:
        return 0
    days = int(ec["options"]["days_before"])
    end = datetime.combine(today + timedelta(days=days), datetime.max.time())
    start = datetime.combine(today, datetime.min.time())
    bills = db.query(Bill).filter(Bill.pending_amount > 0, Bill.due_date >= start, Bill.due_date <= end).all()
    if not bills:
        return 0
    reminded = set()
    for (ctx,) in db.query(NotificationLog.context).filter(NotificationLog.event_key == "due_reminder").all():
        try:
            reminded.update(json.loads(ctx or "{}").get("_bill_ids", []))
        except ValueError:
            pass
    by_user = defaultdict(list)
    for b in bills:
        if b.id not in reminded:
            by_user[b.user_id].append(b)
    users = _tenants(db, by_user)
    n = 0
    for uid, bs in by_user.items():
        if uid not in users:
            continue
        bs.sort(key=lambda b: (b.due_date, b.id))
        ctx = {
            "amount": fmt_money(sum(_dec(b.pending_amount) for b in bs)),
            "bill_types": ", ".join(dict.fromkeys(b.bill_type for b in bs)),
            "due_date": fmt_date(bs[0].due_date),
            "_bill_ids": [b.id for b in bs],
        }
        n += len(notify(db, "due_reminder", user=users[uid], context=ctx,
                        dedupe=f"due:{uid}:{bs[0].id}:{today.isoformat()}", related=("bill", bs[0].id)))
    return n


def overdue_context(db: Session, user: User, today: date) -> Optional[dict]:
    bills = db.query(Bill).filter(Bill.user_id == user.id, Bill.pending_amount > 0,
                                  Bill.due_date.isnot(None)).all()
    over = [b for b in bills if b.due_date.date() < today]
    if not over:
        return None
    months = {(b.bill_date.year, b.bill_date.month) for b in over}
    return {
        "amount": fmt_money(sum(_dec(b.pending_amount) for b in over)),
        "months_unpaid": str(len(months)),
        "_oldest_due": min(b.due_date for b in over).date().isoformat(),
    }


def overdue_reminders(db: Session, today: date) -> int:
    ec = event_config(db, "overdue_reminder")
    if not ec["enabled"]:
        return 0
    o = ec["options"]
    cutoff = datetime.combine(today - timedelta(days=int(o["start_after_days"])), datetime.min.time())
    uids = {uid for (uid,) in db.query(Bill.user_id).filter(
        Bill.pending_amount > 0, Bill.due_date.isnot(None), Bill.due_date < cutoff).distinct().all()}
    users = _tenants(db, uids)
    n = 0
    for uid, user in users.items():
        ctx = overdue_context(db, user, today)
        if not ctx:
            continue
        oldest = datetime.fromisoformat(ctx["_oldest_due"])
        prev = (db.query(NotificationLog).filter(
            NotificationLog.user_id == uid, NotificationLog.event_key == "overdue_reminder",
            NotificationLog.manual.is_(False), NotificationLog.status != "skipped",
            NotificationLog.created_at >= oldest).order_by(NotificationLog.created_at.desc()).all())
        if len(prev) >= int(o["max_times"]):
            continue
        if prev and (utcnow() - prev[0].created_at).days < int(o["repeat_every_days"]):
            continue
        n += len(notify(db, "overdue_reminder", user=user, context=ctx,
                        dedupe=f"overdue:{uid}:{today.isoformat()}"))
    return n


def meter_reminders(db: Session, today: date) -> int:
    ec = event_config(db, "meter_reminder")
    if not ec["enabled"]:
        return 0
    cfg = _cfg(db)
    import calendar
    last = calendar.monthrange(today.year, today.month)[1]
    if cfg.get("meter.tenant_upload_any_day"):
        frm, to = 1, last
    else:
        frm = min(int(cfg.get("meter.tenant_upload_from_day") or 1), last)
        to = min(int(cfg.get("meter.tenant_upload_to_day") or last), last)
    close_day = max(frm, to - int(ec["options"]["days_before_close"]))
    phases = []
    if frm <= today.day <= to:
        phases.append("open")
    if close_day <= today.day <= to:
        phases.append("close")
    if not phases:
        return 0
    month_start = datetime(today.year, today.month, 1)
    rows = (db.query(UserShop.user_id, Meter.id, Meter.meter_number)
            .join(Meter, Meter.shop_id == UserShop.shop_id).filter(Meter.is_active.is_(True)).all())
    meters_by_user = defaultdict(list)
    for uid, mid, mno in rows:
        meters_by_user[uid].append((mid, mno))
    submitted = {mid for (mid,) in db.query(MeterReading.meter_id).filter(
        MeterReading.reading_date >= month_start).distinct().all()}
    users = _tenants(db, meters_by_user)
    n = 0
    for uid, user in users.items():
        missing = [mno for mid, mno in meters_by_user[uid] if mid not in submitted]
        if not missing:
            continue
        ctx = {"last_date": fmt_date(date(today.year, today.month, to)), "meter_no": ", ".join(missing)}
        for phase in phases:
            n += len(notify(db, "meter_reminder", user=user, context=ctx,
                            dedupe=f"meter:{uid}:{today:%Y-%m}:{phase}"))
            if phase == "open" and "close" in phases:
                break           # one message a day is enough when both apply
    return n


def agreement_reminders(db: Session, today: date) -> int:
    ec = event_config(db, "agreement_expiring")
    if not ec["enabled"]:
        return 0
    days = int(ec["options"]["days_before"])
    start = datetime.combine(today, datetime.min.time())
    end = datetime.combine(today + timedelta(days=days), datetime.max.time())
    rows = db.query(UserShop).filter(UserShop.agreement_end_date.isnot(None),
                                     UserShop.agreement_end_date >= start,
                                     UserShop.agreement_end_date <= end).all()
    users = _tenants(db, [r.user_id for r in rows])
    n = 0
    for r in rows:
        if r.user_id not in users:
            continue
        shop = db.get(Shop, r.shop_id)
        ctx = {"shop": shop.shop_number if shop else "-", "end_date": fmt_date(r.agreement_end_date),
               "days_left": str((r.agreement_end_date.date() - today).days)}
        n += len(notify(db, "agreement_expiring", user=users[r.user_id], context=ctx,
                        dedupe=f"agreement:{r.user_id}:{r.shop_id}:{r.agreement_end_date.date().isoformat()}",
                        related=("shop", r.shop_id)))
    return n


def daily_summary_context(db: Session, today: date) -> dict:
    start = datetime.combine(today, datetime.min.time())
    end = start + timedelta(days=1)
    rec = db.query(Receipt).filter(Receipt.kind == "receipt", Receipt.received_date >= start,
                                   Receipt.received_date < end).all()
    total_due = db.query(func.coalesce(func.sum(Bill.pending_amount), 0)).filter(Bill.pending_amount > 0).scalar()
    pending = db.query(MeterReading).filter(MeterReading.status == "pending").count()
    return {"date": fmt_date(today), "received_today": fmt_money(sum(_dec(r.amount) for r in rec)),
            "receipts_today": str(len(rec)), "total_due": fmt_money(total_due),
            "pending_readings": str(pending)}


def daily_summary(db: Session, now_ist: datetime) -> int:
    ec = event_config(db, "admin_daily_summary")
    if not ec["enabled"] or now_ist.hour < int(ec["options"]["hour"]):
        return 0
    return len(notify(db, "admin_daily_summary", context=daily_summary_context(db, now_ist.date()),
                      dedupe=f"summary:{now_ist.date().isoformat()}"))


def requeue_retriable(db: Session) -> int:
    rows = db.query(NotificationLog).filter(NotificationLog.status == "failed",
                                            NotificationLog.retriable.is_(True),
                                            NotificationLog.attempts < 3).all()
    for r in rows:
        r.status = "queued"
        r.send_after = utcnow()
    # A row stuck in "sending" for 30+ minutes: the process died mid-send. We
    # cannot know whether Fast2SMS got it, so mark it failed for the admin to
    # check rather than risk a duplicate.
    stuck = db.query(NotificationLog).filter(NotificationLog.status == "sending",
                                             NotificationLog.updated_at < utcnow() - timedelta(minutes=30)).all()
    for r in stuck:
        r.status = "failed"
        r.retriable = False
        r.error = "Sending was interrupted - check the Fast2SMS panel before using Resend"
    db.flush()
    return len(rows)


def run(db: Session) -> dict:
    """One cron pass. Safe to run as often as you like - dedupe keys make it idempotent."""
    cfg = _cfg(db)
    if not is_enabled(cfg):
        return {"enabled": False}
    now = ist_now()
    today = now.date()
    stats = {"enabled": True}
    from services import receipts as receipt_service
    receipt_service.settle_all(db)        # advance pays new cron bills before anyone is reminded
    db.commit()
    for name, fn in (("new_bills", lambda: catch_up_bills(db)),
                     ("due", lambda: due_reminders(db, today)),
                     ("overdue", lambda: overdue_reminders(db, today)),
                     ("meter", lambda: meter_reminders(db, today)),
                     ("agreement", lambda: agreement_reminders(db, today)),
                     ("summary", lambda: daily_summary(db, now)),
                     ("retries", lambda: requeue_retriable(db))):
        try:
            stats[name] = fn()
            db.commit()
        except Exception as exc:                                  # pragma: no cover - defensive
            db.rollback()
            logger.exception("Notification runner step %s failed: %s", name, exc)
            stats[name] = f"error: {exc}"
    db.info.pop("notify_pending", None)       # the loop below sends everything due
    due_ids = [i for (i,) in db.query(NotificationLog.id).filter(
        NotificationLog.status == "queued", NotificationLog.send_after <= utcnow()).order_by(NotificationLog.id).all()]
    stats["sent"] = process_ids(due_ids)
    stats["queued_checked"] = len(due_ids)
    bal = fast2sms.wallet_balance(cfg) if str(cfg.get("notify.fast2sms_api_key") or "").strip() else None
    if bal is not None and bal.ok:
        store_wallet(db, bal.data)
        db.commit()
        stats["wallet"] = bal.data
    return stats


WALLET_KEY = "_notify.wallet"


def store_wallet(db: Session, amount: float) -> None:
    row = db.query(AppSetting).filter(AppSetting.key == WALLET_KEY).first()
    value = json.dumps({"amount": amount, "at": utcnow().isoformat()})
    if row is None:
        db.add(AppSetting(key=WALLET_KEY, value=value))
    else:
        row.value = value
    db.flush()


def last_wallet(db: Session) -> Optional[dict]:
    row = db.query(AppSetting).filter(AppSetting.key == WALLET_KEY).first()
    try:
        return json.loads(row.value) if row else None
    except ValueError:
        return None


def ensure_webhook_token(db: Session) -> str:
    cfg = _cfg(db)
    token = str(cfg.get("notify.webhook_token") or "").strip()
    if not token:
        token = secrets.token_urlsafe(18)
        settings_service.set_many(db, {"notify.webhook_token": token})
        db.commit()
        settings_service.invalidate_cache()
    return token


STATUS_RANK = {"queued": 0, "sending": 1, "failed": 2, "sent": 3, "delivered": 4, "read": 5}


def apply_delivery_status(db: Session, request_id: str, status: str, description: Optional[str]) -> bool:
    if not request_id:
        return False
    row = db.query(NotificationLog).filter(NotificationLog.provider_request_id == str(request_id)).first()
    if row is None:
        return False
    s = str(status or "").strip().lower()
    mapped = {"delivered": "delivered", "read": "read", "seen": "read", "sent": "sent",
              "failed": "failed", "undelivered": "failed", "rejected": "failed"}.get(s)
    if not mapped:
        return False
    if mapped == "failed":
        row.status = "failed"
        row.retriable = False
        row.error = (description or "Failed at WhatsApp")[:2000]
    elif STATUS_RANK[mapped] > STATUS_RANK.get(row.status, 0):
        row.status = mapped
    db.flush()
    return True


def _cli(argv=None) -> int:
    """
    python -m services.notifications run      one cron pass (reminders, catch-up, retries, send)
    python -m services.notifications status   counts by status
    """
    import argparse
    from dotenv import load_dotenv
    load_dotenv()
    from core.database import SessionLocal

    global DISPATCH_MODE
    DISPATCH_MODE = "off"          # the CLI sends everything itself, in order
    ap = argparse.ArgumentParser(prog="python -m services.notifications")
    ap.add_argument("command", choices=["run", "status"])
    args = ap.parse_args(argv)
    db = SessionLocal()
    try:
        if args.command == "run":
            print(json.dumps(run(db), default=str))
        else:
            for status, n in db.query(NotificationLog.status, func.count()).group_by(NotificationLog.status).all():
                print(f"{status:10} {n}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(_cli())
