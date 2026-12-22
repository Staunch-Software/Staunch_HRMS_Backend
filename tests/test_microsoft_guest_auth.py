"""Microsoft Entra B2B guest + Email OTP login (invitation and guest login).

Microsoft Graph and token validation are always mocked: these tests never
contact Microsoft and never send an invitation email.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

import app.api.v1.auth as auth_api
import app.services.microsoft_guest_invitations as invitation_service
import app.services.microsoft_guest_rate_limit as rate_limit
from app.core.security import hash_password
from app.models.employee import Employee
from app.models.microsoft_guest_attempt import MicrosoftGuestAttempt
from app.models.microsoft_guest_invitation import MicrosoftGuestInvitation
from app.models.user import ROLE_EMPLOYEE, AdminUser
from app.services.microsoft_graph import GraphOutcomeUnknown, MicrosoftGraphError
from tests.sign_in_helpers import enable_sign_in


@pytest.fixture(autouse=True)
def _sign_in_on(db_session):
    enable_sign_in(db_session)


API = "/api/v1"
GENERIC_MESSAGE = (
    "If the account is eligible, Microsoft invitation instructions "
    "will be sent to the registered email."
)
EMAIL = "asha.personal@gmail.com"
TENANT_ID = "11111111-1111-1111-1111-111111111111"
GUEST_OID = "33333333-3333-3333-3333-333333333333"
OTHER_OID = "44444444-4444-4444-4444-444444444444"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    # The rate limiter needs a real-looking secret; never use the .env value.
    monkeypatch.setattr(
        rate_limit, "settings", SimpleNamespace(JWT_SECRET_KEY="unit-test-secret-" + "x" * 32)
    )


class FakeGraph:
    """Stands in for create_guest_invitation; records calls, sends nothing."""

    def __init__(self, guest_oid=GUEST_OID, error=None, status="PendingAcceptance"):
        self.calls = []
        self.guest_oid = guest_oid
        self.error = error
        self.status = status

    def __call__(self, email, display_name):
        self.calls.append((email, display_name))
        if self.error:
            raise self.error
        return {
            "invitation_id": f"inv-{len(self.calls)}",
            "guest_object_id": self.guest_oid,
            "status": self.status,
            "email": email,
        }


@pytest.fixture()
def graph(monkeypatch):
    fake = FakeGraph()
    monkeypatch.setattr(invitation_service, "create_guest_invitation", fake)
    return fake


def make_employee(db, code="EMP1", email=EMAIL, status="Active", login=True,
                  login_active=True, must_change_password=True):
    employee = Employee(
        employee_code=code, first_name="Asha", last_name="K",
        personal_email=email, status=status,
    )
    db.add(employee)
    db.flush()
    user = None
    if login:
        user = AdminUser(
            username=code, hashed_password=hash_password("Temp1234x"),
            role=ROLE_EMPLOYEE, employee_id=employee.id, is_active=login_active,
            must_change_password=must_change_password,
        )
        db.add(user)
    db.commit()
    return employee, user


def invite(client, email=EMAIL):
    return client.post(f"{API}/auth/microsoft/guest-invitation", json={"email": email})


def invitations(db):
    db.expire_all()
    return db.query(MicrosoftGuestInvitation).order_by(MicrosoftGuestInvitation.id).all()


def minutes_ago(minutes):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


def seed_invitation(db, employee, user, *, email=EMAIL, status="PendingAcceptance",
                    guest_oid=None, invitation_id=None, attempt_state="Succeeded",
                    attempt_version=1, started_minutes_ago=0, invited_minutes_ago=None):
    """Insert an invitation row in a chosen state (no Graph, no HTTP)."""
    record = MicrosoftGuestInvitation(
        employee_id=employee.id, admin_user_id=user.id, email=email, status=status,
        guest_object_id=guest_oid, invitation_id=invitation_id,
        attempt_state=attempt_state, attempt_version=attempt_version,
        attempt_started_at=minutes_ago(started_minutes_ago),
        invited_at=minutes_ago(started_minutes_ago if invited_minutes_ago is None else invited_minutes_ago),
    )
    db.add(record)
    db.commit()
    return record


# --- invitation endpoint -----------------------------------------------------

def test_eligible_employee_gets_invitation(client, db_session, graph):
    employee, user = make_employee(db_session)

    response = invite(client)

    assert response.status_code == 202
    assert response.json()["message"] == GENERIC_MESSAGE
    assert graph.calls == [(EMAIL, "Asha K")]
    [record] = invitations(db_session)
    assert record.employee_id == employee.id
    assert record.admin_user_id == user.id
    assert record.guest_object_id == GUEST_OID
    assert record.invitation_id == "inv-1"
    assert record.status == "PendingAcceptance"


def test_email_match_is_case_and_space_insensitive(client, db_session, graph):
    make_employee(db_session, email="  Asha.Personal@Gmail.com ")
    invite(client, "ASHA.personal@gmail.com")
    assert len(graph.calls) == 1


@pytest.mark.parametrize("kwargs", [
    {"status": "Inactive"},
    {"login": False},
    {"login_active": False},
])
def test_ineligible_employee_is_not_invited_and_not_revealed(client, db_session, graph, kwargs):
    make_employee(db_session, **kwargs)

    response = invite(client)

    assert response.status_code == 202
    assert response.json()["message"] == GENERIC_MESSAGE
    assert graph.calls == []
    assert invitations(db_session) == []


def test_unknown_and_malformed_email_get_same_generic_response(client, db_session, graph):
    for email in ("nobody@example.com", "not-an-email"):
        response = invite(client, email)
        assert response.status_code == 202
        assert response.json()["message"] == GENERIC_MESSAGE
    assert graph.calls == []


def test_existing_microsoft_identity_is_not_replaced(client, db_session, graph):
    _, user = make_employee(db_session)
    user.microsoft_tenant_id = TENANT_ID
    user.microsoft_object_id = OTHER_OID
    db_session.commit()

    invite(client)

    assert graph.calls == []
    assert invitations(db_session) == []


def test_duplicate_pending_invitation_is_not_resent(client, db_session, graph):
    make_employee(db_session)
    invite(client)
    invite(client)

    assert len(graph.calls) == 1
    assert len(invitations(db_session)) == 1


def test_in_progress_creating_record_blocks_duplicates(client, db_session, graph):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, status="Creating",
                    attempt_state="Creating", attempt_version=1, started_minutes_ago=1)

    invite(client)

    assert graph.calls == []


def test_abandoned_creating_record_becomes_unknown_then_is_recovered(client, db_session, graph):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, status="Creating",
                    attempt_state="Creating", attempt_version=1, started_minutes_ago=6)

    invite(client)  # abandoned: outcome unknown, so nothing is sent yet
    [record] = invitations(db_session)
    assert graph.calls == []
    assert (record.attempt_state, record.status) == ("Unknown", "Unknown")

    record.attempt_started_at = minutes_ago(31)
    db_session.commit()
    invite(client)

    [record] = invitations(db_session)
    assert len(graph.calls) == 1
    assert record.status == "PendingAcceptance"
    assert record.attempt_state == "Succeeded"
    assert record.attempt_version == 2
    assert record.guest_object_id == GUEST_OID


def test_long_abandoned_creating_record_is_retried_immediately(client, db_session, graph):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, status="Creating",
                    attempt_state="Creating", attempt_version=1, started_minutes_ago=90)

    invite(client)

    assert len(graph.calls) == 1
    assert invitations(db_session)[0].status == "PendingAcceptance"


def test_old_pending_invitation_can_be_resent_on_same_record(client, db_session, graph):
    make_employee(db_session)
    invite(client)
    [record] = invitations(db_session)
    record.invited_at = datetime.now(timezone.utc) - invitation_service.RESEND_AFTER - timedelta(minutes=1)
    db_session.commit()

    invite(client)

    assert len(graph.calls) == 2
    [record] = invitations(db_session)
    assert record.invitation_id == "inv-2"
    assert record.guest_object_id == GUEST_OID


def test_graph_failure_marks_record_failed_and_allows_retry(client, db_session, graph):
    make_employee(db_session)
    graph.error = MicrosoftGraphError("boom")

    response = invite(client)

    assert response.status_code == 202
    assert response.json()["message"] == GENERIC_MESSAGE
    [record] = invitations(db_session)
    assert record.status == "Failed"
    assert record.guest_object_id is None

    graph.error = None
    invite(client)
    [record] = invitations(db_session)
    assert record.status == "PendingAcceptance"


def test_graph_failure_keeps_previously_valid_invitation_usable(client, db_session, graph):
    make_employee(db_session)
    invite(client)
    [record] = invitations(db_session)
    record.invited_at = datetime.now(timezone.utc) - invitation_service.RESEND_AFTER - timedelta(minutes=1)
    db_session.commit()
    graph.error = MicrosoftGraphError("boom")

    invite(client)

    [record] = invitations(db_session)
    assert record.status == "PendingAcceptance"
    assert record.guest_object_id == GUEST_OID


def test_guest_identity_mapped_to_another_employee_is_rejected(client, db_session, graph):
    other, other_user = make_employee(db_session, code="EMP2", email="other@gmail.com")
    db_session.add(MicrosoftGuestInvitation(
        employee_id=other.id, admin_user_id=other_user.id, email="other@gmail.com",
        invitation_id="inv-x", guest_object_id=GUEST_OID, status="PendingAcceptance",
        invited_at=datetime.now(timezone.utc),
    ))
    db_session.commit()
    make_employee(db_session)

    invite(client)

    records = {r.employee_id: r for r in invitations(db_session)}
    assert records[other.id].status == "PendingAcceptance"
    assert records[other.id].guest_object_id == GUEST_OID
    mine = [r for r in records.values() if r.employee_id != other.id]
    # Not mapped, and not retried automatically: a person must look at it.
    assert mine[0].status == "NeedsReview"
    assert mine[0].attempt_state == "NeedsReview"
    assert mine[0].guest_object_id is None
    assert len(graph.calls) == 1


def test_database_failure_before_invitation_returns_503_and_sends_nothing(client, db_session, graph, monkeypatch):
    make_employee(db_session)

    def broken(db, email):
        raise OperationalError("select", {}, Exception("db down"))

    monkeypatch.setattr(invitation_service, "_reserve_invitation", broken)

    response = invite(client)

    assert response.status_code == 503
    assert graph.calls == []


def test_database_failure_after_graph_success_is_recovered_later(client, db_session, graph, monkeypatch, caplog):
    monkeypatch.setattr(rate_limit, "EMAIL_LIMIT", 100)  # this test makes four requests
    make_employee(db_session)
    real = invitation_service._finish_attempt

    def broken(*args, **kwargs):
        raise OperationalError("UPDATE ... [parameters: ('asha.personal@gmail.com',)]", {}, Exception("db down"))

    monkeypatch.setattr(invitation_service, "_finish_attempt", broken)
    caplog.set_level("INFO")
    response = invite(client)

    assert response.status_code == 202
    [record] = invitations(db_session)
    assert (record.attempt_state, record.guest_object_id) == ("Creating", None)
    # The IDs needed for manual reconciliation are logged; the email never is.
    assert GUEST_OID in caplog.text and "inv-1" in caplog.text
    assert EMAIL not in caplog.text

    monkeypatch.setattr(invitation_service, "_finish_attempt", real)
    invite(client)  # attempt still in progress: nothing is sent
    assert len(graph.calls) == 1

    record.attempt_started_at = minutes_ago(6)
    db_session.commit()
    invite(client)  # abandoned -> Unknown, still inside the cool-down
    assert len(graph.calls) == 1
    assert invitations(db_session)[0].attempt_state == "Unknown"

    invitations(db_session)[0].attempt_started_at = minutes_ago(31)
    db_session.commit()
    invite(client)

    [record] = invitations(db_session)
    assert len(graph.calls) == 2
    assert record.status == "PendingAcceptance"
    assert record.guest_object_id == GUEST_OID


# --- attempt versioning, unknown outcomes and identity preservation -----------
# These exercise the service state machine on SQLite. They prove the logic, NOT
# PostgreSQL locking: see tests/test_microsoft_guest_postgres.py for that.

def run(db, email=EMAIL):
    return invitation_service.process_guest_invitation(db, email)


def graph_result(guest_oid=GUEST_OID, invitation_id="inv-x", status="PendingAcceptance"):
    return {"invitation_id": invitation_id, "guest_object_id": guest_oid, "status": status, "email": EMAIL}


def test_older_graph_response_cannot_overwrite_newer_attempt(db_session, graph):
    make_employee(db_session)
    first, _ = invitation_service._reserve_invitation(db_session, EMAIL)  # attempt 1
    invitations(db_session)[0].attempt_started_at = minutes_ago(40)
    db_session.commit()
    graph.guest_oid = OTHER_OID
    assert run(db_session) == "sent"  # attempt 2 supersedes the abandoned attempt 1

    late = invitation_service._finish_attempt(
        db_session, first, "success", graph_result(GUEST_OID, "inv-old")
    )

    assert late == "superseded"
    [record] = invitations(db_session)
    assert (record.guest_object_id, record.invitation_id) == (OTHER_OID, "inv-1")
    assert (record.attempt_version, record.attempt_state) == (2, "Succeeded")


def test_older_failure_cannot_disturb_a_newer_attempt_in_flight(db_session, graph):
    make_employee(db_session)
    first, _ = invitation_service._reserve_invitation(db_session, EMAIL)
    invitations(db_session)[0].attempt_started_at = minutes_ago(40)
    db_session.commit()
    second, _ = invitation_service._reserve_invitation(db_session, EMAIL)  # attempt 2, still running
    assert second.version == 2

    assert invitation_service._finish_attempt(db_session, first, "rejected", error_code="graph_rejected") == "superseded"
    assert invitation_service._finish_attempt(db_session, first, "unknown", error_code="x") == "superseded"
    assert invitation_service._finish_attempt(db_session, first, "success", graph_result()) == "superseded"

    [record] = invitations(db_session)
    assert (record.attempt_state, record.attempt_version, record.guest_object_id) == ("Creating", 2, None)
    assert invitation_service._finish_attempt(db_session, second, "success", graph_result()) == "sent"
    assert invitations(db_session)[0].guest_object_id == GUEST_OID


def test_attempts_are_never_deleted_or_duplicated(db_session, graph):
    make_employee(db_session)
    run(db_session)
    first_id = invitations(db_session)[0].id
    invitations(db_session)[0].invited_at = minutes_ago(61)
    db_session.commit()
    run(db_session)

    [record] = invitations(db_session)
    assert record.id == first_id and record.attempt_version == 2


def test_reservation_loses_cleanly_when_the_row_changed_underneath(db_session, graph, monkeypatch):
    from sqlalchemy import update
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, guest_oid=GUEST_OID, invitation_id="inv-0",
                    started_minutes_ago=120)
    real = invitation_service._guarded_update

    def racing(db, record, expected_state, **values):
        # Another writer changes the row after this request read it.
        db.execute(update(MicrosoftGuestInvitation)
                   .where(MicrosoftGuestInvitation.id == record.id)
                   .values(attempt_version=record.attempt_version + 1)
                   .execution_options(synchronize_session=False))
        return real(db, record, expected_state, **values)

    monkeypatch.setattr(invitation_service, "_guarded_update", racing)

    assert run(db_session) == "lost_race"
    assert graph.calls == []


def test_second_request_while_graph_call_is_running_sends_nothing(db_session, graph, monkeypatch):
    make_employee(db_session)
    nested = []

    def reentrant(email, display_name):
        nested.append(run(db_session))  # a concurrent request arrives mid-call
        return graph(email, display_name)

    monkeypatch.setattr(invitation_service, "create_guest_invitation", reentrant)

    assert run(db_session) == "sent"
    assert nested == ["in_progress"]
    assert len(graph.calls) == 1


def test_graph_timeout_is_an_unknown_outcome_not_a_failure(db_session, graph, caplog):
    make_employee(db_session)
    graph.error = GraphOutcomeUnknown("timeout")

    assert run(db_session) == "unknown"

    [record] = invitations(db_session)
    assert (record.status, record.attempt_state) == ("Unknown", "Unknown")
    assert record.last_error_code == "graph_outcome_unknown"
    assert record.guest_object_id is None
    assert EMAIL not in caplog.text

    graph.error = None
    assert run(db_session) == "unknown"  # no blind second guest inside the cool-down
    assert len(graph.calls) == 1

    invitations(db_session)[0].attempt_started_at = minutes_ago(31)
    db_session.commit()
    assert run(db_session) == "sent"
    assert len(graph.calls) == 2
    assert invitations(db_session)[0].guest_object_id == GUEST_OID


def test_unexpected_error_during_graph_call_is_treated_as_unknown(db_session, graph):
    make_employee(db_session)
    graph.error = RuntimeError("something odd")

    assert run(db_session) == "unknown"
    assert invitations(db_session)[0].attempt_state == "Unknown"


def test_unknown_outcome_on_resend_keeps_the_valid_mapping_usable(client, db_session, graph, monkeypatch):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, guest_oid=GUEST_OID, invitation_id="inv-0",
                    started_minutes_ago=120)
    graph.error = GraphOutcomeUnknown("timeout")

    assert run(db_session) == "unknown"

    [record] = invitations(db_session)
    assert (record.status, record.attempt_state, record.guest_object_id) == ("PendingAcceptance", "Unknown", GUEST_OID)
    mock_token(monkeypatch)
    assert guest_login(client).status_code == 200


def test_definite_graph_rejection_on_resend_keeps_the_mapping(db_session, graph):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, guest_oid=GUEST_OID, invitation_id="inv-0",
                    started_minutes_ago=120)
    graph.error = MicrosoftGraphError("denied")

    assert run(db_session) == "failed"

    [record] = invitations(db_session)
    assert (record.status, record.attempt_state, record.guest_object_id) == ("PendingAcceptance", "Failed", GUEST_OID)


def test_resend_with_same_guest_id_updates_the_invitation_only(db_session, graph):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, guest_oid=GUEST_OID, invitation_id="inv-0",
                    started_minutes_ago=120)

    assert run(db_session) == "sent"

    [record] = invitations(db_session)
    assert (record.guest_object_id, record.invitation_id) == (GUEST_OID, "inv-1")
    assert (record.status, record.attempt_state, record.attempt_version) == ("PendingAcceptance", "Succeeded", 2)


def test_resend_returning_a_different_guest_never_replaces_the_mapping(client, db_session, graph, monkeypatch):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, guest_oid=GUEST_OID, invitation_id="inv-0",
                    started_minutes_ago=120)
    graph.guest_oid = OTHER_OID  # Graph created a second guest for the same email

    assert run(db_session) == "needs_review"

    [record] = invitations(db_session)
    assert (record.guest_object_id, record.invitation_id) == (GUEST_OID, "inv-0")
    assert (record.status, record.attempt_state) == ("PendingAcceptance", "NeedsReview")
    assert run(db_session) == "needs_review"  # and it is not retried automatically
    assert len(graph.calls) == 1

    mock_token(monkeypatch, oid=OTHER_OID)
    assert guest_login(client).status_code == 403  # the extra guest cannot sign in
    mock_token(monkeypatch, oid=GUEST_OID)
    assert guest_login(client).status_code == 200  # the original mapping still works


def test_pending_invitation_is_not_resent_inside_the_window(db_session, graph):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, guest_oid=GUEST_OID, invitation_id="inv-0",
                    started_minutes_ago=10)

    assert run(db_session) == "too_soon"
    assert graph.calls == []


def test_completed_invitation_sends_nothing_and_guest_can_still_sign_in(client, db_session, graph, monkeypatch):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, status="Completed", guest_oid=GUEST_OID,
                    invitation_id="inv-0", started_minutes_ago=600)

    assert run(db_session) == "already_completed"

    assert graph.calls == []
    mock_token(monkeypatch)
    assert guest_login(client).status_code == 200  # signs in again, identity is re-linked


def test_changed_personal_email_never_remaps_an_existing_guest(client, db_session, graph, monkeypatch):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, email="old@gmail.com", guest_oid=GUEST_OID,
                    invitation_id="inv-0", started_minutes_ago=120)

    assert run(db_session) == "email_changed"

    assert graph.calls == []
    [record] = invitations(db_session)
    assert (record.email, record.guest_object_id) == ("old@gmail.com", GUEST_OID)
    mock_token(monkeypatch)
    assert guest_login(client).status_code == 403  # old guest is bound to the old address


def test_graph_reporting_an_already_redeemed_guest_fails_closed(client, db_session, graph, monkeypatch):
    make_employee(db_session)
    graph.status = "Completed"

    assert run(db_session) == "needs_review"

    [record] = invitations(db_session)
    assert (record.status, record.attempt_state) == ("NeedsReview", "NeedsReview")
    mock_token(monkeypatch)
    assert guest_login(client).status_code == 403  # an unverified guest cannot sign in


def test_graph_error_status_fails_closed_without_mapping(db_session, graph):
    make_employee(db_session)
    graph.status = "Error"

    assert run(db_session) == "needs_review"

    [record] = invitations(db_session)
    assert record.guest_object_id is None and record.status == "NeedsReview"


def test_database_allows_one_guest_identity_for_one_record_only(db_session):
    first, first_user = make_employee(db_session, code="EMP1", email="a@gmail.com")
    second, second_user = make_employee(db_session, code="EMP2", email="b@gmail.com")
    seed_invitation(db_session, first, first_user, email="a@gmail.com", guest_oid=GUEST_OID, invitation_id="i1")

    with pytest.raises(IntegrityError):
        seed_invitation(db_session, second, second_user, email="b@gmail.com", guest_oid=GUEST_OID, invitation_id="i2")
    db_session.rollback()


def test_database_allows_one_inflight_attempt_per_employee(db_session):
    employee, user = make_employee(db_session)
    seed_invitation(db_session, employee, user, status="Creating", attempt_state="Creating")

    with pytest.raises(IntegrityError):
        seed_invitation(db_session, employee, user, status="Creating", attempt_state="Creating")
    db_session.rollback()


# --- rate limiting -----------------------------------------------------------

def test_email_rate_limit_stops_further_graph_calls(client, db_session, graph):
    make_employee(db_session)
    graph.error = MicrosoftGraphError("boom")  # failed attempts can be retried

    for _ in range(rate_limit.EMAIL_LIMIT + 3):
        assert invite(client).status_code == 202

    assert len(graph.calls) == rate_limit.EMAIL_LIMIT


def test_ip_rate_limit_applies_across_emails(db_session):
    results = [
        rate_limit.record_and_check_guest_invitation_attempt(db_session, f"user{i}@example.com", "10.0.0.1")
        for i in range(rate_limit.IP_LIMIT + 1)
    ]
    assert results == [True] * rate_limit.IP_LIMIT + [False]
    assert rate_limit.record_and_check_guest_invitation_attempt(db_session, "x@example.com", "10.0.0.2")


def test_rate_limiter_stores_only_hashes(db_session):
    rate_limit.record_and_check_guest_invitation_attempt(db_session, "secret@example.com", "10.9.9.9")
    row = db_session.query(MicrosoftGuestAttempt).one()
    assert "secret" not in row.email_hash and "10.9.9.9" not in row.ip_hash
    assert len(row.email_hash) == 64


# --- guest login -------------------------------------------------------------

def mock_token(monkeypatch, oid=GUEST_OID, tid=TENANT_ID):
    monkeypatch.setattr(
        auth_api, "validate_microsoft_access_token", lambda token, config: {"tid": tid, "oid": oid}
    )


def guest_login(client):
    return client.post(
        f"{API}/auth/microsoft/guest-login",
        json={"microsoft_access_token": "mock-token"},
    )


def make_invited_employee(db, status="PendingAcceptance", **kwargs):
    employee, user = make_employee(db, **kwargs)
    db.add(MicrosoftGuestInvitation(
        employee_id=employee.id, admin_user_id=user.id, email=EMAIL,
        invitation_id="inv-1", guest_object_id=GUEST_OID, status=status,
        invited_at=datetime.now(timezone.utc),
    ))
    db.commit()
    return employee, user


def test_guest_login_with_valid_invitation(client, db_session, monkeypatch):
    _, user = make_invited_employee(db_session)
    mock_token(monkeypatch)

    response = guest_login(client)

    assert response.status_code == 200
    body = response.json()
    assert body["role"] == ROLE_EMPLOYEE
    assert body["must_change_password"] is False
    db_session.refresh(user)
    assert (user.microsoft_tenant_id, user.microsoft_object_id) == (TENANT_ID, GUEST_OID)
    assert invitations(db_session)[0].status == "Completed"


def test_guest_session_reaches_employee_portal_without_password_change(client, db_session, monkeypatch):
    make_invited_employee(db_session, must_change_password=True)
    mock_token(monkeypatch)
    token = guest_login(client).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    me = client.get(f"{API}/auth/me", headers=headers).json()
    profile = client.get(f"{API}/me/profile", headers=headers)

    assert me["auth_method"] == "microsoft_guest"
    assert me["role"] == ROLE_EMPLOYEE
    assert profile.status_code == 200


def test_guest_session_cannot_reach_hr_apis(client, db_session, monkeypatch):
    make_invited_employee(db_session)
    mock_token(monkeypatch)
    token = guest_login(client).json()["access_token"]

    response = client.get(f"{API}/employees", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 403


def test_subsequent_guest_login_after_completion(client, db_session, monkeypatch):
    make_invited_employee(db_session)
    mock_token(monkeypatch)
    assert guest_login(client).status_code == 200
    assert guest_login(client).status_code == 200


def test_guest_login_without_invitation_is_rejected(client, db_session, monkeypatch):
    make_employee(db_session)
    mock_token(monkeypatch)

    assert guest_login(client).status_code == 403


def test_guest_login_with_mismatched_object_id_is_rejected(client, db_session, monkeypatch):
    _, user = make_invited_employee(db_session)
    mock_token(monkeypatch, oid=OTHER_OID)

    assert guest_login(client).status_code == 403
    db_session.refresh(user)
    assert user.microsoft_object_id is None


@pytest.mark.parametrize("status", ["Creating", "Failed"])
def test_guest_login_requires_a_usable_invitation_status(client, db_session, monkeypatch, status):
    make_invited_employee(db_session, status=status)
    mock_token(monkeypatch)

    assert guest_login(client).status_code == 403


def test_guest_login_rejects_inactive_employee(client, db_session, monkeypatch):
    _, user = make_invited_employee(db_session, status="Inactive")
    mock_token(monkeypatch)

    assert guest_login(client).status_code == 403
    db_session.refresh(user)
    assert user.microsoft_object_id is None


def test_guest_login_rejects_disabled_hrms_login(client, db_session, monkeypatch):
    make_invited_employee(db_session, login_active=False)
    mock_token(monkeypatch)

    assert guest_login(client).status_code == 403


def test_guest_login_rejects_changed_personal_email(client, db_session, monkeypatch):
    employee, _ = make_invited_employee(db_session)
    employee.personal_email = "changed@gmail.com"
    db_session.commit()
    mock_token(monkeypatch)

    assert guest_login(client).status_code == 403


def test_guest_login_rejects_identity_linked_to_another_account(client, db_session, monkeypatch, seeded_admin):
    make_invited_employee(db_session)
    seeded_admin.microsoft_tenant_id = TENANT_ID
    seeded_admin.microsoft_object_id = GUEST_OID
    db_session.commit()
    mock_token(monkeypatch)

    assert guest_login(client).status_code == 403


def test_guest_login_does_not_overwrite_a_different_linked_identity(client, db_session, monkeypatch):
    _, user = make_invited_employee(db_session)
    user.microsoft_tenant_id = TENANT_ID
    user.microsoft_object_id = OTHER_OID
    db_session.commit()
    mock_token(monkeypatch)

    assert guest_login(client).status_code == 403
    db_session.refresh(user)
    assert user.microsoft_object_id == OTHER_OID


def test_guest_login_rejects_invalid_microsoft_token(client, db_session):
    make_invited_employee(db_session)

    response = guest_login(client)  # real validator, garbage token

    assert response.status_code in (401, 503)


# --- HR Microsoft SSO regression --------------------------------------------

def test_hr_microsoft_sso_still_works_and_is_not_a_guest_login(client, db_session, seeded_admin, monkeypatch):
    seeded_admin.microsoft_tenant_id = TENANT_ID
    seeded_admin.microsoft_object_id = OTHER_OID
    db_session.commit()
    mock_token(monkeypatch, oid=OTHER_OID)

    sso = client.post(f"{API}/auth/microsoft/login", json={"microsoft_access_token": "mock-token"})
    guest = guest_login(client)

    assert sso.status_code == 200
    assert sso.json()["role"] == seeded_admin.role
    assert guest.status_code == 403  # no HRMS guest invitation exists for this identity
