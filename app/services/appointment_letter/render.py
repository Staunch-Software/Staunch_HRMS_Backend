"""Render prepared appointment-letter snapshots to PDF bytes."""

import hashlib
import hmac
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional

from jinja2 import Environment, FileSystemLoader, TemplateError, nodes, select_autoescape
from jinja2.sandbox import SandboxedEnvironment
from jinja2.visitor import NodeVisitor
from sqlalchemy.orm import Session
from xhtml2pdf.config.resources import ResourceAccessPolicy, use_policy

from app.models.appointment_letter import (
    LETTER_DRAFT,
    SOURCE_TEMPLATE,
    AppointmentLetterVersion,
)
from app.models.payroll_settings import PayslipSettings
from app.services.appointment_letter.template_service import verify_template_snapshot
from app.services.payslip.render import (
    PayslipRenderError,
    html_to_pdf,
    logo_data_uri,
)

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_env = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=select_autoescape(("html", "htm", "xml")),
)
_approved_template_env = SandboxedEnvironment(autoescape=True)
_approved_template_env.filters.pop("safe", None)
_approved_template_env.globals.clear()
_CSS_RESOURCE_PATTERN = re.compile(r"url\s*\(|@import\b", re.IGNORECASE)
_DATA_IMAGE_PATTERN = re.compile(
    r"data:image/(?:png|jpe?g|gif|webp);base64,[A-Za-z0-9+/=]+\Z",
    re.IGNORECASE,
)
_COMPANY_LOGO_PLACEHOLDERS = {"{{ company.logo }}", "{{company.logo}}"}

NOT_PROVIDED = "Not provided"


class AppointmentLetterRenderError(RuntimeError):
    """Raised when the appointment-letter PDF cannot be generated."""


class _TemplateSyntaxGuard(NodeVisitor):
    _forbidden = (
        nodes.EvalContextModifier,
        nodes.ScopedEvalContextModifier,
        nodes.Call,
        nodes.CallBlock,
        nodes.Macro,
        nodes.Import,
        nodes.FromImport,
        nodes.Include,
        nodes.Extends,
        nodes.FilterBlock,
    )
    _filters = {"default", "escape", "e", "length", "lower", "upper", "trim"}

    def generic_visit(self, node: nodes.Node, *args: Any, **kwargs: Any) -> None:
        if isinstance(node, self._forbidden):
            raise AppointmentLetterRenderError(
                "The approved template contains an unsupported Jinja construct."
            )
        if isinstance(node, nodes.Filter) and node.name not in self._filters:
            raise AppointmentLetterRenderError(
                "The approved template contains an unsupported Jinja filter."
            )
        super().generic_visit(node, *args, **kwargs)


class _ApprovedTemplateResourceGuard(HTMLParser):
    _FORBIDDEN_TAGS = {
        "audio",
        "base",
        "embed",
        "form",
        "iframe",
        "link",
        "object",
        "script",
        "source",
        "svg",
        "video",
    }
    _URI_ATTRIBUTES = {
        "action",
        "background",
        "data",
        "formaction",
        "href",
        "poster",
        "srcset",
        "xlink:href",
    }

    def __init__(self, logo: Optional[str] = None, source: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self._inside_style = False
        self._logo = logo
        self._source = source

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag in self._FORBIDDEN_TAGS:
            raise AppointmentLetterRenderError(
                "The approved template contains an unsupported active or external resource."
            )
        if tag == "style":
            self._inside_style = True
        for raw_name, value in attrs:
            name = raw_name.lower()
            attribute_value = (value or "").strip()
            if name.startswith("on"):
                raise AppointmentLetterRenderError(
                    "The approved template cannot contain event-handler attributes."
                )
            if name == "src":
                if (
                    self._source
                    and attribute_value in _COMPANY_LOGO_PLACEHOLDERS
                ) or (
                    not self._source
                    and self._logo
                    and attribute_value == self._logo
                    and _DATA_IMAGE_PATTERN.fullmatch(attribute_value)
                ):
                    continue
                raise AppointmentLetterRenderError(
                    "Template images must use the company logo helper or an embedded local image."
                )
            if name in self._URI_ATTRIBUTES:
                raise AppointmentLetterRenderError(
                    "The approved template cannot load or link to external resources."
                )
            if "{{" in attribute_value or "{%" in attribute_value:
                raise AppointmentLetterRenderError(
                    "Template expressions are only supported in text content and the company logo source."
                )
            if name == "style" and _CSS_RESOURCE_PATTERN.search(attribute_value):
                raise AppointmentLetterRenderError(
                    "The approved template cannot reference external CSS resources."
                )
            if tag == "meta" and name == "http-equiv":
                raise AppointmentLetterRenderError(
                    "The approved template cannot contain a refresh directive."
                )

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "style":
            self._inside_style = False

    def handle_data(self, data: str) -> None:
        if self._inside_style and (
            _CSS_RESOURCE_PATTERN.search(data) or "{{" in data or "{%" in data
        ):
            raise AppointmentLetterRenderError(
                "Template styles cannot load resources or use dynamic expressions."
            )


def _first_value(source: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = source.get(key)
        if value is not None and value != "":
            return value
    return None


def _display(value: Any, default: str = NOT_PROVIDED) -> str:
    if value is None or value == "":
        return default
    if isinstance(value, (date, datetime)):
        return value.strftime("%d %B %Y")
    if isinstance(value, Mapping):
        value = _first_value(value, "name", "full_name", "label", "value")
        if value is None:
            return default
    return str(value)


def _amount(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            return str(value)
        if amount.is_finite():
            return format(amount, ",f")
    return str(value)


def _component_rows(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []

    rows = []
    for component in value:
        if not isinstance(component, Mapping):
            continue
        name = _first_value(
            component, "name", "component_name", "label", "code", "component_code"
        )
        amount = _first_value(component, "amount", "value", "resolved_amount")
        formatted_amount = _amount(amount)
        if name is not None and formatted_amount is not None:
            rows.append({"name": str(name), "amount": formatted_amount})
    return rows


def _terms(value: Any) -> list[str]:
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if not isinstance(value, Sequence) or isinstance(value, (bytes, bytearray)):
        return []

    rendered = []
    for term in value:
        if isinstance(term, str):
            if term.strip():
                rendered.append(term)
        elif isinstance(term, Mapping):
            title = _first_value(term, "title", "name")
            text = _first_value(term, "text", "content", "description")
            if title is not None and text is not None:
                rendered.append(f"{title}: {text}")
            elif title is not None or text is not None:
                rendered.append(str(title if title is not None else text))
    return rendered


def _date_text(value: Any) -> str:
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value)
        except ValueError:
            return _display(value)
    return _display(value)


def _rows(value: Any) -> list[dict[str, Optional[str]]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [
        {"name": str(row["name"]), "monthly": _amount(row.get("monthly")), "annual": _amount(row.get("annual"))}
        for row in value if isinstance(row, Mapping) and row.get("name")
    ]


def _template_context(
    employee_snapshot: Mapping[str, Any],
    compensation_snapshot: Mapping[str, Any],
    terms_snapshot: Mapping[str, Any],
    settings: PayslipSettings,
) -> dict[str, Any]:
    monthly_total = _amount(compensation_snapshot.get("monthly_total"))
    annual_total = _amount(compensation_snapshot.get("annual_total"))
    monthly_components = _component_rows(compensation_snapshot.get("monthly_components"))
    annual_components = _component_rows(compensation_snapshot.get("annual_components"))

    work_location = _first_value(terms_snapshot, "work_location")
    if work_location is None:
        work_location = _first_value(employee_snapshot, "work_location")

    compensation_available = any(
        (monthly_total, annual_total, monthly_components, annual_components)
    )
    return {
        "company": {
            "name": _display(getattr(settings, "company_name", None)),
            "address": _display(getattr(settings, "company_address", None), ""),
            "cin": _display(getattr(settings, "company_cin", None), ""),
            "gstin": _display(getattr(settings, "company_gstin", None), ""),
            "logo": logo_data_uri(settings),
        },
        "issue_date": _date_text(_first_value(terms_snapshot, "issue_date")),
        "employee": {
            "name": _display(
                _first_value(employee_snapshot, "name", "full_name", "employee_name")
            ),
            "code": _display(
                _first_value(employee_snapshot, "employee_code", "code")
            ),
            "designation": _display(employee_snapshot.get("designation")),
            "department": _display(employee_snapshot.get("department")),
            "joining_date": _date_text(
                _first_value(employee_snapshot, "joining_date", "date_of_joining")
            ),
            "work_location": _display(work_location),
            "employment_type": _display(employee_snapshot.get("employment_type")),
            "reporting_manager": _display(
                _first_value(
                    employee_snapshot, "reporting_manager", "reporting_manager_name"
                )
            ),
            "personal_email": _display(employee_snapshot.get("personal_email"), ""),
            "work_email": _display(employee_snapshot.get("work_email"), ""),
            "address": _display(employee_snapshot.get("address"), ""),
            "father_spouse_name": _display(employee_snapshot.get("father_spouse_name"), ""),
        },
        "compensation": {
            "available": compensation_available,
            "currency": _display(compensation_snapshot.get("currency"), ""),
            "monthly_total": monthly_total,
            "annual_total": annual_total,
            "monthly_components": monthly_components,
            "annual_components": annual_components,
            "structured": compensation_snapshot.get("structure_version") == 1,
            "earnings": _rows(compensation_snapshot.get("earnings")),
            "employer_contributions": _rows(compensation_snapshot.get("employer_contributions")),
            "employee_deductions": _rows(compensation_snapshot.get("employee_deductions")),
            "gross_monthly": _amount(compensation_snapshot.get("gross_monthly")),
            "gross_annual": _amount(compensation_snapshot.get("gross_annual")),
            "ctc_policy": _display(compensation_snapshot.get("ctc_policy"), ""),
        },
        "probation_period": _display(
            _first_value(terms_snapshot, "probation_period"), ""
        ),
        "notice_period": _display(_first_value(terms_snapshot, "notice_period"), ""),
        "working_hours": _display(_first_value(terms_snapshot, "working_hours"), ""),
        "other_conditions": _terms(_first_value(terms_snapshot, "other_conditions")),
        "terms": _terms(
            _first_value(terms_snapshot, "terms_and_conditions", "terms")
        ),
        "signatory_name": _display(
            _first_value(
                terms_snapshot,
                "authorized_signatory_name",
                "signatory_name",
            )
        ),
        "signatory_title": _display(
            _first_value(
                terms_snapshot,
                "authorized_signatory_title",
                "signatory_title",
            )
        ),
    }


def render_appointment_letter_pdf(
    employee_snapshot: Mapping[str, Any],
    compensation_snapshot: Mapping[str, Any],
    terms_snapshot: Mapping[str, Any],
    settings: PayslipSettings,
) -> bytes:
    """Render already-prepared snapshots; this function never reads or alters payroll data.

    Compensation snapshots may contain ``currency``, ``monthly_total``,
    ``annual_total``, ``monthly_components`` and ``annual_components``.
    Component entries use a display name and an already-resolved ``amount``.
    """
    context = _template_context(
        employee_snapshot, compensation_snapshot, terms_snapshot, settings
    )
    html = _env.get_template("appointment_letter.html").render(**context)
    try:
        return html_to_pdf(html)
    except PayslipRenderError as exc:
        raise AppointmentLetterRenderError(
            "The appointment letter PDF could not be generated."
        ) from exc


def _render_approved_template(template_content: str, context: dict[str, Any]) -> str:
    try:
        parsed = _approved_template_env.parse(template_content)
        _TemplateSyntaxGuard().visit(parsed)
        guard = _ApprovedTemplateResourceGuard()
        guard.feed(template_content)
        guard.close()
        html = _approved_template_env.from_string(template_content).render(**context)
        rendered_guard = _ApprovedTemplateResourceGuard(
            logo=context["company"]["logo"], source=False
        )
        rendered_guard.feed(html)
        rendered_guard.close()
        return html
    except TemplateError as exc:
        raise AppointmentLetterRenderError(
            "The approved Appointment Letter template could not be rendered."
        ) from exc


def render_template_preview_pdf(
    template_content: str,
    employee_snapshot: Mapping[str, Any],
    compensation_snapshot: Mapping[str, Any],
    terms_snapshot: Mapping[str, Any],
    settings: PayslipSettings,
) -> bytes:
    """Render an approved template with unsaved form values; nothing is stored or approved."""
    context = _template_context(employee_snapshot, compensation_snapshot, terms_snapshot, settings)
    html = _render_approved_template(template_content, context)
    try:
        policy = ResourceAccessPolicy.server(base_dir=None, allow_remote=False)
        with use_policy(policy):
            return html_to_pdf(html)
    except PayslipRenderError as exc:
        raise AppointmentLetterRenderError(
            "The appointment letter PDF could not be generated."
        ) from exc


def render_appointment_letter_version_pdf(
    db: Session,
    version: AppointmentLetterVersion,
    settings: PayslipSettings,
) -> bytes:
    """Render a DRAFT version's immutable template snapshot to preview bytes."""
    if version.status != LETTER_DRAFT:
        raise AppointmentLetterRenderError(
            "Only a draft Appointment Letter version can generate or regenerate a PDF."
        )
    if version.source_type != SOURCE_TEMPLATE:
        raise AppointmentLetterRenderError(
            "Only template-based Appointment Letter versions can be rendered."
        )
    verify_template_snapshot(db, version)
    content = version.template_content_snapshot
    expected_hash = version.template_content_sha256
    if (
        not isinstance(content, str)
        or not content.strip()
        or not isinstance(expected_hash, str)
        or not hmac.compare_digest(
            hashlib.sha256(content.encode("utf-8")).hexdigest(), expected_hash
        )
    ):
        raise AppointmentLetterRenderError(
            "The Appointment Letter template snapshot is missing or has an invalid SHA-256 hash."
        )

    context = _template_context(
        version.employee_details_snapshot or {},
        version.compensation_snapshot or {},
        version.employment_terms_snapshot or {},
        settings,
    )
    html = _render_approved_template(content, context)
    try:
        policy = ResourceAccessPolicy.server(base_dir=None, allow_remote=False)
        with use_policy(policy):
            return html_to_pdf(html)
    except PayslipRenderError as exc:
        raise AppointmentLetterRenderError(
            "The appointment letter PDF could not be generated."
        ) from exc
