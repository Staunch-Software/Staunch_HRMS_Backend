"""The branded email layout (inline styles only, mail clients ignore
stylesheets) and its plain-text twin."""
from html import escape
from typing import Iterable, Optional, Sequence

from sqlalchemy.orm import Session

from app.core.tenancy import public_base_url
from app.services.payroll_settings import payslip_settings

ACCENT = "#2563eb"


def app_url(link: Optional[str]) -> Optional[str]:
    if not link:
        return None
    if link.startswith("http://") or link.startswith("https://"):
        return link
    return public_base_url().rstrip("/") + "/" + link.lstrip("/")


def company_name(db: Session) -> str:
    return payslip_settings(db).company_name or "Staunch HRMS"


def render(db: Session, heading: str, paragraphs: Sequence[str] = (), items: Iterable[str] = (),
           link: Optional[str] = None, link_label: str = "Open Staunch HRMS",
           note: Optional[str] = None, automated: bool = True) -> tuple[str, str]:
    """(html, text). `items` become a bullet list under the paragraphs.
    `automated` False is for messages HR wrote themselves."""
    company = company_name(db)
    url = app_url(link)
    items = list(items)
    body = "".join(
        f'<p style="margin:0 0 12px;font-size:14px;line-height:1.55;color:#1f2937;">{escape(p)}</p>'
        for p in paragraphs
    )
    if items:
        body += ('<ul style="margin:0 0 16px;padding-left:20px;font-size:14px;line-height:1.6;color:#1f2937;">'
                 + "".join(f"<li>{escape(i)}</li>" for i in items) + "</ul>")
    if url:
        body += (f'<p style="margin:20px 0 8px;"><a href="{escape(url, quote=True)}" style="display:inline-block;'
                 f'background:{ACCENT};color:#ffffff;text-decoration:none;font-weight:600;font-size:14px;'
                 f'padding:10px 18px;border-radius:8px;">{escape(link_label)}</a></p>')
    if note:
        body += f'<p style="margin:16px 0 0;font-size:12px;line-height:1.5;color:#6b7280;">{escape(note)}</p>'
    footer = (f"Sent by Staunch HRMS for {company}. This is an automated message." if automated
              else f"Sent by {company} HR through Staunch HRMS.")
    html = (
        '<!doctype html><html><body style="margin:0;padding:0;background:#f3f5f9;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f5f9;'
        'padding:24px 12px;font-family:Segoe UI,Arial,Helvetica,sans-serif;"><tr><td align="center">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;'
        'background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">'
        f'<tr><td style="background:{ACCENT};padding:16px 24px;color:#ffffff;font-size:16px;font-weight:700;">'
        f'{escape(company)}</td></tr>'
        f'<tr><td style="padding:24px;"><h1 style="margin:0 0 16px;font-size:18px;color:#111827;">{escape(heading)}</h1>'
        f'{body}</td></tr>'
        '<tr><td style="padding:12px 24px;background:#f9fafb;border-top:1px solid #e5e7eb;font-size:11px;'
        f'color:#6b7280;">{escape(footer)}</td></tr>'
        '</table></td></tr></table></body></html>'
    )
    lines = [company, "", heading, ""] + list(paragraphs)
    if items:
        lines += [""] + [f"- {i}" for i in items]
    if url:
        lines += ["", f"{link_label}: {url}"]
    if note:
        lines += ["", note]
    return html, "\n".join(lines)
