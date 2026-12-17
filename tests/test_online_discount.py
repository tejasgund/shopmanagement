"""
Online rent payment discount (services/discount.py).

Rules locked down here:
  1. Off by default; the admin switches it on/off and picks percent or fixed.
  2. Only RENT, only ONLINE, only on/before the due date (India time), only
     when the whole unpaid rent is paid in that one payment.
  3. Per-tenant opt-out.
  4. The discount is promised at create-order and written to the bill only
     when the payment is verified (or the webhook reports it).
  5. A discount is not money: receipts/cash totals exclude it, and if the
     online payment is later deleted or reduced so the bill is no longer
     fully paid by it, the discount is removed again.
"""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
import razorpay

from models.schema import Bill, Payment, RazorpayOrder, Receipt
from services import discount as discount_service
from services import receipts as receipt_service
from services import settings as settings_service

CREATE = "/api/tenant/payments/razorpay/create-order"
VERIFY = "/api/tenant/payments/razorpay/verify"
OFFER = "/api/tenant/payments/discount-offer"


def _settings(db, **kw):
    vals = {"payment.razorpay_enabled": True}
    vals.update(kw)
    settings_service.set_many(db, vals)
    db.commit()
    settings_service.invalidate_cache()


def _on(db, kind="percent", value=2.0):
    _settings(db, **{"discount.enabled": True, "discount.type": kind, "discount.value": value})


def _rent(db, tenant, shop, amount=10000, due_in_days=5, bill_type="Rent", when=None):
    now = when or datetime.utcnow()
    b = Bill(user_id=tenant.id, shop_id=shop.id, bill_type=bill_type, amount=amount,
             paid_amount=0, pending_amount=amount, status="pending",
             bill_date=now - timedelta(days=1),
             due_date=(now + timedelta(days=due_in_days)) if due_in_days is not None else None)
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


@pytest.fixture
def rzp(monkeypatch):
    calls = []

    def fake_create(self, data=None, **kwargs):
        calls.append(data)
        return {"id": f"order_D{len(calls)}", "amount": data["amount"], "currency": "INR", "status": "created"}

    monkeypatch.setattr(razorpay.resources.order.Order, "create", fake_create)
    monkeypatch.setattr(razorpay.utility.utility.Utility, "verify_payment_signature", lambda self, p: True)
    return calls


def _pay(client, auth, order_id, pay_id="pay_D1"):
    return client.post(VERIFY, json={"razorpay_order_id": order_id, "razorpay_payment_id": pay_id,
                                      "razorpay_signature": "sig"}, headers=auth)


# ── settings ──────────────────────────────────────────────────────────────

def test_off_by_default_no_discount(client, db, tenant, tenant_auth, shop, rzp):
    _settings(db)
    b = _rent(db, tenant, shop)
    res = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth)
    assert res.status_code == 200, res.text
    assert res.json()["amount"] == 1000000 and res.json()["discount"] == 0
    assert client.get(OFFER, headers=tenant_auth).json()["enabled"] is False


def test_settings_validation(db):
    with pytest.raises(ValueError):
        settings_service.set_many(db, {"discount.type": "half"})
    with pytest.raises(ValueError):
        settings_service.set_many(db, {"discount.type": "percent", "discount.value": 60})
    with pytest.raises(ValueError):
        settings_service.set_many(db, {"discount.value": -1})
    settings_service.set_many(db, {"discount.type": "fixed", "discount.value": 500})


def test_settings_api_lists_type_options(client, admin_auth):
    res = client.get("/api/settings", headers=admin_auth)
    keys = {s["key"]: s for s in res.json()["settings"]}
    assert keys["discount.type"]["options"][0][0] == "percent"
    assert "discount.enabled" in keys and "discount.value" in keys


# ── offer + create-order ──────────────────────────────────────────────────

def test_percent_discount_offer_and_order(client, db, tenant, tenant_auth, shop, rzp):
    _on(db, "percent", 2)
    b = _rent(db, tenant, shop, amount=12000)
    offer = client.get(OFFER, headers=tenant_auth).json()
    assert offer["enabled"] is True
    assert offer["bills"][0]["discount"] == 240.0 and offer["bills"][0]["payable"] == 11760.0
    assert offer["total_payable"] == 11760.0

    res = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth)
    body = res.json()
    assert body["amount"] == 1176000 and body["discount"] == 240.0 and body["original_amount"] == 12000.0
    row = db.query(RazorpayOrder).filter_by(razorpay_order_id=body["order_id"]).first()
    assert discount_service.load(row.discounts) == {b.id: Decimal("240.00")}
    # Nothing changes on the bill until the payment is verified.
    db.refresh(b)
    assert float(b.discount_amount) == 0 and float(b.pending_amount) == 12000


def test_fixed_discount_paid_and_recorded(client, db, tenant, tenant_auth, shop, rzp):
    _on(db, "fixed", 500)
    b = _rent(db, tenant, shop, amount=8000)
    order = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth).json()
    assert order["amount"] == 750000
    res = _pay(client, tenant_auth, order["order_id"])
    assert res.status_code == 200, res.text
    db.refresh(b)
    assert float(b.discount_amount) == 500 and b.discount_ref == "pay_D1"
    assert float(b.paid_amount) == 7500 and float(b.pending_amount) == 0 and b.status == "paid"
    rec = db.query(Receipt).filter_by(razorpay_payment_id="pay_D1").first()
    assert float(rec.amount) == 7500          # the discount is not money received
    line = receipt_service.receipt_dict(db, rec)["lines"][0]
    assert line["amount"] == 7500 and line["discount"] == 500
    assert receipt_service.advance_of(db, tenant.id) == 0


def test_bill_api_shows_discount(client, db, tenant, tenant_auth, admin_auth, shop, rzp):
    _on(db, "fixed", 200)
    b = _rent(db, tenant, shop, amount=5000)
    order = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth).json()
    _pay(client, tenant_auth, order["order_id"])
    admin_bill = client.get(f"/api/bill/{b.id}", headers=admin_auth).json()
    assert admin_bill["discount_amount"] == 200 and admin_bill["total_payable"] == 4800
    tb = [x for x in client.get("/api/tenant/bills", headers=tenant_auth).json() if x["id"] == b.id][0]
    assert tb["discount_amount"] == 200 and tb["status"] == "paid"


def test_no_discount_after_due_date(client, db, tenant, tenant_auth, shop, rzp):
    _on(db)
    b = _rent(db, tenant, shop, due_in_days=-1)
    order = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth).json()
    assert order["discount"] == 0 and order["amount"] == 1000000
    assert client.get(OFFER, headers=tenant_auth).json()["bills"] == []


def test_due_today_still_gets_discount(db, tenant, shop):
    _on(db)
    b = _rent(db, tenant, shop)
    b.due_date = datetime.combine(discount_service.today_ist(), datetime.min.time())
    db.commit()
    cfg = settings_service.get_all(db)
    assert discount_service.bill_discount(b, tenant, cfg) == Decimal("200.00")


def test_only_rent_bills(client, db, tenant, tenant_auth, shop, rzp):
    _on(db)
    b = _rent(db, tenant, shop, bill_type="Electricity", amount=2000)
    order = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth).json()
    assert order["discount"] == 0


def test_partial_online_payment_gets_no_discount(client, db, tenant, tenant_auth, shop, rzp):
    _on(db)
    b = _rent(db, tenant, shop, amount=10000)
    order = client.post(CREATE, json={"bill_id": b.id, "amount": 4000}, headers=tenant_auth).json()
    assert order["discount"] == 0 and order["amount"] == 400000
    _pay(client, tenant_auth, order["order_id"])
    db.refresh(b)
    assert float(b.discount_amount) == 0 and float(b.pending_amount) == 6000


def test_paying_full_amount_without_discount_is_allowed(client, db, tenant, tenant_auth, shop, rzp):
    """Asking for the undiscounted full amount explicitly is still a valid order (no discount)."""
    _on(db)
    b = _rent(db, tenant, shop, amount=10000)
    order = client.post(CREATE, json={"bill_id": b.id, "amount": 10000}, headers=tenant_auth).json()
    assert order["discount"] == 0 and order["amount"] == 1000000


def test_tenant_opted_out(client, db, tenant, tenant_auth, admin_auth, shop, rzp):
    _on(db)
    res = client.put(f"/api/user/{tenant.id}", json={"online_discount_enabled": False}, headers=admin_auth)
    assert res.status_code == 200 and res.json()["online_discount_enabled"] is False
    b = _rent(db, tenant, shop)
    assert client.get(OFFER, headers=tenant_auth).json()["enabled"] is False
    assert client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth).json()["discount"] == 0


def test_after_partial_cash_full_rest_online_still_discounted(client, db, tenant, tenant_auth, shop, rzp):
    _on(db, "fixed", 300)
    b = _rent(db, tenant, shop, amount=10000)
    receipt_service.create_receipt(db, user_id=tenant.id, amount=4000, payment_method="Cash",
                                   allocations=[(b.id, Decimal("4000"))])
    db.commit()
    order = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth).json()
    assert order["amount"] == 570000 and order["discount"] == 300
    _pay(client, tenant_auth, order["order_id"])
    db.refresh(b)
    assert b.status == "paid" and float(b.discount_amount) == 300 and float(b.paid_amount) == 9700


def test_whole_balance_discount_goes_to_the_right_bills(client, db, tenant, tenant_auth, shop, rzp):
    _on(db, "percent", 2)
    rent = _rent(db, tenant, shop, amount=10000, due_in_days=3)
    elec = _rent(db, tenant, shop, amount=1500, due_in_days=1, bill_type="Electricity")
    offer = client.get(OFFER, headers=tenant_auth).json()
    assert offer["total_pending"] == 11500 and offer["total_discount"] == 200 and offer["total_payable"] == 11300
    order = client.post(CREATE, json={}, headers=tenant_auth).json()
    assert order["amount"] == 1130000 and order["discount"] == 200
    assert _pay(client, tenant_auth, order["order_id"]).status_code == 200
    db.refresh(rent); db.refresh(elec)
    assert rent.status == "paid" and float(rent.paid_amount) == 9800 and float(rent.discount_amount) == 200
    assert elec.status == "paid" and float(elec.paid_amount) == 1500 and float(elec.discount_amount) == 0
    assert receipt_service.advance_of(db, tenant.id) == 0


def test_whole_balance_late_rent_mixed(client, db, tenant, tenant_auth, shop, rzp):
    _on(db, "fixed", 100)
    late = _rent(db, tenant, shop, amount=5000, due_in_days=-3)
    ontime = _rent(db, tenant, shop, amount=5000, due_in_days=3)
    order = client.post(CREATE, json={}, headers=tenant_auth).json()
    assert order["discount"] == 100 and order["amount"] == 990000
    _pay(client, tenant_auth, order["order_id"])
    db.refresh(late); db.refresh(ontime)
    assert float(late.discount_amount) == 0 and late.status == "paid"
    assert float(ontime.discount_amount) == 100 and ontime.status == "paid"


def test_advance_never_pays_the_discounted_part(client, db, tenant, tenant_auth, shop, rzp):
    """With old advance on the books, the discounted rest must not be eaten by advance."""
    _on(db, "fixed", 300)
    b = _rent(db, tenant, shop, amount=6000)
    order = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth).json()
    # Advance arrives after the order (e.g. cash for something else, kept as advance).
    other = _rent(db, tenant, shop, amount=100, bill_type="Other", due_in_days=1)
    receipt_service.create_receipt(db, user_id=tenant.id, amount=100, payment_method="Cash",
                                   allocations=[(other.id, Decimal("100"))])
    db.add(Receipt(user_id=tenant.id, kind="receipt", amount=Decimal("1000"), payment_method="Cash",
                   received_date=datetime.utcnow(), source="manual"))
    db.commit()
    _pay(client, tenant_auth, order["order_id"])
    db.refresh(b)
    assert b.status == "paid" and float(b.discount_amount) == 300 and float(b.paid_amount) == 5700
    assert receipt_service.advance_of(db, tenant.id) == Decimal("1000.00")


# ── edits / deletes / refunds remove a discount that is no longer earned ──

def _paid_with_discount(client, db, tenant, tenant_auth, shop, fixed=400, amount=8000):
    _on(db, "fixed", fixed)
    b = _rent(db, tenant, shop, amount=amount)
    order = client.post(CREATE, json={"bill_id": b.id}, headers=tenant_auth).json()
    _pay(client, tenant_auth, order["order_id"])
    db.refresh(b)
    assert float(b.discount_amount) == fixed
    rec = db.query(Receipt).filter_by(razorpay_payment_id="pay_D1").first()
    return b, rec


def test_deleting_the_online_receipt_removes_discount(client, db, tenant, tenant_auth, admin_auth, shop, rzp):
    b, rec = _paid_with_discount(client, db, tenant, tenant_auth, shop)
    res = client.delete(f"/api/receipts/{rec.id}", headers=admin_auth)
    assert res.status_code == 200, res.text
    db.expire_all()
    b = db.get(Bill, b.id)
    assert float(b.discount_amount) == 0 and b.discount_ref is None
    assert float(b.pending_amount) == 8000 and b.status == "pending"


def test_reducing_the_online_receipt_removes_discount(client, db, tenant, tenant_auth, admin_auth, shop, rzp):
    b, rec = _paid_with_discount(client, db, tenant, tenant_auth, shop)
    res = client.put(f"/api/receipts/{rec.id}", json={"amount": 5000}, headers=admin_auth)
    assert res.status_code == 200, res.text
    db.expire_all()
    b = db.get(Bill, b.id)
    assert float(b.discount_amount) == 0
    assert float(b.paid_amount) == 5000 and float(b.pending_amount) == 3000 and b.status == "partial"


def test_deleting_the_payment_line_removes_discount(client, db, tenant, tenant_auth, admin_auth, shop, rzp):
    b, rec = _paid_with_discount(client, db, tenant, tenant_auth, shop)
    pay = db.query(Payment).filter_by(bill_id=b.id).first()
    res = client.delete(f"/api/payment/{pay.id}", headers=admin_auth)
    assert res.status_code == 200, res.text
    db.expire_all()
    b = db.get(Bill, b.id)
    assert float(b.discount_amount) == 0 and float(b.pending_amount) == 8000


def test_unrelated_cash_payment_keeps_discount(client, db, tenant, tenant_auth, shop, rzp):
    b, rec = _paid_with_discount(client, db, tenant, tenant_auth, shop)
    other = _rent(db, tenant, shop, amount=700, bill_type="Electricity")
    receipt_service.create_receipt(db, user_id=tenant.id, amount=700, payment_method="Cash")
    db.commit()
    db.refresh(b); db.refresh(other)
    assert float(b.discount_amount) == 400 and b.status == "paid" and other.status == "paid"


def test_turning_off_keeps_given_discounts(client, db, tenant, tenant_auth, shop, rzp):
    b, rec = _paid_with_discount(client, db, tenant, tenant_auth, shop)
    _settings(db, **{"discount.enabled": False})
    receipt_service.settle_all(db)
    db.commit()
    db.refresh(b)
    assert float(b.discount_amount) == 400 and b.status == "paid"
    b2 = _rent(db, tenant, shop, amount=8000)
    assert client.post(CREATE, json={"bill_id": b2.id}, headers=tenant_auth).json()["discount"] == 0


def test_finance_register_counts_discount_not_as_cash(client, db, tenant, tenant_auth, admin_auth, shop, rzp):
    b, rec = _paid_with_discount(client, db, tenant, tenant_auth, shop)
    now = datetime.utcnow()
    bd = b.bill_date
    reg = client.get(f"/api/finance/register?year={bd.year}&month={bd.month}", headers=admin_auth).json()
    s = reg["summary"]
    assert s["discount"] == 400
    assert s["billed"] == 7600 and s["paid"] == 7600 and s["due"] == 0
    assert s["received_in_month"] == (7600 if (now.year, now.month) == (bd.year, bd.month) else s["received_in_month"])
    assert receipt_service.check_invariants(db) == []


def test_tenant_home_includes_offer(client, db, tenant, tenant_auth, shop):
    _on(db, "percent", 5)
    _rent(db, tenant, shop, amount=10000)
    home = client.get("/api/tenant/home", headers=tenant_auth).json()
    assert home["discount_offer"]["enabled"] is True
    assert home["discount_offer"]["total_discount"] == 500
    _settings(db, **{"payment.razorpay_enabled": False})
    assert client.get("/api/tenant/home", headers=tenant_auth).json()["discount_offer"] is None
