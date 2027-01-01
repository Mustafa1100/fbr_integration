"""Sales reports: customer-wise (what each customer bought) and product-wise
(who bought each product), with totals, from the user's submitted invoices.

Only invoices FBR accepted (status "submitted") count as sales: drafts and
failed invoices are left out. Rows come straight from the invoice lines, so
the figures match the receipts: value excl. tax, tax (sales tax + further
tax + FED), discount and total (value + tax - discount, as on the receipt
lines).
"""

import io
from dataclasses import dataclass, field
from datetime import date

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import Invoice, InvoiceItem
from app.services.invoice_service import resolve_env_filter

KINDS = ("customers", "products")
ENV_LABELS = {"production": "Live", "sandbox": "Test", "test": "Test", "live": "Live", "all": "All (Test + Live)"}
AMOUNTS = ("quantity", "value", "tax", "discount", "total")


def _key(text: str) -> str:
    """Case and extra spaces don't split a customer or product in two."""
    return " ".join((text or "").split()).casefold()


@dataclass
class _Line:
    name: str
    sub: str  # NTN / CNIC for a customer, HS code for a product
    uom: str
    invoices: set = field(default_factory=set)
    quantity: float = 0.0
    value: float = 0.0
    tax: float = 0.0
    discount: float = 0.0
    total: float = 0.0

    def add(self, invoice_id, qty, value, tax, discount):
        self.invoices.add(invoice_id)
        self.quantity += qty
        self.value += value
        self.tax += tax
        self.discount += discount
        self.total += value + tax - discount

    def out(self) -> dict:
        return {
            "name": self.name,
            "sub": self.sub,
            "uom": self.uom,
            "invoices": len(self.invoices),
            "quantity": round(self.quantity, 4),
            "value": round(self.value, 2),
            "tax": round(self.tax, 2),
            "discount": round(self.discount, 2),
            "total": round(self.total, 2),
        }


def _rows(db: Session, user_id: int, fbr_env, date_from, date_to, q):
    query = (
        db.query(
            Invoice.id,
            Invoice.buyer_name,
            Invoice.buyer_ntn_cnic,
            InvoiceItem.product_description,
            InvoiceItem.hs_code,
            InvoiceItem.uom,
            InvoiceItem.quantity,
            InvoiceItem.value_excl_st,
            InvoiceItem.sales_tax,
            InvoiceItem.further_tax,
            InvoiceItem.fed_payable,
            InvoiceItem.discount,
        )
        .join(InvoiceItem, InvoiceItem.invoice_id == Invoice.id)
        .filter(
            Invoice.user_id == user_id,
            Invoice.is_deleted.is_(False),
            Invoice.status == "submitted",
        )
    )
    envs = resolve_env_filter(fbr_env)
    if envs:
        query = query.filter(Invoice.fbr_env.in_(envs))
    if date_from:
        query = query.filter(Invoice.invoice_date >= date_from)
    if date_to:
        query = query.filter(Invoice.invoice_date <= date_to)
    if q and q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                Invoice.buyer_name.ilike(like),
                Invoice.buyer_ntn_cnic.ilike(like),
                InvoiceItem.product_description.ilike(like),
                InvoiceItem.hs_code.ilike(like),
            )
        )
    return query.all()


def build(
    db: Session,
    user_id: int,
    kind: str,
    fbr_env: str | None = "production",
    date_from: date | None = None,
    date_to: date | None = None,
    q: str | None = None,
) -> dict:
    """{"groups": [...], "totals": {...}}. Customer-wise: one group per
    customer (name + NTN/CNIC), its lines are the products it bought.
    Product-wise: one group per product (name + unit), its lines are the
    customers who bought it. Groups are sorted by total, largest first."""
    groups: dict[tuple, dict] = {}
    grand = _Line("", "", "")
    for (inv_id, buyer, ntn, product, hs, uom, qty, value, st, ft, fed, disc) in _rows(
        db, user_id, fbr_env, date_from, date_to, q
    ):
        tax = (st or 0) + (ft or 0) + (fed or 0)
        qty, value, disc = qty or 0, value or 0, disc or 0
        customer = (_key(buyer), (ntn or "").strip())
        item = (_key(product), _key(uom))
        if kind == "customers":
            gkey, lkey = customer, item
            gname, gsub, guom = (buyer or "").strip(), (ntn or "").strip(), ""
            lname, lsub, luom = (product or "").strip(), hs or "", uom or ""
        else:
            gkey, lkey = item, customer
            gname, gsub, guom = (product or "").strip(), hs or "", uom or ""
            lname, lsub, luom = (buyer or "").strip(), (ntn or "").strip(), uom or ""
        g = groups.get(gkey)
        if g is None:
            g = groups[gkey] = {"sum": _Line(gname, gsub, guom), "lines": {}}
        g["sum"].add(inv_id, qty, value, tax, disc)
        line = g["lines"].get(lkey)
        if line is None:
            line = g["lines"][lkey] = _Line(lname, lsub, luom)
        line.add(inv_id, qty, value, tax, disc)
        grand.add(inv_id, qty, value, tax, disc)

    def one_unit(summary: dict, lines) -> None:
        """Quantities only add up when every line has the same unit; then
        the unit is shown with the sum, otherwise the quantity is blank."""
        units = {_key(ln.uom) for ln in lines}
        if len(units) == 1:
            summary["uom"] = next(iter(lines)).uom
        else:
            summary["uom"] = ""
            summary["quantity"] = None

    out = []
    all_lines = []
    for g in groups.values():
        summary = g["sum"].out()
        one_unit(summary, list(g["lines"].values()))
        all_lines += g["lines"].values()
        lines = sorted((ln.out() for ln in g["lines"].values()), key=lambda r: (-r["total"], r["name"].casefold()))
        out.append({**summary, "lines": lines})
    out.sort(key=lambda r: (-r["total"], r["name"].casefold()))
    totals = grand.out()
    if all_lines:
        one_unit(totals, all_lines)
    else:
        totals.update(uom="", quantity=None)
    totals.update({"groups": len(out), "lines": sum(len(g["lines"]) for g in out)})
    return {"groups": out, "totals": totals}


# ── Excel ───────────────────────────────────────────────────────────────


def to_xlsx(report: dict, kind: str, fbr_env, date_from, date_to, q) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    if kind == "customers":
        ws.title = "Customer-wise"
        title = "Customer-wise sales report"
        group_head, line_head, sub_head = "Customer", "Product", "HS Code"
    else:
        ws.title = "Product-wise"
        title = "Product-wise sales report"
        group_head, line_head, sub_head = "Product", "Customer", "HS Code / NTN / CNIC"

    period = (
        f"{date_from.strftime('%d/%m/%Y') if date_from else 'Start'} to "
        f"{date_to.strftime('%d/%m/%Y') if date_to else 'Today'}"
    )
    ws.append([title])
    ws["A1"].font = Font(bold=True, size=14)
    info = f"Period: {period}   ·   Invoices: {ENV_LABELS.get(fbr_env or 'all', fbr_env)}, submitted to FBR"
    if q and q.strip():
        info += f"   ·   Search: {q.strip()}"
    ws.append([info])
    ws.append([])

    headings = [group_head, line_head, sub_head, "Unit", "Invoices", "Quantity",
                "Value excl. tax", "Tax", "Discount", "Total"]
    ws.append(headings)
    head_row = ws.max_row
    head_fill = PatternFill("solid", fgColor="E8F0FE")
    for c in ws[head_row]:
        c.font = Font(bold=True)
        c.fill = head_fill
        c.alignment = Alignment(vertical="center")

    money = "#,##0.00"
    qty_fmt = "#,##0.####"
    group_fill = PatternFill("solid", fgColor="F3F4F6")

    def amounts(r):
        return [r["invoices"], r["quantity"], r["value"], r["tax"], r["discount"], r["total"]]

    for g in report["groups"]:
        name = f"{g['name']} ({g['sub']})" if g["sub"] and kind == "customers" else g["name"]
        sub = g["sub"] if kind == "products" else ""
        ws.append([name, "", sub, g["uom"], *amounts(g)])
        row = ws.max_row
        for c in ws[row]:
            c.font = Font(bold=True)
            c.fill = group_fill
        for ln in g["lines"]:
            ws.append(["", ln["name"], ln["sub"], ln["uom"], *amounts(ln)])
    t = report["totals"]
    ws.append([])
    ws.append(["Grand total", "", "", t.get("uom", ""), *amounts(t)])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
        c.fill = head_fill

    for row in ws.iter_rows(min_row=head_row + 1):
        row[5].number_format = qty_fmt
        for c in row[6:10]:
            c.number_format = money
    widths = [32, 32, 18, 22, 10, 14, 18, 16, 14, 18]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(head_row + 1, 1)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
