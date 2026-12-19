"""
File storage: local disk or S3, switchable at any time (services/file_storage.py,
routers/storage.py). S3 is a fake in-memory bucket - nothing leaves the machine.
"""

import io
from datetime import datetime

import pytest
from botocore.exceptions import ClientError

from models.schema import AgreementDocument, MeterReading
from services import file_storage as fs
from tests.conftest import make_jpeg

PDF = b"%PDF-1.4\n" + b"x" * 400


class FakeS3:
    def __init__(self):
        self.objects = {}           # (bucket, key) -> bytes
        self.buckets = {"tms-files"}
        self.fail = None            # "denied" | "network"
        self.calls = []

    def _check(self, bucket):
        if self.fail == "denied":
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "x")
        if self.fail == "network":
            raise ClientError({"Error": {"Code": "RequestTimeout", "Message": "timeout"}}, "x")
        if bucket not in self.buckets:
            raise ClientError({"Error": {"Code": "NoSuchBucket", "Message": "no"}}, "x")

    def put_object(self, Bucket, Key, Body, **kw):
        self._check(Bucket); self.calls.append(("put", Key))
        self.objects[(Bucket, Key)] = bytes(Body)
        return {}

    def get_object(self, Bucket, Key):
        self._check(Bucket); self.calls.append(("get", Key))
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "no"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def head_object(self, Bucket, Key):
        self._check(Bucket)
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def delete_object(self, Bucket, Key):
        self._check(Bucket); self.calls.append(("delete", Key))
        self.objects.pop((Bucket, Key), None)
        return {}

    def keys(self):
        return sorted(k for (_, k) in self.objects)


@pytest.fixture
def s3(monkeypatch):
    f = FakeS3()
    monkeypatch.setattr(fs, "_make_client", lambda s: f)
    fs.clear_clients()
    yield f
    fs.clear_clients()


@pytest.fixture
def agreement_dir(db):
    import shutil, tempfile
    from services import settings as settings_service
    d = tempfile.mkdtemp(prefix="tms_docs_")
    settings_service.set_many(db, {"agreement.storage_dir": d}); db.commit()
    settings_service.invalidate_cache()
    yield d
    shutil.rmtree(d, ignore_errors=True)


S3_VALUES = {"storage.backend": "s3", "storage.s3_bucket": "tms-files", "storage.s3_region": "ap-south-1",
             "storage.s3_access_key": "AKIAEXAMPLE", "storage.s3_secret_key": "secret/abc"}


def use_s3(client, auth, **extra):
    r = client.put("/api/storage", headers=auth, json={"values": {**S3_VALUES, **extra}})
    assert r.status_code == 200, r.text
    return r.json()


def use_local(client, auth):
    r = client.put("/api/storage", headers=auth, json={"values": {"storage.backend": "local"}})
    assert r.status_code == 200, r.text


def tenant_reading(client, tenant_auth, meter, value="12550"):
    r = client.post("/api/tenant/meter-readings", headers=tenant_auth,
                    data={"meter_id": str(meter.id), "customer_reading": value},
                    files={"photo": ("m.jpg", make_jpeg(4096), "image/jpeg")})
    assert r.status_code in (200, 201), r.text
    return r.json()["reading"]


def upload_agreement(client, auth, tenant, shop, content=PDF):
    r = client.post(f"/api/user/{tenant.id}/shop/{shop.id}/agreement-documents", headers=auth,
                    data={"title": "Agreement"}, files={"file": ("a.pdf", content, "application/pdf")})
    assert r.status_code in (200, 201), r.text
    return r.json()["document"]["id"]


def photo(client, auth, rid):
    return client.get(f"/api/meter-readings/{rid}/photo", headers=auth)


def doc(client, auth, did):
    return client.get(f"/api/agreement-documents/{did}/download", headers=auth)


# ══════════════════════════════════════════════════════════════════════════

def test_default_is_local_and_nothing_changes(client, db, admin_auth, tenant_auth, meter, photo_dir):
    v = client.get("/api/storage", headers=admin_auth).json()
    assert v["backend"] == "local" and v["files"]["meter_photos"] == {"local": 0, "s3": 0}
    rid = tenant_reading(client, tenant_auth, meter)["id"]
    r = db.get(MeterReading, rid)
    assert r.photo_storage == "local"
    assert photo(client, admin_auth, rid).content == make_jpeg(4096)
    assert client.get("/api/storage", headers=admin_auth).json()["totals"] == {"local": 1, "s3": 0}


def test_switch_to_s3_and_back_without_losing_any_file(client, db, s3, admin_auth, tenant_auth, meter, photo_dir,
                                                        tenant, shop, agreement_dir):
    old_photo = tenant_reading(client, tenant_auth, meter, "12500")["id"]          # on disk
    old_doc = upload_agreement(client, admin_auth, tenant, shop)
    use_s3(client, admin_auth)
    db.query(MeterReading).filter(MeterReading.id == old_photo).update({"status": "approved"}); db.commit()
    new_photo = tenant_reading(client, tenant_auth, meter, "12600")["id"]          # in S3
    new_doc = upload_agreement(client, admin_auth, tenant, shop, PDF + b"2")
    db.expire_all()
    assert db.get(MeterReading, new_photo).photo_storage == "s3"
    assert db.get(AgreementDocument, new_doc).storage == "s3"
    assert any(k.startswith("meter-photos/shop-") for k in s3.keys())
    assert any(k.startswith("agreements/user-") for k in s3.keys())
    # every file still opens - old from disk, new from S3
    for rid in (old_photo, new_photo):
        assert photo(client, admin_auth, rid).status_code == 200
    assert doc(client, admin_auth, old_doc).content == PDF
    assert doc(client, admin_auth, new_doc).content == PDF + b"2"
    # ...and still after switching back to local
    use_local(client, admin_auth)
    assert photo(client, tenant_auth, new_photo).status_code == 200
    assert doc(client, admin_auth, new_doc).content == PDF + b"2"


def test_s3_is_tested_before_it_is_saved(client, db, s3, admin_auth):
    s3.fail = "denied"
    r = client.put("/api/storage", headers=admin_auth, json={"values": S3_VALUES})
    assert r.status_code == 400 and "permission" in r.json()["detail"]
    assert client.get("/api/storage", headers=admin_auth).json()["backend"] == "local"
    s3.fail = None
    r = client.put("/api/storage", headers=admin_auth, json={"values": {**S3_VALUES, "storage.s3_bucket": "nope-bucket"}})
    assert r.status_code == 400 and "does not exist" in r.json()["detail"]
    assert s3.keys() == []                                    # the test file was cleaned up


def test_test_button_uses_typed_values_without_saving(client, db, s3, admin_auth):
    r = client.post("/api/storage/test", headers=admin_auth, json={"values": S3_VALUES})
    assert r.status_code == 200 and "tms-files" in r.json()["message"]
    assert client.get("/api/storage", headers=admin_auth).json()["backend"] == "local"


def test_secret_never_echoed(client, db, s3, admin_auth):
    use_s3(client, admin_auth)
    v = client.get("/api/storage", headers=admin_auth).json()
    item = next(i for i in v["settings"] if i["key"] == "storage.s3_secret_key")
    assert item["value"] == "" and item["is_set"]
    # leaving it blank keeps it
    use_s3(client, admin_auth, **{"storage.s3_secret_key": ""})
    from models.schema import AuditLog
    import json
    assert "secret/abc" not in json.dumps([a.new_data for a in db.query(AuditLog).all()], default=str)


def test_bucket_cannot_change_while_files_live_in_it(client, db, s3, admin_auth, tenant_auth, meter, photo_dir):
    use_s3(client, admin_auth)
    tenant_reading(client, tenant_auth, meter)
    s3.buckets.add("other-bucket")
    r = client.put("/api/storage", headers=admin_auth, json={"values": {"storage.s3_bucket": "other-bucket"}})
    assert r.status_code == 400 and "Move them back" in r.json()["detail"]
    r = client.put("/api/storage", headers=admin_auth, json={"values": {"storage.s3_bucket": ""}})
    assert r.status_code == 400


def test_migrate_to_s3_then_back(client, db, s3, admin_auth, tenant_auth, meter, photo_dir, tenant, shop,
                                 agreement_dir):
    import os
    p1 = tenant_reading(client, tenant_auth, meter, "12500")["id"]
    db.query(MeterReading).filter(MeterReading.id == p1).update({"status": "approved"}); db.commit()
    p2 = tenant_reading(client, tenant_auth, meter, "12600")["id"]
    d1 = upload_agreement(client, admin_auth, tenant, shop)
    use_s3(client, admin_auth)
    r = client.post("/api/storage/migrate", headers=admin_auth, json={"to": "s3", "batch": 2}).json()
    assert r["moved"] == 2 and r["remaining"] == 1
    r = client.post("/api/storage/migrate", headers=admin_auth, json={"to": "s3"}).json()
    assert r["moved"] == 1 and r["remaining"] == 0 and r["files"]["meter_photos"] == {"local": 0, "s3": 2}
    # copies kept on disk unless asked
    key = db.get(MeterReading, p1).photo_path
    assert os.path.isfile(os.path.join(str(photo_dir), key))
    assert photo(client, admin_auth, p1).status_code == 200
    # running it again changes nothing
    assert client.post("/api/storage/migrate", headers=admin_auth, json={"to": "s3"}).json()["moved"] == 0
    # back to local, deleting the S3 copies
    use_local(client, admin_auth)
    r = client.post("/api/storage/migrate", headers=admin_auth, json={"to": "local", "delete_source": True}).json()
    assert r["files"]["meter_photos"] == {"local": 2, "s3": 0} and r["files"]["agreements"] == {"local": 1, "s3": 0}
    assert r["already_there"] == 3 and r["deleted_source"] == 3 and s3.keys() == []
    for rid in (p1, p2):
        assert photo(client, admin_auth, rid).content == make_jpeg(4096)
    assert doc(client, admin_auth, d1).content == PDF


def test_migrate_reports_missing_files_and_never_marks_them_moved(client, db, s3, admin_auth, tenant_auth, meter,
                                                                  photo_dir):
    import os
    rid = tenant_reading(client, tenant_auth, meter)["id"]
    os.remove(os.path.join(str(photo_dir), db.get(MeterReading, rid).photo_path))
    use_s3(client, admin_auth)
    r = client.post("/api/storage/migrate", headers=admin_auth, json={"to": "s3"}).json()
    assert r["missing"] == 1 and r["moved"] == 0 and "missing" in r["problems"][0]
    db.expire_all()
    assert db.get(MeterReading, rid).photo_storage == "local"


def test_s3_outage_refuses_upload_instead_of_saving_elsewhere(client, db, s3, admin_auth, tenant_auth, meter,
                                                              photo_dir):
    use_s3(client, admin_auth)
    s3.fail = "network"
    r = client.post("/api/tenant/meter-readings", headers=tenant_auth,
                    data={"meter_id": str(meter.id), "customer_reading": "12550"},
                    files={"photo": ("m.jpg", make_jpeg(4096), "image/jpeg")})
    assert r.status_code == 500 and "S3" in r.json()["detail"]
    assert db.query(MeterReading).count() == 0                # no reading without its photo
    import os
    assert not any(files for _, _, files in os.walk(str(photo_dir)))


def test_s3_read_outage_is_503_not_404(client, db, s3, admin_auth, tenant_auth, meter, photo_dir):
    use_s3(client, admin_auth)
    rid = tenant_reading(client, tenant_auth, meter)["id"]
    s3.fail = "network"
    assert photo(client, admin_auth, rid).status_code == 503


def test_kubernetes_guard_refuses_local(client, db, s3, admin_auth, tenant_auth, meter, photo_dir, monkeypatch):
    monkeypatch.setenv("STORAGE_LOCAL_DISABLED", "true")
    v = client.get("/api/storage", headers=admin_auth).json()
    assert v["local_disabled"] and v["warning"]
    r = client.post("/api/tenant/meter-readings", headers=tenant_auth,
                    data={"meter_id": str(meter.id), "customer_reading": "12550"},
                    files={"photo": ("m.jpg", make_jpeg(4096), "image/jpeg")})
    assert r.status_code == 500 and "S3 only" in r.json()["detail"]
    use_s3(client, admin_auth)
    assert client.put("/api/storage", headers=admin_auth,
                      json={"values": {"storage.backend": "local"}}).status_code == 400
    tenant_reading(client, tenant_auth, meter)


def test_switch_is_seen_at_once_by_every_worker(client, db, s3, admin_auth, tenant_auth, meter, photo_dir):
    from services import settings as settings_service
    settings_service.get_all(db)                               # a worker with a warm, soon-stale cache
    from models.schema import AppSetting
    for k, v in S3_VALUES.items():                             # another pod switched to S3
        db.add(AppSetting(key=k, value=v))
    db.commit()
    rid = tenant_reading(client, tenant_auth, meter)["id"]
    assert db.get(MeterReading, rid).photo_storage == "s3"


def test_storage_keys_not_in_general_settings(client, admin_auth):
    keys = [s["key"] for s in client.get("/api/settings", headers=admin_auth).json()["settings"]]
    assert not any(k.startswith("storage.") for k in keys)
    r = client.put("/api/settings", headers=admin_auth, json={"values": {"storage.backend": "s3"}})
    assert r.status_code == 400 and "File storage" in r.json()["detail"]


def test_delete_agreement_removes_s3_object(client, db, s3, admin_auth, tenant, shop, agreement_dir):
    use_s3(client, admin_auth)
    did = upload_agreement(client, admin_auth, tenant, shop)
    assert any(k.startswith("agreements/") for k in s3.keys())
    assert client.delete(f"/api/agreement-documents/{did}", headers=admin_auth).status_code == 200
    assert s3.keys() == []


def test_prefix_and_validation(client, db, s3, admin_auth, tenant_auth, meter, photo_dir):
    r = client.put("/api/storage", headers=admin_auth, json={"values": {**S3_VALUES, "storage.s3_bucket": "Bad_Bucket"}})
    assert r.status_code == 400
    r = client.put("/api/storage", headers=admin_auth, json={"values": {**S3_VALUES, "storage.s3_endpoint": "ftp://x"}})
    assert r.status_code == 400
    use_s3(client, admin_auth, **{"storage.s3_prefix": "sahyadri/"})
    tenant_reading(client, tenant_auth, meter)
    assert all(k.startswith("sahyadri/meter-photos/") for k in s3.keys())
