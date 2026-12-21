import io
from datetime import date
from decimal import Decimal

from pypdf import PdfReader

from app.models.payroll_settings import PayslipSettings
from app.services.appointment_letter import render_appointment_letter_pdf
from app.services.appointment_letter import render as appointment_render


def _settings():
    return PayslipSettings(
        company_name="Staunch & Company",
        company_address="10 Example Road\nChennai",
        company_cin="CIN-001",
        company_gstin="GST-001",
    )


def _snapshots():
    return (
        {
            "name": "Asha Kumar",
            "employee_code": "ST0100",
            "designation": "Software Engineer",
            "department": "Engineering",
            "joining_date": date(2026, 12, 1),
            "work_location": "Chennai",
            "employment_type": "Full-time",
            "reporting_manager": "Ravi Kumar",
        },
        {
            "currency": "INR",
            "monthly_total": Decimal("85000"),
            "annual_total": Decimal("1020000"),
            "monthly_components": [
                {"name": "Basic", "amount": Decimal("50000")},
                {"name": "Housing allowance", "amount": Decimal("35000")},
            ],
            "annual_components": [{"name": "Basic", "amount": Decimal("600000")}],
        },
        {
            "issue_date": date(2026, 11, 20),
            "probation_period": "Six months",
            "terms_and_conditions": ["Working hours are as agreed."],
            "authorized_signatory_name": "Meera Shah",
            "authorized_signatory_title": "Human Resources Director",
        },
    )


def test_render_appointment_letter_pdf_returns_valid_pdf():
    employee, compensation, terms = _snapshots()

    pdf = render_appointment_letter_pdf(employee, compensation, terms, _settings())

    assert pdf.startswith(b"%PDF")
    text = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages
    )
    assert "APPOINTMENT LETTER" in text
    assert "Asha Kumar" in text
    assert "ST0100" in text
    assert "1,020,000" in text
    assert "Working hours are as agreed." in text


def test_render_preserves_compensation_snapshot_precision():
    pdf = render_appointment_letter_pdf(
        {"name": "Asha Kumar"},
        {
            "currency": "INR",
            "monthly_total": Decimal("1234.56789"),
            "monthly_components": [
                {"name": "Precision component", "amount": Decimal("1.2300")}
            ],
        },
        {},
        _settings(),
    )
    text = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages
    )

    assert "1,234.56789" in text
    assert "1.2300" in text


def test_render_handles_missing_optional_snapshot_fields():
    pdf = render_appointment_letter_pdf(
        {"name": "Asha Kumar"},
        {},
        {},
        PayslipSettings(company_name="Staunch & Company"),
    )

    assert pdf.startswith(b"%PDF")
    text = "\n".join(
        page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages
    )
    assert "Asha Kumar" in text
    assert "Not provided" in text
    assert "None" not in text
    assert "Compensation" not in text


def test_legacy_template_renders_blank_probation_without_placeholder():
    employee, compensation, terms = _snapshots()
    terms["probation_period"] = None
    pdf = render_appointment_letter_pdf(employee, compensation, terms, _settings())
    text = " ".join(
        " ".join(page.extract_text().split()) for page in PdfReader(io.BytesIO(pdf)).pages
    )
    assert "Probation period Not provided" not in text
    assert "None" not in text


def test_render_long_terms_across_pages_keeps_signatures_readable():
    terms = [
        f"Term {number}: "
        + (
            "The employee shall comply with the applicable company policy "
            "and role requirements. "
            * 8
        )
        for number in range(1, 31)
    ]
    pdf = render_appointment_letter_pdf(
        {"name": "Asha Kumar", "employee_code": "ST0100"},
        {},
        {
            "terms_and_conditions": terms,
            "authorized_signatory_name": "Meera Shah",
            "authorized_signatory_title": "Director",
        },
        _settings(),
    )
    reader = PdfReader(io.BytesIO(pdf))
    page_text = [page.extract_text() or "" for page in reader.pages]
    all_text = "\n".join(page_text)

    assert len(reader.pages) > 1
    assert all(f"Term {number}:" in all_text for number in range(1, 31))
    assert "Employee acceptance" in page_text[-1]
    assert "Authorized signatory" in page_text[-1]
    assert "Meera Shah" in page_text[-1]
    assert "Date: ____________________" in page_text[-1]


def test_generated_pdf_contains_company_logo_from_existing_helper():
    pdf = render_appointment_letter_pdf(
        {"name": "Asha Kumar"}, {}, {}, _settings()
    )
    reader = PdfReader(io.BytesIO(pdf))
    embedded_images = [
        image for page in reader.pages for image in page.images
    ]

    assert any(image.data and image.image.format == "PNG" for image in embedded_images)


def test_renderer_escapes_snapshot_text_and_reuses_existing_helpers(monkeypatch):
    employee = {
        "name": '<script>alert("x")</script> & "quoted"',
        "employee_code": "ST<0100>",
        "department": '<img src="https://example.invalid/logo.png">',
    }
    terms = {"terms_and_conditions": ['<img src="https://example.invalid/image.png">']}
    captured = {}
    calls = []

    def fake_logo_data_uri(settings):
        calls.append("logo")
        return "data:image/png;base64,ZmFrZQ=="

    def fake_html_to_pdf(html):
        calls.append("pdf")
        captured["html"] = html
        return b"%PDF-test"

    monkeypatch.setattr(appointment_render, "logo_data_uri", fake_logo_data_uri)
    monkeypatch.setattr(appointment_render, "html_to_pdf", fake_html_to_pdf)

    result = render_appointment_letter_pdf(employee, {}, terms, _settings())

    assert result == b"%PDF-test"
    assert calls == ["logo", "pdf"]
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt; &amp; &#34;quoted&#34;" in captured["html"]
    assert "ST&lt;0100&gt;" in captured["html"]
    assert "<script>" not in captured["html"]
    assert "&lt;img src=&#34;https://example.invalid/logo.png&#34;&gt;" in captured["html"]
    assert '<img src="https://' not in captured["html"]
