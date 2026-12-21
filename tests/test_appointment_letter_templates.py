import hashlib
import io
from datetime import datetime, timezone

import pytest
from pypdf import PdfReader

from app.models.appointment_letter import (
    LETTER_DRAFT,
    SOURCE_TEMPLATE,
    TEMPLATE_APPROVED,
    AppointmentLetter,
    AppointmentLetterTemplate,
    AppointmentLetterVersion,
)
from app.models.employee import Employee
from app.models.payroll_settings import PayslipSettings
from app.models.user import AdminUser
from app.services.appointment_letter import render_appointment_letter_version_pdf
from app.services.appointment_letter import render as appointment_render
from app.services.appointment_letter import storage as appointment_storage
from app.services.appointment_letter.preview import generate_draft_pdf, preview_draft_pdf
from app.services.appointment_letter.storage import AppointmentLetterStorageError
from app.services.appointment_letter.render import AppointmentLetterRenderError
from app.services.appointment_letter.template_service import (
    AppointmentLetterTemplateError,
    snapshot_approved_template,
)


def _approved_template(db_session, content, status=TEMPLATE_APPROVED, content_sha256=None):
    template = AppointmentLetterTemplate(
        template_code="STANDARD",
        name="Standard appointment letter",
        version_number=3,
        content=content,
        content_sha256=content_sha256 or hashlib.sha256(content.encode("utf-8")).hexdigest(),
        status="DRAFT",
    )
    db_session.add(template)
    db_session.flush()
    if status != "DRAFT":
        approver = AdminUser(username="hr-approver", hashed_password="test-hash")
        db_session.add(approver)
        db_session.flush()
        template.status = TEMPLATE_APPROVED
        template.approved_by_user_id = approver.id
        template.approved_by_username = approver.username
        template.approved_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        db_session.flush()
        if status == "RETIRED":
            template.status = status
            db_session.flush()
    return template


def _draft_template_version(db_session, content, employee_name="Asha Kumar"):
    employee = Employee(employee_code="TPL-001", first_name="Asha")
    db_session.add(employee)
    db_session.flush()
    letter = AppointmentLetter(employee_id=employee.id)
    db_session.add(letter)
    db_session.flush()

    template = _approved_template(db_session, content)
    version = AppointmentLetterVersion(
        letter_id=letter.id,
        version_number=1,
        status=LETTER_DRAFT,
        source_type=SOURCE_TEMPLATE,
        employee_details_snapshot={"name": employee_name},
        compensation_snapshot={},
        employment_terms_snapshot={},
    )
    snapshot_approved_template(db_session, version, template.id)
    db_session.add(version)
    db_session.commit()
    return template, version


def test_approved_template_version_is_snapshotted_with_version_and_hash(db_session):
    content = "<html><body><h1>{{ employee.name }}</h1></body></html>"
    template, version = _draft_template_version(db_session, content)

    assert version.template_id == template.id
    assert version.template_version_number == 3
    assert version.template_content_snapshot == content
    assert version.template_content_sha256 == hashlib.sha256(
        content.encode("utf-8")
    ).hexdigest()


@pytest.mark.parametrize("status", ["DRAFT", "RETIRED"])
def test_unapproved_or_retired_template_cannot_be_selected(db_session, status):
    employee = Employee(employee_code=f"TPL-{status}", first_name="Asha")
    db_session.add(employee)
    db_session.flush()
    letter = AppointmentLetter(employee_id=employee.id)
    db_session.add(letter)
    db_session.flush()

    template = _approved_template(
        db_session, "<html><body>Letter</body></html>", status=status
    )
    version = AppointmentLetterVersion(
        letter_id=letter.id,
        version_number=1,
        status=LETTER_DRAFT,
        source_type=SOURCE_TEMPLATE,
        employee_details_snapshot={},
        compensation_snapshot={},
        employment_terms_snapshot={},
    )

    with pytest.raises(AppointmentLetterTemplateError, match="approved, non-retired"):
        snapshot_approved_template(db_session, version, template.id)


def test_template_hash_mismatch_cannot_be_snapshotted(db_session):
    employee = Employee(employee_code="TPL-HASH", first_name="Asha")
    db_session.add(employee)
    db_session.flush()
    letter = AppointmentLetter(employee_id=employee.id)
    db_session.add(letter)
    db_session.flush()
    template = _approved_template(
        db_session, "<html><body>Letter</body></html>", content_sha256="0" * 64
    )
    version = AppointmentLetterVersion(
        letter_id=letter.id,
        version_number=1,
        status=LETTER_DRAFT,
        source_type=SOURCE_TEMPLATE,
        employee_details_snapshot={},
        compensation_snapshot={},
        employment_terms_snapshot={},
    )

    with pytest.raises(AppointmentLetterTemplateError, match="does not match"):
        snapshot_approved_template(db_session, version, template.id)


def test_renderer_uses_version_snapshot_after_template_is_retired(db_session):
    template_content = (
        "<html><body><h1>{{ employee.name }}</h1><p>Approved wording</p></body></html>"
    )
    template, version = _draft_template_version(db_session, template_content)
    template.status = "RETIRED"
    db_session.commit()

    pdf = render_appointment_letter_version_pdf(
        db_session, version, PayslipSettings(company_name="Staunch & Company")
    )
    text = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages
    )

    assert pdf.startswith(b"%PDF")
    assert "Asha Kumar" in text
    assert "Approved wording" in text
    assert "Changed wording" not in text


def test_submitted_template_version_cannot_be_regenerated(db_session):
    _, version = _draft_template_version(
        db_session, "<html><body>Approved wording</body></html>"
    )
    version.status = "PENDING_MANAGER"

    with pytest.raises(AppointmentLetterRenderError, match="Only a draft"):
        render_appointment_letter_version_pdf(
            db_session, version, PayslipSettings(company_name="Staunch")
        )


def test_approved_template_text_is_escaped_and_external_resources_are_rejected(
    db_session, monkeypatch
):
    template, version = _draft_template_version(
        db_session,
        "<html><body><p>{{ employee.name }}</p></body></html>",
        employee_name='<img src="https://example.invalid/x.png">',
    )
    captured = {}
    monkeypatch.setattr(
        appointment_render,
        "html_to_pdf",
        lambda html: captured.setdefault("html", html) and b"%PDF-test",
    )

    result = render_appointment_letter_version_pdf(
        db_session, version, PayslipSettings(company_name="Staunch")
    )

    assert result == b"%PDF-test"
    assert "&lt;img src=&#34;https://example.invalid/x.png&#34;&gt;" in captured["html"]
    assert '<img src="https://' not in captured["html"]

    with pytest.raises(AppointmentLetterRenderError, match="Template images"):
        appointment_render._render_approved_template(
            '<html><body><img src="https://example.invalid/x.png"></body></html>',
            {"company": {"logo": ""}},
        )


@pytest.mark.parametrize(
    "content",
    [
        "{% autoescape false %}{{ employee.name }}{% endautoescape %}",
        "{{ employee.name|safe }}",
        "{{ range(3) }}",
        '<img src="file:///C:/secret.png">',
        '<style>@import "https://example.invalid/a.css";</style>',
    ],
)
def test_unsafe_template_constructs_are_rejected_without_fetching(content, monkeypatch):
    def no_pdf(*args, **kwargs):
        raise AssertionError("Unsafe HTML reached PDF conversion")

    monkeypatch.setattr(appointment_render, "html_to_pdf", no_pdf)
    with pytest.raises(AppointmentLetterRenderError):
        appointment_render._render_approved_template(
            content,
            {"company": {"logo": ""}, "employee": {"name": "<b>untrusted</b>"}},
        )


def test_forged_snapshot_hash_does_not_establish_provenance(db_session):
    _, version = _draft_template_version(
        db_session, "<html><body>Approved</body></html>"
    )
    version.template_content_snapshot = "<html><body>Forged</body></html>"
    version.template_content_sha256 = hashlib.sha256(
        version.template_content_snapshot.encode("utf-8")
    ).hexdigest()
    with pytest.raises(AppointmentLetterTemplateError, match="does not match"):
        render_appointment_letter_version_pdf(
            db_session, version, PayslipSettings(company_name="Staunch")
        )


def test_template_pdf_is_generated_and_previewed_from_approved_snapshot(
    db_session, seeded_admin, monkeypatch, tmp_path
):
    monkeypatch.setattr(appointment_storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    _, version = _draft_template_version(
        db_session,
        '<html><body><img src="{{ company.logo }}"/><p>{{ employee.name }}</p></body></html>',
    )
    generated = generate_draft_pdf(
        db_session, version.id, PayslipSettings(company_name="Staunch"), "letter.pdf"
    )
    db_session.commit()
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    reader = PdfReader(io.BytesIO(preview.pdf_bytes))
    assert preview.sha256 == generated.pdf_sha256
    assert "Asha Kumar" in "".join(page.extract_text() or "" for page in reader.pages)
    assert any(image.data for page in reader.pages for image in page.images)


def test_template_pdf_cannot_be_attached_as_arbitrary_bytes(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(appointment_storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    _, version = _draft_template_version(
        db_session, "<html><body>Approved</body></html>"
    )
    with pytest.raises(AppointmentLetterStorageError, match="approved snapshot"):
        appointment_storage.store_appointment_letter_pdf(
            db_session, version.id, b"%PDF-1.7\nfake", "letter.pdf"
        )


def test_template_regeneration_uses_new_key_and_preserves_old_file(
    db_session, seeded_admin, monkeypatch, tmp_path
):
    monkeypatch.setattr(appointment_storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    _, version = _draft_template_version(db_session, "<p>{{ employee.name }}</p>")
    settings = PayslipSettings(company_name="Staunch")
    generate_draft_pdf(db_session, version.id, settings, "letter.pdf")
    db_session.commit()
    old_preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    old_file = (tmp_path / old_preview.storage_key).read_bytes()

    generate_draft_pdf(db_session, version.id, settings, "letter.pdf")
    db_session.commit()
    new_preview = preview_draft_pdf(db_session, version.id, seeded_admin)

    assert new_preview.storage_key != old_preview.storage_key
    assert (tmp_path / old_preview.storage_key).read_bytes() == old_file
    assert new_preview.pdf_bytes.startswith(b"%PDF")


def test_rendered_html_is_rechecked_before_pdf_conversion(monkeypatch):
    class UnsafeCompiledTemplate:
        def render(self, **kwargs):
            return '<img src="https://example.invalid/untrusted.png">'

    monkeypatch.setattr(
        appointment_render._approved_template_env,
        "from_string",
        lambda source: UnsafeCompiledTemplate(),
    )
    with pytest.raises(AppointmentLetterRenderError, match="Template images"):
        appointment_render._render_approved_template(
            "<p>safe source</p>", {"company": {"logo": ""}}
        )


def test_pdf_conversion_uses_deny_remote_and_local_policy(db_session, monkeypatch):
    from xhtml2pdf.config.resources import active_policy

    _, version = _draft_template_version(db_session, "<p>Approved</p>")
    seen = {}

    def inspect_policy(html):
        policy = active_policy()
        seen["remote"] = policy.allow_remote
        seen["base"] = policy.base_dir
        return b"%PDF-test"

    monkeypatch.setattr(appointment_render, "html_to_pdf", inspect_policy)
    assert render_appointment_letter_version_pdf(
        db_session, version, PayslipSettings(company_name="Staunch")
    ) == b"%PDF-test"
    assert seen == {"remote": False, "base": None}
