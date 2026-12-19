import hashlib
import hmac
import json
from datetime import datetime, timezone
from html import escape

from fastapi import HTTPException
from sqlalchemy import select

from app.core import tenancy
from app.core.config import settings
from app.core.crypto import decrypt_bytes
from app.models.email import EmailMessage
from app.models.user import AdminUser
from app.services import audit
from app.services.email import outbox
from app.services.notifications import notify_users

from .models import Opening, OpeningVersion, RecruitmentMember, RecruitmentTenant
from .records import Activity, Application, Candidate, CompanySettings, Dispatch, Offer, Publication
from .service import commit


def now():
    return datetime.now(timezone.utc)


def utc(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def require(condition, message, status=409):
    if not condition:
        raise HTTPException(status, message)


def found(row):
    require(row is not None, "Record unavailable.", 404)
    return row


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def lookup_secret() -> str:
    """Secret for lookup keys and link/code hashes. Multi mode: the current
    customer's oldest data key, which stays the same when keys are rotated.
    The original installation (the customer using the .env integrations)
    keeps FIELD_ENCRYPTION_KEY, so keys stored before the move keep matching."""
    if tenancy.is_multi_tenant():
        tenant = tenancy.require_tenant()
        if tenant.env_integrations and settings.FIELD_ENCRYPTION_KEY:
            return settings.FIELD_ENCRYPTION_KEY
        keys = tenant.data_keys
        if not keys:
            raise RuntimeError("This customer has no data key.")
        return keys[-1]
    return settings.FIELD_ENCRYPTION_KEY


def keyed(value):
    return hmac.new(lookup_secret().encode(), value.encode(), hashlib.sha256).hexdigest()


def lock_company(db, tenant_id):
    return found(db.scalar(select(RecruitmentTenant).where(
        RecruitmentTenant.id == tenant_id, RecruitmentTenant.enabled.is_(True)
    ).with_for_update().execution_options(populate_existing=True)))


def pending_offer_approvers(db, tenant_id):
    """Protect the current and future reviewers on already assigned offers."""
    pending = set()
    rows = select(Offer.approver_id, Offer.approval_route).join(Application).where(
        Application.tenant_id == tenant_id, Offer.status.in_(("DRAFT", "PENDING")))
    for current, route in db.execute(rows):
        if route and current in route:
            pending.update(route[route.index(current):])
        else:
            pending.add(current)
    return pending


def admin(access):
    access.require_hr()
    require(access.user.id == access.tenant.hr_approver_id, "Company administrator access required.", 403)


def company_config(db, tenant_id):
    from .settings import Preferences
    row = db.get(CompanySettings, tenant_id)
    return Preferences.model_validate(row.config if row else {})


def recruiters(db, tenant_id):
    return db.scalars(select(RecruitmentMember.user_id).where(
        RecruitmentMember.tenant_id == tenant_id, RecruitmentMember.role == "HR"
    )).all()


def staff(db, tenant_id, roles=None):
    query = select(AdminUser).join(RecruitmentMember, AdminUser.id == RecruitmentMember.user_id).where(
        RecruitmentMember.tenant_id == tenant_id, AdminUser.is_active.is_(True))
    if roles:
        query = query.where(RecruitmentMember.role.in_(roles))
    return db.scalars(query.order_by(AdminUser.id)).all()


def owned(db, model, tenant_id, record_id, lock=False):
    query = select(model).where(model.tenant_id == tenant_id, model.id == record_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return found(db.scalar(query))


def application(db, access, app_id, version=None):
    access.require_hr()
    row = owned(db, Application, access.tenant.id, app_id, version is not None)
    if version is not None:
        require(row.version == version, "Application changed. Refresh and try again.")
    return row


def published(db, opening):
    pub = db.get(Publication, opening.id)
    require(pub and pub.approved_version, "Approve a vacancy version first.")
    return found(db.get(OpeningVersion, (opening.id, pub.approved_version)))


def available(db, opening):
    require(opening.status == "OPEN" and opening.filled_count < opening.target_count,
            "This vacancy is closed to applications.")
    details = published(db, opening)
    require(details.deadline >= now().date(), "The application deadline has passed.")
    return details


# How each record type reads in the main Activity History. Summaries name the
# record and the action only: never candidate details.
KIND_LABELS = {
    "application": "Application", "candidate": "Candidate", "channel": "Job channel", "delivery": "Email",
    "domain": "Careers domain", "file": "Document", "import": "Candidate import", "inbound": "Inbound application",
    "interview": "Interview", "offer": "Offer", "opening": "Vacancy", "prejoin": "Joining record",
    "report": "Recruitment report", "request": "Hiring request", "settings": "Recruitment settings",
    "submission": "Application form",
}


def activity_summary(kind, object_id, action) -> str:
    label = KIND_LABELS.get(kind, str(kind).replace("_", " ").capitalize())
    target = f"{label} #{object_id}" if object_id else label
    return f"{target}: {str(action).replace('_', ' ').strip().lower()}"


def log(db, tenant_id, actor, kind, object_id, action, reason=None, key=None):
    db.add(Activity(tenant_id=tenant_id, actor_id=actor.id if actor else None, kind=kind,
                    object_id=object_id, action=action, reason=reason, event_key=key))
    audit.record(db, actor, "recruitment." + action.lower(), entity_type=kind, entity_id=object_id,
                 summary=activity_summary(kind, object_id, action), details={"tenant_id": tenant_id})


def send(db, tenant_id, candidate, subject, body, *, deadline=None, offer_id=None, guard=None):
    if not candidate.email:
        return
    queue_dispatch(db, tenant_id, candidate.id, deadline, dict(email_key=candidate.email_key,
                   subject=subject, body=body, offer_id=offer_id, guard=guard))


def queue_dispatch(db, tenant_id, candidate_id, deadline, payload):
    dispatch = Dispatch(tenant_id=tenant_id, candidate_id=candidate_id, deadline=deadline,
                        payload=json.dumps(payload))
    db.add(dispatch)
    db.flush()
    outbox.queue(db, "private@recruitment.invalid", "Recruitment notification", "",
                 category="recruitment", related_type="rec_dispatch", related_id=dispatch.id)


def resolve_email(db, message):
    from .records import Prejoin
    dispatch = db.get(Dispatch, int(message.related_id))
    if not dispatch or (dispatch.deadline and utc(dispatch.deadline) <= now()):
        return None
    company = db.get(RecruitmentTenant, dispatch.tenant_id)
    if not company or not company.enabled:
        return None
    data = json.loads(dispatch.payload)
    if data.get("receipt_id"):
        from .records import Submission
        event = db.get(Submission, data["receipt_id"])
        if not event or event.tenant_id != company.id or event.channel != "CAREERS":
            return None
        email = json.loads(event.payload).get("person", {}).get("email")
        if not email:
            return None
        return EmailMessage(to_address=email, subject=data["subject"], text=data["body"],
                            html="<p>" + escape(data["body"]) + "</p>"), None
    candidate = db.get(Candidate, dispatch.candidate_id)
    if not candidate or candidate.tenant_id != company.id or not candidate.email:
        return None
    if data.get("email_key") != candidate.email_key:
        return None
    if data.get("guard"):
        prejoin_id, token_hash, otp_hash = data["guard"]
        record = db.get(Prejoin, prejoin_id)
        if (not record or not token_hash or record.token_hash != token_hash
                or not record.expires_at or utc(record.expires_at) <= now()
                or (otp_hash and record.otp_hash != otp_hash)
                or (data["subject"] == "Joining reminder" and record.status not in ("INVITED", "DRAFT", "RETURNED"))):
            return None
    attachment = None
    if data["offer_id"]:
        offer = db.get(Offer, data["offer_id"])
        if not offer or db.get(Application, offer.application_id).candidate_id != candidate.id or offer.status != "SENT" or offer.expires_on < now().date():
            return None
        attachment = ("Offer.pdf", decrypt_bytes(offer.letter))
    outgoing = EmailMessage(to_address=candidate.email, subject=data["subject"], text=data["body"],
                            html="<p>" + escape(data["body"]).replace("\n", "<br>") + "</p>")
    return outgoing, attachment


def alert(db, tenant_id, title, users=None):
    authorized = {member.id for member in staff(db, tenant_id)}
    recipients = sorted(authorized.intersection(recruiters(db, tenant_id) if users is None else users))
    config = company_config(db, tenant_id)
    if config.staff_in_app:
        notify_users(db, recipients, "RECRUITMENT", title)
    if config.staff_email:
        outbox.queue_for_users(db, recipients, "notify_request_submitted", title, title,
                               ["Sign in to HRMS to review the record."], None, category="recruitment")


def finish(db):
    commit(db)
    return {"ok": True}
