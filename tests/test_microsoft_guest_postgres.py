"""PostgreSQL-only checks for the guest invitation workflow.

SQLite ignores SELECT ... FOR UPDATE and runs one writer at a time, so it can
not prove locking or concurrency behaviour. These tests use real threads and
separate connections on a real PostgreSQL server.

Opt in by pointing TEST_POSTGRES_URL at ANY database on a server where the
role may CREATE DATABASE, e.g.

    $env:TEST_POSTGRES_URL = "postgresql+psycopg2://user:pass@localhost:5432/postgres"

Each test run creates its own throwaway database (name ends in "_test") and
drops it afterwards; the database named in the URL is only used to connect.
Without the variable every test here is skipped. Graph is always faked.
"""
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.services.microsoft_guest_invitations as service
from app.core.security import hash_password
from app.models import Base
from app.models.employee import Employee
from app.models.microsoft_guest_invitation import MicrosoftGuestInvitation
from app.models.user import ROLE_EMPLOYEE, AdminUser

BASE_URL = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not BASE_URL, reason="TEST_POSTGRES_URL is not set")

BACKEND_DIR = Path(__file__).resolve().parent.parent
EMAIL = "asha.personal@gmail.com"
GUEST_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
GUEST_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
# Every request that does not send: it lost the race, or arrived after the
# winner had already finished (inside the re-send window).
OTHER_REQUEST_RESULTS = {"in_progress", "lost_race", "too_soon"}


def _create_database():
    name = f"hrms_guest_{uuid.uuid4().hex[:10]}_test"
    admin = create_engine(BASE_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()
    return name, make_url(BASE_URL).set(database=name)


def _drop_database(name):
    assert name.endswith("_test")
    admin = create_engine(BASE_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture(scope="module")
def engine():
    name, url = _create_database()
    eng = create_engine(url, pool_size=10)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()
    _drop_database(name)


@pytest.fixture(autouse=True)
def clean(engine):
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE employees RESTART IDENTITY CASCADE"))
    yield


def seed_employee(engine, code="EMP1", email=EMAIL):
    with Session(engine) as s:
        employee = Employee(employee_code=code, first_name="Asha", last_name="K",
                            personal_email=email, status="Active")
        s.add(employee)
        s.flush()
        s.add(AdminUser(username=code, hashed_password=hash_password("Temp1234x"),
                        role=ROLE_EMPLOYEE, employee_id=employee.id, is_active=True))
        s.commit()
        return employee.id


def seed_invitation(engine, employee_id, **values):
    values.setdefault("invited_at", datetime.now(timezone.utc))
    with Session(engine) as s:
        user_id = s.query(AdminUser.id).filter_by(employee_id=employee_id).scalar()
        record = MicrosoftGuestInvitation(
            employee_id=employee_id, admin_user_id=user_id, email=EMAIL, **values)
        s.add(record)
        s.commit()
        return record.id


def rows(engine):
    with Session(engine) as s:
        return s.query(MicrosoftGuestInvitation).order_by(MicrosoftGuestInvitation.id).all()


def minutes_ago(minutes):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


class FakeGraph:
    """Thread-safe fake. ``behaviour`` maps a thread name to a callable that
    returns the Graph result (and may block); other threads use the default."""

    def __init__(self, guest_oid=GUEST_A, delay=0.0):
        self.guest_oid = guest_oid
        self.delay = delay
        self.behaviour = {}
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, email, display_name):
        with self._lock:
            self.calls.append(threading.current_thread().name)
            number = len(self.calls)
        custom = self.behaviour.get(threading.current_thread().name)
        if custom:
            return custom(email, number)
        time.sleep(self.delay)
        return {"invitation_id": f"inv-{number}", "guest_object_id": self.guest_oid,
                "status": "PendingAcceptance", "email": email}


@pytest.fixture()
def graph(monkeypatch):
    fake = FakeGraph()
    monkeypatch.setattr(service, "create_guest_invitation", fake)
    return fake


def run_in_threads(engine, count, work):
    """Run ``work(session, index)`` in ``count`` threads that start together."""
    barrier = threading.Barrier(count)
    results, errors = [None] * count, []

    def target(index):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                results[index] = work(session, index)
        except Exception as exc:  # pragma: no cover - reported by the asserts
            errors.append(exc)

    threads = [threading.Thread(target=target, args=(i,), name=f"req-{i}") for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    return results


# --- simultaneous requests ---------------------------------------------------

def test_simultaneous_invitation_requests_send_exactly_one(engine, graph):
    seed_employee(engine)
    graph.delay = 0.6

    results = run_in_threads(engine, 5, lambda s, i: service.process_guest_invitation(s, EMAIL))

    assert len(graph.calls) == 1
    assert results.count("sent") == 1
    assert set(results) - {"sent"} <= OTHER_REQUEST_RESULTS
    [record] = rows(engine)
    assert (record.attempt_state, record.attempt_version, record.status) == ("Succeeded", 1, "PendingAcceptance")


def test_simultaneous_stale_recovery_requests_send_exactly_one(engine, graph):
    employee_id = seed_employee(engine)
    seed_invitation(engine, employee_id, status="Creating", attempt_state="Creating",
                    attempt_version=3, attempt_started_at=minutes_ago(90))
    graph.delay = 0.6

    results = run_in_threads(engine, 4, lambda s, i: service.process_guest_invitation(s, EMAIL))

    assert len(graph.calls) == 1
    assert results.count("sent") == 1
    assert set(results) - {"sent"} <= OTHER_REQUEST_RESULTS
    [record] = rows(engine)
    assert (record.attempt_state, record.attempt_version) == ("Succeeded", 4)


def test_simultaneous_pending_resend_requests_send_exactly_one(engine, graph):
    employee_id = seed_employee(engine)
    seed_invitation(engine, employee_id, status="PendingAcceptance", guest_object_id=GUEST_A,
                    invitation_id="inv-0", attempt_state="Succeeded", attempt_version=1,
                    attempt_started_at=minutes_ago(120), invited_at=minutes_ago(120))
    graph.delay = 0.6

    results = run_in_threads(engine, 4, lambda s, i: service.process_guest_invitation(s, EMAIL))

    assert len(graph.calls) == 1
    assert results.count("sent") == 1
    assert set(results) - {"sent"} <= OTHER_REQUEST_RESULTS
    [record] = rows(engine)
    assert (record.guest_object_id, record.attempt_version) == (GUEST_A, 2)


# --- older Graph response arriving late --------------------------------------

def test_older_graph_response_after_a_newer_attempt_is_discarded(engine, graph):
    seed_employee(engine)
    in_graph, release = threading.Event(), threading.Event()

    def slow_first_attempt(email, number):
        in_graph.set()
        assert release.wait(timeout=20)
        return {"invitation_id": "inv-slow", "guest_object_id": GUEST_A,
                "status": "PendingAcceptance", "email": email}

    graph.behaviour["slow"] = slow_first_attempt
    graph.guest_oid = GUEST_B
    outcome = {}

    def first():
        with Session(engine) as session:
            outcome["first"] = service.process_guest_invitation(session, EMAIL)

    slow = threading.Thread(target=first, name="slow")
    slow.start()
    assert in_graph.wait(timeout=10)

    # Attempt 1 is still waiting on Graph, but is now considered abandoned.
    with engine.begin() as conn:
        conn.execute(text("UPDATE microsoft_guest_invitations SET attempt_started_at = now() - interval '90 minutes'"))
    with Session(engine) as session:
        assert service.process_guest_invitation(session, EMAIL) == "sent"  # attempt 2

    release.set()
    slow.join(timeout=20)

    assert outcome["first"] == "superseded"
    [record] = rows(engine)
    assert (record.guest_object_id, record.attempt_version, record.attempt_state) == (GUEST_B, 2, "Succeeded")
    assert record.invitation_id != "inv-slow"


# --- locks ---------------------------------------------------------------------

def test_no_database_lock_or_open_transaction_is_held_during_the_graph_call(engine, graph):
    employee_id = seed_employee(engine)
    in_graph, release = threading.Event(), threading.Event()

    def blocked(email, number):
        in_graph.set()
        assert release.wait(timeout=20)
        return {"invitation_id": "inv-1", "guest_object_id": GUEST_A,
                "status": "PendingAcceptance", "email": email}

    graph.behaviour["req"] = blocked

    def request():
        with Session(engine) as session:
            service.process_guest_invitation(session, EMAIL)

    worker = threading.Thread(target=request, name="req")
    worker.start()
    assert in_graph.wait(timeout=10)
    try:
        with engine.connect() as conn:
            # NOWAIT raises immediately if another transaction holds the lock.
            conn.execute(text("SELECT id FROM employees WHERE id = :i FOR UPDATE NOWAIT"), {"i": employee_id})
            conn.execute(text("SELECT id FROM microsoft_guest_invitations FOR UPDATE NOWAIT"))
            idle = conn.execute(text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'")).scalar()
            conn.rollback()
        assert idle == 0
    finally:
        release.set()
        worker.join(timeout=20)


# --- the database enforces the rules itself ------------------------------------

def test_database_allows_one_inflight_attempt_even_without_the_employee_lock(engine):
    employee_id = seed_employee(engine)
    with Session(engine) as s:
        user_id = s.query(AdminUser.id).filter_by(employee_id=employee_id).scalar()
    insert = text(
        "INSERT INTO microsoft_guest_invitations (employee_id, admin_user_id, email, status, invited_at, "
        "attempt_state, attempt_version, created_at, updated_at) VALUES (:e, :u, 'x@y.com', 'Creating', now(), "
        "'Creating', 1, now(), now())")
    first = engine.connect()
    first.execute(insert, {"e": employee_id, "u": user_id})  # not committed yet
    failure = []

    def second_insert():
        with engine.connect() as conn:
            try:
                conn.execute(insert, {"e": employee_id, "u": user_id})  # waits for the first
                conn.commit()
            except IntegrityError as exc:
                failure.append(exc)

    waiter = threading.Thread(target=second_insert)
    waiter.start()
    time.sleep(0.8)
    assert waiter.is_alive()  # blocked behind the uncommitted first insert
    first.commit()
    first.close()
    waiter.join(timeout=10)

    assert len(failure) == 1
    assert len(rows(engine)) == 1


def test_guarded_update_lets_only_one_of_two_concurrent_writers_win(engine):
    employee_id = seed_employee(engine)
    seed_invitation(engine, employee_id, status="Failed", attempt_state="Failed", attempt_version=1,
                    attempt_started_at=minutes_ago(5))

    def work(session, index):
        record = session.query(MicrosoftGuestInvitation).one()
        session.expunge(record)  # both read version 1 before either writes
        time.sleep(0.2)
        won = service._guarded_update(session, record, "Failed", attempt_version=2,
                                      attempt_state="Creating", last_error_code=f"writer-{index}")
        time.sleep(0.2)
        session.commit()
        return won

    results = run_in_threads(engine, 2, work)

    assert sorted(results) == [False, True]
    [record] = rows(engine)
    assert record.attempt_version == 2


def test_one_guest_identity_cannot_be_mapped_to_two_employees_concurrently(engine, graph):
    first = seed_employee(engine, code="EMP1", email="a@gmail.com")
    second = seed_employee(engine, code="EMP2", email="b@gmail.com")
    reservations = []
    for email in ("a@gmail.com", "b@gmail.com"):
        with Session(engine) as s:
            reservation, _ = service._reserve_invitation(s, email)
            reservations.append(reservation)
    assert all(reservations)

    def work(session, index):
        return service._finish_attempt(
            session, reservations[index], "success",
            {"invitation_id": f"inv-{index}", "guest_object_id": GUEST_A,
             "status": "PendingAcceptance", "email": "x"})

    results = run_in_threads(engine, 2, work)

    mapped = [r for r in rows(engine) if r.guest_object_id == GUEST_A]
    assert len(mapped) == 1
    assert sorted(results) == ["needs_review", "sent"]
    loser = [r for r in rows(engine) if r.guest_object_id is None][0]
    assert (loser.status, loser.attempt_state) == ("NeedsReview", "NeedsReview")
    assert {first, second} == {r.employee_id for r in rows(engine)}


# --- migration -----------------------------------------------------------------

def _alembic(url, *args):
    env = dict(os.environ, DATABASE_URL=url.render_as_string(hide_password=False))
    done = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=BACKEND_DIR, env=env,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]


def test_migration_preserves_existing_invitations_and_is_reversible():
    name, url = _create_database()
    assert name.endswith("_test")  # DATABASE_URL below can never be a real database
    try:
        _alembic(url, "upgrade", "cbee3a2b7bae")
        eng = create_engine(url)
        legacy = [("Creating", None, None), ("PendingAcceptance", "inv-p", GUEST_A),
                  ("Completed", "inv-c", GUEST_B), ("Failed", None, None)]
        with Session(eng) as s:
            for number, (status, invitation_id, guest_id) in enumerate(legacy, start=1):
                employee = Employee(employee_code=f"E{number}", first_name="A", status="Active",
                                    personal_email=f"e{number}@gmail.com")
                s.add(employee)
                s.flush()
                user = AdminUser(username=f"E{number}", hashed_password="x", role=ROLE_EMPLOYEE,
                                 employee_id=employee.id)
                s.add(user)
                s.flush()
                s.execute(text(
                    "INSERT INTO microsoft_guest_invitations (employee_id, admin_user_id, email, invitation_id, "
                    "guest_object_id, status, invited_at, created_at, updated_at) "
                    "VALUES (:e, :u, :m, :i, :g, :s, now(), now(), now())"),
                    {"e": employee.id, "u": user.id, "m": f"e{number}@gmail.com", "i": invitation_id,
                     "g": guest_id, "s": status})
            s.commit()
        before = _snapshot(eng, "status, invitation_id, guest_object_id, email, employee_id, admin_user_id")

        _alembic(url, "upgrade", "head")

        assert _snapshot(eng, "status, invitation_id, guest_object_id, email, employee_id, admin_user_id") == before
        assert _snapshot(eng, "status, attempt_state, attempt_version") == [
            ("Creating", "Unknown", 0), ("PendingAcceptance", "Succeeded", 0),
            ("Completed", "Succeeded", 0), ("Failed", "Failed", 0)]
        with eng.connect() as conn:
            index = conn.execute(text(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_microsoft_guest_one_inflight_per_employee'")).scalar()
        assert "UNIQUE" in index and "attempt_state" in index

        _alembic(url, "downgrade", "cbee3a2b7bae")
        assert _snapshot(eng, "status, invitation_id, guest_object_id, email, employee_id, admin_user_id") == before
        _alembic(url, "upgrade", "head")
        eng.dispose()
    finally:
        _drop_database(name)


def _snapshot(eng, columns):
    with eng.connect() as conn:
        return [tuple(r) for r in conn.execute(text(
            f"SELECT {columns} FROM microsoft_guest_invitations ORDER BY id"))]
