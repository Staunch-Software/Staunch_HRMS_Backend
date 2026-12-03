"""Go-live Excel imports. Each module has KIND, TITLE, read(db, content),
build_template(db), plan(db, rows) and apply(db, plans, user)."""
from app.services.data_imports import leave_opening, opening_ytd, pay_profiles

IMPORTS = {module.KIND: module for module in (pay_profiles, opening_ytd, leave_opening)}
