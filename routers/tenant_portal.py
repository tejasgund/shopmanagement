"""
routers/tenant_portal.py - Read-only tenant self-service endpoints: profile,
shops, bills, payments, deposit payments, the tenant's own financial
summary, and the combined tenant_home bundle. Razorpay-related tenant routes
(create-order, verify-payment, webhook) live in routers/razorpay.py instead,
since they depend on services/razorpay.py rather than anything here.

Extracted verbatim from app.py (step 20 of the router/service split;
tenant_home joined it in step 23). _tenant_payment_dict lives in
helpers/domain.py rather than here, shared as-is from before this file
existed.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from core.config import APP_TIMEZONE
from core.database import get_db
from core.security import require_tenant
from models.schema import Bill, Complex, DepositPayment, Meter, MeterReading, Payment, Shop, User, UserShop
from schemas.api import UserResponse
from services import discount as discount_service
from services import meter as meter_service
from services import settings as settings_service
from services.razorpay import _razorpay_public_config
from routers.agreements import documents_by_shop
from services import receipts as receipt_service
from helpers.domain import (
    _build_user_financial_summary, _decimal_to_float, _tenant_payment_dict, bill_relations,
)
from helpers.meter import _reading_to_dict, _tenant_shop_ids


router = APIRouter(tags=["Tenant"])


@router.get("/api/tenant/profile", response_model=UserResponse, tags=["Tenant"])
def tenant_profile(current_user: User = Depends(require_tenant)):
    """Return the authenticated tenant's own profile."""
    return current_user


@router.get("/api/tenant/shops", tags=["Tenant"])
def tenant_shops(
    db:           Session = Depends(get_db),
    current_user: User    = Depends(require_tenant),
):
    """Return all shops assigned to the authenticated tenant."""
    rows = (
        db.query(Shop, UserShop)
        .join(UserShop, UserShop.shop_id == Shop.id)
        .filter(UserShop.user_id == current_user.id)
        .all()
    )
    complexes = {c.id: c.name for c in db.query(Complex).all()}
    return [
        {
            "id":           s.id,
            "shop_number":  s.shop_number,
            "area_sqft":    _decimal_to_float(s.area_sqft),
            "status":       s.status,
            "complex_id":   s.complex_id,
            "complex_name": complexes.get(s.complex_id),
            "shop_rent":    _decimal_to_float(s.shop_rent),  # <-- DIRECT
            "shop_deposit": _decimal_to_float(s.shop_deposit),
            "agreement_start_date": us.agreement_start_date,
            "agreement_end_date": us.agreement_end_date,
        }
        for s, us in rows
    ]


@router.get("/api/tenant/bills", tags=["Tenant"])
def tenant_bills(
    db:           Session = Depends(get_db),
    current_user: User    = Depends(require_tenant),
):
    """Return all bills for the authenticated tenant."""
    if receipt_service.settle(db, current_user.id):
        db.commit()
    bills = db.query(Bill).filter(Bill.user_id == current_user.id).order_by(Bill.id).all()
    links = bill_relations(bills)
    return [
        {
            "id":             b.id,
            "shop_id":        b.shop_id,
            "bill_type":      b.bill_type,
            "description":    b.description,
            "amount":         _decimal_to_float(b.amount),
            "paid_amount":    _decimal_to_float(b.paid_amount),
            "pending_amount": _decimal_to_float(b.pending_amount),
            "discount_amount": _decimal_to_float(b.discount_amount),
            "bill_date":      b.bill_date,
            "due_date":       b.due_date,
            "status":         b.status,
            # A late fee is its own bill. `late_fee` is the fee raised against
            # THIS bill; `parent_bill` is the bill this fee was raised for.
            # Exactly one of them is ever set.
            "parent_bill_id": b.parent_bill_id,
            "late_fee":       links[b.id]["late_fee"],
            "parent_bill":    links[b.id]["parent"],
        }
        for b in bills
    ]


@router.get("/api/tenant/payments", tags=["Tenant"])
def tenant_payments(
    db:           Session = Depends(get_db),
    current_user: User    = Depends(require_tenant),
):
    """Return all payments made by the authenticated tenant (via their bills)."""
    # Join Payment → Bill → filter by user
    payments = (
        db.query(Payment)
        .join(Bill, Bill.id == Payment.bill_id)
        .filter(Bill.user_id == current_user.id)
        .order_by(Payment.id)
        .all()
    )
    return [_tenant_payment_dict(p) for p in payments]


@router.get("/api/tenant/deposit-payments", tags=["Tenant"])
def tenant_deposit_payments(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_tenant),
):
    """Return all deposit payments made by the authenticated tenant."""
    deposits = (
        db.query(DepositPayment)
        .filter(DepositPayment.user_id == current_user.id)
        .order_by(DepositPayment.payment_date.desc())
        .all()
    )
    return [
        {
            "id": dp.id,
            "shop_id": dp.shop_id,
            "amount": _decimal_to_float(dp.amount),
            "payment_date": dp.payment_date,
            "remarks": dp.remarks,
        }
        for dp in deposits
    ]


@router.get("/api/tenant/financial-summary", tags=["Tenant"])
def tenant_financial_summary(
    db:           Session = Depends(get_db),
    current_user: User    = Depends(require_tenant),
):
    """Return the authenticated tenant's own full financial picture."""
    return _build_user_financial_summary(db, current_user)


def _tenant_receipts(db: Session, user_id: int) -> list:
    bal = receipt_service.balances(db, user_id)
    shop_numbers = {s.id: s.shop_number for s in db.query(Shop).all()}
    out = []
    for r in sorted(bal["receipts"], key=lambda r: (r.received_date, r.id), reverse=True):
        d = receipt_service.receipt_dict(db, r, bal)
        for line in d["lines"]:
            line["shop_number"] = shop_numbers.get(line["shop_id"])
        out.append(d)
    return out


@router.get("/api/tenant/home", tags=["Tenant"])
def tenant_home(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_tenant),
):
    """
    Everything the tenant portal needs on open, in one response.

    The portal previously made seven parallel calls on every load. On a shop's
    phone connection each round trip costs more than the query does, so this
    collapses them into one. Same data, same shapes as the individual
    endpoints - those are all still there and still work, so nothing that
    already calls them breaks.
    """
    # Apply any advance first, so a bill the cron raised overnight shows as
    # paid from advance rather than as something the tenant still owes.
    if receipt_service.settle(db, current_user.id):
        db.commit()
    shop_ids = _tenant_shop_ids(db, current_user.id)

    # ── Shops (with agreement dates and rent) ──
    shops = []
    if shop_ids:
        rows = (
            db.query(Shop, UserShop)
            .join(UserShop, UserShop.shop_id == Shop.id)
            .filter(UserShop.user_id == current_user.id)
            .all()
        )
        complexes = {c.id: c.name for c in db.query(Complex).all()}
        docs_by_shop = documents_by_shop(db, current_user.id)
        shops = [
            {
                "id": s.id,
                "shop_number": s.shop_number,
                "complex_id": s.complex_id,
                "complex_name": complexes.get(s.complex_id),
                "area_sqft": _decimal_to_float(s.area_sqft),
                "shop_rent": _decimal_to_float(s.shop_rent),
                "shop_deposit": _decimal_to_float(s.shop_deposit),
                "agreement_start_date": us.agreement_start_date,
                "agreement_end_date": us.agreement_end_date,
                "agreement_documents": docs_by_shop.get(s.id, []),
            }
            for s, us in rows
        ]

    # ── Bills ──
    bills = db.query(Bill).filter(Bill.user_id == current_user.id).order_by(Bill.id).all()
    bill_links = bill_relations(bills)
    bills_out = [
        {
            "id": b.id, "shop_id": b.shop_id, "bill_type": b.bill_type,
            "description": b.description,
            "amount": _decimal_to_float(b.amount),
            "paid_amount": _decimal_to_float(b.paid_amount),
            "pending_amount": _decimal_to_float(b.pending_amount),
            "discount_amount": _decimal_to_float(b.discount_amount),
            "bill_date": b.bill_date, "due_date": b.due_date, "status": b.status,
            "parent_bill_id": b.parent_bill_id,
            "late_fee": bill_links[b.id]["late_fee"],
            "parent_bill": bill_links[b.id]["parent"],
        }
        for b in bills
    ]

    # ── Payments ──
    payments = (
        db.query(Payment)
        .join(Bill, Bill.id == Payment.bill_id)
        .filter(Bill.user_id == current_user.id)
        .order_by(Payment.id)
        .all()
    )

    # ── Deposit payments ──
    deposits = (
        db.query(DepositPayment)
        .filter(DepositPayment.user_id == current_user.id)
        .order_by(DepositPayment.payment_date.desc())
        .all()
    )

    # ── Meters + readings ──
    meters_out, readings_out = [], []
    if shop_ids:
        meters = (
            db.query(Meter)
            .filter(Meter.shop_id.in_(shop_ids), Meter.is_active == True)
            .order_by(Meter.id)
            .all()
        )
        shop_numbers = {s["id"]: s["shop_number"] for s in shops}
        for m in meters:
            pending = (
                db.query(MeterReading)
                .filter(
                    MeterReading.meter_id == m.id,
                    MeterReading.user_id == current_user.id,
                    MeterReading.status == "pending",
                )
                .order_by(MeterReading.id.desc())
                .first()
            )
            meters_out.append({
                "id": m.id,
                "meter_number": m.meter_number,
                "meter_type": m.meter_type,
                "shop_id": m.shop_id,
                "shop_number": shop_numbers.get(m.shop_id),
                "previous_reading": float(meter_service.previous_reading_value(db, m)),
                "pending_reading_id": pending.id if pending else None,
                "has_pending": pending is not None,
            })

        readings = (
            db.query(MeterReading)
            .filter(MeterReading.user_id == current_user.id)
            .order_by(MeterReading.reading_date.desc(), MeterReading.id.desc())
            .limit(24)          # the portal only ever shows the recent ones
            .all()
        )
        readings_out = [_reading_to_dict(db, r) for r in readings]

    # ── Branding / payment-methods line ──
    cfg = settings_service.get_all(db)
    razorpay_enabled, razorpay_key_id = _razorpay_public_config(cfg)
    today = datetime.now(ZoneInfo(APP_TIMEZONE)).date()

    return {
        "profile": {
            "id": current_user.id, "name": current_user.name,
            "mobile": current_user.mobile, "email": current_user.email,
            "role": current_user.role,
        },
        "shops": shops,
        "bills": bills_out,
        "payments": [_tenant_payment_dict(p) for p in payments],
        "deposits": [
            {
                "id": dp.id, "shop_id": dp.shop_id,
                "amount": _decimal_to_float(dp.amount),
                "payment_date": dp.payment_date, "remarks": dp.remarks,
            }
            for dp in deposits
        ],
        "meters": meters_out,
        "readings": readings_out,
        # Money paid in advance and not yet used on a bill (see services/receipts.py).
        "advance": float(receipt_service.advance_of(db, current_user.id)),
        # One entry per amount the tenant handed over (or got back as a
        # refund), each with its month-by-month split - the "I paid" screen.
        "receipts": _tenant_receipts(db, current_user.id),
        # Online rent discount the tenant can get right now (services/discount.py).
        "discount_offer": discount_service.tenant_offer(db, current_user, cfg) if razorpay_enabled else None,
        "settings": {
            "app_name": cfg.get("app.name"),
            "currency_symbol": cfg.get("app.currency_symbol"),
            "support_contact": cfg.get("app.support_contact"),
            "payment_methods": cfg.get("app.payment_methods"),
            "razorpay_enabled": razorpay_enabled,
            "razorpay_key_id": razorpay_key_id,
            # Meter reading rules the portal needs in order to show the right
            # form: whether to offer the photo field at all, and whether
            # today is inside the submission window. The API enforces both
            # regardless - these only stop the portal offering something that
            # would be refused on submit.
            "meter_photo_upload_enabled": meter_service.photo_upload_allowed(
                cfg, meter_service.TENANT
            ),
            "meter_photo_required": meter_service.photo_required(
                cfg, meter_service.TENANT
            ),
            # Off means the portal asks the phone for the camera specifically;
            # on means it accepts an existing photo too. See
            # meter.allow_gallery_upload in services/settings.py for why this
            # can only ever be what the app offers, not an enforced rule.
            "meter_gallery_upload_enabled": bool(cfg.get("meter.allow_gallery_upload")),
            "meter_upload_open_today": meter_service.tenant_upload_open_on(cfg, today),
            # The raw window rather than a ready-made sentence: the portal is
            # Marathi by default, so it builds its own wording from these.
            "meter_upload_window": meter_service.tenant_upload_window(cfg),
        },
    }
