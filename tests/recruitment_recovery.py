"""Rehearse a dump and restore using only the disposable PostgreSQL test fixture."""
import hashlib
import os
import re
import secrets
import subprocess
import tempfile
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session


def test_url():
    url = make_url(os.environ["DATABASE_URL"])
    if (url.get_backend_name() != "postgresql" or url.host != "127.0.0.1" or not url.port
            or url.username != "recruitment_test" or not re.fullmatch("rec_check_[a-f0-9]+", url.database or "")
            or url.password or url.query or not os.environ.get("FIELD_ENCRYPTION_KEY")
            or any(os.environ.get(k) for k in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"))):
        raise SystemExit("Use a disposable rec_check_ database on 127.0.0.1 and a test encryption key.")
    for key in ("ATTENDANCE_SYNC_ENABLED", "LEAVE_CREDIT_ENABLED", "EMAIL_JOBS_ENABLED",
                "RECRUITMENT_JOBS_ENABLED", "WHATSAPP_ENABLED"):
        os.environ[key] = "false"
    return url


def check(url):
    from app.core.crypto import decrypt_bytes
    from app.models.employee import EmployeeBankAccount
    from app.models.pay_group import EmployeePayProfile
    from app.recruitment.records import Candidate, Document, Offer, Prejoin
    from app.recruitment.storage import read

    engine = create_engine(url)
    try:
        with Session(engine) as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            assert db.query(Candidate).one().email == "test@example.invalid"
            employee = db.query(Prejoin).filter_by(status="JOINED").one().employee_id
            assert db.query(EmployeePayProfile).filter_by(employee_id=employee).count() == 1
            assert db.query(EmployeeBankAccount).filter_by(employee_id=employee).one().account_number == "12345678"
            assert decrypt_bytes(db.query(Offer).one().letter).startswith(b"%PDF")
            documents = db.query(Document).all()
            assert documents and any(d.employee_id == employee for d in documents)
            for doc in documents:
                assert hashlib.sha256(read(doc)).hexdigest() == doc.digest
            names = inspect(engine).get_table_names()
            assert "alembic_version" in names
            checksums = {}
            for name in sorted(names):
                table = engine.dialect.identifier_preparer.quote_identifier(name)
                # Stable across heap order, including composite keys and binary columns.
                digest = hashlib.sha256()
                for row in db.execute(text(f"SELECT to_jsonb(t)::text AS v FROM {table} t ORDER BY to_jsonb(t)::text COLLATE \"C\"")):
                    digest.update(row.v.encode() + b"\n")
                checksums[name] = digest.digest()
            return checksums
    finally:
        engine.dispose()


def main():
    source = test_url()
    previous = check(source)
    target = "rec_check_" + secrets.token_hex(6)
    args = ["-h", source.host, "-p", str(source.port), "-U", source.username, "--no-password"]
    with tempfile.TemporaryDirectory() as directory:
        dump = str(Path(directory) / "fixture.dump")
        subprocess.run(["pg_dump", *args, "-Fc", "-f", dump, source.database], check=True)
        subprocess.run(["createdb", *args, "-T", "template0", target], check=True)
        subprocess.run(["pg_restore", *args, "--exit-on-error", "--no-owner", "-d", target, dump], check=True)
        restored = check(source.set(database=target))
        if previous != restored:
            raise RuntimeError("Restored database diverged from the source fixture.")
        print(f"Restored {len(previous)} tables to {target}. All checksums matched.")
        print("Candidate, offer PDF, document digests, bank account and effective pay profile verified.")


if __name__ == "__main__":
    main()
