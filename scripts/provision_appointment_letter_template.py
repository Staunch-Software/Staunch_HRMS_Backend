"""Provisions the initial approved Appointment Letter template.

    python scripts/provision_appointment_letter_template.py --approver HR_USERNAME [--dry-run]

The named HR login is recorded as the template's approver, so run it only after the
business owner has approved the template wording (see
app/services/appointment_letter/templates/staunch_appointment_letter_v1.html).
Safe to re-run: unchanged content makes no change.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.db import SessionLocal  # noqa: E402
import app.models  # noqa: E402,F401  (register models)
from app.models.user import AdminUser  # noqa: E402
from app.services.appointment_letter.provisioning import (  # noqa: E402
    TemplateProvisioningError,
    provision_initial_template,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--approver", required=True, help="username of the active HR login approving the template")
    parser.add_argument("--dry-run", action="store_true", help="validate and report without saving")
    args = parser.parse_args()
    db = SessionLocal()
    try:
        approver = db.query(AdminUser).filter(AdminUser.username == args.approver).first()
        if approver is None:
            print(f"No login named '{args.approver}'.")
            return 1
        result = provision_initial_template(db, approver)
        template = result.template
        if args.dry_run:
            db.rollback()
            print(f"Dry run: would leave template version {template.version_number} {result.action}.")
            return 0
        db.commit()
        print(f"Template '{template.name}' version {template.version_number}: {result.action} "
              f"(sha256 {template.content_sha256[:12]}..., approved by {template.approved_by_username}).")
        return 0
    except TemplateProvisioningError as exc:
        db.rollback()
        print(f"Not provisioned: {exc}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
