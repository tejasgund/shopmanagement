"""
In-app 🔔 notifications, phone push (Firebase, faked), tenant choices,
announcements and the new admin alerts.

Nothing leaves the machine: services.push._http is replaced by FakeFCM,
which answers like Google's token endpoint and the FCM v1 API.
"""

import json
from datetime import date, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from models.schema import (
    Announcement, Bill, Complex, DeviceToken, NotificationLog, Receipt, SchedulerRun, Shop, User,
    UserNotification, UserShop, hash_password,
)
from services import notifications as nt
from services import push as push_service
from tests.conftest import auth_header
from tests.test_notifications import Clock, FakeFast2SMS, configure, rent_bill  # noqa: F401 (fixtures reuse)
from services import fast2sms


# ══════════════════════════════════════════════════════════════════════════
# Fakes and fixtures
# ══════════════════════════════════════════════════════════════════════════

def _service_account() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return json.dumps({"type": "service_account", "project_id": "shop-test", "private_key_id": "k1",
                       "private_key": pem, "client_email": "fcm@shop-test.iam.gserviceaccount.com",
                       "token_uri": "https://oauth2.googleapis.com/token"})


SA = _service_account()


class FakeFCM:
    def __init__(self):
        self.calls = []
        self.dead_tokens = set()

    def __call__(self, method, url, headers, body):
        self.calls.append({"url": url, "headers": headers, "body": body})
        if url.endswith("/token"):
            return 200, {"access_token": "ya29.fake", "expires_in": 3600}
        msg = json.loads(body)["message"]
        if msg["token"] in self.dead_tokens:
            return 404, {"error": {"code": 404, "message": "Requested entity was not found.",
                                   "details": [{"errorCode": "UNREGISTERED"}]}}
        return 200, {"name": f"projects/shop-test/messages/{len(self.calls)}"}

    def sends(self):
        return [json.loads(c["body"])["message"] for c in self.calls if "messages:send" in c["url"]]


@pytest.fixture
def fcm(monkeypatch):
    f = FakeFCM()
    monkeypatch.setattr(push_service, "_http", f)
    push_service.clear_token_cache()
    return f


@pytest.fixture
def sync(monkeypatch):
    monkeypatch.setattr(nt, "DISPATCH_MODE", "sync")
    f = FakeFast2SMS()
    monkeypatch.setattr(fast2sms, "_http", f)
    return f


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(nt, "ist_now", c.ist)
    monkeypatch.setattr(nt, "utcnow", c.utc)
    return c


@pytest.fixture
def push_on(client, admin_auth, fcm, sync, clock):
    r = client.put("/api/notifications/settings", headers=admin_auth,
                   json={"values": {"notify.push_enabled": True, "notify.push_service_account": SA}})
    assert r.status_code == 200, r.text
    return fcm


def phone(client, auth, token, **extra):
    r = client.post("/api/me/devices", headers=auth, json={"token": token, "platform": "android", **extra})
    assert r.status_code == 200, r.text
    return r.json()


def inbox(client, auth, **params):
    r = client.get("/api/me/notifications", headers=auth, params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ══════════════════════════════════════════════════════════════════════════
# 🔔 inbox
# ══════════════════════════════════════════════════════════════════════════

def test_new_bill_lands_in_tenant_bell_in_both_languages(client, db, sync, clock, admin_auth, tenant_auth,
                                                         tenant, shop):
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    data = inbox(client, tenant_auth)
    assert data["unread"] == 1
    [n] = data["items"]
    assert n["title_en"] == "New rent bill" and n["title_mr"] == "नवीन भाडे बिल"
    assert "₹10,000" in n["body_en"] and "A-101" in n["body_en"] and "10 Dec 2026" in n["body_en"]
    assert "पर्यंत भरा" in n["body_mr"] and n["link"] == "bills" and not n["read"]
    # WhatsApp is off: nothing went to Fast2SMS, and no log rows for it
    assert sync.calls == [] and db.query(NotificationLog).count() == 0


def test_read_one_and_read_all(client, db, sync, clock, admin_auth, tenant_auth, tenant, shop):
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 11, 1))
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    items = inbox(client, tenant_auth)["items"]
    assert [i["read"] for i in items] == [False, False]
    r = client.post(f"/api/me/notifications/{items[0]['id']}/read", headers=tenant_auth)
    assert r.json()["unread"] == 1
    assert client.get("/api/me/notifications/unread-count", headers=tenant_auth).json()["unread"] == 1
    client.post("/api/me/notifications/read-all", headers=tenant_auth)
    assert client.get("/api/me/notifications/unread-count", headers=tenant_auth).json() == {
        "unread": 0, "latest_id": items[0]["id"]}


def test_a_tenant_cannot_read_anothers_notification(client, db, sync, clock, admin_auth, tenant, shop,
                                                    other_tenant_auth, tenant_auth):
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    nid = inbox(client, tenant_auth)["items"][0]["id"]
    assert client.post(f"/api/me/notifications/{nid}/read", headers=other_tenant_auth).status_code == 404
    assert inbox(client, other_tenant_auth)["items"] == []


def test_inapp_switch_off_hides_the_bell_row(client, db, sync, clock, admin_auth, tenant_auth, tenant, shop):
    r = client.put("/api/notifications/events/bill_rent", headers=admin_auth, json={"inapp_enabled": False})
    assert r.status_code == 200 and r.json()["inapp_enabled"] is False
    rent_bill(client, admin_auth, tenant, shop, datetime(2027, 1, 1))
    assert inbox(client, tenant_auth)["items"] == []
    nt.run(db)
    assert inbox(client, tenant_auth)["items"] == []


def test_paging_with_before_id(client, db, sync, clock, admin_auth, tenant_auth, tenant, shop):
    for m in range(1, 6):
        rent_bill(client, admin_auth, tenant, shop, datetime(2026, m, 1))
    first = inbox(client, tenant_auth, limit=3)
    assert len(first["items"]) == 3 and first["has_more"]
    rest = inbox(client, tenant_auth, limit=3, before_id=first["items"][-1]["id"])
    assert len(rest["items"]) == 2 and not rest["has_more"]


def test_admins_all_get_online_payment_alert(client, db, sync, clock, admin, admin_auth, tenant, shop):
    second = User(name="Admin Two", mobile="9000000009", password_hash=hash_password("x"), role="admin",
                  is_active=True)
    db.add(second); db.commit()
    bid = rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    from services import receipts as rs
    rs.create_receipt(db, user_id=tenant.id, amount=10000, payment_method="UPI",
                      received_date=datetime(2026, 12, 2), source="online", razorpay_payment_id="pay_X")
    db.commit()
    for who in (admin, second):
        items = inbox(client, auth_header(who))["items"]
        assert any(i["event_key"] == "admin_online_payment" and "Tenant One" in i["body_en"] for i in items), items


def test_runner_announces_cron_bill_in_bell_even_with_whatsapp_off(client, db, sync, clock, admin_auth,
                                                                   tenant_auth, tenant, shop):
    nt.enabled_since(db); db.commit()
    row = db.query(nt.AppSetting).filter(nt.AppSetting.key == nt.ENABLED_AT_KEY).one()
    row.value = (clock.utc() - timedelta(minutes=1)).isoformat(); db.commit()
    b = Bill(user_id=tenant.id, shop_id=shop.id, bill_type="Rent", amount=10000, paid_amount=0,
             pending_amount=10000, status="pending", bill_date=datetime(2027, 1, 1),
             due_date=datetime(2027, 1, 10), created_at=clock.utc())
    db.add(b); db.commit()
    stats = nt.run(db)
    assert stats["enabled"] is False and stats["new_bills"] == 0      # no WhatsApp rows...
    assert [i["event_key"] for i in inbox(client, tenant_auth)["items"]] == ["bill_rent"]   # ...but the bell has it
    nt.run(db)
    assert len(inbox(client, tenant_auth)["items"]) == 1


def test_due_reminder_in_bell_only_once_per_bill(client, db, sync, clock, admin_auth, tenant_auth, tenant, shop):
    today = clock.ist().date()
    rent_bill(client, admin_auth, tenant, shop, datetime(today.year, today.month, 1) - timedelta(days=0),
              due=datetime.combine(today + timedelta(days=2), datetime.min.time()))
    nt.run(db)
    clock.set(clock.ist() + timedelta(days=1))
    nt.run(db)
    rem = [i for i in inbox(client, tenant_auth)["items"] if i["event_key"] == "due_reminder"]
    assert len(rem) == 1 and "₹10,000" in rem[0]["body_en"]


def test_overdue_reminder_repeats_and_stops_at_max(client, db, sync, clock, admin_auth, tenant_auth, tenant, shop):
    client.put("/api/notifications/events/overdue_reminder", headers=admin_auth,
               json={"options": {"start_after_days": 1, "repeat_every_days": 7, "max_times": 2}})
    today = clock.ist().date()
    due = datetime.combine(today - timedelta(days=5), datetime.min.time())
    rent_bill(client, admin_auth, tenant, shop, due.replace(day=1), due=due)
    got = []
    for d in range(0, 30):
        nt.run(db)
        got.append(len([i for i in inbox(client, tenant_auth)["items"] if i["event_key"] == "overdue_reminder"]))
        clock.set(clock.ist() + timedelta(days=1))
    assert got[0] == 1 and got[6] == 1 and got[7] == 2 and got[-1] == 2


# ══════════════════════════════════════════════════════════════════════════
# Push
# ══════════════════════════════════════════════════════════════════════════

def test_push_goes_to_every_phone_of_the_tenant_in_marathi(client, db, push_on, admin_auth, tenant_auth,
                                                           tenant, shop):
    phone(client, tenant_auth, "tok-phone-1-aaaaaaaaaaaaaaaaaaaa")
    phone(client, tenant_auth, "tok-phone-2-aaaaaaaaaaaaaaaaaaaa")
    bid = rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    sends = push_on.sends()
    assert {s["token"] for s in sends} == {"tok-phone-1-aaaaaaaaaaaaaaaaaaaa", "tok-phone-2-aaaaaaaaaaaaaaaaaaaa"}
    assert sends[0]["notification"]["title"] == "नवीन भाडे बिल"
    assert sends[0]["data"]["link"] == "bills" and sends[0]["data"]["related_id"] == str(bid)
    auth_call = [c for c in push_on.calls if c["url"].endswith("/token")]
    assert len(auth_call) == 1                                    # access token cached between sends
    send_call = [c for c in push_on.calls if "messages:send" in c["url"]][0]
    assert send_call["url"] == "https://fcm.googleapis.com/v1/projects/shop-test/messages:send"
    assert send_call["headers"]["Authorization"] == "Bearer ya29.fake"
    [row] = db.query(NotificationLog).filter_by(channel="push").all()
    assert row.status == "sent" and row.to_number == "2 phone(s)" and row.user_id == tenant.id


def test_push_language_follows_the_users_choice(client, db, push_on, admin_auth, tenant_auth, tenant, shop):
    phone(client, tenant_auth, "tok-english-aaaaaaaaaaaaaaaaaaaaaa", language="en")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert push_on.sends()[0]["notification"]["title"] == "New rent bill"


def test_uninstalled_phone_is_forgotten(client, db, push_on, admin_auth, tenant_auth, tenant, shop):
    phone(client, tenant_auth, "tok-dead-aaaaaaaaaaaaaaaaaaaaaaaaa")
    push_on.dead_tokens.add("tok-dead-aaaaaaaaaaaaaaaaaaaaaaaaa")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    db.expire_all()
    assert db.query(DeviceToken).count() == 0
    [row] = db.query(NotificationLog).filter_by(channel="push").all()
    assert row.status == "failed" and "UNREGISTERED" in row.error and not row.retriable


def test_no_phone_means_push_skipped_but_bell_still_works(client, db, push_on, admin_auth, tenant_auth,
                                                          tenant, shop):
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    [row] = db.query(NotificationLog).filter_by(channel="push").all()
    assert row.status == "skipped" and push_on.sends() == []
    assert len(inbox(client, tenant_auth)["items"]) == 1


def test_inapp_off_push_on_keeps_a_hidden_record(client, db, push_on, admin_auth, tenant_auth, tenant, shop):
    phone(client, tenant_auth, "tok-h-aaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    client.put("/api/notifications/events/bill_rent", headers=admin_auth, json={"inapp_enabled": False})
    rent_bill(client, admin_auth, tenant, shop, datetime(2027, 1, 1))
    nt.run(db)
    assert len(push_on.sends()) == 1 and inbox(client, tenant_auth)["items"] == []
    assert db.query(UserNotification).filter_by(visible=False).count() == 1


def test_push_switch_per_event(client, db, push_on, admin_auth, tenant_auth, tenant, shop):
    phone(client, tenant_auth, "tok-a-aaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    client.put("/api/notifications/events/bill_rent", headers=admin_auth, json={"push_enabled": False})
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert push_on.sends() == [] and len(inbox(client, tenant_auth)["items"]) == 1


def test_push_waits_for_quiet_hours(client, db, push_on, clock, admin_auth, tenant_auth, tenant, shop):
    clock.set(clock.ist().replace(hour=22))
    phone(client, tenant_auth, "tok-night-aaaaaaaaaaaaaaaaaaaaaaaaa")
    rent_bill(client, admin_auth, tenant, shop, datetime(2027, 1, 1))
    assert push_on.sends() == [] and len(inbox(client, tenant_auth)["items"]) == 1   # bell is instant
    clock.set(clock.ist() + timedelta(hours=12))
    nt.run(db)
    assert len(push_on.sends()) == 1


def test_one_phone_moves_to_the_user_who_signs_in(client, db, push_on, admin_auth, tenant_auth,
                                                  other_tenant_auth, tenant, other_tenant, shop):
    phone(client, tenant_auth, "tok-shared-aaaaaaaaaaaaaaaaaaaaaaaa")
    phone(client, other_tenant_auth, "tok-shared-aaaaaaaaaaaaaaaaaaaaaaaa")
    db.expire_all()
    [d] = db.query(DeviceToken).all()
    assert d.user_id == other_tenant.id
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert push_on.sends() == []                  # not to the phone now used by someone else
    r = client.post("/api/me/devices/remove", headers=other_tenant_auth,
                    json={"token": "tok-shared-aaaaaaaaaaaaaaaaaaaaaaaa"})
    assert r.json()["removed"] == 1


def test_push_never_runs_without_the_master_switch(client, db, fcm, sync, clock, admin_auth, tenant_auth,
                                                   tenant, shop):
    client.put("/api/notifications/settings", headers=admin_auth,
               json={"values": {"notify.push_service_account": SA}})            # key saved, switch off
    phone(client, tenant_auth, "tok-off-aaaaaaaaaaaaaaaaaaaaaaaaaaa")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert fcm.calls == [] and db.query(NotificationLog).count() == 0


def test_bad_firebase_key_is_refused(client, db, admin_auth):
    for bad, msg in (("not json", "whole JSON"), ('{"project_id": "x"}', "missing")):
        r = client.put("/api/notifications/settings", headers=admin_auth,
                       json={"values": {"notify.push_service_account": bad}})
        assert r.status_code == 400 and msg in r.json()["detail"]


def test_firebase_key_is_never_echoed_or_audited(client, db, push_on, admin_auth):
    s = client.get("/api/notifications/settings", headers=admin_auth).json()["settings"]
    item = next(i for i in s if i["key"] == "notify.push_service_account")
    assert item["value"] == "" and item["is_set"] is True
    from models.schema import AuditLog
    assert "PRIVATE KEY" not in json.dumps([a.new_data for a in db.query(AuditLog).all()], default=str)


def test_push_status_and_test_to_own_phone(client, db, push_on, admin_auth):
    r = client.post("/api/notifications/push/test", headers=admin_auth)
    assert r.status_code == 400 and "sign in" in r.json()["detail"]
    phone(client, admin_auth, "tok-admin-aaaaaaaaaaaaaaaaaaaaaaaaa")
    st = client.get("/api/notifications/push/status", headers=admin_auth).json()
    assert st["ready"] and st["project_id"] == "shop-test" and st["phones"] == {"admin": 1, "tenant": 0}
    r = client.post("/api/notifications/push/test", headers=admin_auth)
    assert r.status_code == 200 and push_on.sends()[-1]["token"] == "tok-admin-aaaaaaaaaaaaaaaaaaaaaaaaa"


def test_resend_a_push(client, db, push_on, admin_auth, tenant_auth, tenant, shop):
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    [row] = db.query(NotificationLog).filter_by(channel="push").all()
    assert row.status == "skipped"
    phone(client, tenant_auth, "tok-later-aaaaaaaaaaaaaaaaaaaaaaaaa")
    r = client.post(f"/api/notifications/log/{row.id}/resend", headers=admin_auth)
    assert r.status_code == 200, r.text
    assert push_on.sends()[0]["notification"]["title"] == "नवीन भाडे बिल"
    assert client.get("/api/notifications/log?channel=push", headers=admin_auth).json()["total"] == 2


# ══════════════════════════════════════════════════════════════════════════
# Tenant choices
# ══════════════════════════════════════════════════════════════════════════

def test_tenant_can_mute_reminder_push_but_not_bills(client, db, push_on, clock, admin_auth, tenant_auth,
                                                     tenant, shop):
    phone(client, tenant_auth, "tok-mute-aaaaaaaaaaaaaaaaaaaaaaaaaa")
    r = client.put("/api/me/notification-prefs", headers=tenant_auth, json={"reminder_push": False})
    assert r.status_code == 200 and r.json()["reminder_push"] is False and r.json()["push_available"]
    today = clock.ist().date()
    rent_bill(client, admin_auth, tenant, shop, datetime(today.year, today.month, 1),
              due=datetime.combine(today + timedelta(days=2), datetime.min.time()))
    nt.run(db)
    titles = [s["notification"]["title"] for s in push_on.sends()]
    assert titles == ["नवीन भाडे बिल"]            # the bill pushed, the reminder did not
    assert any(i["event_key"] == "due_reminder" for i in inbox(client, tenant_auth)["items"])   # still in the bell


def test_tenant_can_mute_whatsapp_reminders(client, db, push_on, clock, admin_auth, tenant_auth, tenant, shop):
    client.put("/api/notifications/settings", headers=admin_auth, json={"values": {
        "notify.enabled": True, "notify.test_mode": False, "notify.fast2sms_api_key": "K",
        "notify.wa_phone_number_id": "555", "notify.wa_waba_id": "777"}})
    configure(client, admin_auth, "due_reminder")
    client.put("/api/me/notification-prefs", headers=tenant_auth, json={"reminder_whatsapp": False})
    today = clock.ist().date()
    rent_bill(client, admin_auth, tenant, shop, datetime(today.year, today.month, 1),
              due=datetime.combine(today + timedelta(days=2), datetime.min.time()))
    nt.run(db)
    [row] = db.query(NotificationLog).filter_by(event_key="due_reminder", channel="whatsapp").all()
    assert row.status == "skipped" and "turned off WhatsApp reminders" in row.error


def test_prefs_language_validation(client, tenant_auth):
    assert client.put("/api/me/notification-prefs", headers=tenant_auth, json={"language": "hi"}).status_code == 400
    assert client.put("/api/me/notification-prefs", headers=tenant_auth,
                      json={"language": "en"}).json()["language"] == "en"


# ══════════════════════════════════════════════════════════════════════════
# Announcements
# ══════════════════════════════════════════════════════════════════════════

def test_announcement_preview_then_send_to_one_complex(client, db, push_on, admin_auth, tenant, other_tenant,
                                                       tenant_auth, other_tenant_auth, shop, other_shop):
    c = Complex(name="North Wing"); db.add(c); db.commit()
    s = db.get(Shop, shop.id); s.complex_id = c.id; db.commit()
    phone(client, tenant_auth, "tok-ann-aaaaaaaaaaaaaaaaaaaaaaaaaaa")
    body = {"title": "Water off", "body": "Water supply is off tomorrow 10 am to 2 pm {sorry}.",
            "audience": "complexes", "complex_ids": [c.id], "push": True}
    pre = client.post("/api/notifications/announcements", headers=admin_auth, json=body).json()
    assert pre["recipients"] == 1 and pre["names"] == ["Tenant One"] and pre["with_app"] == 1
    assert db.query(Announcement).count() == 0
    r = client.post("/api/notifications/announcements", headers=admin_auth, json={**body, "confirm": True})
    assert r.status_code == 200, r.text
    [n] = inbox(client, tenant_auth)["items"]
    assert n["title_en"] == n["title_mr"] == "Water off" and n["body_en"].endswith("{sorry}.")
    assert inbox(client, other_tenant_auth)["items"] == []
    assert push_on.sends()[0]["notification"]["title"] == "Water off"
    client.post(f"/api/me/notifications/{n['id']}/read", headers=tenant_auth)
    lst = client.get("/api/notifications/announcements", headers=admin_auth).json()["data"]
    assert lst[0]["recipients"] == 1 and lst[0]["read"] == 1 and lst[0]["created_by"] == "Admin One"


def test_announcement_to_all_and_whatsapp_needs_template(client, db, sync, clock, admin_auth, tenant, shop,
                                                         other_tenant, other_shop):
    r = client.post("/api/notifications/announcements", headers=admin_auth,
                    json={"title": "Hi", "body": "Hello", "whatsapp": True, "confirm": True})
    assert r.status_code == 400 and "template" in r.json()["detail"]
    r = client.post("/api/notifications/announcements", headers=admin_auth,
                    json={"title": "Hi", "body": "Hello", "confirm": True})
    assert r.json()["recipients"] == 2
    assert db.query(UserNotification).filter_by(event_key="announcement").count() == 2


def test_announcement_only_for_admins(client, tenant_auth):
    r = client.post("/api/notifications/announcements", headers=tenant_auth,
                    json={"title": "x", "body": "y", "confirm": True})
    assert r.status_code == 403


# ══════════════════════════════════════════════════════════════════════════
# Admin alerts and housekeeping
# ══════════════════════════════════════════════════════════════════════════

def test_admin_long_overdue_alert_once_a_month(client, db, sync, clock, admin_auth, tenant, shop):
    today = clock.ist().date()
    due = datetime.combine(today - timedelta(days=40), datetime.min.time())
    rent_bill(client, admin_auth, tenant, shop, due.replace(day=1), due=due)
    nt.run(db); nt.run(db)
    items = [i for i in inbox(client, admin_auth)["items"] if i["event_key"] == "admin_long_overdue"]
    assert len(items) == 1 and "Tenant One" in items[0]["body_en"] and "40 days" in items[0]["body_en"]


def test_admin_agreement_and_scheduler_alerts(client, db, sync, clock, admin_auth, tenant, shop):
    us = db.query(UserShop).filter_by(user_id=tenant.id).one()
    us.agreement_end_date = datetime.combine(clock.ist().date() + timedelta(days=10), datetime.min.time())
    db.add(SchedulerRun(run_id="r1", scheduler="auto_rent_generation", run_date=clock.ist().date(),
                        status="FAILED", error_message="DB down", started_at=clock.utc()))
    db.commit()
    nt.run(db)
    keys = {i["event_key"]: i for i in inbox(client, admin_auth)["items"]}
    assert "10 days" in keys["admin_agreement_expiring"]["body_en"]
    assert "Monthly rent bills" in keys["admin_scheduler_failed"]["body_en"]
    assert "DB down" in keys["admin_scheduler_failed"]["body_en"]


def test_cleanup_removes_old_bell_rows(client, db, sync, clock, admin_auth, tenant_auth, tenant, shop):
    rent_bill(client, admin_auth, tenant, shop, datetime(2027, 1, 1))
    row = db.query(UserNotification).one()
    row.created_at = clock.utc() - timedelta(days=200)
    db.commit()
    nt.run(db)
    assert inbox(client, tenant_auth)["items"] == []


def test_rules_list_has_channels_and_text(client, admin_auth):
    ev = {e["event_key"]: e for e in client.get("/api/notifications/events", headers=admin_auth).json()["events"]}
    assert ev["bill_rent"]["inapp_enabled"] and ev["bill_rent"]["push_enabled"] and not ev["bill_rent"]["enabled"]
    assert ev["reading_approved"]["push_enabled"] is False
    assert ev["announcement"]["group"] == "announcement" and "admin_long_overdue" in ev
    assert "पर्यंत भरा" in ev["bill_rent"]["text_mr"]
