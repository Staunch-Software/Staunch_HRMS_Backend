"""The email outbox. `queue*` only add EmailMessage rows (no commit, no
network); `send_pending` (background job) delivers them over SMTP, up to
MAX_ATTEMPTS tries each. Errors are stored without secrets."""
import logging
import smtplib
import ssl
from datetime import datetime, timezone
from functools import lru_cache
from email.message import EmailMessage as MimeMessage
from email.utils import formataddr, make_msgid, parseaddr
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from app.core.config import settings as app_settings
from app.core.tenancy import integration_settings
from app.models.email import (
    MAX_ATTEMPTS,
    SECURITY_SSL,
    SECURITY_STARTTLS,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_SENT,
    EmailMessage,
)
from app.services.email import senders, template
from app.services.email.settings import can_send, email_settings, is_configured, user_email

logger = logging.getLogger(__name__)

BATCH_SIZE = 25  # Microsoft 365 allows 30 messages a minute per mailbox.
MAX_ERROR = 500
CONNECTION_ERRORS = (smtplib.SMTPAuthenticationError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected,
                     smtplib.SMTPHeloError, smtplib.SMTPNotSupportedError, ssl.SSLError, OSError)


class SendError(RuntimeError):
    pass

@lru_cache(maxsize=1)
def _oauth_client(tenant_id: str, client_id: str, client_secret: str):
    import msal

    return msal.ConfidentialClientApplication(
        client_id=client_id,
        authority=f"https://login.microsoftonline.com/{tenant_id}",
        client_credential=client_secret,
    )


def _get_oauth_access_token(oauth=None) -> str:
    oauth = oauth or app_settings
    tenant_id = oauth.EMAIL_OAUTH_TENANT_ID.strip()
    client_id = oauth.EMAIL_OAUTH_CLIENT_ID.strip()
    client_secret = oauth.EMAIL_OAUTH_CLIENT_SECRET

    if not tenant_id or not client_id or not client_secret:
        raise SendError("Microsoft OAuth2 credentials are not fully configured.")

    try:
        result = _oauth_client(
            tenant_id, client_id, client_secret
        ).acquire_token_for_client(
            scopes=["https://outlook.office365.com/.default"]
        )
    except Exception as exc:
        logger.error("Microsoft OAuth2 token request failed: %s", type(exc).__name__)
        raise SendError("Microsoft OAuth2 token request failed. Check the Entra app configuration.") from None

    token = result.get("access_token")
    if not token:
        logger.error("Microsoft OAuth2 token request failed. Error code: %s", result.get("error", "unknown"))
        raise SendError(
            "Microsoft OAuth2 token request failed. Verify the app credentials and SMTP.SendAsApp permission."
        )

    return token


def queue(db: Session, to: str, subject: str, html: str, text: Optional[str] = None, *, cc: Optional[str] = None,
          attachment_filename: Optional[str] = None, attachment_data: Optional[bytes] = None,
          attachment_ref: Optional[str] = None, category: Optional[str] = None, related_type: Optional[str] = None,
          related_id=None, employee_id: Optional[int] = None, created_by: Optional[int] = None,
          sender: Optional[str] = None) -> EmailMessage:
    sender_address = senders.resolve_sender(category, sender)  # raises SenderError, never falls back
    message = EmailMessage(
        sender_address=sender_address,
        to_address=to.strip(), cc=cc, subject=subject[:300], html=html, text=text,
        attachment_filename=attachment_filename, attachment_data=attachment_data, attachment_ref=attachment_ref,
        status=STATUS_QUEUED, attempts=0, category=category, related_type=related_type,
        related_id=None if related_id is None else str(related_id), employee_id=employee_id, created_by=created_by,
    )
    db.add(message)
    return message


def queue_for_users(db: Session, user_ids: Iterable[Optional[int]], toggle: str, subject: str, heading: str,
                    paragraphs: list[str], link: Optional[str], *, exclude: Iterable[Optional[int]] = (),
                    category: Optional[str] = None, related=None) -> int:
    """One email per distinct address of the given logins, when email is on
    and the `toggle` setting (e.g. notify_request_decided) is on."""
    settings = email_settings(db)
    if not can_send(settings) or not getattr(settings, toggle, False):
        return 0
    ids = sorted({uid for uid in user_ids if uid is not None} - set(exclude))
    if not ids:
        return 0
    html, text = template.render(db, heading, paragraphs, link=link)
    related_type, related_id = related if related else (None, None)
    seen, count = set(), 0
    for uid in ids:
        address, employee_id = user_email(db, uid)
        if not address or address.lower() in seen:
            continue
        seen.add(address.lower())
        queue(db, address, subject, html, text, category=category, related_type=related_type,
              related_id=related_id, employee_id=employee_id)
        count += 1
    return count

def sanitize_error(exc: BaseException, settings) -> str:
    text = f"{type(exc).__name__}: {exc}"

    password = getattr(settings, "password", None)
    if password:
        text = text.replace(password, "***")

    if isinstance(exc, smtplib.SMTPAuthenticationError):
        auth_mode = app_settings.EMAIL_SMTP_AUTH_MODE.strip().upper()

        if auth_mode == "OAUTH2":
            text += (
                " - Check Microsoft Entra SMTP.SendAsApp permission, "
                "Exchange service principal, mailbox permissions, "
                "and SMTP AUTH configuration."
            )
        else:
            text += (
                " - Check the username and password, and that SMTP AUTH "
                "is enabled for this mailbox in Microsoft 365."
            )

    return text[:MAX_ERROR]



def message_sender(message: EmailMessage) -> str:
    """The mailbox this message is sent from. Rows queued before senders existed
    have none, so it is derived from their category."""
    if message.sender_address:
        return senders.validate(message.sender_address)
    return senders.resolve_sender(message.category)


def _sender(message: EmailMessage) -> str:
    address = message_sender(message)
    return formataddr((senders.display_name(address), address))


def build_mime(settings, message: EmailMessage, attachment: Optional[tuple[str, bytes]] = None) -> MimeMessage:
    mime = MimeMessage()
    mime["Subject"] = message.subject
    mime["From"] = _sender(message)
    mime["To"] = message.to_address
    if message.cc:
        mime["Cc"] = message.cc
    if settings.reply_to and senders.normalize(settings.reply_to) not in senders.BLOCKED_SENDERS:
        mime["Reply-To"] = settings.reply_to
    mime["Message-ID"] = make_msgid(domain=message_sender(message).split("@")[-1])
    mime.set_content(message.text or "This message needs an HTML-capable mail client.")
    mime.add_alternative(message.html, subtype="html")
    if attachment is not None:
        name, data = attachment
        maintype, subtype = ("application", "pdf") if name.lower().endswith(".pdf") else ("application", "octet-stream")
        mime.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return mime

def smtp_send(settings, mime: MimeMessage, sender: str, integrations=None) -> None:
    """Send through SMTP using the selected, validated sender mailbox."""
    sender = senders.validate(sender)

    mime_sender = senders.normalize(parseaddr(str(mime["From"]))[1])
    if mime_sender != sender:
        raise SendError("The From address does not match the sending mailbox.")

    integrations = integrations or integration_settings()

    timeout = app_settings.EMAIL_SMTP_TIMEOUT_SECONDS
    host, port = settings.host, int(settings.port)
    auth_mode = integrations.EMAIL_SMTP_AUTH_MODE.strip().upper()

    if auth_mode not in ("OAUTH2", "PASSWORD"):
        raise SendError("Unsupported SMTP authentication mode.")

    if auth_mode == "PASSWORD" and senders.normalize(settings.username) in senders.BLOCKED_SENDERS:
        raise SendError("The SMTP username is a retired mailbox. Use an authorized HR mailbox.")

    if settings.security == SECURITY_SSL:
        smtp = smtplib.SMTP_SSL(
            host, port, timeout=timeout,
            context=ssl.create_default_context()
        )
    else:
        smtp = smtplib.SMTP(host, port, timeout=timeout)

    try:
        smtp.ehlo()

        if settings.security == SECURITY_STARTTLS:
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()

        if auth_mode == "OAUTH2":
            access_token = _get_oauth_access_token(integrations)
            auth_string = (
                f"user={sender}\x01"
                f"auth=Bearer {access_token}\x01\x01"
            )
            smtp.auth(
                "XOAUTH2",
                lambda challenge=None: auth_string,
                initial_response_ok=True,
            )
        elif settings.username and settings.password:
            smtp.login(settings.username, settings.password)

        smtp.send_message(mime)

    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001 - connection may already be gone
            pass


def _attachment(db: Session, message: EmailMessage) -> Optional[tuple[str, bytes]]:
    if message.attachment_data is not None:
        return message.attachment_filename or "attachment", message.attachment_data
    if message.attachment_ref:
        from app.services.email.payslips import resolve_attachment

        return resolve_attachment(db, message.attachment_ref)
    return None


def deliver(db: Session, settings, message: EmailMessage) -> None:
    """Sends one message now (raises on failure)."""
    if message.related_type == "rec_dispatch":
        from app.recruitment.common import resolve_email

        payload = resolve_email(db, message)
        if payload is None:
            raise SendError("Recruitment notification expired or revoked.")

        mime = build_mime(settings, *payload)
        sender = senders.normalize(parseaddr(str(mime["From"]))[1])
        smtp_send(
            settings,
            mime,
            sender,
            integrations=integration_settings(db),
        )
        return

    sender = message_sender(message)
    mime = build_mime(settings, message, _attachment(db, message))
    smtp_send(
        settings,
        mime,
        sender,
        integrations=integration_settings(db),
    )


def send_pending(db: Session, limit: int = BATCH_SIZE, now: Optional[datetime] = None) -> dict:
    """Sends up to `limit` queued messages, committing after each. A
    connection / login problem stops the batch so the rest keep their tries."""
    settings = email_settings(db)
    stats = {"sent": 0, "failed": 0, "retry": 0}
    if not can_send(settings):
        return stats
    rows = (db.query(EmailMessage).filter(EmailMessage.status == STATUS_QUEUED)
            .order_by(EmailMessage.id).limit(limit).all())
    for message in rows:
        message.attempts = (message.attempts or 0) + 1
        try:
            deliver(db, settings, message)
        except Exception as exc:  # noqa: BLE001 - every failure is recorded on the message
            message.last_error = ("Private Recruitment delivery failed" if message.category == "recruitment"
                                  else sanitize_error(exc, settings))
            if message.attempts >= MAX_ATTEMPTS:
                message.status = STATUS_FAILED
                stats["failed"] += 1
            else:
                stats["retry"] += 1
            db.commit()
            logger.warning("Email %s to %s not sent (attempt %s): %s", message.id, message.to_address,
                           message.attempts, message.last_error)
            if isinstance(exc, CONNECTION_ERRORS):
                break
            continue
        message.status = STATUS_SENT
        message.sent_at = now or datetime.now(timezone.utc)
        message.last_error = None
        db.commit()
        stats["sent"] += 1
    return stats


def retry(message: EmailMessage) -> None:
    message.status = STATUS_QUEUED
    message.attempts = 0
    message.last_error = None


def send_test(db: Session, to: str, actor_id: Optional[int] = None, sender: Optional[str] = None) -> EmailMessage:
    """Sends a test email right away with the saved settings (even while
    email is switched off) and records it in the outbox. Commits."""
    settings = email_settings(db)
    if not is_configured(settings):
        raise SendError("Fill in the SMTP server and the from address (or username) first.")
    html, text = template.render(
        db, "Test email from Staunch HRMS",
        ["Your email settings work. Staunch HRMS can send notifications, reminders and payslips from this "
         "mailbox."],
    )
    message = queue(db, to, "Staunch HRMS test email", html, text, category="TEST", created_by=actor_id,
                    sender=sender)
    message.attempts = 1
    try:
        deliver(db, settings, message)
    except Exception as exc:  # noqa: BLE001 - reported to HR
        message.status = STATUS_FAILED
        message.last_error = sanitize_error(exc, settings)
        db.commit()
        raise SendError(message.last_error) from exc
    message.status = STATUS_SENT
    message.sent_at = datetime.now(timezone.utc)
    db.commit()
    return message
