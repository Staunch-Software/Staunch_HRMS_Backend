"""In-app notifications for flagged mobile punches and HR's decision."""
from app.models.notification import Notification
from app.services.attendance import mobile
from tests.leave_helpers import make_user
from tests.test_mobile_attendance import _item, _setup, _submit


def _inbox(db, user):
    return db.query(Notification).filter(Notification.user_id == user.id).order_by(Notification.id).all()


def test_flagged_punch_notifies_employee_and_hr_and_decision_notifies_employee(db_session):
    employee, _ = _setup(db_session)
    login = make_user(db_session, "asha", employee)
    hr = make_user(db_session, "hr2", role="HR")
    punch = _submit(db_session, employee, _item(is_mock=True)).punch
    assert punch.status == "FLAGGED"

    [mine] = _inbox(db_session, login)
    assert mine.type == "MOBILE_PUNCH_FLAGGED" and mine.link == "/portal/attendance"
    assert mine.title == "Your check-in at 09:30 is waiting for HR review"
    assert "waiting for HR review: Mock location detected on the phone" in mine.message
    [for_hr] = _inbox(db_session, hr)
    assert for_hr.type == "MOBILE_PUNCH_FLAGGED" and "STEMP0101" in for_hr.title
    assert for_hr.link == "/app/attendance/mobile-punches"

    mobile.approve(db_session, punch, "hr2", "Checked CCTV")
    approved = _inbox(db_session, login)[-1]
    assert approved.type == "MOBILE_PUNCH_APPROVED" and "approved" in approved.title
    assert "Note: Checked CCTV" in approved.message

    mobile.reject(db_session, punch, "hr2", None)
    rejected = _inbox(db_session, login)[-1]
    assert rejected.type == "MOBILE_PUNCH_REJECTED" and "rejected" in rejected.title
    assert len(_inbox(db_session, hr)) == 1


def test_accepted_punch_notifies_nobody(db_session):
    employee, _ = _setup(db_session)
    login = make_user(db_session, "asha", employee)
    hr = make_user(db_session, "hr2", role="HR")
    assert _submit(db_session, employee, _item()).punch.status == "ACCEPTED"
    assert _inbox(db_session, login) == [] and _inbox(db_session, hr) == []
