"""Sets a new password for an HRMS login in the database from .env.

    python scripts/reset_password.py            # the HR login "admin"
    python scripts/reset_password.py STEMP0192  # any other login

The password is typed at a hidden prompt, never passed on the command line.
The login is re-enabled, unlocked, signed out everywhere and not asked to
change the password at next sign-in.
"""
import getpass
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.db import SessionLocal  # noqa: E402
from app.core.security import (  # noqa: E402
    PASSWORD_RULES,
    clear_lock,
    hash_password,
    password_problem,
    revoke_sessions,
)
import app.models  # noqa: E402,F401  (register models)
from app.models.user import AdminUser  # noqa: E402
from app.services import audit  # noqa: E402


def main() -> int:
    username = sys.argv[1] if len(sys.argv) > 1 else "admin"
    db = SessionLocal()
    try:
        user = db.query(AdminUser).filter(AdminUser.username == username).first()
        if user is None:
            names = ", ".join(u for (u,) in db.query(AdminUser.username).order_by(AdminUser.username).limit(20))
            print(f"No login named '{username}'. Logins: {names or 'none'}")
            return 1
        print("Password rules: " + "; ".join(PASSWORD_RULES) + ".")
        password = getpass.getpass(f"New password for '{username}': ")
        problem = password_problem(password, user.username)
        if problem:
            print(problem)
            return 1
        if getpass.getpass("Type it again: ") != password:
            print("The two entries do not match. Nothing changed.")
            return 1
        user.hashed_password = hash_password(password)
        user.is_active = True
        user.must_change_password = False
        user.password_changed_at = datetime.now(timezone.utc)
        clear_lock(user)
        revoke_sessions(user)
        audit.record(db, None, "auth.password_reset", entity_type="user", entity_id=user.id,
                     employee_id=user.employee_id, summary=f"Password of {user.username} reset from the server console")
        db.commit()
        print(f"Password updated for '{username}'.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
