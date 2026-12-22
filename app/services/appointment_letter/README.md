# Appointment Letter integrity

Revisions `e2f4a8c91b63` and `f3b7c8d91e42` are deliberately irreversible. Their downgrade fails before
making changes; restore a verified backup during a write-free maintenance window
instead of bypassing audit protections or downgrading earlier revisions.

The upgrade refuses existing incomplete PDF metadata or later versions without a
predecessor. Investigate those records before upgrading; do not invent lineage.
Submitted versions without a snapshot binding are quarantined. They cannot advance
to approval or publication, and their PDFs cannot be retrieved as verified.
Pending versions may be rejected; corrections require a new version. Already
approved or published legacy records need a separately authorized manual
investigation and remediation. A checksum computed later cannot establish what
was originally previewed.

Manager and HR approvals and publication verify the stored encrypted PDF and
its snapshot binding. Rejection remains possible when a pending PDF is
quarantined or damaged, so that a new correction can be prepared; a reason is
required and rejection does not attest to the PDF's integrity.

Actor-name backfills use the account's current username, which may differ from
the historical name; deleted or unavailable accounts remain unknown.

Preview tokens attest only that the server returned a particular PDF to an HR
account, not that anyone read it. They expire after 30 minutes and are invalidated
by changes to the draft PDF or its bound snapshots.

The decision and publication services do not commit; callers must commit or
roll back the entire transaction. Publication requires an active employee
login so that its in-app notification is recorded in the same transaction.
HR endpoints and the employee portal call these services in their own
transactions. The manager review endpoint returns the verified submitted PDF
and a short-lived, actor- and version-bound token required by the decision API.
This token proves PDF delivery, not that the manager read it. A quarantined
pending PDF cannot be reviewed or rejected through that API and requires
separately authorized remediation.

HR must select an existing approved template for template-generated drafts;
template authoring and approval are not exposed by the management page.
Company details and the logo are reused from Payslip Settings.
Probation and notice periods are optional; when omitted, their values are blank
in the generated letter. Issue date and authorized signatory details remain required.

HR can instead create an upload-based draft and upload an unencrypted PDF with
at least one page, up to 10 MiB. The endpoint parses the PDF and rejects common
active features, but this is not a malware scan or a guarantee of harmless PDF
content. Apply deployment-level request limits and malware screening as needed.
Replacement creates a new encrypted file and invalidates previous preview tokens.
Uploaded files follow the same review, approval and publication flow as generated
files. A manager cannot decide their own Appointment Letter; new submissions
also cannot assign the letter's employee as manager.

The HR list flags submitted records whose snapshot binding is missing, malformed
or inconsistent. This metadata check does not verify that a file exists or its
contents until the PDF is read. An already rejected record can be corrected
through a new version. Pending, approved or published quarantined records cannot
be automatically replaced or corrected without bypassing existing approval or
lineage protections and require separately authorized manual investigation.

## Phase 1: Employee auto-fill, provisioning, compensation and approver policy

**Employee details.** The HR page reads Employee Master through
`GET /appointment-letters/employees/{id}/context` and shows it read-only. Required:
name, employee code, designation, department, joining date, work location and
employment type; drafts cannot be saved or submitted while any is missing. The
draft stores a frozen snapshot; saving a draft again refreshes it. The reporting
manager is shown but not required to create a draft.

**Standard template.** No migration or server step. Each customer's HR opens
Appointment Letters, previews `templates/standard_appointment_letter_v1.html` with
sample values and their own company details (Payslip Settings), and approves it
(`GET /appointment-letters/templates/standard`, `POST .../templates/standard/approve`).
The approving HR login is recorded as approver with an audit entry. Re-running
with unchanged content changes nothing; changed content becomes the next version
(older versions are not retired automatically). Only APPROVED templates are offered.

**Compensation (CTC policy - needs business sign-off).** Monthly amounts, at most
two decimals. Gross = Basic + HRA + Special + Other allowances. Monthly CTC = Gross +
employer PF + employer ESI + other employer benefits; annual = x12. Employee PF/ESI
are deductions outside CTC. PF/ESI need the matching flag in Employee Master. Any
supplied gross/CTC must equal the computed value. Payroll structure can be imported
only by explicit HR action and remains a reference; the letter keeps the saved values.

**Approver.** The default approver is the employee's reporting manager. Any other
active employee with an active login needs a reason of at least 10 characters; it is
recorded as an APPROVER_EXCEPTION event and audit entry. The employee cannot approve
their own letter. An employee with a letter in progress (draft through approved)
cannot get a second one until it is published.

## Payroll-sourced compensation

`GET /appointment-letters/employees/{id}/payroll-structure[?as_of=YYYY-MM-DD][&profile_id=N]` is read-only and resolves
compensation from the canonical payroll source: the employee's effective-dated `EmployeePayProfile` and its
`PayGroup` formulas, evaluated by the existing payroll engine for one full month (no LOP, OT or TDS).
`as_of` defaults to the joining date. Only a profile in force on that date is used; a later or earlier profile is never substituted silently. If none covers it the response is `status: NO_PROFILE_ON_DATE` with no amounts and a `candidates` list, and HR may confirm one explicitly with `profile_id` (the response then carries `confirmation` and a warning when the profile was not in force on the date; the confirmation is frozen in `payroll_reference`). PF/ESI applicability is resolved as Payroll does (pay-profile override, then Employee Master, then group default); the server recomputes `payroll_reference.flags` on save, ignoring client values. The legacy salary-structure assignment is only a fallback. With no source the response has
`status: NO_PAYROLL_PROFILE` and no amounts (never zeros).

Mapping: BASIC/HRA/SPECIAL earnings fill those fields, other earnings go to Other Allowances; `PF_ER`/`ESI_ER`
employer lines fill the employer fields; `PF_EE`/`ESI_EE` deductions fill employee deductions; other deductions
are shown for reference only. Saving a draft freezes the amounts plus a whitelisted `payroll_reference`
(profile, as-of date, flags, payroll CTC, warnings) into the compensation snapshot; later payroll changes
never alter it. HR refreshes explicitly from the page.

`POST /appointment-letters/templates/{id}/preview` renders an approved template with unsaved values for HR to
review. It stores nothing and issues no submit token; submission still requires the saved draft's PDF preview.

Items to confirm: registered address, CIN and GSTIN (Payslip Settings) render as "to be confirmed" until set;
legal wording and the CTC policy need business sign-off before the template is provisioned.

## Fixed company clauses

The 16 standard clauses (Appointment and Designation through Acceptance of Appointment) are part of
`templates/standard_appointment_letter_v1.html`, so they are version-controlled, hashed and snapshotted with
every letter. `normalize_terms` keeps only a whitelist of HR fields (`ALLOWED_TERMS`), so clause content cannot
be supplied or overridden per employee. HR may add optional, employee-specific `other_conditions`
(max 10,000 characters; legacy `terms_and_conditions` / `terms` still render), shown separately after the clauses
and HTML-escaped. Changing the clauses means a new template version; existing letters keep their own
`template_content_snapshot`.

**The clause wording is a draft and needs approval by authorised Staunch HR / legal before provisioning.**
It deliberately states no hours, leave, probation, notice, benefit or legal values; it points to the employment
details and to Company policies. Decisions needed: policy names/references, IP and confidentiality wording,
any restrictive covenants, governing law and jurisdiction, and whether acceptance needs a witness or e-signature.
