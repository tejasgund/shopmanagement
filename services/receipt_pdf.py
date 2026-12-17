"""
services/receipt_pdf.py - server-side receipt PDF, for WhatsApp document headers.

WhatsApp fetches the PDF from a URL, so the receipt is served by
GET /api/public/receipts/{id}/{exp}/{sig}/receipt.pdf - no login, but the
link is HMAC-signed and expires (services/notifications.receipt_pdf_url).
Built with fpdf2's core fonts, which have no ₹ or Devanagari glyphs, so the
PDF is English with "Rs" - the same choice as the PDFs made in the browser.
"""

from fpdf import FPDF
from sqlalchemy.orm import Session

from models.schema import Receipt, Shop, User, UserShop
from services import receipts as receipt_service
from services import settings as settings_service


def _latin(s) -> str:
    return str(s if s is not None else "").encode("latin-1", "replace").decode("latin-1")


def _money(v) -> str:
    from services.notifications import fmt_money
    return "Rs " + fmt_money(v)


def build_receipt_pdf(db: Session, receipt: Receipt) -> bytes:
    cfg = settings_service.get_all(db)
    bal = receipt_service.balances(db, receipt.user_id)
    d = receipt_service.receipt_dict(db, receipt, bal)
    user = db.get(User, receipt.user_id)
    shops = [s.shop_number for s in db.query(Shop).join(UserShop, UserShop.shop_id == Shop.id)
             .filter(UserShop.user_id == receipt.user_id).all()]
    refund = receipt.kind == "refund"

    pdf = FPDF(format="A5")
    pdf.set_auto_page_break(True, margin=12)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 8, _latin(cfg.get("app.name") or "Receipt"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, "REFUND" if refund else "PAYMENT RECEIPT", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    for label, value in (
        ("Receipt no", d["receipt_no"]),
        ("Date", receipt.received_date.strftime("%d %b %Y") if receipt.received_date else ""),
        ("Received from" if not refund else "Paid to", f"{user.name if user else ''}  {user.mobile if user else ''}"),
        ("Shop(s)", ", ".join(shops)),
        ("Method", receipt.payment_method),
    ):
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(32, 6, _latin(label))
        pdf.set_font("Helvetica", "", 9)
        pdf.cell(0, 6, _latin(value), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(0, 8, _latin(f"{'Amount refunded' if refund else 'Amount received'}: {_money(d['amount'])}"),
             new_x="LMARGIN", new_y="NEXT")
    if not refund:
        pdf.ln(2)
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_fill_color(58, 54, 46)
        pdf.set_text_color(255, 255, 255)
        pdf.cell(28, 7, "Month", fill=True)
        pdf.cell(62, 7, "Bill", fill=True)
        pdf.cell(0, 7, "Amount", fill=True, align="R", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 9)
        for line in d["lines"]:
            month = ""
            if line.get("period"):
                y, m = line["period"].split("-")
                from datetime import date
                month = date(int(y), int(m), 1).strftime("%b %Y")
            pdf.cell(28, 6, _latin(month))
            pdf.cell(62, 6, _latin(f"{line['bill_type']} #{line['bill_id']}"))
            pdf.cell(0, 6, _latin(_money(line["amount"])), align="R", new_x="LMARGIN", new_y="NEXT")
            if line.get("discount"):
                pdf.set_font("Helvetica", "I", 8)
                pdf.cell(28, 5, "")
                pdf.cell(62, 5, _latin(f"Online payment discount on #{line['bill_id']}"))
                pdf.cell(0, 5, _latin(f"({_money(line['discount'])} off, not charged)"), align="R",
                         new_x="LMARGIN", new_y="NEXT")
                pdf.set_font("Helvetica", "", 9)
        if d["advance_left"] > 0:
            pdf.cell(28, 6, "")
            pdf.cell(62, 6, "Kept as advance")
            pdf.cell(0, 6, _latin(_money(d["advance_left"])), align="R", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(90, 7, "Total")
        pdf.cell(0, 7, _latin(_money(d["amount"])), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.set_font("Helvetica", "", 8)
    if receipt.remarks:
        pdf.multi_cell(0, 5, _latin(f"Remarks: {receipt.remarks}"), new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 5, "This is a computer-generated receipt.", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())
