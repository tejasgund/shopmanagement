"""
routers/inbox.py - the 🔔 bell, phone registration and notification choices,
for every signed-in user (admin and tenant alike).

    GET  /api/me/notifications                 newest first; ?before_id= for more
    GET  /api/me/notifications/unread-count    polled by the bell every minute
    POST /api/me/notifications/{id}/read
    POST /api/me/notifications/read-all
    POST /api/me/devices                       the Android app registers its push token
    POST /api/me/devices/remove                ... and removes it on logout
    GET  /api/me/notification-prefs            language, reminder switches
    PUT  /api/me/notification-prefs
"""

import hashlib
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.database import get_db
from core.security import get_current_user
from models.schema import DeviceToken, User, UserNotification
from services import push as push_service
from services import settings as settings_service

router = APIRouter(tags=["Inbox"])


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(d: Optional[datetime]) -> Optional[str]:
    # Stored as naive UTC; say so, so the browser shows local time.
    return d.replace(tzinfo=timezone.utc).isoformat() if d else None


def _item(n: UserNotification) -> dict:
    return {
        "id": n.id, "event_key": n.event_key,
        "title_en": n.title_en, "body_en": n.body_en or "",
        "title_mr": n.title_mr, "body_mr": n.body_mr or "",
        "link": n.link, "related_type": n.related_type, "related_id": n.related_id,
        "read": n.read_at is not None, "created_at": _iso(n.created_at),
    }


def _visible(db: Session, user: User):
    return db.query(UserNotification).filter(UserNotification.user_id == user.id,
                                             UserNotification.visible.is_(True))


def _unread(db: Session, user: User) -> int:
    return _visible(db, user).filter(UserNotification.read_at.is_(None)).count()


@router.get("/api/me/notifications")
def list_notifications(before_id: Optional[int] = None, unread_only: bool = False,
                       limit: int = Query(30, ge=1, le=100),
                       db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    q = _visible(db, user)
    if before_id:
        q = q.filter(UserNotification.id < before_id)
    if unread_only:
        q = q.filter(UserNotification.read_at.is_(None))
    rows = q.order_by(UserNotification.id.desc()).limit(limit + 1).all()
    return {"items": [_item(n) for n in rows[:limit]], "has_more": len(rows) > limit,
            "unread": _unread(db, user)}


@router.get("/api/me/notifications/unread-count")
def unread_count(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    latest = _visible(db, user).order_by(UserNotification.id.desc()).first()
    return {"unread": _unread(db, user), "latest_id": latest.id if latest else 0}


@router.post("/api/me/notifications/{notification_id}/read")
def mark_read(notification_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    n = db.get(UserNotification, notification_id)
    if not n or n.user_id != user.id:
        raise HTTPException(404, detail="Notification not found")
    if n.read_at is None:
        n.read_at = _now()
        db.commit()
    return {"success": True, "unread": _unread(db, user)}


@router.post("/api/me/notifications/read-all")
def mark_all_read(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    n = _visible(db, user).filter(UserNotification.read_at.is_(None)).update(
        {UserNotification.read_at: _now()}, synchronize_session=False)
    db.commit()
    return {"success": True, "marked": n, "unread": 0}


# ── Phones (push) ─────────────────────────────────────────────────────────

class DeviceIn(BaseModel):
    token: str = Field(..., min_length=20, max_length=4096)
    platform: str = Field("android", max_length=20)
    app_version: Optional[str] = Field(None, max_length=20)
    language: Optional[str] = Field(None, max_length=5)


class DeviceOut(BaseModel):
    token: str = Field(..., min_length=1, max_length=4096)


def _hash(token: str) -> str:
    return hashlib.sha256(token.strip().encode()).hexdigest()


@router.post("/api/me/devices")
def register_device(body: DeviceIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """
    Called by the app after every login / start. The same phone may move
    between users (an admin signs out, a tenant signs in): the token then
    simply changes owner, so one phone never gets two people's messages.
    """
    token = body.token.strip()
    h = _hash(token)
    row = db.query(DeviceToken).filter(DeviceToken.token_hash == h).first()
    if row is None:
        row = DeviceToken(token=token, token_hash=h, created_at=_now())
        db.add(row)
    row.user_id = user.id
    row.platform = (body.platform or "android").lower()[:20]
    row.app_version = body.app_version
    row.last_seen_at = _now()
    if body.language in ("mr", "en"):
        user.language = body.language
    db.commit()
    return {"success": True, "push_ready": push_service.ready(settings_service.get_all(db))}


@router.post("/api/me/devices/remove")
def remove_device(body: DeviceOut, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    n = db.query(DeviceToken).filter(DeviceToken.token_hash == _hash(body.token),
                                     DeviceToken.user_id == user.id).delete(synchronize_session=False)
    db.commit()
    return {"success": True, "removed": n}


# ── Choices ───────────────────────────────────────────────────────────────

class PrefsIn(BaseModel):
    language: Optional[str] = Field(None, max_length=5)
    reminder_push: Optional[bool] = None
    reminder_whatsapp: Optional[bool] = None


def _prefs(db: Session, user: User) -> dict:
    cfg = settings_service.get_all(db)
    return {
        "language": user.language or ("en" if user.role == "admin" else "mr"),
        "reminder_push": not user.mute_reminder_push,
        "reminder_whatsapp": not user.mute_reminder_whatsapp,
        "push_available": push_service.ready(cfg),
        "whatsapp_available": bool(cfg.get("notify.enabled")) and bool(user.notify_enabled),
        "devices": db.query(DeviceToken).filter(DeviceToken.user_id == user.id).count(),
    }


@router.get("/api/me/notification-prefs")
def get_prefs(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return _prefs(db, user)


@router.put("/api/me/notification-prefs")
def save_prefs(body: PrefsIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if body.language is not None:
        if body.language not in ("mr", "en"):
            raise HTTPException(400, detail="Language must be mr or en")
        user.language = body.language
    if body.reminder_push is not None:
        user.mute_reminder_push = not body.reminder_push
    if body.reminder_whatsapp is not None:
        user.mute_reminder_whatsapp = not body.reminder_whatsapp
    db.commit()
    return _prefs(db, user)
