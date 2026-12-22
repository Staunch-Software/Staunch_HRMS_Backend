"""PostgreSQL-only checks; run solely against a freshly provisioned test cluster."""

import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models.appointment_letter import (
    AppointmentLetter,
    AppointmentLetterEvent,
    AppointmentLetterTemplate,
    AppointmentLetterVersion,
)
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.user import AdminUser
from app.services.appointment_letter import storage, workflow
from app.services.appointment_letter.preview import preview_draft_pdf, submit_previewed_draft
from app.services.appointment_letter.version_service import create_draft_version


@pytest.fixture
def pg_session():
    url = os.environ.get("APPOINTMENT_LETTER_DISPOSABLE_URL")
    expected_data_dir = os.environ.get("APPOINTMENT_LETTER_DISPOSABLE_DATA_DIR")
    if not url or not expected_data_dir:
        pytest.skip("A newly provisioned disposable PostgreSQL cluster is required")
    parsed = make_url(url)
    if (
        parsed.get_backend_name() != "postgresql"
        or parsed.host != "127.0.0.1"
        or parsed.database != "appointment_disposable_test"
        or parsed.username != "appointment_test"
        or parsed.port is None
        or parsed.port == 5432
    ):
        pytest.fail("Refusing an unexpected PostgreSQL test connection")
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            data_dir, database, user = connection.execute(text(
                "SELECT current_setting('data_directory'), current_database(), current_user"
            )).one()
            if (
                Path(data_dir).resolve() != Path(expected_data_dir).resolve()
                or database != "appointment_disposable_test"
                or user != "appointment_test"
            ):
                pytest.fail("Refusing an unexpected PostgreSQL cluster identity")
            transaction = connection.begin_nested()
            with Session(bind=connection) as session:
                try:
                    yield session
                finally:
                    session.close()
                    transaction.rollback()
    finally:
        engine.dispose()


def _records(db):
    actor = AdminUser(username="pg-actor", hashed_password="synthetic", is_active=True)
    employee = Employee(employee_code="PG-ACTOR-1", first_name="Synthetic")
    db.add_all([actor, employee])
    db.flush()
    letter = AppointmentLetter(employee_id=employee.id)
    db.add(letter)
    db.flush()
    version = AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, status="DRAFT", source_type="UPLOAD",
        employee_details_snapshot={}, compensation_snapshot={}, employment_terms_snapshot={},
    )
    db.add(version)
    db.flush()
    event = AppointmentLetterEvent(
        version_id=version.id, actor_user_id=actor.id, actor_username=actor.username,
        action="CREATED", to_status="DRAFT",
    )
    content = "<p>Example</p>"
    template = AppointmentLetterTemplate(
        template_code="PG-TEST", name="Synthetic", version_number=1,
        content=content, content_sha256=hashlib.sha256(content.encode()).hexdigest(),
        status="DRAFT",
    )
    db.add_all([event, template])
    db.flush()
    template.status = "APPROVED"
    template.approved_by_user_id = actor.id
    template.approved_by_username = actor.username
    template.approved_at = datetime.now(timezone.utc)
    db.flush()
    return actor, event, template


@pytest.mark.parametrize("kind", ["event", "template"])
def test_actor_id_cannot_be_cleared_directly(pg_session, kind):
    actor, event, template = _records(pg_session)
    table, row_id, column = (
        (AppointmentLetterEvent, event.id, "actor_user_id")
        if kind == "event"
        else (AppointmentLetterTemplate, template.id, "approved_by_user_id")
    )
    with pytest.raises(DBAPIError), pg_session.begin_nested():
        pg_session.execute(update(table).where(table.id == row_id).values({column: None}))
    assert pg_session.execute(select(getattr(table, column)).where(table.id == row_id)).scalar_one() == actor.id


def test_account_deletion_keeps_event_and_template_snapshots(pg_session):
    actor, event, template = _records(pg_session)
    actor_id, event_id, template_id = actor.id, event.id, template.id
    pg_session.execute(delete(AdminUser).where(AdminUser.id == actor_id))
    assert pg_session.execute(
        select(AppointmentLetterEvent.actor_user_id, AppointmentLetterEvent.actor_username)
        .where(AppointmentLetterEvent.id == event_id)
    ).one() == (None, "pg-actor")
    assert pg_session.execute(
        select(AppointmentLetterTemplate.approved_by_user_id, AppointmentLetterTemplate.approved_by_username)
        .where(AppointmentLetterTemplate.id == template_id)
    ).one() == (None, "pg-actor")


def test_event_rejects_forged_actor_snapshot(pg_session):
    actor, event, _ = _records(pg_session)
    with pytest.raises(DBAPIError), pg_session.begin_nested():
        pg_session.add(AppointmentLetterEvent(
            version_id=event.version_id, actor_user_id=actor.id,
            actor_username="forged", action="FORGED",
        ))
        pg_session.flush()


def test_template_rejects_forged_approver_snapshot(pg_session):
    actor = AdminUser(username="pg-real-approver", hashed_password="synthetic", is_active=True)
    content = "<p>Example</p>"
    template = AppointmentLetterTemplate(
        template_code="PG-FORGED", name="Synthetic", version_number=1,
        content=content, content_sha256=hashlib.sha256(content.encode()).hexdigest(),
        status="DRAFT",
    )
    pg_session.add_all([actor, template])
    pg_session.flush()
    with pytest.raises(DBAPIError), pg_session.begin_nested():
        pg_session.execute(update(AppointmentLetterTemplate).where(
            AppointmentLetterTemplate.id == template.id
        ).values(
            status="APPROVED", approved_by_user_id=actor.id,
            approved_by_username="forged", approved_at=datetime.now(timezone.utc),
        ))


def test_verified_workflow_and_correction_lineage(pg_session, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    employee = Employee(employee_code="PG-WF-EMP", first_name="Employee")
    manager = Employee(employee_code="PG-WF-MAN", first_name="Manager")
    hr = AdminUser(username="pg-wf-hr", hashed_password="synthetic", is_active=True, role="HR")
    pg_session.add_all([employee, manager, hr])
    pg_session.flush()
    employee_user = AdminUser(
        username="pg-wf-employee", hashed_password="synthetic", is_active=True,
        role="EMPLOYEE", employee_id=employee.id,
    )
    manager_user = AdminUser(
        username="pg-wf-manager", hashed_password="synthetic", is_active=True,
        role="EMPLOYEE", employee_id=manager.id,
    )
    letter = AppointmentLetter(employee_id=employee.id, created_by_user_id=hr.id)
    pg_session.add_all([employee_user, manager_user, letter])
    pg_session.flush()
    version = AppointmentLetterVersion(
        letter_id=letter.id, version_number=1, status="DRAFT", source_type="UPLOAD",
        employee_details_snapshot={}, compensation_snapshot={}, employment_terms_snapshot={},
        created_by_user_id=hr.id,
    )
    pg_session.add(version)
    pg_session.flush()
    with pytest.raises(DBAPIError), pg_session.begin_nested():
        pg_session.add(AppointmentLetterVersion(
            letter_id=letter.id, version_number=2, status="DRAFT", source_type="UPLOAD",
            employee_details_snapshot={}, compensation_snapshot={}, employment_terms_snapshot={},
        ))
        pg_session.flush()
    storage.store_appointment_letter_pdf(pg_session, version.id, b"%PDF-1.7\nsynthetic\n", "test.pdf")
    preview = preview_draft_pdf(pg_session, version.id, hr)
    submit_previewed_draft(pg_session, version.id, hr, manager.id, preview.token)
    workflow.manager_decision(pg_session, version.id, manager_user, True)
    workflow.hr_decision(pg_session, version.id, hr, True)
    workflow.publish(pg_session, version.id, hr)
    workflow.publish(pg_session, version.id, hr)
    assert version.status == "PUBLISHED"
    assert len(pg_session.execute(select(Notification.id).where(
        Notification.user_id == employee_user.id,
        Notification.type == "APPOINTMENT_LETTER_PUBLISHED",
    )).all()) == 1
    pg_session.execute(delete(AdminUser).where(AdminUser.id == hr.id))
    attribution = pg_session.execute(select(
        AppointmentLetterVersion.created_by_user_id,
        AppointmentLetterVersion.created_by_name_snapshot,
        AppointmentLetterVersion.hr_action_by_user_id,
        AppointmentLetterVersion.hr_action_by_name_snapshot,
        AppointmentLetterVersion.published_by_user_id,
        AppointmentLetterVersion.published_by_name_snapshot,
    ).where(AppointmentLetterVersion.id == version.id)).one()
    assert attribution == (None, "pg-wf-hr", None, "pg-wf-hr", None, "pg-wf-hr")


def _committed_draft(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    suffix = uuid4().hex[:12]
    with Session(engine) as db:
        employee = Employee(employee_code=f"RACE-E-{suffix}", first_name="Employee")
        manager = Employee(employee_code=f"RACE-M-{suffix}", first_name="Manager")
        hr = AdminUser(username=f"race-hr-{suffix}", hashed_password="synthetic", is_active=True, role="HR")
        db.add_all([employee, manager, hr])
        db.flush()
        manager_user = AdminUser(username=f"race-manager-{suffix}", hashed_password="synthetic",
                                 employee_id=manager.id, role="EMPLOYEE", is_active=True)
        letter = AppointmentLetter(employee_id=employee.id)
        db.add_all([manager_user, letter])
        db.flush()
        version = AppointmentLetterVersion(
            letter_id=letter.id, version_number=1, status="DRAFT", source_type="UPLOAD",
            employee_details_snapshot={}, compensation_snapshot={}, employment_terms_snapshot={},
        )
        db.add(version)
        db.flush()
        storage.store_appointment_letter_pdf(db, version.id, b"%PDF-1.7\nsynthetic\n", "test.pdf")
        ids = (letter.id, version.id, hr.id, manager.id, manager_user.id)
        db.commit()
        return ids


@pytest.mark.parametrize("isolation", ["READ COMMITTED", "REPEATABLE READ"])
def test_concurrent_correction_numbering_is_serialized(pg_session, monkeypatch, tmp_path, isolation):
    engine = pg_session.bind.engine
    letter_id, version_id, hr_id, manager_id, manager_user_id = _committed_draft(engine, tmp_path, monkeypatch)
    with Session(engine) as db:
        hr = db.get(AdminUser, hr_id)
        token = preview_draft_pdf(db, version_id, hr).token
        submit_previewed_draft(db, version_id, hr, manager_id, token)
        workflow.manager_decision(db, version_id, db.get(AdminUser, manager_user_id), False, "Correction")
        db.commit()

    barrier = Barrier(2)
    def create():
        with engine.connect().execution_options(isolation_level=isolation) as connection:
            with Session(connection) as db:
                try:
                    db.execute(text("SET LOCAL lock_timeout = '5s'"))
                    db.execute(select(AppointmentLetter.id).where(AppointmentLetter.id == letter_id)).one()
                    barrier.wait(timeout=10)
                    create_draft_version(db, AppointmentLetterVersion(
                        letter_id=letter_id, version_number=2, status="DRAFT", source_type="UPLOAD",
                        supersedes_version_id=version_id, employee_details_snapshot={},
                        compensation_snapshot={}, employment_terms_snapshot={},
                    ))
                    db.commit()
                    return "created"
                except (DBAPIError, ValueError):
                    db.rollback()
                    return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    assert sorted(results) == ["created", "rejected"]
    with Session(engine) as db:
        assert db.query(AppointmentLetterVersion).filter_by(letter_id=letter_id, version_number=2).count() == 1


def test_preview_lock_blocks_replacement_and_stale_submission(pg_session, monkeypatch, tmp_path):
    engine = pg_session.bind.engine
    _, version_id, hr_id, manager_id, _ = _committed_draft(engine, tmp_path, monkeypatch)
    replacement_started, replacement_done = Event(), Event()
    def replace():
        with Session(engine) as db:
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            replacement_started.set()
            storage.replace_draft_appointment_letter_pdf(
                db, version_id, b"%PDF-1.7\nreplacement\n", "replacement.pdf"
            )
            db.commit()
            replacement_done.set()

    with Session(engine) as reader:
        hr = reader.get(AdminUser, hr_id)
        preview = preview_draft_pdf(reader, version_id, hr)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(replace)
            assert replacement_started.wait(5)
            assert not replacement_done.wait(0.5)
            reader.commit()
            future.result(timeout=10)
    with Session(engine) as db:
        with pytest.raises(storage.AppointmentLetterStorageError, match="stale"):
            submit_previewed_draft(db, version_id, db.get(AdminUser, hr_id), manager_id, preview.token)


def test_cleanup_waits_for_reader_and_preserves_referenced_pdf(pg_session, monkeypatch, tmp_path):
    engine = pg_session.bind.engine
    _, version_id, _, _, _ = _committed_draft(engine, tmp_path, monkeypatch)
    with Session(engine) as db:
        version = db.get(AppointmentLetterVersion, version_id)
        old_path = tmp_path / version.pdf_storage_key
        storage.replace_draft_appointment_letter_pdf(
            db, version_id, b"%PDF-1.7\nnew version\n", "replacement.pdf"
        )
        current_path = tmp_path / version.pdf_storage_key
        db.commit()
    old_time = time.time() - 2 * 24 * 60 * 60
    os.utime(old_path, (old_time, old_time))
    os.utime(current_path, (old_time, old_time))
    cleanup_started, cleanup_done = Event(), Event()
    def cleanup():
        with Session(engine) as db:
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            cleanup_started.set()
            removed = storage.reconcile_appointment_letter_orphans(db)
            db.commit()
            cleanup_done.set()
            return removed

    with Session(engine) as reader:
        version = reader.get(AppointmentLetterVersion, version_id)
        assert storage.read_appointment_letter_pdf(reader, version).startswith(b"%PDF-")
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(cleanup)
            assert cleanup_started.wait(5)
            assert not cleanup_done.wait(0.5)
            assert old_path.exists()
            reader.commit()
            assert future.result(timeout=10) == 1
    assert not old_path.exists()
    assert current_path.exists()


def test_concurrent_publication_notifies_once(pg_session, monkeypatch, tmp_path):
    engine = pg_session.bind.engine
    _, version_id, hr_id, manager_id, manager_user_id = _committed_draft(engine, tmp_path, monkeypatch)
    with Session(engine) as db:
        version = db.get(AppointmentLetterVersion, version_id)
        employee_user = AdminUser(
            username=f"published-{uuid4().hex[:12]}", hashed_password="synthetic",
            employee_id=version.letter.employee_id, role="EMPLOYEE", is_active=True,
        )
        db.add(employee_user)
        db.flush()
        employee_user_id = employee_user.id
        hr = db.get(AdminUser, hr_id)
        token = preview_draft_pdf(db, version_id, hr).token
        submit_previewed_draft(db, version_id, hr, manager_id, token)
        workflow.manager_decision(db, version_id, db.get(AdminUser, manager_user_id), True)
        workflow.hr_decision(db, version_id, hr, True)
        db.commit()
    barrier = Barrier(2)
    def publish():
        with Session(engine) as db:
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            barrier.wait(timeout=10)
            version = workflow.publish(db, version_id, db.get(AdminUser, hr_id))
            db.commit()
            return version.status
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: publish(), range(2))) == ["PUBLISHED", "PUBLISHED"]
    with Session(engine) as db:
        assert db.query(Notification).filter_by(
            user_id=employee_user_id, type="APPOINTMENT_LETTER_PUBLISHED"
        ).count() == 1


def test_workflow_http_endpoints_on_postgresql(pg_session, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.core.db import get_db
    from app.core.security import issue_token
    from app.main import app
    from tests.test_appointment_letter_api import test_appointment_workflow_api

    admin = AdminUser(username="pg-http-hr", hashed_password="synthetic", is_active=True, role="HR")
    pg_session.add(admin)
    pg_session.flush()

    def override_db():
        yield pg_session

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            client.headers["Authorization"] = f"Bearer {issue_token(admin)}"
            test_appointment_workflow_api(client, pg_session, admin, monkeypatch, tmp_path, "manager", False)
    finally:
        app.dependency_overrides.clear()


def test_upload_http_on_postgresql(pg_session, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.core.db import get_db
    from app.core.security import issue_token
    from app.main import app
    from tests.appointment_helpers import complete_employee
    from tests.test_appointment_letter_api import _pdf

    monkeypatch.setattr(storage, "APPOINTMENT_LETTER_STORAGE_DIR", tmp_path)
    hr = AdminUser(username="pg-upload-hr", hashed_password="synthetic", is_active=True, role="HR")
    pg_session.add(hr)
    manager = complete_employee(pg_session, "PG-UP-MGR", "Manager")
    employee = complete_employee(pg_session, "PG-UP-EMP", "Employee", reporting_manager_id=manager.id)
    pg_session.add(AdminUser(username="pg-upload-mgr", hashed_password="synthetic",
                             employee_id=manager.id, role="EMPLOYEE", is_active=True))
    pg_session.flush()

    def override_db():
        yield pg_session

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            client.headers["Authorization"] = f"Bearer {issue_token(hr)}"
            base = "/api/v1/appointment-letters"
            created = client.post(base, json={
                "employee_id": employee.id, "source_type": "UPLOAD",
                "compensation": {}, "terms": {},
            })
            assert created.status_code == 201, created.text
            version_id = created.json()["id"]
            uploaded = client.post(f"{base}/{version_id}/upload", files={
                "file": ("letter.pdf", _pdf(), "application/pdf"),
            })
            assert uploaded.status_code == 200, uploaded.text
            version = pg_session.get(AppointmentLetterVersion, version_id)
            assert (tmp_path / version.pdf_storage_key).read_bytes().startswith(b"enc:v1:")
            token = client.get(f"{base}/{version_id}/preview").json()["preview_token"]
            assert client.post(f"{base}/{version_id}/submit", json={
                "manager_employee_id": employee.id, "preview_token": token,
            }).status_code == 422
            submitted = client.post(f"{base}/{version_id}/submit", json={
                "manager_employee_id": manager.id, "preview_token": token,
            })
            assert submitted.status_code == 200, submitted.text
            assert client.post(f"{base}/{version_id}/upload", files={
                "file": ("letter.pdf", _pdf(), "application/pdf"),
            }).status_code == 409
    finally:
        app.dependency_overrides.clear()
