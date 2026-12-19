# Recruitment release exercise

## Local evidence · 19 December 2026

All exercises used synthetic data. The test server bound to loopback. The existing HRMS production database, tenant settings and mail accounts were left untouched.

| Area | Observed result |
| --- | --- |
| Backend | All 905 repository tests passed in four batches. The 35 Recruitment tests ran with six additional audit checks, all passing. The other 870 tests passed in groups of 236, 216 and 418. Each batch emitted a test client deprecation warning. |
| Frontend | All 13 tests passed across three suites, including the public app route, correction restrictions and joining preview reset. The production React build completed with warnings outside Recruitment. |
| PostgreSQL | PostgreSQL 18 at migration `b7158ac302e1`. Upgrade, downgrade to `b7158ac302e0` and second upgrade passed. Two simultaneous joining requests returned the same employee ID. A forced leave failure rolled back the conversion. A repeated join returned the existing ID. In a separate database two verified applicants competed for the last position. One joined, the other received HTTP 409 and exactly one position was filled. |
| Payroll | Two scored interviews, approved offer and PDF, OTP lockout and reissue, document correction, duplicate identity checks and verified joining ran in sequence. The new employee had a bank account, tax opening and leave credit. Payroll scope excluded the hire before a pay profile was saved. An unresolved salary change was blocked. The saved profile produced one payroll preview line for that employee. |
| Backup | Restored a PostgreSQL custom archive to a fresh database. All 84 table checksums matched. Recovered the candidate, bank number, offer PDF, document digests and employee pay profile using the test key. |
| Browser | Headless Chromium opened the built site over local HTTPS at 1366 × 900 and 390 × 844. Search, keyboard job selection, Tab navigation, résumé upload, receipt, offer attachment, OTP, draft persistence and logout passed. A temporary self-signed certificate was used. |
| Load | The last run completed 200 public job list and detail requests with eight concurrent clients in 2.27 seconds. Median 75.1 ms, p95 177.6 ms and p99 215.8 ms. The regression suite and PostgreSQL checks were running on the same machine. These figures describe one local synthetic vacancy. They do not establish production capacity. |
| Email and file safety | A local SMTP sink exercised failure, authorized retry and delivery. The scanner fixture exercised INSTREAM framing, partial replies, blocked files, quarantine and rescan. No external messages or production scanner calls were needed. |
| Company isolation | Tests compared two branded company listings, denied cross-company posting, file and export access, and exercised restricted applicant and interview access, custom domain binding and expiry, mail retry permissions, independent maintenance and retention holds. DNS verification responses were simulated. |
| Workflow regression | The additional cases cover designation templates, immutable plans, score revisions, cross-company bulk actions, authorized reopening, import error workbooks, correction of a mistaken match, signed previews, file limits, costs, export rights and vacancy deadlines. |
| Board simulation | The in-process verifier rejected an invalid request and wrong account. Unknown postings entered quarantine. A repeated authorized application created one submission. The worker delivered one permitted signal and flagged simulated drift. No real credentials or external requests were used. |

## V2 regression coverage

The four failures identified on 18 December are covered by permanent tests. A returned document leaves unrelated pending and verified fields locked across saves. Joining preserves HR's unique code through retries and reports the source of conflicting fields. Approving a replacement supersedes the previous negotiated offer and retains its PDF. Feedback reminders start 24 hours after the Done action and run once per missing interviewer.

The additional cases in [test_recruitment_v2.py](../../tests/test_recruitment_v2.py) exercise headcount increases and rejection history, cancellation and restricted reopening, tenant-scoped offer routing, reviewer access during approval, immutable salary and PDF data, first and last discovery sources, a receipt during contact review, one person applying to two vacancies, leave conflicts, peer feedback, invitation expiry and the three-day reminder window. The private disk test checks encrypted content, deletion rollback and retention cleanup. The database restore used the default encrypted database storage. A deployment using a private volume needs a matching volume restore rehearsal.

Use the [acceptance checklist](ACCEPTANCE.md) to record independent testing and company decisions separately. The local run used an isolated copy of the module. The migration was exercised on disposable PostgreSQL databases including a downgrade and a second upgrade. The application database was left untouched.

## Reproduce in a test installation

Use a dedicated local PostgreSQL cluster with the role `recruitment_test`, a test-only Fernet key and no real users or credentials. Set `DATABASE_URL` to a fresh local database named `rec_check_` followed by random hexadecimal digits. Specify `127.0.0.1` and an explicit port. Use a different migrated database for each workflow. Keep production credentials and partner adapters out of this environment.

From the backend, run the repository tests and then the concurrent workflow. For a shorter check, use the five Recruitment test files listed in [the setup guide](README.md). The six extra audit checks were run separately from the repository test inventory. Keep the fixture unchanged until the restore comparison completes. The recovery command uses the PostgreSQL utilities on PATH and leaves the new database available for inspection.

```powershell
python -m pytest tests -q
python -m alembic upgrade head
python -m tests.recruitment_postgres_check
python -m tests.recruitment_recovery
```

For the separate capacity race, switch to another fresh migrated test database and run `python -m tests.recruitment_postgres_check --capacity`. This adds two synthetic verified handoffs and asserts the HTTP results, employee count and filled headcount.

From the frontend, use the local React Router mappings for the existing Jest resolver. Build for the same origin as the test API.

```powershell
$mapper = '{"^react-router-dom$":"<rootDir>/node_modules/react-router-dom/dist/index.js","^react-router$":"<rootDir>/node_modules/react-router/dist/development/index.js","^react-router/dom$":"<rootDir>/node_modules/react-router/dist/development/dom-export.js","[.]module[.](css|sass|scss)$":"identity-obj-proxy"}'
node node_modules/react-scripts/bin/react-scripts.js test --watch=false --watchAll=false --forceExit --runInBand "--moduleNameMapper=$mapper"
$env:REACT_APP_API_BASE_URL="/api/v1"
$env:GENERATE_SOURCEMAP="false"
npm.cmd run build
```

For browser verification, make the Playwright Node package and its Chromium headless browser available. Set `PLAYWRIGHT_MODULE` to the installed package directory if it is outside Node's lookup path. From the backend, switch `DATABASE_URL` to a second fresh test database and run the following.

```powershell
python -m alembic upgrade head
python -m tests.recruitment_browser
```

## Pilot and production decisions

| Owner | Required evidence |
| --- | --- |
| Deployment administrator | Confirm stable production secrets, active company assignments, approved domains, trusted TLS, proxy restrictions and working DNS verification. Validate the example proxy configuration against the chosen server. Run the readiness command in the target environment. |
| Operations | Verify mail delivery to an approved test mailbox, actual scanner health and quarantine, worker logs and alerts. Rehearse encrypted backup and key recovery with representative volumes. Record restore time, recovery point and approved traffic targets. |
| HR and payroll | Independently repeat a dummy hire in the pilot, compare the approved offer and payroll preview, verify leave policy and confirm no pay run is finalized during acceptance. |
| Privacy and security owners | Approve the notice and retention periods, exercise a hold and deletion, review real role assignments and confirm accessibility, isolation and incident procedures. |
| Release owner | Record the pilot company, tester, build, date, acceptance decision and any exceptions. Enable the approved company only after review. |

The earlier readiness check on the disposable fixture flagged the test origin and keys, disabled mail worker, missing encrypted relay and absent persistent scanner. Its successful checks covered the built index, database engine, tenant, careers notice, pay group and work location. Live provider automation remains disabled.
