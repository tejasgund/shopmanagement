"""
routers/storage.py - Settings → File storage (admin only).

    GET  /api/storage            where new uploads go, S3 settings (secret masked), file counts
    POST /api/storage/test       try S3 with the values typed (unsaved) merged over the saved ones
    PUT  /api/storage            save; switching to S3 only after a passing connection test
    POST /api/storage/migrate    move a batch of files (the page calls it until nothing remains)

The rules (services/file_storage.py): every file records where it is, so a
switch never hides older files; S3 settings cannot be cleared or changed to
another bucket while files still live in S3; local disk cannot be chosen on
a server started with STORAGE_LOCAL_DISABLED=true.
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.database import get_db
from core.logger import get_logger
from core.security import require_admin
from models.schema import User
from services import file_storage as fs
from services import settings as settings_service
from services.audit import write_audit

logger = get_logger("app")
router = APIRouter(tags=["File storage"])

BUCKET_KEYS = ("storage.s3_bucket", "storage.s3_endpoint", "storage.s3_prefix")


class StorageSave(BaseModel):
    values: Dict[str, Any]


class MigrateIn(BaseModel):
    to: str = Field(..., pattern="^(local|s3)$")
    delete_source: bool = False
    batch: int = Field(50, ge=1, le=500)


def _view(db: Session) -> dict:
    cfg = fs.fresh_config(db)
    schema = settings_service.describe_for("storage")
    for item in schema:
        real = cfg.get(item["key"], item["default"])
        if item["type"] == "secret":
            item["is_set"] = bool(real)
            item["value"] = ""
        else:
            item["value"] = real
    c = fs.counts(db)
    return {
        "backend": fs.active_backend(cfg),
        "local_disabled": fs.local_disabled(),
        "settings": schema,
        "files": c,
        "totals": {fs.LOCAL: sum(v[fs.LOCAL] for v in c.values()), fs.S3: sum(v[fs.S3] for v in c.values())},
        "warning": ("New uploads are set to this server's disk, but this server is marked as one of several "
                    "(STORAGE_LOCAL_DISABLED) - uploads will be refused until S3 is chosen."
                    if fs.local_disabled() and fs.active_backend(cfg) == fs.LOCAL else None),
    }


@router.get("/api/storage")
def get_storage(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return _view(db)


def _merged(db: Session, values: Dict[str, Any]) -> dict:
    cfg = dict(fs.fresh_config(db))
    for k, v in (values or {}).items():
        if not str(k).startswith(settings_service.STORAGE_PREFIX) or k not in settings_service.DEFAULTS:
            continue
        spec = settings_service.DEFAULTS[k]
        if spec["type"] == "secret" and (v is None or str(v).strip() == ""):
            continue
        cfg[k] = settings_service._coerce(v, spec["type"])
    return cfg


@router.post("/api/storage/test")
def test_storage(body: StorageSave, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    cfg = _merged(db, body.values)
    fs.clear_clients()
    ok, msg = fs.test_s3(cfg)
    if not ok:
        raise HTTPException(400, detail=msg)
    return {"success": True, "message": msg}


@router.put("/api/storage")
def save_storage(body: StorageSave, db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    bad = [k for k in body.values if not str(k).startswith(settings_service.STORAGE_PREFIX)]
    if bad:
        raise HTTPException(400, detail="Only file storage settings can be saved here: " + ", ".join(sorted(bad)))
    current = fs.fresh_config(db)
    new = _merged(db, body.values)

    if fs.active_backend(new) == fs.LOCAL and fs.local_disabled():
        raise HTTPException(400, detail="This server keeps files in S3 only (STORAGE_LOCAL_DISABLED) - "
                                        "local disk cannot be chosen here.")
    # Files already in S3 must stay reachable: same bucket / endpoint / folder
    # until they have been moved back to local.
    if fs.s3_in_use(db):
        changed = [k for k in BUCKET_KEYS if str(new.get(k) or "").strip() != str(current.get(k) or "").strip()]
        if changed:
            n = fs.counts(db)
            total = sum(v[fs.S3] for v in n.values())
            raise HTTPException(400, detail=f"{total} file(s) are stored in the current S3 bucket. Move them back "
                                            "to this server first (Move files → local), then change the bucket.")
    # S3 must actually work before anything is sent there - and whenever the
    # S3 details change while S3 is in use.
    s3_changed = any(str(new.get(k) or "") != str(current.get(k) or "") for k in
                     ("storage.s3_bucket", "storage.s3_region", "storage.s3_endpoint", "storage.s3_access_key",
                      "storage.s3_secret_key", "storage.s3_prefix", "storage.s3_path_style"))
    if fs.active_backend(new) == fs.S3 and (s3_changed or fs.active_backend(current) != fs.S3):
        fs.clear_clients()
        ok, msg = fs.test_s3(new)
        if not ok:
            raise HTTPException(400, detail="Not saved - the S3 connection test failed: " + msg)

    try:
        changed = settings_service.set_many(db, body.values, actor_id=actor.id)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, detail=str(exc))
    if changed:
        masked = {k: ({"old": "***", "new": "***"} if k == "storage.s3_secret_key" else v) for k, v in changed.items()}
        write_audit(db, actor.id, "UPDATE", "app_settings", None, new_data=masked)
    db.commit()
    settings_service.invalidate_cache()
    fs.clear_clients()
    view = _view(db)
    view.update({"success": True, "changed": list(changed),
                 "message": f"{len(changed)} setting(s) saved" if changed else "No changes to save"})
    return view


@router.post("/api/storage/migrate")
def migrate_files(body: MigrateIn, db: Session = Depends(get_db), actor: User = Depends(require_admin)):
    """
    Move up to `batch` files (and at most ~20 seconds of work) to `to`.
    The page repeats the call until `remaining` is 0; the command line
    (python -m services.file_storage migrate --to s3) does the same in one go.
    """
    try:
        stats = fs.migrate(db, body.to, delete_source=body.delete_source, limit=body.batch, time_budget=20)
    except (fs.StorageError, ValueError) as exc:
        raise HTTPException(400, detail=str(exc))
    if stats["moved"] or stats["already_there"]:
        write_audit(db, actor.id, "MIGRATE", "file_storage", None,
                    new_data={k: stats[k] for k in ("to", "moved", "already_there", "missing", "failed",
                                                      "deleted_source")})
        db.commit()
    stats["files"] = fs.counts(db)
    return stats
