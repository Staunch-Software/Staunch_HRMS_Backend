# Go-live: loading employees and payroll history from Excel

Moves the data entered on one server (e.g. the dev/test machine) to a new
production server, or loads it fresh from HR's own sheets. Everything goes
through **Settings > Payroll > Go-live Data**, HR login only.

## 1. Make the files (on the machine that has the data)

```
cd backend
.venv\Scripts\python.exe scripts\export_go_live_data.py --out C:\Staunch\HRMS_go_live
```

| File | What it holds | What HR does with it |
|---|---|---|
| `1_employee_master.xlsx` | Every employee (active and left), same columns as the employee import | Delete test rows, check, upload as is |
| `2_pay_profiles.xlsx` | Current pay profiles, then active employees without one (blank cells) | Fill the blank rows: Pay Group, Effective From, salary or day wage |
| `3_opening_salary_tds_FY2026-27.xlsx` | One row per active payroll employee; amounts blank | Enter gross paid and TDS deducted from April up to the last month paid outside the system |
| `4_leave_balances_2026.xlsx` | Leave balances today | Correct the cells that are wrong |

The files contain full PAN, Aadhaar and bank account numbers. The script
refuses to write inside the repository. Never commit them, send them only
through a restricted channel, and delete them once imported. The script
changes nothing in the database.

## 2. Prepare the production server

1. Deploy the current backend and frontend code.
2. `cd backend` then `.venv\Scripts\python.exe -m alembic upgrade head`
   (adds the opening salary/TDS columns, among others).
3. Restart the backend.
4. `.venv\Scripts\python.exe -m app.db.seed.seed_all` once: admin user, pay
   groups, salary components, statutory (TDS/PF/ESI/PT) rules and leave
   types. It also adds sample departments and locations (Engineering, Mumbai
   (HQ), Delhi, ...): set them Inactive if unused.
5. Settings are **not** in the Excel files. Re-enter on the new server what
   was changed in Settings on the old one: pay group formula edits, rounding,
   payslip and approval settings, attendance rules, shifts, holidays (the
   holiday import has its own template), office locations, company bank and
   email settings.

## 3. Import, in this order

Each import shows a preview (New / Update / Unchanged / Skipped / Error per
row) and saves nothing until **Save** is clicked. Uploading the same file
again is harmless: matching rows show as Unchanged.

1. **Employees**: `1_employee_master.xlsx`. Creates departments, designations
   and locations as needed and links reporting managers by Employee ID.
2. **Pay profiles**: `2_pay_profiles.xlsx`. Each changed row saves a new
   effective-dated profile; an Effective From before the current profile is
   rejected.
3. **Opening salary and TDS**: `3_opening_salary_tds_FY2026-27.xlsx`. With
   Paid Up To = 2026-11, the December 2026 run is the first one in the
   system; its TDS spreads the remaining tax over December to March.
4. **Opening leave balances**: `4_leave_balances_2026.xlsx`. Adds this year's
   leave credits up to today first, then posts the difference as an
   adjustment ("Opening balance from Excel (set to X)").

## 4. After the import, by hand

- Department managers (Organisation > Departments) and employee logins
  (Settings > Users & Access > Employee Logins; bulk create is available).
- The Matrix attendance sync settings (`.env`): the server must reach the
  Matrix COSEC server.
- Office locations for mobile attendance.

## Known limits

- Payslip year-to-date totals show only runs made in this system; the
  opening figures are used for TDS and Form 24Q Annexure II, not printed on
  payslips.
- Approved payroll runs inside the opening months are ignored for TDS once
  opening figures exist (the opening figures replace them).
- Casual Leave for staff under 1 year is only the current month's credit and
  cannot be set by the leave import.
- Employee names are split on the last word (first name = everything before
  it), so a middle name joins the first name.
