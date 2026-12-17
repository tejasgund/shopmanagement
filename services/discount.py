"""
services/discount.py - Online rent payment discount.

Rules (agreed with the owner, 2026-12-18):
  * Admin switches it on/off any time (Settings → "Online payment discount")
    and chooses a percentage of the rent or a fixed ₹ amount.
  * Only RENT bills, only when paid ONLINE (Razorpay), only on or before the
    bill's due date (India time), and only when that one payment clears the
    whole rent that is still unpaid.
  * Every tenant gets it unless the admin turns it off for that tenant
    (User.online_discount_enabled).

How it is recorded:
  * When a Razorpay order is created, the discount each bill qualifies for
    is worked out here and stored on the order (RazorpayOrder.discounts), and
    the order is for the discounted amount.
  * Only when that order is PAID (verify or webhook) is the discount written
    to the bill (Bill.discount_amount + discount_ref = Razorpay payment id),
    which lowers what the bill owes (helpers.domain.bill_payable).
  * A discount is not money received: receipts and cash totals never include
    it. If the online payment is later deleted/reduced so the bill is no
    longer fully paid by it, helpers.domain._reconcile_bill removes it.
"""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from models.schema import Bill, User

TWO = Decimal("0.01")
ZERO = Decimal("0")
MIN_CHARGE = Decimal("1.00")          # Razorpay's minimum is ₹1
TYPES = ("percent", "fixed")


def D(x) -> Decimal:
    return Decimal(str(x if x is not None else 0)).quantize(TWO, rounding=ROUND_HALF_UP)


def today_ist() -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()


def settings_view(cfg: dict) -> dict:
    """The discount settings, cleaned up. `active` = switched on with a usable value."""
    kind = str(cfg.get("discount.type") or "percent").strip().lower()
    if kind not in TYPES:
        kind = "percent"
    try:
        value = Decimal(str(cfg.get("discount.value") or 0))
    except Exception:
        value = ZERO
    enabled = bool(cfg.get("discount.enabled"))
    return {
        "enabled": enabled,
        "type": kind,
        "value": float(value),
        "active": enabled and value > 0,
    }


def is_rent_bill(bill: Bill) -> bool:
    return (bill.bill_type or "").strip().lower() == "rent" and not getattr(bill, "parent_bill_id", None)


def bill_discount(bill: Bill, user: Optional[User], cfg: dict, today: Optional[date] = None) -> Decimal:
    """
    The discount this bill would get if its whole unpaid rent were paid
    online right now. ZERO when it does not qualify.
    """
    view = settings_view(cfg)
    if not view["active"] or user is None or not getattr(user, "online_discount_enabled", True):
        return ZERO
    if not is_rent_bill(bill) or bill.status == "paid":
        return ZERO
    if D(bill.discount_amount) > 0:            # already earned once
        return ZERO
    if D(bill.penalty_amount) > 0:             # late fee charged = not on time
        return ZERO
    today = today or today_ist()
    if bill.due_date is not None and today > bill.due_date.date():
        return ZERO
    pending = D(bill.pending_amount)
    if pending <= MIN_CHARGE:
        return ZERO
    base = D(bill.amount)
    value = Decimal(str(view["value"]))
    if view["type"] == "percent":
        disc = (base * value / Decimal(100)).quantize(TWO, rounding=ROUND_HALF_UP)
    else:
        disc = D(value)
    # Never more than the rent still unpaid, and always leave ₹1 to pay online.
    disc = min(disc, pending - MIN_CHARGE)
    return disc if disc > 0 else ZERO


def offer_for_bills(bills: Iterable[Bill], user: Optional[User], cfg: dict,
                    today: Optional[date] = None) -> Dict[int, Decimal]:
    """{bill_id: discount} for the bills that qualify (others left out)."""
    today = today or today_ist()
    out = {}
    for b in bills:
        d = bill_discount(b, user, cfg, today)
        if d > 0:
            out[b.id] = d
    return out


def tenant_offer(db: Session, user: User, cfg: dict) -> dict:
    """Everything the tenant portal shows about the discount, for one tenant."""
    view = settings_view(cfg)
    eligible = view["active"] and bool(getattr(user, "online_discount_enabled", True))
    today = today_ist()
    unpaid = (db.query(Bill)
              .filter(Bill.user_id == user.id, Bill.status.in_(["pending", "partial"]))
              .order_by(Bill.due_date.is_(None), Bill.due_date.asc(), Bill.id.asc()).all())
    offers = offer_for_bills(unpaid, user, cfg, today) if eligible else {}
    bills = []
    for b in unpaid:
        d = offers.get(b.id, ZERO)
        if d <= 0:
            continue
        pending = D(b.pending_amount)
        bills.append({
            "bill_id": b.id,
            "bill_type": b.bill_type,
            "rent_period": b.rent_period,
            "bill_date": b.bill_date.isoformat() if b.bill_date else None,
            "due_date": b.due_date.isoformat() if b.due_date else None,
            "pending": float(pending),
            "discount": float(d),
            "payable": float(pending - d),
        })
    total_pending = sum((D(b.pending_amount) for b in unpaid), ZERO)
    total_discount = sum((offers.get(b.id, ZERO) for b in unpaid), ZERO)
    return {
        "enabled": eligible,
        "type": view["type"],
        "value": view["value"],
        "bills": bills,
        "total_pending": float(total_pending),
        "total_discount": float(total_discount),
        "total_payable": float(total_pending - total_discount),
    }


def dump(discounts: Dict[int, Decimal]) -> Optional[str]:
    if not discounts:
        return None
    return json.dumps([{"bill_id": int(k), "discount": str(D(v))} for k, v in discounts.items()])


def load(raw: Optional[str]) -> Dict[int, Decimal]:
    if not raw:
        return {}
    try:
        return {int(x["bill_id"]): D(x["discount"]) for x in json.loads(raw) if D(x.get("discount")) > 0}
    except Exception:
        return {}


def apply_earned(db: Session, receipt, discounts: Dict[int, Decimal]) -> List[int]:
    """
    Called by receipts.create_receipt for an online receipt that came with a
    promised discount, after the receipt's money is on the bills and BEFORE
    any advance is used: write the discount to each bill that this receipt
    has now paid in full except for that discount. Returns the bill ids that
    got it. A bill that still owes more than the discount (e.g. something
    changed between order and payment) gets no discount.
    """
    from helpers.domain import _reconcile_bill   # local: avoid an import cycle
    got = []
    ref = getattr(receipt, "razorpay_payment_id", None)
    if not ref:
        return got
    for bill_id, disc in discounts.items():
        bill = db.query(Bill).filter(Bill.id == bill_id).first()
        if not bill or bill.user_id != receipt.user_id or D(bill.discount_amount) > 0:
            continue
        if not any(p.receipt_id == receipt.id for p in bill.payments):
            continue
        pending = D(bill.pending_amount)
        if pending <= 0 or pending > D(disc):
            continue
        bill.discount_amount = pending          # exactly what is left (≤ the promise)
        bill.discount_ref = ref
        db.flush()
        _reconcile_bill(bill)
        got.append(bill.id)
    return got
