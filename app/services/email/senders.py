"""This customer's sender mailboxes: the main mailbox (Settings > Email From
address) plus the extra ones HR adds there. Nothing is fixed in code, so each
customer sends from its own addresses."""
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from app.models.email import EmailSender


class SenderError(ValueError):
    pass


@dataclass(frozen=True)
class Sender:
    address: str
    name: Optional[str]
    # None for the main mailbox.
    id: Optional[int] = None


def normalize(address: Optional[str]) -> str:
    return (address or "").strip().lower()


def main_sender(settings) -> Optional[Sender]:
    address = (settings.from_address or settings.username or "").strip()
    return Sender(address, settings.from_name) if "@" in address else None


def is_main(settings, address: Optional[str]) -> bool:
    value = normalize(address)
    return bool(value) and value in {normalize(settings.from_address), normalize(settings.username)}


def listed(db: Session) -> list[EmailSender]:
    return db.query(EmailSender).order_by(EmailSender.display_name, EmailSender.id).all()


def find(db: Session, address: Optional[str]) -> Optional[EmailSender]:
    value = normalize(address)
    return db.query(EmailSender).filter(EmailSender.address == value).first() if value else None


def as_sender(row: EmailSender) -> Sender:
    return Sender(row.address, row.display_name, row.id)


def direct_sender(db: Session, settings) -> Optional[Sender]:
    """Where one-to-one HR messages come from: the mailbox marked for them,
    else the main mailbox."""
    row = db.query(EmailSender).filter(EmailSender.use_for_direct.is_(True)).order_by(EmailSender.id).first()
    return as_sender(row) if row else main_sender(settings)


def announcement_sender(db: Session, settings, sender_id: Optional[int]) -> Optional[Sender]:
    if sender_id is None:
        return main_sender(settings)
    row = db.get(EmailSender, sender_id)
    if row is None:
        raise SenderError("Choose one of the sender mailboxes in Settings > Email.")
    return as_sender(row)


def resolve(db: Session, settings, address: Optional[str]) -> Optional[Sender]:
    """The mailbox a queued message is sent from. A blank address means the
    main mailbox; an address that was removed from Settings is an error, never
    a silent switch to another mailbox."""
    if not normalize(address):
        return None
    row = find(db, address)
    if row is None:
        raise SenderError(f"The sender mailbox {address} is no longer in Settings > Email. Add it back, then retry.")
    return as_sender(row)
