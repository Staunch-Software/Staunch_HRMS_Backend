# Moving the Staunch installation to customer 1 (W10)

Turns today's single-company server (`hr.staunchtec.com`) into the first customer, `staunch`, of the multi-customer setup. The data stays in the same database. Nothing is copied or re-encrypted, and the switch can be undone by changing one setting back.

Rehearsed end to end on PostgreSQL 18 with throwaway data: encrypted PAN, HR sign-in, Recruitment lookup keys, host routing, careers host and per-customer migrations all behaved the same before and after.

## What changes for people

- Everyone signs in once more, on the web and in the mobile app, because sign-in tokens now name the customer.
- `hr.staunchtec.com` keeps working, including the ICICI callback URL that is registered with the bank.
- Nothing else: same pages, same data, same links.

## Before you start

- The SaaS code (branches `saas/*`) must be on the server. It includes the Recruitment release.
- Pick a quiet time. The switch needs one backend restart, which is about 10 seconds of downtime.
- Have an offline place for one new secret, the master key (step 3). A password manager is fine.

## Steps

Run everything as the app user in `~/hrms-test/backend`, with the venv: `.venv/bin/python`.

### 1. Backup

```
mkdir -p ~/hrms_backups
pg_dump --format=custom --file ~/hrms_backups/before_saas_$(date +%F).dump "$(grep ^DATABASE_URL= .env | cut -d= -f2- | sed 's/+psycopg2//')"
cp .env ~/hrms_backups/env_before_saas_$(date +%F)
chmod 600 ~/hrms_backups/env_before_saas_*
```

### 2. Deploy the code and migrate (still single mode)

```
git pull
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m alembic upgrade head
sudo systemctl restart hrms-backend
curl -s http://127.0.0.1:8010/health
```

The app works exactly as before. The new tables (customer integrations) are empty.

### 3. Control database and master key

The control database lists the customers. Create it with the same owner as the HR database (the user in `DATABASE_URL`):

```
sudo -u postgres psql -c "CREATE DATABASE hrms_control OWNER <db user from DATABASE_URL>;"
.venv/bin/python -m app.control.cli generate-master-key
```

The second command prints the master key. Store it offline in two places. Without it no customer database can be opened. Add these lines to `.env`. Keep `TENANCY_MODE` unset (single) for now.

```
CONTROL_DATABASE_URL=postgresql+psycopg2://<db user>:<password>@127.0.0.1:5432/hrms_control
TENANCY_MASTER_KEY=<the printed key>
```

Then:

```
.venv/bin/python -m alembic -c alembic_control.ini upgrade head
```

### 4. Register Staunch as customer `staunch`

```
.venv/bin/python -m app.control.cli add-tenant --slug staunch --name "Staunch Technologies" \
    --host hr.staunchtec.com --use-current-key --env-integrations
```

- It asks for the database URL with hidden input. Paste the `DATABASE_URL` value, so it does not end up in the shell history.
- `--use-current-key` makes the current `FIELD_ENCRYPTION_KEY` this customer's data key, so PAN, Aadhaar and bank numbers stay readable.
- `--env-integrations` keeps ICICI, Matrix and Outlook reading `.env` until step 5. It also protects this customer from being deleted from the console.
- `hr.staunchtec.com` is the primary host, so email links stay the same. When `staunchhrms.com` exists, add `staunch.staunchhrms.com` with `add-domain` and make it primary if wanted.

Check: `.venv/bin/python -m app.control.cli list` shows `staunch  Active  [.env integrations]`.

### 5. Copy the integration settings into the database (still single mode)

A dry run first. It prints field names only, never values:

```
.venv/bin/python -m app.control.copy_env_integrations
```

Then copy. Our ICICI certificate is optional; it is shown on Settings > Integrations:

```
.venv/bin/python -m app.control.copy_env_integrations --apply --client-certificate ~/icici_keys/staunch_icici.cer
```

It reads every value back and prints `same as .env` for each one. Anything `DIFFERENT` stops here: check Settings > Integrations.

Test before the switch, because single mode already uses these rows:

- Attendance: **Test connection** on Settings > Integrations, then **Sync now** on the Attendance Log.
- ICICI has no test call that does not move money. The read-back check above compares every value and both keys, which is what matters.

To undo only this step, switch the integrations off on Settings > Integrations, and `.env` is used again.

### 6. nginx: pass the host name

Every `location` that proxies to the backend in `/etc/nginx/sites-enabled/hrms-domain` must have:

```
proxy_set_header Host $host;
```

Without it the backend sees `127.0.0.1:8010` and answers "Unknown site" to everyone. Check with:

```
sudo grep -n "proxy_pass\|proxy_set_header Host" /etc/nginx/sites-enabled/hrms-domain
sudo nginx -t && sudo systemctl reload nginx
```

### 7. Switch to multi mode

```
echo "TENANCY_MODE=multi" >> .env
sudo systemctl restart hrms-backend
```

Check:

```
curl -s http://127.0.0.1:8010/health
curl -s -o /dev/null -w "%{http_code}\n" https://hr.staunchtec.com/api/v1/site      # 200
curl -s -o /dev/null -w "%{http_code}\n" -H "Host: unknown.example" http://127.0.0.1:8010/api/v1/site   # 404
.venv/bin/python -m alembic -x tenant=staunch current
```

Then sign in on the web and the app, open an employee (PAN shows), and run **Sync now** once more.

From now on:

- Migrations: `alembic -x tenant=staunch upgrade head`, or `python -m app.control.cli migrate-all` for every customer. A plain `alembic upgrade head` is refused.
- Recruitment commands need `--customer staunch`, for example `python -m app.recruitment.readiness <company> --customer staunch`.

### 8. Tidy up (a week later, when all is well)

- The ICICI, Matrix and Outlook values in `.env` are no longer used for Staunch. They can stay as a fallback. Keep `FIELD_ENCRYPTION_KEY` in `.env`: Recruitment's candidate links and duplicate checks for Staunch use it.
- Optional: the provider console (see `tenancy.md`, "Provider console") and the candidate portal (see `tenancy.md`, "Candidate portal"). Both need DNS for `staunchhrms.com`.

## Undo

Any time after step 7:

```
sed -i 's/^TENANCY_MODE=multi$/TENANCY_MODE=single/' .env
sudo systemctl restart hrms-backend
```

The data was never changed by the switch, so single mode works as before. People sign in once more. The integration rows from step 5 stay and are still used; switch them off on Settings > Integrations to go back to `.env`.

If something is badly wrong, restore the step 1 backup with `pg_restore --clean --if-exists --dbname <url> <file>` and the `.env` copy.
