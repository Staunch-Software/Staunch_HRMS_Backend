"""The mailboxes HRMS may send from, and which one each kind of email uses.

Only the addresses in SENDERS are ever used. A missing or unknown sender is an
error; it never falls back to another mailbox. Microsoft 365 must also let the
app send as the mailbox (see outbox.smtp_send), so changing the From header
alone is not enough.
"""
from typing import Optional

HR_DEPARTMENT = "hr@staunchtec.com"
HR_PERSONAL = "hr.gurunathan@staunchtec.com"

SENDERS = {
    HR_DEPARTMENT: "HR Department",
    HR_PERSONAL: "Gurunathan",
}
# Retired mailbox: refused even if it ends up in settings or a stored message.
BLOCKED_SENDERS = frozenset({"erpsupport@staunchtec.com"})

CATEGORY_ANNOUNCEMENT = "HR_ANNOUNCEMENT"
CATEGORY_DIRECT = "HR_DIRECT"
CATEGORY_TEST = "TEST"

# Automatic choices; any other category is an HR system notification.
CATEGORY_SENDERS = {
    "LOGIN_OTP": HR_DEPARTMENT,
    "ACCESS_REQUEST": HR_DEPARTMENT,
    CATEGORY_DIRECT: HR_PERSONAL,
}
DEFAULT_SENDER = HR_DEPARTMENT
# Categories where HR picks the sender.
CHOOSABLE = (CATEGORY_ANNOUNCEMENT, CATEGORY_TEST)


class SenderError(ValueError):
    pass


def normalize(address: Optional[str]) -> str:
    return (address or "").strip().lower()


def validate(address: Optional[str]) -> str:
    """The allowlisted sender address, or SenderError."""
    value = normalize(address)
    if value in BLOCKED_SENDERS or value not in SENDERS:
        raise SenderError("Choose one of the authorized sender mailboxes.")
    return value


def resolve_sender(category: Optional[str], requested: Optional[str] = None) -> str:
    """The sender for an email of this category. `requested` is honoured only
    for announcements and test emails; elsewhere it must match the rule."""
    if category in CHOOSABLE:
        if not normalize(requested):
            if category == CATEGORY_ANNOUNCEMENT:
                raise SenderError("Choose the sender for this announcement.")
            return DEFAULT_SENDER
        return validate(requested)
    automatic = CATEGORY_SENDERS.get(category, DEFAULT_SENDER)
    if normalize(requested) and validate(requested) != automatic:
        raise SenderError("This kind of email is always sent from its own mailbox.")
    return automatic


def display_name(address: str) -> str:
    return SENDERS[validate(address)]


def sender_options() -> list[dict]:
    return [{"address": address, "name": name} for address, name in SENDERS.items()]
