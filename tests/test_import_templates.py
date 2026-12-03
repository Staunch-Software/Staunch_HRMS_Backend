"""Downloadable templates for the employee master and holiday imports: every
heading is one the importer reads, and a filled-in template imports."""
from io import BytesIO

from openpyxl import load_workbook

from app.services.employee_import.template import GUIDE, build_master_template, columns
from app.services.employee_import.workbook import match_header, read_master_workbook
from tests.leave_helpers import API, make_location

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _save(workbook) -> bytes:
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def test_master_template_headings_are_all_read():
    workbook = load_workbook(BytesIO(build_master_template()))
    assert workbook.sheetnames == ["Employee Master", "Instructions"]
    headings = [c.value for c in workbook["Employee Master"][1]]
    assert [match_header(h) for h in headings] == [field for field, _ in columns()]
    assert set(GUIDE) == {field for field, _ in columns()}
    assert workbook["Employee Master"].max_row == 1


def test_master_template_as_is_imports_nothing():
    parsed = read_master_workbook(build_master_template())
    assert parsed.sheets_used == ["Employee Master"] and parsed.records == []


def test_master_template_download_and_upload(client):
    response = client.get(f"{API}/employees/import/master/template")
    assert response.status_code == 200
    assert "employee_master_template.xlsx" in response.headers["content-disposition"]
    workbook = load_workbook(BytesIO(response.content))
    sheet = workbook["Employee Master"]
    headings = [c.value for c in sheet[1]]
    row = [None] * len(headings)
    row[headings.index("Employee ID")] = "STEMP0999"
    row[headings.index("Employee Name")] = "Arun Kumar"
    row[headings.index("Date of Joining")] = "01-04-2024"
    sheet.append(row)
    preview = client.post(f"{API}/employees/import/master/preview",
                          files={"file": ("master.xlsx", _save(workbook), XLSX)})
    assert preview.status_code == 200, preview.text
    assert preview.json()["summary"]["new"] == 1


def test_holiday_template_download_and_upload(client, db_session):
    make_location(db_session, "Chennai")
    response = client.get(f"{API}/attendance-settings/holidays/template", params={"year": 2027})
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content))
    assert [c.value for c in workbook["Holidays"][1]] == ["Date", "Holiday Name", "Location"]
    assert any("Chennai" in (r[0] or "") for r in workbook["Instructions"].iter_rows(values_only=True))
    workbook["Holidays"].append(["26-01-2027", "Republic Day", "All"])
    workbook["Holidays"].append(["15-01-2027", "Pongal", "Chennai"])
    result = client.post(f"{API}/attendance-settings/holidays/import",
                         files={"file": ("holidays.xlsx", _save(workbook), XLSX)})
    assert result.status_code == 200, result.text
    assert result.json()["created"] == 2 and result.json()["errors"] == []
