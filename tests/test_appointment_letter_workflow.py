import pytest
from sqlalchemy import select, update

from app.core.crypto import encrypt_bytes
from app.models.appointment_letter import (
    AppointmentLetter,
    AppointmentLetterEvent,
    AppointmentLetterVersion,
)
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.user import AdminUser
from app.services.appointment_letter import storage, workflow
from app.services.appointment_letter.preview import preview_draft_pdf, submit_previewed_draft

PDF = b"%PDF-1.7\nsynthetic appointment\n%%EOF"


@pytest.fixture
def submitted(db_session, seeded_admin, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    employee = Employee(employee_code="WF-EMP", first_name="Employee")
    manager = Employee(employee_code="WF-MAN", first_name="Manager")
    db_session.add_all([employee, manager])
    db_session.flush()
    manager_user = AdminUser(
        username="wf-manager", hashed_password="synthetic", role="EMPLOYEE",
        employee_id=manager.id, is_active=True,
    )
    employee_user = AdminUser(
        username="wf-employee", hashed_password="synthetic", role="EMPLOYEE",
        employee_id=employee.id, is_active=True,
    )
    db_session.add_all([manager_user, employee_user])
    letter = AppointmentLetter(employee_id=employee.id)
    db_session.add(letter)
    db_session.flush()
    version = AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, status="DRAFT", source_type="UPLOAD",
        employee_details_snapshot={}, compensation_snapshot={}, employment_terms_snapshot={},
    )
    db_session.add(version)
    db_session.flush()
    storage.store_appointment_letter_pdf(db_session, version.id, PDF, "letter.pdf")
    db_session.commit()
    preview = preview_draft_pdf(db_session, version.id, seeded_admin)
    submit_previewed_draft(db_session, version.id, seeded_admin, manager.id, preview.token)
    db_session.commit()
    return version, manager_user, employee_user


def test_decisions_publish_and_retry_notify_once(db_session, seeded_admin, submitted):
    version, manager, employee = submitted
    workflow.manager_decision(db_session, version.id, manager, True)
    workflow.hr_decision(db_session, version.id, seeded_admin, True)
    workflow.publish(db_session, version.id, seeded_admin)
    db_session.commit()
    workflow.publish(db_session, version.id, seeded_admin)
    db_session.commit()

    assert version.status == "PUBLISHED"
    assert version.manager_action_by_name_snapshot == manager.username
    assert version.hr_action_by_name_snapshot == seeded_admin.username
    assert version.published_by_name_snapshot == seeded_admin.username
    notices = db_session.execute(select(Notification).where(
        Notification.type == "APPOINTMENT_LETTER_PUBLISHED"
    )).scalars().all()
    assert len(notices) == 1
    assert notices[0].user_id == employee.id
    actions = db_session.execute(select(AppointmentLetterEvent.action).where(
        AppointmentLetterEvent.version_id == version.id
    )).scalars().all()
    assert actions == ["SUBMITTED", "MANAGER_APPROVED", "HR_APPROVED", "PUBLISHED"]


@pytest.mark.parametrize("stage", ["manager", "hr"])
def test_rejection_requires_reason_and_records_it(db_session, seeded_admin, submitted, stage):
    version, manager, _ = submitted
    if stage == "hr":
        workflow.manager_decision(db_session, version.id, manager, True)
        actor, decide = seeded_admin, workflow.hr_decision
    else:
        actor, decide = manager, workflow.manager_decision
    with pytest.raises(workflow.AppointmentLetterWorkflowError, match="reason"):
        decide(db_session, version.id, actor, False, "  ")
    decide(db_session, version.id, actor, False, "Correction needed")
    db_session.commit()
    assert version.status == "REJECTED"
    assert (version.hr_comment if stage == "hr" else version.manager_comment) == "Correction needed"


def test_other_employee_cannot_decide_and_employee_cannot_publish(db_session, submitted):
    version, _, employee = submitted
    with pytest.raises(workflow.AppointmentLetterWorkflowError, match="not assigned"):
        workflow.manager_decision(db_session, version.id, employee, True)
    with pytest.raises(workflow.AppointmentLetterWorkflowError, match="HR access"):
        workflow.publish(db_session, version.id, employee)
    assert version.status == "PENDING_MANAGER"


@pytest.mark.parametrize("approve", [True, False])
def test_legacy_self_assigned_manager_cannot_decide(db_session, submitted, approve):
    version, _, employee = submitted
    db_session.execute(update(AppointmentLetterVersion).where(
        AppointmentLetterVersion.id == version.id
    ).values(assigned_manager_employee_id=employee.employee_id))
    db_session.commit()
    with pytest.raises(workflow.AppointmentLetterWorkflowError, match="own Appointment Letter"):
        workflow.manager_decision(db_session, version.id, employee, approve, "reason")
    assert version.status == "PENDING_MANAGER"


@pytest.mark.parametrize("stage", ["manager", "hr", "publication"])
def test_changed_pdf_cannot_advance(db_session, seeded_admin, submitted, tmp_path, stage):
    version, manager, _ = submitted
    if stage in ("hr", "publication"):
        workflow.manager_decision(db_session, version.id, manager, True)
        db_session.commit()
    if stage == "publication":
        workflow.hr_decision(db_session, version.id, seeded_admin, True)
        db_session.commit()
    (tmp_path / version.pdf_storage_key).write_bytes(encrypt_bytes(PDF.replace(b"synthetic", b"modified!")))
    with pytest.raises(storage.AppointmentLetterStorageError, match="checksum"):
        if stage == "manager":
            workflow.manager_decision(db_session, version.id, manager, True)
        elif stage == "hr":
            workflow.hr_decision(db_session, version.id, seeded_admin, True)
        else:
            workflow.publish(db_session, version.id, seeded_admin)


def test_quarantined_pending_version_can_be_rejected(db_session, submitted):
    version, manager, _ = submitted
    db_session.execute(update(AppointmentLetterVersion).where(
        AppointmentLetterVersion.id == version.id
    ).values(pdf_snapshot_sha256=None))
    db_session.commit()
    workflow.manager_decision(db_session, version.id, manager, False, "Recreate missing evidence")
    db_session.commit()
    assert version.status == "REJECTED"


def test_publication_rolls_back_with_notification_and_audit(db_session, seeded_admin, submitted):
    version, manager, _ = submitted
    workflow.manager_decision(db_session, version.id, manager, True)
    workflow.hr_decision(db_session, version.id, seeded_admin, True)
    db_session.commit()
    workflow.publish(db_session, version.id, seeded_admin)
    db_session.rollback()
    assert db_session.get(AppointmentLetterVersion, version.id).status == "APPROVED"
    assert not db_session.execute(select(Notification.id).where(
        Notification.type == "APPOINTMENT_LETTER_PUBLISHED"
    )).all()
    assert not db_session.execute(select(AppointmentLetterEvent.id).where(
        AppointmentLetterEvent.action == "PUBLISHED"
    )).all()


def test_publication_requires_active_employee_login(db_session, seeded_admin, submitted):
    version, manager, employee = submitted
    workflow.manager_decision(db_session, version.id, manager, True)
    workflow.hr_decision(db_session, version.id, seeded_admin, True)
    employee.is_active = False
    db_session.commit()
    with pytest.raises(workflow.AppointmentLetterWorkflowError, match="active login"):
        workflow.publish(db_session, version.id, seeded_admin)
    assert version.status == "APPROVED"
