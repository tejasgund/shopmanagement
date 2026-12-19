"""
services/file_storage.py - where uploaded files live: this server's disk or S3.

Two kinds of file ("areas"):
    meter_photos   meter reading photos     MeterReading.photo_path / photo_storage
    agreements     agreement documents      AgreementDocument.file_path / storage

THE RULE THAT MAKES SWITCHING SAFE
    Every file row records WHERE its file is ("local" - also NULL for files
    from before this existed - or "s3"). Reads and deletes always go to that
    place, whatever Settings says today. The setting `storage.backend` only
    decides where NEW uploads go. So storage can be switched at any time, in
    either direction, and no file is ever "lost": an old photo on disk keeps
    opening after a switch to S3, and an S3 photo keeps opening after a
    switch back - until `migrate` moves it.

KEYS
    The storage key (e.g. "shop-4/meter-7/2026/12/20261219-a3f9c1e2b4d5.jpg")
    is the same in both places. Locally it is a path under the area's folder
    setting; in S3 it is <storage.s3_prefix><area-prefix>/<key>.

KUBERNETES / SEVERAL SERVERS
    Local disk is per pod: a photo saved on one pod is missing on the others
    and gone when that pod restarts. Set env STORAGE_LOCAL_DISABLED=true on
    such deployments: saving to local disk is then refused with a clear error
    instead of silently losing files. The backend for a new upload is read
    straight from the database (not the 10-second settings cache), so right
    after a switch no pod keeps writing to the old place.

S3
    Any S3-compatible store: AWS S3, Cloudflare R2, MinIO, DigitalOcean
    Spaces. The bucket stays PRIVATE - files are streamed to the browser
    only by the existing authorised endpoints, exactly as before.

MIGRATION
    migrate(db, to="s3"|"local") copies files that are not yet there, checks
    the copy (size), then records the new place - one file at a time, so it
    can be stopped and started again at any point. The old copy is deleted
    only when asked (delete_source=True). CLI:
        python -m services.file_storage status
        python -m services.file_storage test
        python -m services.file_storage migrate --to s3 [--delete-source]
"""

import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from core.logger import get_logger
from services import photo_storage

logger = get_logger("app")

LOCAL, S3 = "local", "s3"


class StorageError(photo_storage.PhotoStorageError):
    """Any failure saving / reading / deleting a file (subclass, so old except clauses still catch it)."""


@dataclass(frozen=True)
class Area:
    name: str
    folder_setting: str       # local folder (setting key)
    s3_prefix: str            # folder inside the bucket


AREAS: Dict[str, Area] = {
    "meter_photos": Area("meter_photos", "meter.photo_storage_dir", "meter-photos/"),
    "agreements":   Area("agreements", "agreement.storage_dir", "agreements/"),
}


def local_disabled() -> bool:
    """True on deployments (Kubernetes) where the server's own disk must not hold uploads."""
    return str(os.getenv("STORAGE_LOCAL_DISABLED", "")).strip().lower() in ("1", "true", "yes", "on")


def location_of(value: Optional[str]) -> str:
    return S3 if str(value or "").strip().lower() == S3 else LOCAL


# ══════════════════════════════════════════════════════════════════════════
# Settings
# ══════════════════════════════════════════════════════════════════════════

def fresh_config(db: Session) -> dict:
    """
    All settings with the storage.* ones read straight from the database.
    The rest of the app may use the cached settings; where a NEW file goes
    must not lag behind a switch made on another pod.
    """
    from models.schema import AppSetting
    from services import settings as settings_service
    cfg = dict(settings_service.get_all(db))
    for row in db.query(AppSetting).filter(AppSetting.key.like(f"{settings_service.STORAGE_PREFIX}%")).all():
        spec = settings_service.DEFAULTS.get(row.key)
        if spec is not None:
            try:
                cfg[row.key] = settings_service._coerce(row.value, spec["type"])
            except (TypeError, ValueError):
                pass
    return cfg


def active_backend(cfg: dict) -> str:
    return location_of(cfg.get("storage.backend"))


def s3_settings(cfg: dict) -> dict:
    return {
        "bucket": str(cfg.get("storage.s3_bucket") or "").strip(),
        "region": str(cfg.get("storage.s3_region") or "").strip() or None,
        "endpoint": str(cfg.get("storage.s3_endpoint") or "").strip() or None,
        "access_key": str(cfg.get("storage.s3_access_key") or "").strip() or None,
        "secret_key": str(cfg.get("storage.s3_secret_key") or "").strip() or None,
        "prefix": str(cfg.get("storage.s3_prefix") or "").strip().lstrip("/"),
        "path_style": bool(cfg.get("storage.s3_path_style")),
    }


# ══════════════════════════════════════════════════════════════════════════
# S3 client
# ══════════════════════════════════════════════════════════════════════════

_client_lock = threading.Lock()
_clients: Dict[tuple, object] = {}


def _make_client(s: dict):
    """A boto3 S3 client for these settings. Replaced by a fake in tests."""
    import boto3
    from botocore.config import Config
    kw = {
        "config": Config(
            s3={"addressing_style": "path" if s["path_style"] else "auto"},
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=10, read_timeout=60,
            signature_version="s3v4",
        ),
    }
    if s["region"]:
        kw["region_name"] = s["region"]
    if s["endpoint"]:
        kw["endpoint_url"] = s["endpoint"]
    if s["access_key"] and s["secret_key"]:
        kw["aws_access_key_id"] = s["access_key"]
        kw["aws_secret_access_key"] = s["secret_key"]
    return boto3.client("s3", **kw)


def s3_client(s: dict):
    key = (s["region"], s["endpoint"], s["access_key"], s["secret_key"], s["path_style"])
    with _client_lock:
        c = _clients.get(key)
        if c is None:
            c = _make_client(s)
            _clients[key] = c
        return c


def clear_clients() -> None:
    with _client_lock:
        _clients.clear()


def _s3_error_code(exc) -> str:
    resp = getattr(exc, "response", None) or {}
    return str((resp.get("Error") or {}).get("Code") or "")


def _friendly_s3_error(exc) -> str:
    code = _s3_error_code(exc)
    if code in ("NoSuchBucket",):
        return "The S3 bucket does not exist (check the bucket name and region)."
    if code in ("AccessDenied", "403", "Forbidden", "AllAccessDisabled"):
        return "S3 refused access: the key has no permission for this bucket (s3:GetObject, s3:PutObject, s3:DeleteObject)."
    if code in ("InvalidAccessKeyId", "SignatureDoesNotMatch"):
        return "S3 rejected the access key / secret key."
    if code in ("PermanentRedirect", "AuthorizationHeaderMalformed", "IllegalLocationConstraintException"):
        return "Wrong S3 region for this bucket."
    name = type(exc).__name__
    if name in ("EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionClosedError"):
        return "Could not reach S3 (network / endpoint address)."
    if name == "NoCredentialsError":
        return "No S3 credentials: enter an access key, or give the server an IAM role."
    return f"S3 error: {code or name}: {exc}"[:300]


# ══════════════════════════════════════════════════════════════════════════
# Backends
# ══════════════════════════════════════════════════════════════════════════

class LocalBackend:
    kind = LOCAL

    def __init__(self, base_dir: str):
        self.base_dir = str(base_dir or "").strip()
        if not self.base_dir:
            raise StorageError("The storage folder is not set.")

    def save(self, key: str, content: bytes, mime: Optional[str] = None) -> None:
        try:
            photo_storage.save(self.base_dir, key, content)
        except photo_storage.PhotoStorageError as exc:
            raise StorageError(str(exc)) from exc

    def read(self, key: str) -> bytes:
        try:
            return photo_storage.read(self.base_dir, key)
        except photo_storage.PhotoStorageError as exc:
            raise StorageError(str(exc)) from exc

    def size(self, key: str) -> Optional[int]:
        try:
            p = photo_storage._full_path(self.base_dir, key)
        except photo_storage.PhotoStorageError:
            return None
        return os.path.getsize(p) if os.path.isfile(p) else None

    def delete(self, key: str) -> bool:
        try:
            target = photo_storage._full_path(self.base_dir, key)
        except photo_storage.PhotoStorageError:
            return False
        try:
            os.remove(target)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            logger.error("Failed deleting %s: %s", target, exc)
            return False


class S3Backend:
    kind = S3

    def __init__(self, s: dict, area: Area):
        if not s["bucket"]:
            raise StorageError("S3 bucket is not set (Settings → File storage).")
        self.s = s
        self.bucket = s["bucket"]
        self.prefix = (s["prefix"].rstrip("/") + "/" if s["prefix"] else "") + area.s3_prefix

    def object_key(self, key: str) -> str:
        key = str(key or "").replace("\\", "/").lstrip("/")
        if not key or ".." in key.split("/"):
            raise StorageError("Invalid file location.")
        return self.prefix + key

    def _client(self):
        try:
            return s3_client(self.s)
        except Exception as exc:                                  # bad endpoint URL etc.
            raise StorageError(_friendly_s3_error(exc)) from exc

    def save(self, key: str, content: bytes, mime: Optional[str] = None) -> None:
        extra = {"ContentType": mime} if mime else {}
        try:
            self._client().put_object(Bucket=self.bucket, Key=self.object_key(key), Body=content, **extra)
        except StorageError:
            raise
        except Exception as exc:
            logger.error("S3 upload failed for %s: %s", key, exc)
            raise StorageError("Could not save the file to S3. " + _friendly_s3_error(exc)) from exc

    def read(self, key: str) -> bytes:
        try:
            obj = self._client().get_object(Bucket=self.bucket, Key=self.object_key(key))
            return obj["Body"].read()
        except StorageError:
            raise
        except Exception as exc:
            if _s3_error_code(exc) in ("NoSuchKey", "404", "NotFound"):
                raise StorageError("The file is missing from S3.") from exc
            logger.error("S3 read failed for %s: %s", key, exc)
            raise StorageError("Could not read the file from S3. " + _friendly_s3_error(exc)) from exc

    def size(self, key: str) -> Optional[int]:
        try:
            head = self._client().head_object(Bucket=self.bucket, Key=self.object_key(key))
            return int(head.get("ContentLength"))
        except StorageError:
            raise
        except Exception as exc:
            if _s3_error_code(exc) in ("NoSuchKey", "404", "NotFound"):
                return None
            raise StorageError(_friendly_s3_error(exc)) from exc

    def delete(self, key: str) -> bool:
        try:
            self._client().delete_object(Bucket=self.bucket, Key=self.object_key(key))
            return True
        except Exception as exc:
            logger.error("S3 delete failed for %s: %s", key, exc)
            return False


def backend(cfg: dict, area_name: str, kind: str):
    area = AREAS[area_name]
    if kind == S3:
        return S3Backend(s3_settings(cfg), area)
    return LocalBackend(cfg.get(area.folder_setting))


# ══════════════════════════════════════════════════════════════════════════
# What the routers call
# ══════════════════════════════════════════════════════════════════════════

def save_new(db: Session, area_name: str, key: str, content: bytes, mime: Optional[str] = None) -> str:
    """
    Save a NEW upload where Settings says, and return the location to store
    on the row ("local" / "s3"). Raises StorageError.
    """
    cfg = fresh_config(db)
    kind = active_backend(cfg)
    if kind == LOCAL and local_disabled():
        raise StorageError("This server is set up to keep files in S3 only (STORAGE_LOCAL_DISABLED). "
                           "An admin must choose S3 in Settings → File storage.")
    backend(cfg, area_name, kind).save(key, content, mime)
    return kind


def read(db: Session, area_name: str, key: str, location: Optional[str]) -> bytes:
    from services import settings as settings_service
    return backend(settings_service.get_all(db), area_name, location_of(location)).read(key)


def delete(db: Session, area_name: str, key: str, location: Optional[str]) -> bool:
    """Never raises: the database row is what is being deleted."""
    from services import settings as settings_service
    try:
        return backend(settings_service.get_all(db), area_name, location_of(location)).delete(key)
    except StorageError:
        return False


# ══════════════════════════════════════════════════════════════════════════
# Connection test, counts
# ══════════════════════════════════════════════════════════════════════════

def test_s3(cfg: dict) -> Tuple[bool, str]:
    """Write, read back and delete a small file. (ok, message)"""
    try:
        b = S3Backend(s3_settings(cfg), AREAS["meter_photos"])
    except StorageError as exc:
        return False, str(exc)
    key = f"_connection-test/{uuid.uuid4().hex}.txt"
    body = f"shopmanagement storage test {time.time()}".encode()
    b.prefix = b.prefix[: -len(AREAS["meter_photos"].s3_prefix)]       # test at the root prefix
    try:
        b.save(key, body, "text/plain")
        if b.read(key) != body:
            return False, "S3 returned different content than was written."
    except StorageError as exc:
        return False, str(exc).replace("Could not save the file to S3. ", "")
    finally:
        try:
            b.delete(key)
        except Exception:
            pass
    return True, f"Connected: wrote, read and deleted a test file in bucket '{b.bucket}'."


def _rows(db: Session, area_name: str):
    from models.schema import AgreementDocument, MeterReading
    if area_name == "meter_photos":
        return MeterReading, MeterReading.photo_path, MeterReading.photo_storage, "photo_storage"
    return AgreementDocument, AgreementDocument.file_path, AgreementDocument.storage, "storage"


def counts(db: Session) -> Dict[str, Dict[str, int]]:
    """{area: {"local": n, "s3": n}} - files recorded in each place."""
    from sqlalchemy import func, or_
    out = {}
    for name in AREAS:
        model, path_col, loc_col, _ = _rows(db, name)
        base = db.query(func.count(model.id)).filter(path_col.isnot(None), path_col != "")
        s3n = base.filter(loc_col == S3).scalar() or 0
        localn = base.filter(or_(loc_col.is_(None), loc_col != S3)).scalar() or 0
        out[name] = {LOCAL: int(localn), S3: int(s3n)}
    return out


def s3_in_use(db: Session) -> bool:
    return any(c[S3] for c in counts(db).values())


# ══════════════════════════════════════════════════════════════════════════
# Migration
# ══════════════════════════════════════════════════════════════════════════

def migrate(db: Session, to: str, *, delete_source: bool = False, limit: Optional[int] = None,
            time_budget: Optional[float] = None, progress: Optional[Callable[[str], None]] = None) -> dict:
    """
    Move files to `to` ("s3" or "local"). Safe to stop and run again:
    each file is copied, checked, and only then recorded in its new place
    (one commit per file). A file whose source is missing is reported, never
    "moved". Returns counts and the first few problems.
    """
    to = location_of(to)
    if to not in (LOCAL, S3):
        raise ValueError("to must be 'local' or 's3'")
    if to == LOCAL and local_disabled():
        raise StorageError("Local disk is disabled on this server (STORAGE_LOCAL_DISABLED).")
    from services import settings as settings_service
    cfg = settings_service.get_all(db)
    if to == S3:
        ok, msg = test_s3(cfg)
        if not ok:
            raise StorageError(msg)
    from sqlalchemy import or_
    started = time.monotonic()
    stats = {"to": to, "moved": 0, "already_there": 0, "missing": 0, "failed": 0, "deleted_source": 0,
             "remaining": 0, "problems": []}
    done = 0
    for name in AREAS:
        model, path_col, loc_col, attr = _rows(db, name)
        cond = (loc_col != S3) | loc_col.is_(None) if to == S3 else (loc_col == S3)
        ids = [i for (i,) in db.query(model.id).filter(path_col.isnot(None), path_col != "", cond)
               .order_by(model.id).all()]
        for rid in ids:
            if (limit is not None and done >= limit) or \
                    (time_budget is not None and time.monotonic() - started > time_budget):
                stats["remaining"] += 1
                continue
            done += 1
            row = db.get(model, rid)
            key = getattr(row, "photo_path" if name == "meter_photos" else "file_path")
            src_kind = location_of(getattr(row, attr))
            label = f"{name} #{rid}"
            try:
                src = backend(cfg, name, src_kind)
                dst = backend(cfg, name, to)
                have = dst.size(key)
                try:
                    content = src.read(key)
                except StorageError:
                    if have is not None:            # source gone but target has it: just record it
                        content = None
                    else:
                        stats["missing"] += 1
                        stats["problems"].append(f"{label}: file missing at {src_kind} ({key})")
                        continue
                if content is not None and have != len(content):
                    if have is not None and to == LOCAL:
                        dst.delete(key)              # a broken earlier copy
                    dst.save(key, content, getattr(row, "photo_mime", None) or getattr(row, "mime_type", None))
                    if dst.size(key) != len(content):
                        raise StorageError("copy check failed (size differs)")
                    stats["moved"] += 1
                else:
                    stats["already_there"] += 1
                setattr(row, attr, to if to == S3 else None)
                db.commit()
                if delete_source and content is not None and src.delete(key):
                    stats["deleted_source"] += 1
                if progress:
                    progress(f"{label} → {to}")
            except Exception as exc:
                db.rollback()
                stats["failed"] += 1
                stats["problems"].append(f"{label}: {exc}"[:300])
                logger.error("Migrating %s to %s failed: %s", label, to, exc)
    stats["problems"] = stats["problems"][:20]
    return stats


# ══════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════

def _cli(argv: Optional[List[str]] = None) -> int:
    """
    python -m services.file_storage status
    python -m services.file_storage test
    python -m services.file_storage migrate --to s3|local [--delete-source] [--limit N]
    """
    import argparse
    import json
    from dotenv import load_dotenv
    load_dotenv()
    from core.database import SessionLocal
    from services import settings as settings_service

    ap = argparse.ArgumentParser(prog="python -m services.file_storage")
    ap.add_argument("command", choices=["status", "test", "migrate"])
    ap.add_argument("--to", choices=[LOCAL, S3])
    ap.add_argument("--delete-source", action="store_true", help="delete the old copy after a checked copy")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args(argv)
    db = SessionLocal()
    try:
        cfg = settings_service.get_all(db)
        if args.command == "status":
            print(json.dumps({"new_uploads_go_to": active_backend(cfg), "local_disabled": local_disabled(),
                              "files": counts(db)}, indent=2))
            return 0
        if args.command == "test":
            ok, msg = test_s3(cfg)
            print(msg)
            return 0 if ok else 1
        if not args.to:
            ap.error("migrate needs --to s3 or --to local")
        stats = migrate(db, args.to, delete_source=args.delete_source, limit=args.limit,
                        progress=lambda m: print(m, flush=True))
        print(json.dumps(stats, indent=2))
        return 0 if not stats["failed"] and not stats["missing"] else 1
    except (StorageError, ValueError) as exc:
        print(f"Error: {exc}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(_cli())
