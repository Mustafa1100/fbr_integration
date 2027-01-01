from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import User
from app.services import reports
from app.services.invoice_service import ENV_FILTER_ALIASES
from app.services.plans import require_active_plan

router = APIRouter(
    prefix="/api/reports",
    tags=["reports"],
    # An expired plan blocks everything here (see services/plans.py).
    dependencies=[Depends(require_active_plan)],
)

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _check(kind: str, fbr_env: str | None):
    if kind not in reports.KINDS:
        raise HTTPException(404, "Unknown report.")
    if fbr_env and fbr_env != "all" and fbr_env not in ENV_FILTER_ALIASES:
        raise HTTPException(400, f"fbr_env must be one of: all, {', '.join(ENV_FILTER_ALIASES)}")


@router.get("/{kind}")
def get_report(
    kind: str,
    fbr_env: str | None = "production",
    date_from: date | None = None,
    date_to: date | None = None,
    q: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Customer-wise or product-wise sales with totals (submitted invoices)."""
    _check(kind, fbr_env)
    return reports.build(db, user.id, kind, fbr_env, date_from, date_to, q)


@router.get("/{kind}/export")
def export_report(
    kind: str,
    fbr_env: str | None = "production",
    date_from: date | None = None,
    date_to: date | None = None,
    q: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The same report as an Excel file."""
    _check(kind, fbr_env)
    report = reports.build(db, user.id, kind, fbr_env, date_from, date_to, q)
    content = reports.to_xlsx(report, kind, fbr_env, date_from, date_to, q)
    name = "customer" if kind == "customers" else "product"
    filename = f"{name}_wise_report_{date.today().isoformat()}.xlsx"
    return Response(
        content,
        media_type=XLSX_TYPE,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
