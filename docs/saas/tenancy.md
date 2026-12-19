# SaaS tenancy: one database per customer

Phase 1 of the SaaS plan. It covers the control database, the host-name tenant resolver, the per-customer engine cache, per-customer login tokens and encryption keys, and the isolation tests.

## Modes

| `TENANCY_MODE` | Behaviour |
| --- | --- |
| `single` (default) | Exactly as before. Uses one database (`DATABASE_URL`), one encryption key (`FIELD_ENCRYPTION_KEY`) and the integration settings in `.env`. |
| `multi` | Every request is matched to a customer by its `Host` header, and uses that customer's database and data key. |

## How a request finds its customer

1. `app/core/tenant_middleware.py` reads the `Host` header and looks it up in the control database snapshot (`app/control/registry.py`, refreshed every `TENANT_CACHE_SECONDS`).
   - An unknown host gets 404.
   - A Suspended customer gets 403.
   - A customer that is Provisioning or Deleting gets 503.
   - `/health` is always open.
2. The customer is put in context (`app.core.tenancy.use_tenant`). Code then reads it in four ways:
   - `SessionLocal()` and `get_db()` open a session on that customer's database. Each customer gets a pool of 2 connections plus up to 5 overflow, created on first use.
   - `app.core.crypto` encrypts and decrypts with that customer's data keys.
   - Login tokens carry `tid` and are signed with a key derived per customer (`HMAC(JWT_SECRET_KEY, customer)`). A token issued for one customer fails on every other.
   - Email links use the customer's primary host name (`tenancy.public_base_url()`).
3. If no customer is in context in multi mode, opening a session, encrypting or issuing a token raises an error. Nothing falls back to a default database.

Background jobs (attendance sync, email, monthly leave credit) run once per Active customer through `tenancy.for_each_tenant`. One customer's failure is logged and the others still run. Scripts use `with tenancy.tenant_session("acme") as db:`.

## Integrations

Each customer enters its own ICICI, Matrix COSEC and Microsoft 365 settings in **Settings › Integrations** (HR only). They are stored in that customer's database, with secrets encrypted by the customer's data key.

- **Write-only secrets.** The page shows only whether an API key, password, private key or callback token is saved. A blank field keeps the saved value; "Remove the saved value" clears it.
- **ICICI key pair.** "Create our key pair" makes a 4096-bit RSA key and a self-signed certificate. The private key never leaves the database; HR downloads only the certificate for ICICI. Replacing an existing pair needs a confirmation, because ICICI must then install the new certificate.
- **Callback URL.** Each customer gets its own token, shown once as the full URL `https://<customer host>/api/v1/icici/callback/<token>`. A new one replaces the old.
- **Validation.** The ICICI address must be `https://` on an `icicibank.com` host. The Matrix address must be `https://` on a public host name (no IP addresses or `localhost`).
- **Audit.** Every change is in Activity History with the names of the changed fields, never their values.

How the settings are chosen, in `integration_settings()`:

1. **Base.** In single mode, or for the one customer flagged `env_integrations` (the original Staunch installation), the base is `.env`. Every other customer starts from blank values, which the code reports as "not configured" (ICICI submit 503, callback 404, attendance sync skipped).
2. **Overlay.** If the customer has switched an integration on in Settings › Integrations, those values replace the base for that integration.

So the Staunch installation keeps working from `.env` until HR enters the same values on the page and switches them on.

## Background jobs: the worker

Attendance sync, monthly leave credit, email sending and backups run for every active customer.

- **Where they run.** `RUN_JOBS_IN_WEB=true` (the default) keeps them in the web process, as before. On a server, run them in a separate service and set `RUN_JOBS_IN_WEB=false` on the web service.
- **One at a time per customer.** Each job takes a Postgres advisory lock per customer and job name, so a second worker or a manual run skips instead of running twice.
- **History.** Every run is recorded in the control database's `job_runs` table: `python -m app.control.cli jobs [--slug acme]`.
- `JOB_CONCURRENCY` sets how many customers run in parallel.

systemd unit `/etc/systemd/system/hrms-worker.service`:

```ini
[Unit]
Description=Staunch HRMS background jobs
After=network.target postgresql.service

[Service]
User=AdminDeveloper
WorkingDirectory=/home/AdminDeveloper/hrms-test/backend
EnvironmentFile=/home/AdminDeveloper/hrms-test/backend/.env
ExecStart=/home/AdminDeveloper/hrms-test/backend/.venv/bin/python -m app.worker
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Then add `RUN_JOBS_IN_WEB=false` to `.env`, and run `sudo systemctl daemon-reload && sudo systemctl enable --now hrms-worker && sudo systemctl restart hrms-backend`.

## Adding a customer

```
python -m app.control.cli provision --slug acme --name "Acme Pvt Ltd" [--host hr.acme.com]
```

Needs `PROVISIONING_DATABASE_URL` (a Postgres login allowed to create roles and databases) and `TENANT_BASE_DOMAIN`. The steps:

1. Create a Postgres role and a database `hrms_acme` owned by it. Other roles lose `CONNECT`, and the `public` schema is locked to the owner.
2. Run the migrations on the new database.
3. Seed the defaults: salary components, statutory settings, leave types and the company name. No sample departments, pay groups or `admin` login.
4. Create the first HR login `hr.admin` with a temporary password. It is printed once and must be changed at first sign-in.
5. Mark the customer Active.

The site is reachable at `acme.<TENANT_BASE_DOMAIN>` plus any `--host`. If a step fails, the customer stays in Provisioning (the site answers 503) and the error is saved. Running the same command again resumes from the failed step.

Point DNS (a wildcard `*.<TENANT_BASE_DOMAIN>` record) and the TLS certificate at the server. That is the provider's job, not the command's.

## Releasing a new version: migrate-all

```
python -m app.control.cli migrate-all [--canary alpha] [--concurrency 4] [--backup]
```

1. **Canary first.** The canary customer (default: the `env_integrations` customer, else the first) is migrated alone. If it fails, nothing else is touched.
2. **The rest in parallel.** Each customer runs `alembic -x tenant=<slug> upgrade head` in its own process. After the first failure, no new customer is started.
3. **Record.** Each customer's schema revision goes into the control database.
4. `--backup` takes a backup of each customer just before migrating it.

**While a customer is behind.** A customer whose recorded revision is older than the code gets 503 "being upgraded" until its migration finishes. Deploy order: stop the web service, pull the code, run `migrate-all`, start the web service.

## Backups

The worker backs up the control database and every customer at `BACKUP_TIME` when `BACKUP_DIR` is set. A manual run: `python -m app.control.cli backup [--slug acme]`.

- **Encryption.** A customer's dump (`pg_dump -Fc`) is encrypted with that customer's own data key. Deleting a customer's keys therefore also makes its old backups unreadable. The control database dump is encrypted with `TENANCY_MASTER_KEY`.
- **Layout.** `BACKUP_DIR/<slug>/<slug>-YYYYMMDD-HHMMSS.dump.enc`.
- **Retention.** The newest backup of each of the last `BACKUP_KEEP_DAILY` days, plus the first backup of each of the last `BACKUP_KEEP_MONTHLY` months.
- **Off-site copy.** `BACKUP_UPLOAD_COMMAND` runs after each file, for example `azcopy` to Azure Blob Storage. Keep the off-site copy in a different region from the server.
- **Restore.** `python -m app.control.cli restore --slug acme --file <backup> [--target-url ...]`. Restore into a scratch database first and check it; the command asks for the target URL when it is not given, so the password is not left in shell history.

## Removing a customer

```
python -m app.control.cli request-deletion --slug acme --confirm acme
python -m app.control.cli deprovision --slug acme --confirm acme
```

1. `--confirm` repeats the customer code. `request-deletion` marks the customer Deleting. The site answers 503 at once, and nothing is removed yet.
2. After `TENANT_DELETION_GRACE_DAYS` (default 30), `deprovision` drops the database and role and deletes the control rows and keys.
3. Take a final backup before step 2 if the customer wants an export. Once the keys are gone, no backup can be decrypted.

## Control database

Tables: `tenants`, `tenant_domains` and `tenant_keys`. Each customer's database URL and data keys are sealed with `TENANCY_MASTER_KEY`.

The control database has its own migrations:

```
alembic -c alembic_control.ini upgrade head
```

Commands (the database URL is asked for at a hidden prompt when `--database-url` is left out):

```
python -m app.control.cli generate-master-key
python -m app.control.cli add-tenant --slug acme --name "Acme Pvt Ltd" --host acme.staunchhrms.com
python -m app.control.cli add-domain --slug acme --host hr.acme.com
python -m app.control.cli set-status --slug acme --status Suspended
python -m app.control.cli rotate-key --slug acme
python -m app.control.cli list
```

Migrating a customer database:

```
alembic -x tenant=acme upgrade head
```

In multi mode a plain `alembic upgrade head` is refused, so a migration never runs against the wrong database.

## Registering the existing Staunch installation as the first customer

The full step-by-step move, with checks and undo, is in `move_staunch_to_customer_1.md`. The one-time copy of the `.env` integration settings into the database is `python -m app.control.copy_env_integrations`.

The data is not copied or re-encrypted.

```
python -m app.control.cli add-tenant --slug staunch --name "Staunch Technologies" \
    --host staunch.staunchhrms.com --host hr.staunchtec.com \
    --use-current-key --env-integrations
```

- `--use-current-key` stores the current `FIELD_ENCRYPTION_KEY` as the customer's data key, so PAN, Aadhaar and bank numbers stay readable.
- Keeping `hr.staunchtec.com` as a host keeps the ICICI callback URL working.
- Then set `TENANCY_MODE=multi` and restart. Everyone signs in once more, because tokens now carry the customer.

**nginx must pass the browser's host name.** Every `location` that proxies to the backend needs `proxy_set_header Host $host;`. Without it, nginx sends `127.0.0.1:8010` as the host, and every request gets "Unknown site".

## Provider console

A web page for Staunch staff to run every customer from one place. It lives at `/console` in the same React build, and it talks to `/control-api/` on the backend.

### Turning it on

1. Pick an admin host name, e.g. `admin.staunchhrms.com`, and point its DNS at the server.
2. Set `CONSOLE_HOSTS=admin.staunchhrms.com` and restart. `/control-api/` answers only on these hosts, and only in multi mode. On a customer's host it returns 404, so customers cannot even find it.
3. In nginx, give the admin host the same `location` blocks as a customer host (the built frontend, and `/api/` and `/control-api/` proxied to the backend with `proxy_set_header Host $host;`). Then open `https://admin.staunchhrms.com/console`.
4. Create the first login on the server:

```
python -m app.control.cli create-console-user --username kavi --name "Kaviyarasan" --role Owner
```

It prints a temporary password once. At first sign-in the person sets up two-factor with an authenticator app (Microsoft or Google Authenticator: "Enter a setup key", time-based), then chooses their own password. Passwords need at least 12 characters. Repeated wrong passwords lock the login for a while, with the same rules as the customer site.

### Roles

| Role | Can |
|---|---|
| Owner | Everything: create, suspend and delete customers, host names, releases, staff logins, support access with changes allowed |
| Support | View everything; read-only support access |
| Billing | View everything; change a customer's plan, modules and name |

Changing someone's role or disabling them signs out their open sessions. At least one active Owner is always kept.

### Customers

- **New customer** runs the same steps as `provision`, in the background. The page shows the steps and updates by itself. If a step fails, the error is shown with **Resume setup**, which carries on from the failed step. Needs `TENANT_BASE_DOMAIN` and `PROVISIONING_DATABASE_URL`.
- When setup finishes, an Owner clicks **Show first login** once to get the HR username and temporary password for the customer. It is then forgotten.
- **Suspend** signs everyone out and shows "account suspended"; **Resume** undoes it. Nothing is deleted.
- **Request deletion** closes the site and starts the waiting period (`TENANT_DELETION_GRACE_DAYS`, 30 days). **Cancel deletion** restores the customer unchanged. After the waiting period, **Delete database and keys** removes everything. The original Staunch installation (the one with `.env` integrations) cannot be deleted from the console.

### Modules

Payroll, Leave, Attendance, ICICI bank payments, Recruitment and WhatsApp can be switched off per customer. A switched-off module:

- disappears from the customer's menus, settings and page search (the app reads `GET /api/v1/site`);
- has its APIs return 403 "<Module> is not enabled for your company", so a bookmarked page or a script cannot reach it either.

The router-to-module map is `MODULE_OF` in `app/api/v1/router.py`. Recruitment and WhatsApp are listed but not yet gated, because that code is not merged yet.

### Host names

- **Add host name** on a customer adds a custom domain (e.g. `hr.acme.com`). It does **not** go live yet: the page shows the DNS record the customer must create, a CNAME to `<slug>.<TENANT_BASE_DOMAIN>`, or an A record to `SERVER_PUBLIC_IPS` when no base domain is set.
- **Check DNS** goes live only when every address the name resolves to is the server's (`SERVER_PUBLIC_IPS`, or the addresses of `<slug>.<TENANT_BASE_DOMAIN>`). This stops anyone pointing the console at a domain they do not control. A stray AAAA record pointing elsewhere fails the check; the message says which address is wrong.
- The HTTPS certificate for a custom domain is still issued on the server (`certbot --nginx -d hr.acme.com`).
- A host name is either an **app** host (the HR app and employee portal) or a **careers** host (the candidate portal). A careers host can never be the primary one. Its DNS record points at `<slug>.<TENANT_CAREERS_BASE_DOMAIN>`.

### Health

One row per customer: database version, last attendance sync, last backup, failed and queued emails, failed background jobs in the last 24 hours, and database size. Only counts and dates are read, never HR data. Rows with something wrong are flagged.

### Support access

To look at a customer's site, ask for access on **Support access**: pick the customer, give a reason (at least 10 characters) and a duration, at most `SUPPORT_ACCESS_MAX_HOURS` (4).

- Access is **read-only** unless an Owner ticks **Allow changes**. A read-only session gets 403 for anything that is not a read.
- **Open site** opens the customer's site in a new tab, signed in as `staunch.support`, with a banner naming the staff member and the end time. That login cannot be used with a password.
- The customer's **Activity History** shows each visit with the staff name, the mode, the end time and the reason. With changes allowed, every change is recorded there as usual.
- **End** stops the access at once. Every request re-checks the grant (cached for 15 seconds at most).

### Releases

After deploying new code, open **Releases** and click **Start release**. It runs `migrate-all`: the canary customer first, and the rest only if the canary succeeds. Ticking backups takes each customer's backup just before migrating it (needs `BACKUP_DIR`). The page shows the result per customer, including the error for any failure. The CLI `migrate-all` still works and does the same thing.

### Activity

Every console action is recorded with who, when, which customer and the IP address: sign-ins, failed two-factor codes, customers, modules, host names, support access, releases and staff changes. **Activity** lists them, with a filter per customer; each customer page shows its own.

## Mobile app: company codes

One Android app serves every customer. On first launch it asks for a **company code** (the customer code, e.g. `acme`), looks it up, and from then on talks to that company's own address.

### Server

- Pick a lookup host name, e.g. `app.staunchhrms.com`, point its DNS at the server and give it an HTTPS certificate.
- Set `DISCOVERY_HOSTS=app.staunchhrms.com` and restart. `GET /api/discover/<code>` then answers on that host only, and only in multi mode. In nginx, proxy `/api/discover/` on that host to the backend with `proxy_set_header Host $host;`.
- The answer holds only the company name, its logo address and its API address (`DISCOVERY_API_URL`, default `https://{host}/api/v1`, built from the customer's primary host name). There is no way to list customers.
- Unknown codes get the same "No company uses this code" answer whether the customer does not exist, is being set up or is being removed. A caller who tries more than `DISCOVERY_FAILURE_LIMIT` (10) unknown codes in 10 minutes is refused for the rest of that window. The count is kept in the web process's memory, so a restart clears it.
- Suspended customers are found, so their staff see "account suspended" at sign-in instead of "unknown company".
- The logo is `GET /api/v1/site/logo` on the customer's own site: the payslip logo from Settings › Payslip, or the Staunch logo when none is uploaded.

### Building the app

Build the web bundle with the lookup address, then copy it into the Android project:

```
set REACT_APP_DISCOVERY_URL=https://app.staunchhrms.com/api/discover
npm run build
npx cap sync android
```

Then build the APK in Android Studio, or with `gradlew assembleRelease` in `android/`.

- A build **without** `REACT_APP_DISCOVERY_URL` behaves as before: one fixed server (`REACT_APP_API_BASE_URL`), with the "Server: Change" link on the sign-in page. Keep using that for the current single-company APK until Staunch moves to the new setup.
- The web app on customer sites is built without it, so browsers never see the company-code screen.

### In the app

- **First launch:** the company-code screen. After a valid code the sign-in page shows "Company: <name> (<code>)" and the company's logo.
- **Change company** is in the profile menu (and on the sign-in page). It signs the user out and clears what the app keeps for that company: the attendance device registration, office locations, time anchor and punch history. The phone's device ID is kept.
- Change company is refused while attendance punches taken offline are still waiting to upload, because they belong to the current company.
- Someone who works for two customers changes company to switch; they have a separate login in each.

## Candidate portal

Candidates (job applicants and new joiners filling the pre-joining form) use a separate site, so the HR app's code and API are never exposed to the public.

**Host names.** With `TENANT_CAREERS_BASE_DOMAIN=jobs.staunchhrms.com`, every new customer also gets `<slug>.jobs.staunchhrms.com` as a careers host. For an existing customer, add one by hand:

```
python -m app.control.cli add-domain --slug acme --host acme.jobs.staunchhrms.com --careers
```

or with **Add host name** in the console, choosing "Careers site".

**What a careers host can reach.** Only `/api/v1/public/...`, `/careers...` and `/health`. Everything else, including sign-in, gets 404 from the backend itself, whatever nginx does.

**Links.** Application confirmations, job share links and pre-joining links use the careers host when the customer has one. HR emails keep using the primary host.

**Which careers site.** The candidate portal's home page opens the customer's careers site. When a customer has more than one Recruitment company, each company needs its own careers host bound with `python -m app.recruitment.sites <company> request|verify --host ... --customer <slug>`; otherwise the home page shows "no open positions" and the links name the company.

**Branding.** `GET /api/v1/public/careers/brand` returns the customer's name, logo (`/api/v1/public/careers/logo`, the payslip logo) and the careers site's colour.

**Frontend build.** The same React project builds both sites:

```
npm run build              # HR app and employee portal -> build/
npm run build:candidate    # candidate portal         -> build-candidate/
```

The candidate build holds only the careers and pre-joining pages (about 85 KB gzipped). Set `RECRUITMENT_CANDIDATE_WEB_INDEX` to its `index.html`: the backend fills job details into it for `/careers/...` pages on careers hosts, so search engines and link previews see the job.

**nginx.** `docs/saas/candidate-portal.nginx.conf` is a complete example: rate limits, a 12 MB upload cap, JSON error pages, and a 404 for any other `/api/` path. It needs a wildcard certificate for `*.jobs.staunchhrms.com`, which certbot issues with a DNS challenge.

**Abuse limits.** Applications and verification codes already have rate limits and Cloudflare Turnstile. On top of that, at most three "application received" emails an hour go to one address, so the form cannot be used to flood someone's inbox. Extra applications are still saved.

**Per-customer secrets and files.** In multi mode, Recruitment's lookup keys and link hashes use the customer's own first data key, and private files (when `RECRUITMENT_PRIVATE_ROOT` is set) go under `customers/<slug>/`. Staunch's first data key is its current `FIELD_ENCRYPTION_KEY`, so existing candidate links keep working after the move.

## Recruitment in multi mode

- The scheduler runs per customer through `run_for_customers` (`recruitment_daily`, `recruitment_delivery`), and only where the module is on.
- The router is gated by `require_module("recruitment")`.
- The command-line tools (`configure`, `readiness`, `sites`) need `--customer <slug>`.
- WhatsApp is not merged yet. When it is, its `.env` fields (`WHATSAPP_*`) go into `ENV_INTEGRATION_FIELDS` in `app/core/tenancy.py`, its router into `MODULE_OF`, and its menu paths into `MODULE_PATHS` in `src/services/siteService.js`.

## Not built yet

- "Export customer data" from the console.

See the SaaS plan, phases 3 and 4.
