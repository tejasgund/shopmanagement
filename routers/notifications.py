"""
routers/notifications.py - the admin "WhatsApp" screen, the Fast2SMS delivery
webhook and the signed public receipt PDF.

Admin (all require_admin):
    GET  /api/notifications/settings            settings (API key never echoed), webhook URL, wallet
    PUT  /api/notifications/settings            save settings (same rules as PUT /api/settings)
    POST /api/notifications/test-connection     wallet balance = key + network OK
    GET  /api/notifications/provider-templates  approved templates from Fast2SMS
    GET  /api/notifications/events              every message type with its configuration
    PUT  /api/notifications/events/{key}        change one message type
    POST /api/notifications/events/{key}/test   send it now, with sample values, to one number
    GET  /api/notifications/log                 message log (filters, paging)
    GET  /api/notifications/summary             counts for the screen's header
    POST /api/notifications/log/{id}/resend     send a failed/skipped message again
    POST /api/notifications/send                send a reminder/receipt by hand
    POST /api/notifications/run                 run the cron pass now
    GET  /api/notifications/push/status         Firebase set up? phones signed in?
    POST /api/notifications/push/test           push a test message to the admin's own phones
    GET  /api/notifications/announcements       announcements sent so far
    POST /api/notifications/announcements       send one (confirm=false: preview who gets it)
Public:
    GET|POST /api/notifications/webhook/{token}            Fast2SMS delivery status
    GET      /api/public/receipts/{id}/{exp}/{sig}/receipt.pdf   signed, expiring

Step 29 of the router/service split (new module).
"""

import json
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from core.database import get_db
from core.logger import get_logger
from core.security import require_admin
from models.schema import Announcement, Complex, DeviceToken, NotificationLog, Receipt, Shop, User, UserShop
from services import fast2sms
from services import push as push_service
from services import notifications as nt
from services import settings as settings_service
from services.audit import write_audit

logger = get_logger("app")
router = APIRouter(tags=["Notifications"])


class EventUpdate(BaseModel):
    enabled: Optional[bool] = None
    wa_template_name: Optional[str] = Field(None, max_length=120)
    wa_language: Optional[str] = Field(None, max_length=20)
    wa_template_text: Optional[str] = None
    wa_variables: Optional[List[str]] = None
    attach_pdf: Optional[bool] = None
    sms_message_id: Optional[str] = Field(None, max_length=40)
    sms_variables: Optional[List[str]] = None
    options: Optional[Dict[str, Any]] = None
    inapp_enabled: Optional[bool] = None
    push_enabled: Optional[bool] = None


class AnnouncementIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=150)
    body: str = Field(..., min_length=1, max_length=2000)
    audience: str = Field("all", pattern="^(all|complexes|tenants)$")
    complex_ids: List[int] = Field(default_factory=list)
    user_ids: List[int] = Field(default_factory=list)
    push: bool = True
    whatsapp: bool = False
    confirm: bool = False


class TestSend(BaseModel):
    number: Optional[str] = None


class ManualSend(BaseModel):
    event_key: str
    user_ids: List[int] = Field(default_factory=list)
    receipt_id: Optional[int] = None
    confirm: bool = False      # False = dry run: who would get it and the estimated cost


class SettingsSave(BaseModel):
    values: Dict[str, Any]


COST_PER_MESSAGE = 0.25    # Fast2SMS utility template, per delivered message


# ══════════════════════════════════════════════════════════════════════════
# Settings
# ══════════════════════════════════════════════════════════════════════════

def _webhook_url(request: Request, cfg: dict, token: str) -> str:
    base = str(cfg.get("notify.public_base_url") or "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    return f"{base}/api/notifications/webhook/{token}"


@router.get("/api/notifications/settings")
def get_notify_settings(request: Request, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    token = nt.ensure_webhook_token(db)
    values = settings_service.get_all(db)
    schema = settings_service.describe_for("notify")
    for item in schema:
        real = values.get(item["key"], item["default"])
        if item["type"] == "secret":
            item["is_set"] = bool(real)
            item["value"] = ""
        else:
            item["value"] = real
    wallet = nt.last_wallet(db)
    return {
        "settings": schema,
        "webhook_url": _webhook_url(request, values, token),
        "wallet": wallet,
        "low_balance": bool(wallet and wallet.get("amount") is not None
                            and float(wallet["amount"]) < float(values.get("notify.low_balance_alert") or 0)),
        "cron_command": "python -m services.notifications run",
    }


@router.put("/api/notifications/settings")
def save_notify_settings(body: SettingsSave, db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    bad = [k for k in body.values if not str(k).startswith(settings_service.NOTIFY_PREFIX)]
    if bad:
        raise HTTPException(400, detail="Only WhatsApp settings can be saved here: " + ", ".join(sorted(bad)))
    try:
        changed = settings_service.set_many(db, body.values, actor_id=actor.id)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, detail=str(exc))
    if changed:
        secret_keys = {i["key"] for i in settings_service.describe_for("notify") if i["type"] == "secret"}
        masked = {k: ({"old": "***", "new": "***"} if k in secret_keys else v)
                  for k, v in changed.items()}
        if "notify.push_service_account" in changed:
            push_service.clear_token_cache()
        write_audit(db, actor.id, "UPDATE", "app_settings", None, new_data=masked)
    if changed.get("notify.enabled", {}).get("new") is True:
        nt.mark_enabled_now(db)
    db.commit()
    settings_service.invalidate_cache()
    return {"success": True, "changed": list(changed),
            "message": f"{len(changed)} setting(s) saved" if changed else "No changes to save"}


@router.post("/api/notifications/test-connection")
def test_connection(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    cfg = settings_service.get_all(db)
    res = fast2sms.wallet_balance(cfg)
    if not res.ok:
        raise HTTPException(400, detail=res.error)
    nt.store_wallet(db, res.data)
    db.commit()
    return {"success": True, "wallet": res.data}


@router.get("/api/notifications/provider-templates")
def provider_templates(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    res = fast2sms.list_templates(settings_service.get_all(db))
    if not res.ok:
        raise HTTPException(400, detail=res.error)
    return {"templates": res.data}


# ══════════════════════════════════════════════════════════════════════════
# Message types (events)
# ══════════════════════════════════════════════════════════════════════════

@router.get("/api/notifications/events")
def list_events(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return {"events": nt.all_event_configs(db)}


@router.put("/api/notifications/events/{key}")
def update_event(key: str, body: EventUpdate, db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    if key not in nt.EVENTS:
        raise HTTPException(404, detail="Unknown message type")
    before = nt.event_config(db, key)
    try:
        after = nt.save_event_config(db, key, body.model_dump(exclude_none=True), actor.id)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, detail=str(exc))
    write_audit(db, actor.id, "UPDATE", "notification_templates", None,
                old_data={"event": key, **{k: before[k] for k in ("enabled", "inapp_enabled", "push_enabled",
                                                                  "wa_template_name", "wa_variables")}},
                new_data={"event": key, **{k: after[k] for k in ("enabled", "inapp_enabled", "push_enabled",
                                                                 "wa_template_name", "wa_variables")}})
    db.commit()
    return next(e for e in nt.all_event_configs(db) if e["event_key"] == key)


def _sample_context(key: str) -> dict:
    return {f: nt.FIELDS[f][2] for f in nt.EVENTS[key]["fields"]}


@router.post("/api/notifications/events/{key}/test")
def test_event(key: str, body: TestSend, db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    """Send this message once, right now, with sample values. Ignores on/off switches."""
    if key not in nt.EVENTS:
        raise HTTPException(404, detail="Unknown message type")
    cfg = settings_service.get_all(db)
    number = nt.normalize_number(body.number or cfg.get("notify.test_number"))
    if not number:
        raise HTTPException(400, detail="Enter a 10-digit mobile number (or set the test number).")
    ec = nt.event_config(db, key)
    if not ec["wa_template_name"]:
        raise HTTPException(400, detail="Choose a WhatsApp template for this message first.")
    ctx = _sample_context(key)
    ctx["portal_link"] = nt.portal_link(cfg)
    variables = [str(ctx.get(k, "-")) for k in ec["wa_variables"]]
    row = NotificationLog(
        event_key=key, channel="whatsapp", to_number=number, template_name=ec["wa_template_name"],
        variables=json.dumps(variables, ensure_ascii=False),
        context=json.dumps({**ctx, "_lang": ec["wa_language"] or cfg.get("notify.wa_default_language") or "en",
                            **({"_pdf_receipt_id": _latest_receipt_id(db)} if ec["attach_pdf"] and _latest_receipt_id(db) else {})},
                           ensure_ascii=False),
        status="sending", attempts=1, dedupe_key=f"test:{key}:{secrets.token_hex(6)}", manual=True,
        test_mode=True, send_after=nt.utcnow(), created_by=actor.id,
    )
    db.add(row)
    db.flush()
    nt.send_row(db, row, cfg)
    db.commit()
    if row.status != "sent":
        raise HTTPException(400, detail=row.error or "Fast2SMS did not accept the message")
    return {"success": True, "message": f"Test message sent to {number}", "variables": variables,
            "request_id": row.provider_request_id}


def _latest_receipt_id(db: Session) -> Optional[int]:
    r = db.query(Receipt.id).filter(Receipt.kind == "receipt").order_by(Receipt.id.desc()).first()
    return r[0] if r else None


# ══════════════════════════════════════════════════════════════════════════
# Log
# ══════════════════════════════════════════════════════════════════════════

def _log_dict(r: NotificationLog, names: dict) -> dict:
    try:
        variables = json.loads(r.variables or "[]")
    except ValueError:
        variables = []
    spec = nt.EVENTS.get(r.event_key, {})
    return {
        "id": r.id, "event_key": r.event_key,
        "event_label_en": spec.get("label_en", r.event_key), "event_label_mr": spec.get("label_mr", r.event_key),
        "channel": r.channel, "user_id": r.user_id, "tenant_name": names.get(r.user_id),
        "to_number": r.to_number, "intended_number": r.intended_number, "template_name": r.template_name,
        "variables": variables, "status": r.status, "error": r.error, "attempts": r.attempts,
        "test_mode": r.test_mode, "manual": r.manual, "related_type": r.related_type, "related_id": r.related_id,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "sent_at": r.sent_at.isoformat() if r.sent_at else None,
        "send_after": r.send_after.isoformat() if r.send_after else None,
    }


@router.get("/api/notifications/log")
def list_log(
    status: Optional[str] = None, event_key: Optional[str] = None, user_id: Optional[int] = None,
    channel: Optional[str] = None,
    search: Optional[str] = None, start_date: Optional[datetime] = None, end_date: Optional[datetime] = None,
    page: int = Query(1, ge=1), limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db), _: User = Depends(require_admin),
):
    q = db.query(NotificationLog)
    if status:
        q = q.filter(NotificationLog.status.in_([s.strip() for s in status.split(",") if s.strip()]))
    if event_key:
        q = q.filter(NotificationLog.event_key == event_key)
    if channel:
        q = q.filter(NotificationLog.channel.in_([c.strip() for c in channel.split(",") if c.strip()]))
    if user_id:
        q = q.filter(NotificationLog.user_id == user_id)
    if start_date:
        q = q.filter(NotificationLog.created_at >= start_date)
    if end_date:
        q = q.filter(NotificationLog.created_at <= end_date)
    if search and search.strip():
        term = f"%{search.strip()}%"
        uids = [u for (u,) in db.query(User.id).filter(User.name.ilike(term) | User.mobile.ilike(term)).all()]
        q = q.filter(NotificationLog.user_id.in_(uids or [-1]) | NotificationLog.to_number.ilike(term))
    total = q.count()
    rows = q.order_by(NotificationLog.id.desc()).offset((page - 1) * limit).limit(limit).all()
    ids = {r.user_id for r in rows if r.user_id}
    names = {u.id: u.name for u in db.query(User.id, User.name).filter(User.id.in_(ids)).all()} if ids else {}
    return {"total": total, "page": page, "limit": limit, "data": [_log_dict(r, names) for r in rows]}


@router.get("/api/notifications/summary")
def log_summary(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    cfg = settings_service.get_all(db)
    since = nt.utcnow() - timedelta(days=30)
    counts = dict(db.query(NotificationLog.status, func.count()).filter(
        NotificationLog.created_at >= since, NotificationLog.channel != "push").group_by(NotificationLog.status).all())
    wallet = nt.last_wallet(db)
    return {
        "push_ready": push_service.ready(cfg),
        "enabled": bool(cfg.get("notify.enabled")), "test_mode": bool(cfg.get("notify.test_mode")),
        "configured": bool(str(cfg.get("notify.wa_phone_number_id") or "").strip()),
        "last_30_days": counts, "wallet": wallet,
        "low_balance": bool(wallet and float(wallet.get("amount") or 0) < float(cfg.get("notify.low_balance_alert") or 0)),
    }


@router.post("/api/notifications/log/{log_id}/resend")
def resend(log_id: int, db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    """Send the same message again as a NEW log row (the old one is kept as history)."""
    old = db.get(NotificationLog, log_id)
    if not old:
        raise HTTPException(404, detail="Message not found")
    if old.status in ("sending", "queued"):
        raise HTTPException(400, detail="This message is still waiting to be sent.")
    cfg = settings_service.get_all(db)
    if old.channel == "push":
        if not push_service.ready(cfg):
            raise HTTPException(400, detail="Phone notifications are switched off (Notifications → Phone setup).")
        row = NotificationLog(
            event_key=old.event_key, channel="push", user_id=old.user_id, variables=old.variables,
            context=old.context, related_type=old.related_type, related_id=old.related_id, status="sending",
            attempts=1, dedupe_key=f"resend:{old.id}:{secrets.token_hex(6)}", manual=True,
            send_after=nt.utcnow(), created_by=actor.id,
        )
        db.add(row)
        db.flush()
        nt.send_row(db, row, cfg)
        db.commit()
        if row.status != "sent":
            raise HTTPException(400, detail=row.error or "Firebase did not accept the message")
        u = db.get(User, old.user_id) if old.user_id else None
        return {"success": True, "log": _log_dict(row, {u.id: u.name} if u else {})}
    if not nt.is_enabled(cfg):
        raise HTTPException(400, detail="WhatsApp notifications are switched off.")
    user = db.get(User, old.user_id) if old.user_id else None
    to = old.to_number
    if user is not None:
        reason = nt._skip_reason_for_tenant(user)
        if reason:
            raise HTTPException(400, detail=reason)
        real = nt.normalize_number(user.whatsapp_number) or nt.normalize_number(user.mobile)
        to = nt.normalize_number(cfg.get("notify.test_number")) if cfg.get("notify.test_mode") else real
    if not to:
        raise HTTPException(400, detail="No valid number to send to.")
    ec = nt.event_config(db, old.event_key)
    template = (ec["wa_template_name"] if old.channel == "whatsapp" else ec["sms_message_id"]) or old.template_name
    row = NotificationLog(
        event_key=old.event_key, channel=old.channel, user_id=old.user_id, to_number=to,
        intended_number=old.intended_number, template_name=template, variables=old.variables,
        context=old.context, related_type=old.related_type, related_id=old.related_id, status="sending",
        attempts=1, dedupe_key=f"resend:{old.id}:{secrets.token_hex(6)}", manual=True,
        test_mode=bool(cfg.get("notify.test_mode")), send_after=nt.utcnow(), created_by=actor.id,
    )
    db.add(row)
    db.flush()
    nt.send_row(db, row, cfg)
    db.commit()
    names = {user.id: user.name} if user else {}
    if row.status != "sent":
        raise HTTPException(400, detail=row.error or "Fast2SMS did not accept the message")
    return {"success": True, "log": _log_dict(row, names)}


# ══════════════════════════════════════════════════════════════════════════
# Manual send
# ══════════════════════════════════════════════════════════════════════════

MANUAL_EVENTS = {"overdue_reminder", "due_reminder", "payment_received", "online_payment", "welcome"}


@router.post("/api/notifications/send")
def manual_send(body: ManualSend, db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    """
    Send a reminder (or a receipt) by hand. confirm=false returns a preview:
    who will get it, who will be skipped and why, and the estimated cost.
    """
    if body.event_key not in MANUAL_EVENTS:
        raise HTTPException(400, detail="This message can't be sent by hand.")
    cfg = settings_service.get_all(db)
    if not nt.is_enabled(cfg):
        raise HTTPException(400, detail="WhatsApp notifications are switched off. Turn them on in WhatsApp → Setup.")
    ec = nt.event_config(db, body.event_key)
    if not ec["wa_template_name"]:
        raise HTTPException(400, detail="Choose a WhatsApp template for this message first (WhatsApp → Messages).")

    today = nt.ist_now().date()
    stamp = nt.utcnow().strftime("%Y%m%d%H%M%S") + secrets.token_hex(3)
    plan, skipped = [], []

    if body.event_key in ("payment_received", "online_payment"):
        r = db.get(Receipt, body.receipt_id) if body.receipt_id else None
        if not r or r.kind != "receipt":
            raise HTTPException(404, detail="Receipt not found")
        user = db.get(User, r.user_id)
        reason = nt._skip_reason_for_tenant(user)
        (skipped if reason else plan).append({"user_id": r.user_id, "name": user.name if user else None,
                                               "reason": reason, "ctx": nt.receipt_context(db, r), "receipt": r.id})
    else:
        users = db.query(User).filter(User.id.in_(body.user_ids or [-1])).all()
        for u in users:
            reason = nt._skip_reason_for_tenant(u)
            ctx = {}
            if not reason and body.event_key == "overdue_reminder":
                ctx = nt.overdue_context(db, u, today) or {}
                total = db.query(func.coalesce(func.sum(nt.Bill.pending_amount), 0)).filter(
                    nt.Bill.user_id == u.id, nt.Bill.pending_amount > 0).scalar()
                if not float(total or 0):
                    reason = "Owes nothing"
                elif not ctx:
                    ctx = {"months_unpaid": "0", "amount": nt.fmt_money(total)}
            if not reason and body.event_key == "due_reminder":
                bills = db.query(nt.Bill).filter(nt.Bill.user_id == u.id, nt.Bill.pending_amount > 0).order_by(
                    nt.Bill.due_date.is_(None), nt.Bill.due_date).all()
                if not bills:
                    reason = "Owes nothing"
                else:
                    ctx = {"amount": nt.fmt_money(sum(float(b.pending_amount) for b in bills)),
                           "bill_types": ", ".join(dict.fromkeys(b.bill_type for b in bills)),
                           "due_date": nt.fmt_date(bills[0].due_date)}
            if not reason and not (nt.normalize_number(u.whatsapp_number) or nt.normalize_number(u.mobile)):
                reason = "No valid 10-digit mobile number"
            (skipped if reason else plan).append({"user_id": u.id, "name": u.name, "reason": reason, "ctx": ctx})

    if not body.confirm:
        return {"will_send": len(plan), "skipped": [{"name": s["name"], "reason": s["reason"]} for s in skipped],
                "recipients": [p["name"] for p in plan],
                "estimated_cost": round(len(plan) * COST_PER_MESSAGE, 2),
                "test_mode": bool(cfg.get("notify.test_mode"))}

    queued = 0
    for p in plan:
        user = db.get(User, p["user_id"])
        rows = nt.notify(db, body.event_key, user=user, context=p["ctx"], actor_id=actor.id, manual=True,
                         ignore_switch=True, dedupe=f"manual:{body.event_key}:{p['user_id']}:{stamp}",
                         related=("receipt", p["receipt"]) if p.get("receipt") else (None, None),
                         pdf_receipt_id=p.get("receipt"))
        queued += sum(1 for r in rows if r.status == "queued")
    write_audit(db, actor.id, "SEND", "notification_log", None,
                new_data={"event": body.event_key, "users": [p["user_id"] for p in plan], "queued": queued})
    db.commit()
    return {"success": True, "queued": queued, "skipped": [{"name": s["name"], "reason": s["reason"]} for s in skipped],
            "message": f"{queued} message(s) sent" + (" to the test number (test mode)" if cfg.get("notify.test_mode") else "")}


@router.post("/api/notifications/run")
def run_now(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    """Run the cron pass now (reminders, catch-up, retries)."""
    return nt.run(db)


# ══════════════════════════════════════════════════════════════════════════
# Public: delivery webhook and signed receipt PDF
# ══════════════════════════════════════════════════════════════════════════

@router.api_route("/api/notifications/webhook/{token}", methods=["GET", "POST", "PUT"], include_in_schema=False)
async def delivery_webhook(token: str, request: Request, db: Session = Depends(get_db)):
    cfg = settings_service.get_all(db)
    expected = str(cfg.get("notify.webhook_token") or "")
    if not expected or not secrets.compare_digest(expected, token):
        raise HTTPException(404, detail="Not found")
    payload: Any = {}
    try:
        if request.method != "GET":
            ctype = request.headers.get("content-type", "")
            if "json" in ctype:
                payload = await request.json()
            else:
                form = await request.form()
                payload = dict(form)
    except Exception:
        payload = {}
    items = payload if isinstance(payload, list) else [payload or dict(request.query_params)]
    updated = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        rid = it.get("request_id") or it.get("msgId") or it.get("id")
        if nt.apply_delivery_status(db, rid, it.get("status"), it.get("status_description") or it.get("description")):
            updated += 1
    db.commit()
    return {"ok": True, "updated": updated}


@router.get("/api/public/receipts/{receipt_id}/{exp}/{sig}/receipt.pdf", include_in_schema=False)
def public_receipt_pdf(receipt_id: int, exp: int, sig: str, db: Session = Depends(get_db)):
    if not nt.verify_receipt_sig(receipt_id, exp, sig):
        raise HTTPException(404, detail="This link has expired")
    r = db.get(Receipt, receipt_id)
    if not r:
        raise HTTPException(404, detail="This link has expired")
    from services.receipt_pdf import build_receipt_pdf
    return Response(build_receipt_pdf(db, r), media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="R-{receipt_id:05d}.pdf"',
        "Cache-Control": "private, no-store",
    })


# ══════════════════════════════════════════════════════════════════════════
# Phone (push) notifications
# ══════════════════════════════════════════════════════════════════════════

@router.get("/api/notifications/push/status")
def push_status(db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    cfg = settings_service.get_all(db)
    sa = push_service.service_account(cfg)
    by_role = dict(db.query(User.role, func.count(DeviceToken.id)).join(DeviceToken, DeviceToken.user_id == User.id)
                   .group_by(User.role).all())
    users_with_app = db.query(func.count(func.distinct(DeviceToken.user_id))).scalar() or 0
    since = nt.utcnow() - timedelta(days=30)
    counts = dict(db.query(NotificationLog.status, func.count()).filter(
        NotificationLog.channel == "push", NotificationLog.created_at >= since).group_by(NotificationLog.status).all())
    return {
        "enabled": bool(cfg.get("notify.push_enabled")), "key_saved": sa is not None,
        "project_id": sa.get("project_id") if sa else None,
        "ready": push_service.ready(cfg),
        "phones": {"admin": int(by_role.get("admin", 0)), "tenant": int(by_role.get("tenant", 0))},
        "users_with_app": int(users_with_app),
        "my_phones": db.query(DeviceToken).filter(DeviceToken.user_id == actor.id).count(),
        "last_30_days": counts,
    }


@router.post("/api/notifications/push/test")
def push_test(db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    """Send a test notification to the phones where THIS admin is signed in to the app."""
    cfg = settings_service.get_all(db)
    if push_service.service_account(cfg) is None:
        raise HTTPException(400, detail="Save the Firebase key first.")
    tokens = db.query(DeviceToken).filter(DeviceToken.user_id == actor.id).all()
    if not tokens:
        raise HTTPException(400, detail="Open the Android app on your phone and sign in as this admin first, "
                                        "then try again.")
    ok, errors = 0, []
    for t in tokens:
        res = push_service.send(cfg, t.token, "Test notification ✅",
                                "Phone notifications are working.", {"link": "inbox", "event": "test"})
        if res.ok:
            ok += 1
        else:
            errors.append(res.error)
            if res.unregistered:
                db.delete(t)
    db.commit()
    if not ok:
        raise HTTPException(400, detail="; ".join(dict.fromkeys(e for e in errors if e)) or "Not delivered")
    return {"success": True, "message": f"Sent to {ok} of {len(tokens)} phone(s)", "errors": errors}


# ══════════════════════════════════════════════════════════════════════════
# Announcements
# ══════════════════════════════════════════════════════════════════════════

def _announcement_dict(a: Announcement, names: dict) -> dict:
    try:
        target = json.loads(a.target or "[]")
    except ValueError:
        target = []
    return {"id": a.id, "title": a.title, "body": a.body, "audience": a.audience, "target": target,
            "push": a.push, "whatsapp": a.whatsapp, "recipients": a.recipients,
            "created_by": names.get(a.created_by), "created_at": a.created_at.isoformat() if a.created_at else None}


@router.get("/api/notifications/announcements")
def list_announcements(page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100),
                       db: Session = Depends(get_db), _: User = Depends(require_admin)):
    q = db.query(Announcement)
    total = q.count()
    rows = q.order_by(Announcement.id.desc()).offset((page - 1) * limit).limit(limit).all()
    ids = {a.created_by for a in rows if a.created_by}
    names = {u.id: u.name for u in db.query(User.id, User.name).filter(User.id.in_(ids)).all()} if ids else {}
    read = {}
    if rows:
        from models.schema import UserNotification
        for aid, total_n, read_n in db.query(
                UserNotification.related_id, func.count(UserNotification.id), func.count(UserNotification.read_at)
        ).filter(UserNotification.related_type == "announcement",
                 UserNotification.related_id.in_([a.id for a in rows])).group_by(UserNotification.related_id).all():
            read[aid] = int(read_n)
    out = []
    for a in rows:
        d = _announcement_dict(a, names)
        d["read"] = read.get(a.id, 0)
        out.append(d)
    return {"total": total, "page": page, "limit": limit, "data": out}


def _announcement_targets(db: Session, body: AnnouncementIn) -> List[User]:
    q = db.query(User).filter(User.role == "tenant", User.is_active.is_(True))
    if body.audience == "tenants":
        q = q.filter(User.id.in_(body.user_ids or [-1]))
    elif body.audience == "complexes":
        uids = {u for (u,) in db.query(UserShop.user_id).join(Shop, Shop.id == UserShop.shop_id)
                .filter(Shop.complex_id.in_(body.complex_ids or [-1])).distinct().all()}
        q = q.filter(User.id.in_(uids or [-1]))
    else:
        # "All tenants" = everyone who currently has a shop.
        uids = {u for (u,) in db.query(UserShop.user_id).distinct().all()}
        q = q.filter(User.id.in_(uids or [-1]))
    return q.order_by(User.name).all()


@router.post("/api/notifications/announcements")
def send_announcement(body: AnnouncementIn, db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    cfg = settings_service.get_all(db)
    users = _announcement_targets(db, body)
    if not users:
        raise HTTPException(400, detail="No active tenants match this choice.")
    ec = nt.event_config(db, "announcement")
    wa_possible = nt.is_enabled(cfg) and bool(ec["wa_template_name"])
    if body.whatsapp and not wa_possible:
        raise HTTPException(400, detail="WhatsApp is not ready for announcements: switch WhatsApp on and choose an "
                                        "approved template for 'Announcement' (WhatsApp → Messages).")
    push_ready = push_service.ready(cfg)
    phones = db.query(func.count(func.distinct(DeviceToken.user_id))).filter(
        DeviceToken.user_id.in_([u.id for u in users])).scalar() or 0
    wa_count = sum(1 for u in users if u.notify_enabled and (nt.normalize_number(u.whatsapp_number)
                                                              or nt.normalize_number(u.mobile)))
    preview = {
        "recipients": len(users), "names": [u.name for u in users[:50]],
        "push_ready": push_ready, "with_app": int(phones) if push_ready else 0,
        "whatsapp_possible": wa_possible, "whatsapp_count": wa_count if body.whatsapp else 0,
        "estimated_cost": round(wa_count * COST_PER_MESSAGE, 2) if body.whatsapp else 0,
    }
    if not body.confirm:
        return preview
    a = Announcement(title=body.title.strip(), body=body.body.strip(), audience=body.audience,
                     target=json.dumps(body.complex_ids if body.audience == "complexes" else
                                       body.user_ids if body.audience == "tenants" else []),
                     push=bool(body.push and push_ready), whatsapp=bool(body.whatsapp),
                     recipients=len(users), created_by=actor.id, created_at=nt.utcnow())
    db.add(a)
    db.flush()
    channels = {"inapp"} | ({"push"} if body.push else set()) | ({"whatsapp"} if body.whatsapp else set())
    for u in users:
        nt.notify(db, "announcement", user=u, context={"headline": a.title, "message": a.body},
                  dedupe=f"announce:{a.id}", related=("announcement", a.id), actor_id=actor.id,
                  manual=True, channels=channels)
    write_audit(db, actor.id, "SEND", "announcements", a.id,
                new_data={"title": a.title, "audience": a.audience, "recipients": len(users),
                          "push": a.push, "whatsapp": a.whatsapp})
    db.commit()
    names = {actor.id: actor.name}
    return {"success": True, "announcement": _announcement_dict(a, names), **preview,
            "message": f"Sent to {len(users)} tenant(s)"}
