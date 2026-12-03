"""Writes the go-live Excel files from this database, ready to upload on the
production server (Settings > Payroll > Go-live data), in this order:

    1_employee_master.xlsx      every employee, the employee master import format
    2_pay_profiles.xlsx         current pay profiles, plus active employees without one
    3_opening_salary_tds.xlsx   one row per active payroll employee, amounts blank for HR
    4_leave_balances.xlsx       balances today, for HR to check and correct

    .venv/Scripts/python.exe scripts/export_go_live_data.py --out C:\\Staunch\\HRMS_go_live

The files hold full PAN, Aadhaar and bank account numbers. Write them outside
the repository, never commit them, share them only through a restricted
channel and delete them once imported. Nothing in the database is changed.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.db import SessionLocal  # noqa: E402
from app.services.data_imports import leave_opening, opening_ytd, pay_profiles  # noqa: E402
from app.services.employee_import.export import build_master_export  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, help="Folder outside the repository")
    out = Path(parser.parse_args().out).resolve()
    if out == REPO or REPO in out.parents:
        print(f"Refusing to write personal data inside the repository ({REPO}). Pick a folder outside it.")
        return 2
    out.mkdir(parents=True, exist_ok=True)

    db = SessionLocal()
    try:
        content, count = build_master_export(db)
        files = [("1_employee_master.xlsx", content, f"{count} employees")]
        for prefix, module in (("2", pay_profiles), ("3", opening_ytd), ("4", leave_opening)):
            data, name = module.build_template(db)
            rows = module.read(db, data)
            files.append((f"{prefix}_{name}", data, f"{len(rows)} rows"))
            db.rollback()
    finally:
        db.rollback()
        db.close()

    for name, data, note in files:
        (out / name).write_bytes(data)
        print(f"{out / name}  ({note})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
