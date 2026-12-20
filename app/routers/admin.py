import hmac
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import hash_password, require_admin
from app.config import ADMIN_TOKEN, GA_MEASUREMENT_ID
from app.db import get_db
from app.models import Broadcast, Business, Call, Job, Lead, SmsOptOut, TextMessage
from app.templates_env import templates

router = APIRouter()

PAGE_SIZE = 15


@router.get("/admin/login")
def admin_login_form(request: Request):
    return templates.TemplateResponse(request, "admin_login.html", {"error": None})


@router.post("/admin/login")
def admin_login_submit(request: Request, token: str = Form(...)):
    if not hmac.compare_digest(token, ADMIN_TOKEN):
        return templates.TemplateResponse(
            request, "admin_login.html", {"error": "Invalid admin token"}, status_code=401
        )
    request.session["is_admin"] = True
    return RedirectResponse(url="/admin/analytics", status_code=303)


@router.get("/admin/logout")
def admin_logout(request: Request):
    request.session.pop("is_admin", None)
    return RedirectResponse(url="/admin/login", status_code=303)


# Date-range filter options for the platform activity section, matching the business
# dashboard's own Calls filter for a familiar pattern.
_ACTIVITY_RANGES = {"7": 7, "30": 30, "90": 90, "all": None}


def _paginate_list(items: list, page: int):
    total = len(items)
    total_pages = max(1, -(-total // PAGE_SIZE))  # ceil division
    page = max(1, min(page, total_pages))
    start = (page - 1) * PAGE_SIZE
    return items[start:start + PAGE_SIZE], page, total_pages, total


@router.get("/admin/analytics", dependencies=[Depends(require_admin)])
def analytics(
    request: Request,
    days: str = "30",
    growth_q: str = "",
    growth_page: int = 1,
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    days_n = _ACTIVITY_RANGES.get(days, 30)
    cutoff = now - timedelta(days=days_n) if days_n else None

    # Archived businesses/leads are admin-list clutter (a churned business, a dead lead) —
    # every count below is scoped to active rows only, so an archived business can't keep
    # inflating "active businesses," MRR, or platform activity after it's been archived.
    active_businesses = (
        db.query(Business.id, Business.monthly_price).filter(Business.archived_at.is_(None)).all()
    )
    active_business_ids = [b.id for b in active_businesses]
    business_count = len(active_business_ids)
    # Each business pays its own monthly_price (published rate or a custom negotiated
    # amount) — summing the real per-business amount instead of assuming a flat price.
    mrr = sum(b.monthly_price for b in active_businesses)
    lead_count = db.query(Lead).filter(Lead.archived_at.is_(None)).count()
    leads_last_30 = (
        db.query(Lead)
        .filter(Lead.archived_at.is_(None), Lead.created_at >= now - timedelta(days=30))
        .count()
    )

    # Best-effort lead -> signup match: a lead whose email was later used as a business's
    # login. Not a tracked funnel (leads and businesses aren't linked by ID — a business is
    # created manually by an admin after the onboarding call) so this only catches the case
    # where the same email was used both times; it undercounts real conversions where it wasn't.
    owner_emails = {
        b.owner_email for b in db.query(Business.owner_email).filter(Business.archived_at.is_(None)).all()
    }
    matched_leads = (
        db.query(Lead).filter(Lead.archived_at.is_(None), Lead.email.in_(owner_emails)).count()
        if owner_emails
        else 0
    )

    call_query = db.query(Call).filter(Call.business_id.in_(active_business_ids))
    text_query = db.query(TextMessage).filter(
        TextMessage.direction == "outbound", TextMessage.business_id.in_(active_business_ids)
    )
    job_query = db.query(Job).filter(Job.business_id.in_(active_business_ids))
    broadcast_query = db.query(Broadcast).filter(Broadcast.business_id.in_(active_business_ids))
    if cutoff:
        call_query = call_query.filter(Call.timestamp >= cutoff)
        text_query = text_query.filter(TextMessage.timestamp >= cutoff)
        job_query = job_query.filter(Job.created_at >= cutoff)
        broadcast_query = broadcast_query.filter(Broadcast.created_at >= cutoff)

    calls = call_query.all()
    calls_total = len(calls)
    calls_missed = sum(1 for c in calls if c.status == "missed")
    calls_answered = calls_total - calls_missed

    texts_sent = text_query.count()
    jobs_completed = job_query.filter(Job.completed_at.isnot(None)).count()
    broadcasts = broadcast_query.all()
    broadcasts_sent = len(broadcasts)
    announcement_recipients = sum(b.recipient_count for b in broadcasts)

    # Sign-ups and leads by week, newest first, covering the platform's full history (not
    # just a fixed recent window) — every business and lead ever created falls in some week
    # here, which is what makes searching/paginating this table actually useful.
    this_week_start = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    earliest_business = db.query(Business.created_at).order_by(Business.created_at.asc()).first()
    earliest_lead = db.query(Lead.created_at).order_by(Lead.created_at.asc()).first()
    candidates = [d[0] for d in (earliest_business, earliest_lead) if d]
    earliest = min(candidates) if candidates else now
    earliest_week_start = (earliest - timedelta(days=earliest.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    total_weeks = max(1, int((this_week_start - earliest_week_start).days / 7) + 1)

    all_weeks = []
    for i in range(0, total_weeks):
        week_start = this_week_start - timedelta(days=i * 7)
        week_end = week_start + timedelta(days=7)
        label = week_start.strftime("%b %-d, %Y")
        if growth_q and growth_q.lower() not in label.lower():
            continue
        all_weeks.append(
            {
                "label": label,
                "new_businesses": db.query(Business)
                .filter(Business.created_at >= week_start, Business.created_at < week_end)
                .count(),
                "new_leads": db.query(Lead)
                .filter(Lead.created_at >= week_start, Lead.created_at < week_end)
                .count(),
            }
        )

    weeks, growth_page, growth_total_pages, growth_total = _paginate_list(all_weeks, growth_page)

    return templates.TemplateResponse(
        request,
        "admin_analytics.html",
        {
            "business_count": business_count,
            "mrr": mrr,
            "lead_count": lead_count,
            "leads_last_30": leads_last_30,
            "matched_leads": matched_leads,
            "days": days,
            "calls_total": calls_total,
            "calls_missed": calls_missed,
            "calls_answered": calls_answered,
            "texts_sent": texts_sent,
            "jobs_completed": jobs_completed,
            "broadcasts_sent": broadcasts_sent,
            "announcement_recipients": announcement_recipients,
            "weeks": weeks,
            "growth_q": growth_q,
            "growth_page": growth_page,
            "growth_total_pages": growth_total_pages,
            "growth_total": growth_total,
            "page_size": PAGE_SIZE,
            "ga_configured": bool(GA_MEASUREMENT_ID),
        },
    )


def _paginate(query, page: int):
    total = query.count()
    total_pages = max(1, -(-total // PAGE_SIZE))  # ceil division
    page = max(1, min(page, total_pages))
    items = query.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE).all()
    return items, page, total_pages, total


def _search_leads(db: Session, q: str, show: str):
    query = db.query(Lead)
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                Lead.contact_name.ilike(like),
                Lead.business_name.ilike(like),
                Lead.business_address.ilike(like),
                Lead.email.ilike(like),
                Lead.phone.ilike(like),
            )
        )
    query = query.filter(Lead.archived_at.isnot(None)) if show == "archived" else query.filter(Lead.archived_at.is_(None))
    return query.order_by(Lead.created_at.desc())


def _search_businesses(db: Session, q: str, show: str):
    query = db.query(Business)
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                Business.name.ilike(like),
                Business.owner_email.ilike(like),
                Business.owner_phone.ilike(like),
                Business.twilio_number.ilike(like),
            )
        )
    query = (
        query.filter(Business.archived_at.isnot(None))
        if show == "archived"
        else query.filter(Business.archived_at.is_(None))
    )
    return query.order_by(Business.created_at.desc())


@router.get("/admin/leads", dependencies=[Depends(require_admin)])
def list_leads(request: Request, q: str = "", show: str = "active", page: int = 1, db: Session = Depends(get_db)):
    leads, page, total_pages, total = _paginate(_search_leads(db, q.strip(), show), page)
    archived_count = db.query(Lead).filter(Lead.archived_at.isnot(None)).count()
    return templates.TemplateResponse(
        request,
        "admin_leads.html",
        {
            "leads": leads,
            "q": q,
            "show": show,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "page_size": PAGE_SIZE,
            "archived_count": archived_count,
        },
    )


@router.post("/admin/leads/{lead_id}/notes", dependencies=[Depends(require_admin)])
def update_lead_notes(
    lead_id: int,
    request: Request,
    notes: str = Form(""),
    q: str = Form(""),
    show: str = Form("active"),
    page: int = Form(1),
    db: Session = Depends(get_db),
):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(status_code=404)
    lead.notes = notes.strip() or None
    db.add(lead)
    db.commit()
    return RedirectResponse(url=f"/admin/leads?q={q}&show={show}&page={page}", status_code=303)


@router.post("/admin/leads/{lead_id}/archive", dependencies=[Depends(require_admin)])
def archive_lead(
    lead_id: int, q: str = Form(""), page: int = Form(1), db: Session = Depends(get_db)
):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(status_code=404)
    lead.archived_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(lead)
    db.commit()
    return RedirectResponse(url=f"/admin/leads?q={q}&page={page}", status_code=303)


@router.post("/admin/leads/{lead_id}/unarchive", dependencies=[Depends(require_admin)])
def unarchive_lead(
    lead_id: int, q: str = Form(""), page: int = Form(1), db: Session = Depends(get_db)
):
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(status_code=404)
    lead.archived_at = None
    db.add(lead)
    db.commit()
    return RedirectResponse(url=f"/admin/leads?q={q}&show=archived&page={page}", status_code=303)


@router.post("/admin/leads/{lead_id}/delete", dependencies=[Depends(require_admin)])
def delete_lead(
    lead_id: int, q: str = Form(""), page: int = Form(1), db: Session = Depends(get_db)
):
    """Permanently removes an archived lead. Archiving first is deliberate: deleting is the second,
    separate step, so a lead can't be lost from the active list by a single click."""
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(status_code=404)
    if lead.archived_at is not None:
        db.delete(lead)
        db.commit()
    return RedirectResponse(url=f"/admin/leads?q={q}&show=archived&page={page}", status_code=303)


@router.get("/admin/businesses", dependencies=[Depends(require_admin)])
def list_businesses(
    request: Request, q: str = "", show: str = "active", page: int = 1, db: Session = Depends(get_db)
):
    businesses, page, total_pages, total = _paginate(_search_businesses(db, q.strip(), show), page)
    archived_count = db.query(Business).filter(Business.archived_at.isnot(None)).count()
    return templates.TemplateResponse(
        request,
        "admin_businesses.html",
        {
            "businesses": businesses,
            "error": None,
            "q": q,
            "show": show,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "page_size": PAGE_SIZE,
            "archived_count": archived_count,
        },
    )


@router.post("/admin/businesses/{business_id}/archive", dependencies=[Depends(require_admin)])
def archive_business(
    business_id: int, q: str = Form(""), page: int = Form(1), db: Session = Depends(get_db)
):
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404)
    business.archived_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(business)
    db.commit()
    return RedirectResponse(url=f"/admin/businesses?q={q}&page={page}", status_code=303)


@router.post("/admin/businesses/{business_id}/unarchive", dependencies=[Depends(require_admin)])
def unarchive_business(
    business_id: int, q: str = Form(""), page: int = Form(1), db: Session = Depends(get_db)
):
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404)
    business.archived_at = None
    db.add(business)
    db.commit()
    return RedirectResponse(url=f"/admin/businesses?q={q}&show=archived&page={page}", status_code=303)


def _business_data_counts(db: Session, business_id: int) -> dict:
    return {
        "calls": db.query(Call).filter(Call.business_id == business_id).count(),
        "texts": db.query(TextMessage).filter(TextMessage.business_id == business_id).count(),
        "broadcasts": db.query(Broadcast).filter(Broadcast.business_id == business_id).count(),
        "jobs": db.query(Job).filter(Job.business_id == business_id).count(),
        "opt_outs": db.query(SmsOptOut).filter(SmsOptOut.business_id == business_id).count(),
    }


@router.get("/admin/businesses/{business_id}/delete", dependencies=[Depends(require_admin)])
def delete_business_form(business_id: int, request: Request, db: Session = Depends(get_db)):
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404)
    if business.archived_at is None:
        return RedirectResponse(url="/admin/businesses", status_code=303)
    return templates.TemplateResponse(
        request,
        "admin_delete_business.html",
        {"business": business, "counts": _business_data_counts(db, business.id), "error": None},
    )


@router.post("/admin/businesses/{business_id}/delete", dependencies=[Depends(require_admin)])
def delete_business_submit(
    business_id: int,
    request: Request,
    confirm_name: str = Form(""),
    db: Session = Depends(get_db),
):
    """Permanently removes an archived business and everything that belongs to it. The business
    name has to be typed back, so this can't happen by accident."""
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404)
    if business.archived_at is None:
        return RedirectResponse(url="/admin/businesses", status_code=303)
    if confirm_name.strip() != business.name:
        return templates.TemplateResponse(
            request,
            "admin_delete_business.html",
            {
                "business": business,
                "counts": _business_data_counts(db, business.id),
                "error": "That doesn't match the business name, so nothing was deleted.",
            },
            status_code=400,
        )
    # The foreign keys have no cascade, so children go first: texts point at calls and broadcasts.
    try:
        for model in (TextMessage, Call, Broadcast, Job, SmsOptOut):
            db.query(model).filter(model.business_id == business.id).delete(synchronize_session=False)
        db.delete(business)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return RedirectResponse(url="/admin/businesses?show=archived", status_code=303)


@router.post("/admin/businesses", dependencies=[Depends(require_admin)])
def create_business(
    request: Request,
    name: str = Form(...),
    owner_email: str = Form(...),
    owner_phone: str = Form(...),
    password: str = Form(...),
    twilio_number: str = Form(...),
    monthly_price: int = Form(39),
    db: Session = Depends(get_db),
):
    business = Business(
        name=name.strip(),
        owner_email=owner_email.strip().lower(),
        owner_phone=owner_phone.strip(),
        password_hash=hash_password(password),
        twilio_number=twilio_number.strip(),
        monthly_price=monthly_price,
    )
    db.add(business)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        businesses, page, total_pages, total = _paginate(_search_businesses(db, "", "active"), 1)
        return templates.TemplateResponse(
            request,
            "admin_businesses.html",
            {
                "businesses": businesses,
                "error": "A business with that owner email or Twilio number already exists.",
                "q": "",
                "show": "active",
                "page": page,
                "total_pages": total_pages,
                "total": total,
                "page_size": PAGE_SIZE,
                "archived_count": db.query(Business).filter(Business.archived_at.isnot(None)).count(),
            },
            status_code=400,
        )
    return RedirectResponse(url="/admin/businesses", status_code=303)


@router.get("/admin/businesses/{business_id}/edit", dependencies=[Depends(require_admin)])
def edit_business_form(business_id: int, request: Request, db: Session = Depends(get_db)):
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request, "admin_edit_business.html", {"business": business, "error": None}
    )


@router.post("/admin/businesses/{business_id}/edit", dependencies=[Depends(require_admin)])
def edit_business_submit(
    business_id: int,
    request: Request,
    name: str = Form(...),
    owner_email: str = Form(...),
    owner_phone: str = Form(...),
    twilio_number: str = Form(...),
    monthly_price: int = Form(...),
    password: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404)

    business.name = name.strip()
    business.owner_email = owner_email.strip().lower()
    business.owner_phone = owner_phone.strip()
    business.twilio_number = twilio_number.strip()
    business.monthly_price = monthly_price
    business.notes = notes.strip() or None
    if password.strip():
        business.password_hash = hash_password(password.strip())

    db.add(business)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return templates.TemplateResponse(
            request,
            "admin_edit_business.html",
            {
                "business": business,
                "error": "That owner email or Twilio number is already used by another business.",
            },
            status_code=400,
        )
    return RedirectResponse(url="/admin/businesses", status_code=303)
