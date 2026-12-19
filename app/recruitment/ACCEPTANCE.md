# Recruitment V2 acceptance record

Use this checklist for independent acceptance on the test server. The automated checks listed here use synthetic data. Record the build, company, roles, reviewer, evidence, date and outcome for each manual run. Keep names, identity numbers, banks, access links and source files out of the evidence repository.

The V2 regression tests in [test_recruitment_v2.py](../../tests/test_recruitment_v2.py) complement the end-to-end handoff in [test_recruitment_flow.py](../../tests/test_recruitment_flow.py). The results describe local development checks. Each independent acceptance column remains open.

## Core workflow

The test modules below are in `backend/tests`. The [validation record](VALIDATION.md) lists commands and results. Use separate manager, recruiter, approver and interviewer accounts. Start with two companies and disjoint departments.

| Specification | Automated coverage | Independent acceptance |
| --- | --- | --- |
| AT-01 | Separate company branding, listings, file access, bulk selection, domain checks and export authorization | Compare two branded sites, exports, files, users, vacancies and channel settings. Confirm no access across companies. |
| AT-02, HR-01 | Signed approvals, department scope, amendment rejection history, headcount reapproval, cancellation and restricted reopening | Return and reject with reasons, resubmit, verify budget and approved count, then compare visible versions before and after approval. |
| AT-03 | Desktop and mobile, Enter and Tab navigation in recruitment_browser. Domain proof and sitemap tests in test_recruitment_operations and test_recruitment_flow | Verify actual DNS ownership and TLS, metadata, keyboard navigation, zoom and a screen reader. Confirm that domain expiry removes access. |
| AT-04 | Upload validation, quarantine, scanner recovery, duplicate submission, pending-review email, preview expiry and closure | Verify actual scanner and proxy limits. Inspect receipt and recipient once. Test an expired and a closed vacancy. |
| AT-05, AT-06 | First and last discovery sources, campaign, repeat submission, contact review, corrected match and one candidate across two jobs | Compare two tracking links to one vacancy. Verify attribution, separate submissions and documents. Apply for a different role with the same contact. |
| AT-07 | Interview, score revision, offer negotiation, decline and employee handoff | Compare stage history, approvals and document evidence with the actual decisions made. |
| AT-08 | Concurrent duplicate joining, two people competing for one position, injected failure and retry in recruitment_postgres_check | Race two different eligible people for the last position and verify the loser sees an actionable result. Check the filled vacancy is hidden. |
| AT-09 | Version approval, applicant deadline, manual listing status and unsupported board behavior | Check edit, pause, reopen and closure. Confirm a manual board listing stays unconfirmed until reviewed. Check independent closure before archive. |
| AT-10 | Retention, signed preview, recovery, role checks, reporting, mail failure and requeue | Validate backup custody and recovery time, audit permissions, retention exceptions and aggregate totals. |

## Employee handoff

| Specification | Automated coverage | Independent acceptance |
| --- | --- | --- |
| HR-02 | Ten-row import with repeated contact, invalid row, repeat commit, explicit match and expiring errors | Use the current template. Confirm zero profile writes at preview, role-scoped download, final totals and no duplicate write on retry. |
| HR-03 | Two rounds, assigned access, leave conflict override, hidden peer feedback, saved designation plan, score ceiling and revision audit | Test concurrent assignments, approved leave, a conflict override, hidden peer scores, and the absence of salary fields in portal responses. |
| HR-04 | Formula preview, ordered approval, superseded negotiations, immutable PDF and salary snapshot after formula changes, expiry and effective pay comparison | Compare pay-group test output and monthly totals. Revise the group and compare the old approved PDF and snapshot byte for byte. |
| HR-05 | OTP, link and session expiry, failed attempts, reissue, fragment clearing, draft and logout | Confirm invalid, expired and superseded sessions cannot access the file or form. |
| HR-06, HR-07 | Checklist snapshot, assisted entry audit, validation, correction restrictions across drafts and verified joining | Confirm locked sections stay locked, send back one document, replace and verify it. Exercise HR assistance with consent evidence. |
| HR-08, HR-09 | Source mapping, duplicate identity checks, transaction rollback, custom employee code, bank, tax, documents and leave in the PostgreSQL workflow | Compare the joining preview to employee records and recipient notifications. Verify payroll and headcount after recovery. |
| HR-10 | Pending pay profile, blocked mismatch and eligible payroll preview | Check the actual pay period, current group and effective date. Reconcile excluded employees with reasons. Leave the test pay run unfinalized. |
| HR-11 | Retention, holds, anonymization, file access, encrypted disk removal and rollback | Confirm the approved policy covers copies, notes, email and backups. Confirm held and employed people remain protected. |
| HR-12 | Company name in PDF, three-day joining reminder, feedback 24 hours after Done, expired offers, no-shows and accepted cohort counts | Inspect branding, recipient and reminder timing using the pilot time zone. Compare the issued PDF and joining dashboard. |

## Provider boundary

IT-01 through IT-10 require separate evidence for each board. The local tests use an in-process adapter with invented identifiers. They exercise the disabled path, charge gate, throttling, timeout reconciliation, adapter verification boundary, mismatched account rejection, quarantine, duplicate delivery, permitted stage signal and detected drift. They cannot establish actual account entitlements, verifier correctness, pricing, API behavior, status mapping or pilot acceptance.

Keep manual sharing available until each provider supplies its approved contract and credentials. Test each granted operation with the pilot employer, including revocation, replay, duplicate charges, late responses, replacement, reconciliation and closure. Record unsupported capabilities separately and leave them disabled. The release owner should record independent HR, payroll, QA, operations and privacy decisions before production.
