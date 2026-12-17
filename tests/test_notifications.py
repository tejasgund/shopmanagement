"""
WhatsApp notifications (services/notifications.py) against a fake Fast2SMS.

`fake` records every HTTP call the app makes to Fast2SMS and answers like
Fast2SMS would; nothing ever leaves the machine. `clock` controls "now" for
quiet hours and reminder dates.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from models.schema import Bill, MeterReading, NotificationLog, Receipt, User, UserShop
from services import fast2sms
from services import notifications as nt
from services import receipts as rs
from services import settings as settings_service
from tests.conftest import make_jpeg

IST = nt.IST


# ══════════════════════════════════════════════════════════════════════════
# Fixtures
# ══════════════════════════════════════════════════════════════════════════

class FakeFast2SMS:
    def __init__(self):
        self.calls = []
        self.fail_next = []          # list of (status, payload) or "network"
        self.templates = [
            {"id": "1", "name": "rent_bill_v1", "language": "en", "status": "APPROVED", "category": "UTILITY",
             "components": [{"type": "BODY", "text": "Hi {{1}} {{2}} {{3}} {{4}} {{5}}"}]},
            {"id": "2", "name": "receipt_pdf_v1", "language": "en", "status": "APPROVED", "category": "UTILITY",
             "components": [{"type": "HEADER", "format": "DOCUMENT"},
                            {"type": "BODY", "text": "Got {{1}} {{2}}"}]},
        ]
        self.n = 0

    def __call__(self, method, url, api_key, body=None):
        self.calls.append({"method": method, "url": url, "key": api_key, "body": body})
        if self.fail_next:
            f = self.fail_next.pop(0)
            if f == "network":
                raise OSError("connection refused")
            return f
        if "/message_templates" in url:
            return 200, {"data": self.templates, "paging": {"cursors": {}}}
        if url.endswith("/wallet"):
            return 200, {"return": True, "wallet": "512.50", "sms_count": 100}
        if "/bulkV2" in url:
            self.n += 1
            return 200, {"return": True, "request_id": f"sms{self.n}", "message": ["Message sent successfully"]}
        self.n += 1
        return 200, {"messaging_product": "whatsapp", "messages": [{"id": f"wamid.{self.n}"}],
                     "request_id": f"req{self.n}"}

    def wa(self):
        return [c for c in self.calls if c["url"].endswith("/messages")]


@pytest.fixture
def fake(monkeypatch):
    f = FakeFast2SMS()
    monkeypatch.setattr(fast2sms, "_http", f)
    monkeypatch.setattr(nt, "DISPATCH_MODE", "sync")
    return f


class Clock:
    def __init__(self):
        self.now_ist = datetime.now(IST).replace(hour=11, minute=0, second=0, microsecond=0)

    def set(self, dt_ist):
        self.now_ist = dt_ist

    def ist(self):
        return self.now_ist

    def utc(self):
        return self.now_ist.astimezone(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(nt, "ist_now", c.ist)
    monkeypatch.setattr(nt, "utcnow", c.utc)
    return c


@pytest.fixture
def on(db, fake, clock, client, admin_auth):
    """Notifications switched on, live (not test mode), Fast2SMS configured."""
    r = client.put("/api/notifications/settings", headers=admin_auth, json={"values": {
        "notify.enabled": True, "notify.test_mode": False, "notify.fast2sms_api_key": "KEY123",
        "notify.wa_phone_number_id": "555", "notify.wa_waba_id": "777",
        "notify.admin_numbers": "9811111111", "notify.public_base_url": "https://rent.example.com",
    }})
    assert r.status_code == 200, r.text
    # the catch-up must not count bills from "before" - but tests create
    # bills right after, so start the window a minute ago
    row = db.query(nt.AppSetting).filter(nt.AppSetting.key == nt.ENABLED_AT_KEY).one()
    row.value = (clock.utc() - timedelta(minutes=1)).isoformat()
    db.commit()
    return True


def configure(client, auth, key, template="rent_bill_v1", **extra):
    r = client.put(f"/api/notifications/events/{key}", headers=auth,
                   json={"enabled": True, "wa_template_name": template, "wa_language": "en", **extra})
    assert r.status_code == 200, r.text
    return r.json()


def rent_bill(client, auth, tenant, shop, when, due=None):
    r = client.post("/api/bill", headers=auth, json={
        "user_id": tenant.id, "shop_id": shop.id, "bill_type": "Rent",
        "bill_date": when.isoformat(), "due_date": (due or when.replace(day=10)).isoformat()})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def logs(db, **flt):
    db.expire_all()
    q = db.query(NotificationLog)
    for k, v in flt.items():
        q = q.filter(getattr(NotificationLog, k) == v)
    return q.order_by(NotificationLog.id).all()


# ══════════════════════════════════════════════════════════════════════════
# Switches
# ══════════════════════════════════════════════════════════════════════════

def test_nothing_happens_when_master_switch_off(client, db, fake, admin_auth, tenant, shop):
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert fake.calls == [] and logs(db) == []


def test_nothing_when_event_not_switched_on(client, db, fake, on, admin_auth, tenant, shop):
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert fake.wa() == [] and logs(db) == []


def test_new_rent_bill_sends_whatsapp_with_variables_in_order(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "bill_rent")
    bid = rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    [call] = fake.wa()
    assert call["key"] == "KEY123" and call["method"] == "POST"
    assert call["url"] == "https://www.fast2sms.com/dev/whatsapp/v26.0/555/messages"
    body = call["body"]
    assert body["to"] == "919000000002" and body["type"] == "template"
    assert body["template"]["name"] == "rent_bill_v1" and body["template"]["language"]["code"] == "en"
    params = [p["text"] for p in body["template"]["components"][0]["parameters"]]
    assert params == ["Tenant One", "Dec 2026", "A-101", "10,000", "10 Dec 2026"]
    [row] = logs(db)
    assert row.status == "sent" and row.provider_request_id == "req1"
    assert row.dedupe_key == f"bill:{bid}" and row.related_id == bid


def test_tenant_opt_out_is_logged_as_skipped(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "bill_rent")
    client.put(f"/api/user/{tenant.id}", headers=admin_auth, json={"notify_enabled": False})
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    [row] = logs(db)
    assert row.status == "skipped" and "turned off" in row.error and fake.wa() == []


def test_whatsapp_number_overrides_mobile(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "bill_rent")
    r = client.put(f"/api/user/{tenant.id}", headers=admin_auth, json={"whatsapp_number": "+91 98222 33444"})
    assert r.status_code == 200 and r.json()["whatsapp_number"] == "9822233444"
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert fake.wa()[0]["body"]["to"] == "919822233444"
    bad = client.put(f"/api/user/{tenant.id}", headers=admin_auth, json={"whatsapp_number": "12345"})
    assert bad.status_code == 400


def test_test_mode_sends_only_to_test_number(client, db, fake, on, admin_auth, tenant, shop):
    client.put("/api/notifications/settings", headers=admin_auth,
               json={"values": {"notify.test_mode": True, "notify.test_number": "9700000000"}})
    configure(client, admin_auth, "bill_rent")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert fake.wa()[0]["body"]["to"] == "919700000000"
    [row] = logs(db)
    assert row.test_mode and row.intended_number == "9000000002"


def test_test_mode_without_test_number_sends_nothing(client, db, fake, on, admin_auth, tenant, shop):
    client.put("/api/notifications/settings", headers=admin_auth, json={"values": {"notify.test_mode": True}})
    configure(client, admin_auth, "bill_rent")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    assert fake.wa() == [] and logs(db)[0].status == "skipped"


# ══════════════════════════════════════════════════════════════════════════
# Never twice, never for something that wasn't saved
# ══════════════════════════════════════════════════════════════════════════

def test_runner_catch_up_does_not_resend_a_bill(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "bill_rent")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    nt.run(db)
    nt.run(db)
    assert len(fake.wa()) == 1


def test_cron_created_bill_is_announced_by_runner(client, db, fake, on, admin_auth, tenant, shop, clock):
    configure(client, admin_auth, "bill_rent")
    b = Bill(user_id=tenant.id, shop_id=shop.id, bill_type="Rent", amount=10000, paid_amount=0,
             pending_amount=10000, status="pending", bill_date=datetime(2026, 12, 1),
             due_date=datetime(2026, 12, 10), created_at=clock.utc())
    db.add(b); db.commit()
    nt.run(db)
    assert len(fake.wa()) == 1 and logs(db)[0].dedupe_key == f"bill:{b.id}"


def test_bills_from_before_switch_on_are_never_announced(client, db, fake, on, admin_auth, tenant, shop, clock):
    configure(client, admin_auth, "bill_rent")
    old = Bill(user_id=tenant.id, shop_id=shop.id, bill_type="Rent", amount=10000, paid_amount=0,
               pending_amount=10000, status="pending", bill_date=datetime(2026, 11, 1),
               created_at=clock.utc() - timedelta(hours=2))
    db.add(old); db.commit()
    nt.run(db)
    assert fake.wa() == []


def test_rolled_back_transaction_sends_nothing(db, fake, on, client, admin_auth, tenant, shop):
    configure(client, admin_auth, "bill_rent")
    b = Bill(user_id=tenant.id, shop_id=shop.id, bill_type="Rent", amount=10000, paid_amount=0,
             pending_amount=10000, status="pending", bill_date=datetime(2026, 12, 1))
    db.add(b); db.flush()
    nt.notify_bill_created(db, b)
    db.rollback()
    assert fake.wa() == [] and logs(db) == []


def test_dedupe_key_blocks_a_second_row(db, fake, on, client, admin_auth, tenant):
    configure(client, admin_auth, "welcome")
    first = nt.notify(db, "welcome", user=tenant, dedupe="welcome:x")
    second = nt.notify(db, "welcome", user=tenant, dedupe="welcome:x")
    db.commit()
    assert len(first) == 1 and second == [] and len(fake.wa()) == 1


# ══════════════════════════════════════════════════════════════════════════
# Receipts, PDF, online payment, admin alerts
# ══════════════════════════════════════════════════════════════════════════

def _lump(client, auth, tenant, amount, when=datetime(2026, 12, 13)):
    prev = client.post("/api/payment/auto-allocate/preview", headers=auth,
                       json={"user_id": tenant.id, "amount": amount}).json()
    return client.post("/api/payment/auto-allocate/confirm", headers=auth, json={
        "user_id": tenant.id, "amount_received": amount, "payment_method": "Cash",
        "allocations": [{"bill_id": r["bill_id"], "amount": r["allocated"]} for r in prev["rows"]],
        "payment_date": when.isoformat()}).json()


def test_receipt_message_lists_months_and_advance(client, db, fake, on, admin_auth, tenant, shop):
    for m in (9, 10, 11):
        rent_bill(client, admin_auth, tenant, shop, datetime(2026, m, 1))
    configure(client, admin_auth, "payment_received", template="receipt_v1")
    res = _lump(client, admin_auth, tenant, 35000)
    [call] = fake.wa()
    params = [p["text"] for p in call["body"]["template"]["components"][0]["parameters"]]
    assert params == ["Tenant One", "35,000", res["receipt_no"], "13 Dec 2026", "Sep-Nov 2026 Rent", "5,000"]


def test_receipt_with_pdf_header_sends_signed_link_that_works(client, db, fake, on, admin_auth, tenant, shop):
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 11, 1))
    configure(client, admin_auth, "payment_received", template="receipt_pdf_v1", attach_pdf=True)
    res = _lump(client, admin_auth, tenant, 10000)
    comps = fake.wa()[0]["body"]["template"]["components"]
    header = comps[0]
    assert header["type"] == "header"
    doc = header["parameters"][0]["document"]
    assert doc["filename"] == f"{res['receipt_no']}.pdf"
    link = doc["link"]
    assert link.startswith("https://rent.example.com/api/public/receipts/")
    path = link.replace("https://rent.example.com", "")
    pdf = client.get(path)
    assert pdf.status_code == 200 and pdf.content[:5] == b"%PDF-"
    assert client.get(path.replace("/receipt.pdf", "x/receipt.pdf")).status_code == 404
    parts = path.split("/")
    parts[-2] = "0" * 32
    assert client.get("/".join(parts)).status_code == 404          # wrong signature


def test_pdf_template_without_public_address_fails_clearly(client, db, fake, on, admin_auth, tenant, shop):
    client.put("/api/notifications/settings", headers=admin_auth, json={"values": {"notify.public_base_url": ""}})
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 11, 1))
    configure(client, admin_auth, "payment_received", template="receipt_pdf_v1", attach_pdf=True)
    _lump(client, admin_auth, tenant, 10000)
    row = logs(db, event_key="payment_received")[0]
    assert row.status == "failed" and "Public website address" in row.error and fake.wa() == []


def test_online_payment_messages_tenant_and_admin(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "online_payment")
    configure(client, admin_auth, "admin_online_payment")
    receipt, _ = rs.create_receipt(db, user_id=tenant.id, amount=500, payment_method="Razorpay",
                                   source="online")
    db.commit()
    tos = sorted(c["body"]["to"] for c in fake.wa())
    assert tos == ["919000000002", "919811111111"]


def test_refund_message(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "refund")
    client.post("/api/receipts", headers=admin_auth, json={"user_id": tenant.id, "amount": 3000, "payment_method": "Cash"})
    client.post("/api/receipts/refund", headers=admin_auth, json={"user_id": tenant.id, "amount": 1000})
    [row] = logs(db, event_key="refund")
    assert row.status == "sent" and json.loads(row.variables)[1] == "1,000"


# ══════════════════════════════════════════════════════════════════════════
# Other events
# ══════════════════════════════════════════════════════════════════════════

def test_reading_rejected_and_admin_alert_on_submit(client, db, fake, on, admin_auth, tenant_auth, tenant,
                                                    meter, tariff, photo_dir):
    configure(client, admin_auth, "admin_reading_submitted")
    configure(client, admin_auth, "reading_rejected")
    sub = client.post("/api/tenant/meter-readings", headers=tenant_auth,
                      data={"meter_id": str(meter.id), "customer_reading": "12550"},
                      files={"photo": ("m.jpg", make_jpeg(), "image/jpeg")})
    assert sub.status_code == 201, sub.text
    assert fake.wa()[-1]["body"]["to"] == "919811111111"
    rid = sub.json()["reading"]["id"]
    r = client.post(f"/api/meter-readings/{rid}/reject", headers=admin_auth, json={"reason": "Photo is blurry"})
    assert r.status_code == 200, r.text
    params = [p["text"] for p in fake.wa()[-1]["body"]["template"]["components"][0]["parameters"]]
    assert params[0] == "Tenant One" and params[2] == "Photo is blurry"


def test_reading_approved_sends_electricity_bill(client, db, fake, on, admin_auth, tenant_auth, tenant,
                                                 meter, tariff, photo_dir):
    configure(client, admin_auth, "bill_electricity")
    sub = client.post("/api/tenant/meter-readings", headers=tenant_auth,
                      data={"meter_id": str(meter.id), "customer_reading": "12550"},
                      files={"photo": ("m.jpg", make_jpeg(), "image/jpeg")}).json()
    client.post(f"/api/meter-readings/{sub['reading']['id']}/approve", headers=admin_auth,
                json={"admin_verified_reading": 12550})
    [row] = logs(db, event_key="bill_electricity")
    assert row.status == "sent" and json.loads(row.variables)[3] == "950"


def test_welcome_only_once(client, db, fake, on, admin_auth, tenant, other_shop):
    configure(client, admin_auth, "welcome")
    from models.schema import Shop
    s3 = Shop(shop_number="C-303", status="available", shop_rent=5000, shop_deposit=0)
    db.add(s3); db.commit()
    db.query(UserShop).filter(UserShop.shop_id == other_shop.id).delete(); db.commit()
    client.post(f"/api/user/{tenant.id}/assign-shops", headers=admin_auth, json={"shop_ids": [other_shop.id]})
    client.post(f"/api/user/{tenant.id}/assign-shops", headers=admin_auth, json={"shop_ids": [s3.id]})
    assert len(logs(db, event_key="welcome")) == 1


def test_deposit_and_agreement_messages(client, db, fake, on, admin_auth, tenant, shop, tmp_path):
    configure(client, admin_auth, "deposit_received")
    configure(client, admin_auth, "agreement_uploaded")
    r = client.post("/api/deposit-payment", headers=admin_auth,
                    json={"user_id": tenant.id, "shop_id": shop.id, "amount": 20000})
    assert r.status_code == 201, r.text
    dep = logs(db, event_key="deposit_received")[0]
    assert json.loads(dep.context)["deposit_left"] == "30,000"
    settings_service.set_many(db, {"agreement.storage_dir": str(tmp_path)}); db.commit(); settings_service.invalidate_cache()
    up = client.post(f"/api/user/{tenant.id}/shop/{shop.id}/agreement-documents", headers=admin_auth,
                     files={"file": ("a.pdf", b"%PDF-1.7\n" + b"0" * 500, "application/pdf")})
    assert up.status_code == 201, up.text
    assert logs(db, event_key="agreement_uploaded")[0].status == "sent"


# ══════════════════════════════════════════════════════════════════════════
# Quiet hours, failures, retries, SMS fallback
# ══════════════════════════════════════════════════════════════════════════

def test_quiet_hours_hold_until_morning(client, db, fake, on, admin_auth, tenant, shop, clock):
    configure(client, admin_auth, "bill_rent")
    clock.set(clock.now_ist.replace(hour=22))
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    [row] = logs(db)
    assert row.status == "queued" and fake.wa() == []
    clock.set(clock.now_ist + timedelta(hours=12))          # 10:00 next day
    nt.run(db)
    assert logs(db)[0].status == "sent" and len(fake.wa()) == 1


def test_network_failure_is_retried_by_runner(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "bill_rent")
    fake.fail_next = ["network"]
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    row = logs(db)[0]
    assert row.status == "failed" and row.retriable and "reach Fast2SMS" in row.error
    nt.run(db)
    assert logs(db)[0].status == "sent" and logs(db)[0].attempts == 2


def test_rejected_by_fast2sms_is_not_retried_and_falls_back_to_sms(client, db, fake, on, admin_auth, tenant, shop):
    client.put("/api/notifications/settings", headers=admin_auth, json={"values": {
        "notify.sms_enabled": True, "notify.sms_sender_id": "SHOPRT"}})
    configure(client, admin_auth, "bill_rent", sms_message_id="171234")
    fake.fail_next = [(400, {"error": {"message": "Template name does not exist"}})]
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    wa_row, sms_row = logs(db)
    assert wa_row.status == "failed" and not wa_row.retriable and "does not exist" in wa_row.error
    assert sms_row.channel == "sms" and sms_row.status == "sent"
    sms_call = [c for c in fake.calls if "/bulkV2" in c["url"]][0]
    assert "route=dlt" in sms_call["url"] and "sender_id=SHOPRT" in sms_call["url"] and "message=171234" in sms_call["url"]
    nt.run(db)
    assert len(fake.wa()) == 1                             # not retried


def test_sms_only_when_no_whatsapp_template(client, db, fake, on, admin_auth, tenant, shop):
    client.put("/api/notifications/settings", headers=admin_auth, json={"values": {
        "notify.sms_enabled": True, "notify.sms_sender_id": "SHOPRT"}})
    configure(client, admin_auth, "bill_rent", template="", sms_message_id="171234")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    [row] = logs(db)
    assert row.channel == "sms" and row.status == "sent" and fake.wa() == []


# ══════════════════════════════════════════════════════════════════════════
# Reminders (cron runner)
# ══════════════════════════════════════════════════════════════════════════

def test_due_reminder_once_per_bill(client, db, fake, on, admin_auth, tenant, shop, clock):
    configure(client, admin_auth, "due_reminder", options={"days_before": 3})
    today = clock.now_ist.date()
    rent_bill(client, admin_auth, tenant, shop, datetime(today.year, today.month, 1),
              due=datetime.combine(today + timedelta(days=2), datetime.min.time()))
    nt.run(db)
    nt.run(db)
    clock.set(clock.now_ist + timedelta(days=1))
    nt.run(db)
    rows = logs(db, event_key="due_reminder")
    assert len(rows) == 1 and rows[0].status == "sent"


def test_overdue_reminder_repeats_then_stops(client, db, fake, on, admin_auth, tenant, shop, clock):
    configure(client, admin_auth, "overdue_reminder",
              options={"start_after_days": 1, "repeat_every_days": 7, "max_times": 2})
    today = clock.now_ist.date()
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 1, 1),
              due=datetime.combine(today - timedelta(days=5), datetime.min.time()))
    sent_days = []
    for d in range(0, 30):
        clock.set(clock.now_ist.replace() if d == 0 else clock.now_ist + timedelta(days=1))
        before = len(logs(db, event_key="overdue_reminder"))
        nt.run(db)
        # created_at uses the real clock; age the rows to match the fake one
        for r in logs(db, event_key="overdue_reminder")[before:]:
            r.created_at = clock.utc()
            sent_days.append(d)
        db.commit()
    assert sent_days == [0, 7]


def test_daily_reminder_limit_holds_extra_until_tomorrow(client, db, fake, on, admin_auth, tenant, shop, clock):
    client.put("/api/notifications/settings", headers=admin_auth, json={"values": {"notify.daily_reminder_limit": 1}})
    configure(client, admin_auth, "due_reminder", options={"days_before": 3})
    configure(client, admin_auth, "agreement_expiring", options={"days_before": 30})
    today = clock.now_ist.date()
    rent_bill(client, admin_auth, tenant, shop, datetime(today.year, today.month, 1),
              due=datetime.combine(today + timedelta(days=1), datetime.min.time()))
    us = db.query(UserShop).filter(UserShop.user_id == tenant.id).one()
    us.agreement_end_date = datetime.combine(today + timedelta(days=10), datetime.min.time())
    db.commit()
    nt.run(db)
    statuses = sorted(r.status for r in logs(db) if r.event_key in ("due_reminder", "agreement_expiring"))
    assert statuses == ["queued", "sent"]
    held = [r for r in logs(db) if r.status == "queued"][0]
    assert "limit" in held.error
    clock.set(clock.now_ist + timedelta(days=1))
    nt.run(db)
    assert all(r.status == "sent" for r in logs(db) if r.event_key in ("due_reminder", "agreement_expiring"))


def test_meter_reminder_only_for_tenants_without_reading(client, db, fake, on, admin_auth, tenant, meter, clock,
                                                         other_tenant, other_shop):
    from models.schema import Meter
    m2 = Meter(shop_id=other_shop.id, meter_number="MTR-002", meter_type="electricity", initial_reading=0, is_active=True)
    db.add(m2); db.commit()
    now = clock.now_ist
    db.add(MeterReading(meter_id=m2.id, shop_id=other_shop.id, user_id=other_tenant.id, previous_reading=0,
                        customer_reading=10, reading_date=datetime(now.year, now.month, 1, 12), status="pending"))
    db.commit()
    configure(client, admin_auth, "meter_reminder")
    nt.run(db)
    rows = logs(db, event_key="meter_reminder")
    assert [r.user_id for r in rows] == [tenant.id]


def test_admin_daily_summary_only_in_evening_once(client, db, fake, on, admin_auth, clock):
    configure(client, admin_auth, "admin_daily_summary", options={"hour": 18})
    nt.run(db)
    assert logs(db, event_key="admin_daily_summary") == []
    clock.set(clock.now_ist.replace(hour=18))
    nt.run(db); nt.run(db)
    assert len(logs(db, event_key="admin_daily_summary")) == 1


# ══════════════════════════════════════════════════════════════════════════
# Webhook, manual send, admin screen APIs
# ══════════════════════════════════════════════════════════════════════════

def test_delivery_webhook_updates_status(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "bill_rent")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    s = client.get("/api/notifications/settings", headers=admin_auth).json()
    path = s["webhook_url"].split("://", 1)[1].split("/", 1)[1]
    r = client.post("/" + path, json={"request_id": "req1", "status": "delivered", "mobile": "9000000002"})
    assert r.status_code == 200 and r.json()["updated"] == 1
    assert logs(db)[0].status == "delivered"
    client.post("/" + path, json={"request_id": "req1", "status": "sent"})       # never downgrades
    assert logs(db)[0].status == "delivered"
    client.post("/" + path, data={"request_id": "req1", "status": "failed", "status_description": "Not on WhatsApp"})
    assert logs(db)[0].status == "failed" and logs(db)[0].error == "Not on WhatsApp"
    assert client.post("/api/notifications/webhook/wrong", json={}).status_code == 404


def test_manual_overdue_reminder_preview_then_send(client, db, fake, on, admin_auth, tenant, shop, other_tenant):
    configure(client, admin_auth, "overdue_reminder")
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 1, 1), due=datetime(2026, 1, 10))
    body = {"event_key": "overdue_reminder", "user_ids": [tenant.id, other_tenant.id]}
    prev = client.post("/api/notifications/send", headers=admin_auth, json=body).json()
    assert prev["will_send"] == 1 and prev["estimated_cost"] == 0.25
    assert prev["skipped"] == [{"name": "Tenant Two", "reason": "Owes nothing"}]
    assert fake.wa() == []
    done = client.post("/api/notifications/send", headers=admin_auth, json={**body, "confirm": True}).json()
    assert done["queued"] == 1 and len(fake.wa()) == 1
    again = client.post("/api/notifications/send", headers=admin_auth, json={**body, "confirm": True}).json()
    assert again["queued"] == 1                      # manual = admin's choice, not deduped across clicks


def test_resend_failed_message(client, db, fake, on, admin_auth, tenant, shop):
    configure(client, admin_auth, "bill_rent")
    fake.fail_next = [(400, {"message": "Invalid number"})]
    rent_bill(client, admin_auth, tenant, shop, datetime(2026, 12, 1))
    failed = logs(db)[0]
    r = client.post(f"/api/notifications/log/{failed.id}/resend", headers=admin_auth)
    assert r.status_code == 200, r.text
    assert [x.status for x in logs(db)] == ["failed", "sent"]


def test_settings_secret_never_echoed_and_kept_out_of_general_settings(client, db, on, admin_auth):
    s = client.get("/api/notifications/settings", headers=admin_auth).json()
    key = next(i for i in s["settings"] if i["key"] == "notify.fast2sms_api_key")
    assert key["value"] == "" and key["is_set"] is True
    general = client.get("/api/settings", headers=admin_auth).json()
    assert not any(i["key"].startswith("notify.") for i in general["settings"])
    bad = client.put("/api/notifications/settings", headers=admin_auth, json={"values": {"app.name": "X"}})
    assert bad.status_code == 400
    client.post("/api/settings/reset", headers=admin_auth)
    settings_service.invalidate_cache()
    assert settings_service.get_all(db)["notify.enabled"] is True        # reset-all leaves WhatsApp alone


def test_settings_validation(client, on, admin_auth):
    for values in ({"notify.test_number": "123"}, {"notify.quiet_end_hour": 30},
                   {"notify.admin_numbers": "9811111111, 555"}, {"notify.public_base_url": "rent.example.com"}):
        assert client.put("/api/notifications/settings", headers=admin_auth, json={"values": values}).status_code == 400


def test_event_config_validation(client, on, admin_auth):
    r = client.put("/api/notifications/events/bill_rent", headers=admin_auth, json={"enabled": True})
    assert r.status_code == 400 and "template" in r.json()["detail"]
    r = client.put("/api/notifications/events/bill_rent", headers=admin_auth,
                   json={"wa_template_name": "x", "wa_variables": ["receipt_no"]})
    assert r.status_code == 400
    r = client.put("/api/notifications/events/due_reminder", headers=admin_auth,
                   json={"wa_template_name": "x", "options": {"days_before": 99}})
    assert r.status_code == 400
    assert client.put("/api/notifications/events/nope", headers=admin_auth, json={}).status_code == 404


def test_provider_templates_connection_and_test_send(client, db, fake, on, admin_auth):
    t = client.get("/api/notifications/provider-templates", headers=admin_auth).json()["templates"]
    assert t[0]["name"] == "rent_bill_v1" and t[0]["variable_count"] == 5
    assert t[1]["header"] == "DOCUMENT"
    w = client.post("/api/notifications/test-connection", headers=admin_auth).json()
    assert w["wallet"] == 512.5
    configure(client, admin_auth, "bill_rent")
    r = client.post("/api/notifications/events/bill_rent/test", headers=admin_auth, json={"number": "9700000000"})
    assert r.status_code == 200, r.text
    assert fake.wa()[-1]["body"]["to"] == "919700000000"
    assert r.json()["variables"] == ["Ravi Patil", "Dec 2026", "A-101", "10,000", "10 Dec 2026"]


def test_admin_only(client, tenant_auth):
    for method, path in (("get", "/api/notifications/settings"), ("get", "/api/notifications/events"),
                         ("get", "/api/notifications/log"), ("post", "/api/notifications/run")):
        assert getattr(client, method)(path, headers=tenant_auth).status_code == 403


def test_money_and_number_formatting():
    assert nt.fmt_money(100000) == "1,00,000" and nt.fmt_money(1240.5) == "1,240.50" and nt.fmt_money(950) == "950"
    assert nt.normalize_number("+91 98765 43210") == "9876543210"
    assert nt.normalize_number("09876543210") == "9876543210"
    assert nt.normalize_number("12345") is None and nt.normalize_number("5876543210") is None
    assert fast2sms.clean_param("a\n\tb     c") == "a b c" and fast2sms.clean_param("") == "-"


def test_message_is_sent_only_after_the_real_commit(db, fake, on, client, admin_auth, tenant, shop):
    """Two rows in one transaction (savepoints in between) - nothing goes out until COMMIT."""
    configure(client, admin_auth, "welcome")
    configure(client, admin_auth, "deposit_received")
    nt.notify(db, "welcome", user=tenant, dedupe="w:1")
    nt.notify(db, "deposit_received", user=tenant, dedupe="d:1")
    assert fake.wa() == []
    db.commit()
    assert len(fake.wa()) == 2


def test_rollback_after_savepoints_sends_nothing(db, fake, on, client, admin_auth, tenant):
    configure(client, admin_auth, "welcome")
    configure(client, admin_auth, "deposit_received")
    nt.notify(db, "welcome", user=tenant, dedupe="w:2")
    nt.notify(db, "deposit_received", user=tenant, dedupe="d:2")
    nt.notify(db, "deposit_received", user=tenant, dedupe="d:2")      # duplicate -> savepoint path
    db.rollback()
    assert fake.wa() == [] and logs(db) == []


def test_create_user_with_whatsapp_fields(client, admin_auth):
    r = client.post("/api/user", headers=admin_auth, json={
        "name": "New T", "mobile": "9123456780", "password": "secret1", "role": "tenant",
        "notify_enabled": False, "whatsapp_number": "91 98888 77777"})
    assert r.status_code == 201, r.text
    assert r.json()["notify_enabled"] is False and r.json()["whatsapp_number"] == "9888877777"
    bad = client.post("/api/user", headers=admin_auth, json={
        "name": "X", "mobile": "9123456781", "password": "secret1", "whatsapp_number": "777"})
    assert bad.status_code == 400
