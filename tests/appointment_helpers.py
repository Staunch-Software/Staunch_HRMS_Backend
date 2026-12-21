from datetime import date

from app.models.employee import Employee
from app.models.org import Department, Designation, WorkLocation

FULL_TERMS = {
    "issue_date": "2025-05-20",
    "probation_period": "6 months",
    "notice_period": "60 days",
    "authorized_signatory_name": "A Signer",
    "authorized_signatory_title": "HR Head",
    "terms_and_conditions": ["Synthetic terms"],
}

FULL_COMPENSATION = {
    "currency": "INR", "basic": "40000", "hra": "16000",
    "special_allowance": "10000", "other_allowances": "4000",
}


def complete_employee(db, code, first_name="Employee", **overrides):
    """An Employee Master record with every field an Appointment Letter needs."""
    department = db.query(Department).filter_by(code="ENG-T").first()
    if department is None:
        department = Department(name="Engineering", code="ENG-T")
        db.add(department)
        db.flush()
    designation = db.query(Designation).filter_by(name="Software Engineer").first()
    if designation is None:
        designation = Designation(name="Software Engineer")
        db.add(designation)
    location = db.query(WorkLocation).filter_by(name="Bengaluru").first()
    if location is None:
        location = WorkLocation(name="Bengaluru")
        db.add(location)
    db.flush()
    values = dict(
        employee_code=code, first_name=first_name, department_id=department.id,
        designation_id=designation.id, work_location_id=location.id,
        employment_type="Full-time", date_of_joining=date(2025, 6, 2),
    )
    values.update(overrides)
    employee = Employee(**values)
    db.add(employee)
    db.flush()
    return employee
