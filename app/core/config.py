"""Application settings, loaded from environment variables (with a .env
file read for local dev). All local-dev defaults below are safe fallbacks;
override every one of them with real values outside local development.
"""
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Resolve .env relative to this file's location (backend/.env), not the
# process's current working directory â€” a bare relative path silently finds
# nothing (falling back to defaults) whenever this app is launched from
# somewhere other than the backend/ folder, e.g. via a tool that starts
# uvicorn with --app-dir from a different cwd.
_ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=_ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    # SQLite by default so the project runs with zero external services;
    # point DATABASE_URL at Postgres for anything beyond local smoke tests, e.g.
    #   postgresql+psycopg2://payroll_user:payroll_pass@localhost:5432/staunch_payroll
    DATABASE_URL: str = "sqlite:///./payroll_dev.db"

    JWT_SECRET_KEY: str = "dev-only-secret-change-me"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480

    # Comma-separated Fernet keys for field/file encryption at rest; the
    # first is used for new writes. See app/core/crypto.py.
    FIELD_ENCRYPTION_KEY: str = ""

    # Comma-separated origins, e.g. "http://localhost:3000,https://payroll.staunchtec.com".
    # https://localhost and capacitor://localhost are the Android / iOS app WebViews.
    CORS_ORIGINS: str = "http://localhost:3000,https://localhost,capacitor://localhost"

    API_V1_PREFIX: str = "/api/v1"

    # --- SaaS tenancy (see docs/saas/tenancy.md) ----------------------------
    # "single": one company, DATABASE_URL and FIELD_ENCRYPTION_KEY as before.
    # "multi": one database per customer, chosen by the request's host name
    # from the control database; DATABASE_URL is then not used by requests.
    TENANCY_MODE: str = "single"
    CONTROL_DATABASE_URL: str = ""
    # Comma-separated Fernet keys sealing each customer's database URL and data
    # keys in the control database; the first seals new values.
    TENANCY_MASTER_KEY: str = ""
    TENANT_CACHE_SECONDS: int = 30
    # Background jobs inside the web process (the old behaviour). Set False
    # once the separate worker service (python -m app.worker) is installed.
    RUN_JOBS_IN_WEB: bool = True
    JOB_CONCURRENCY: int = 4
    # Privileged Postgres login (CREATEDB, CREATEROLE) used only by the
    # provisioning commands, never by the running app. A sqlite:///<folder>
    # URL creates SQLite files there instead (local trials only).
    PROVISIONING_DATABASE_URL: str = ""
    # New customers get <code>.<TENANT_BASE_DOMAIN>, e.g. acme.staunchhrms.com.
    TENANT_BASE_DOMAIN: str = ""
    # New customers also get the candidate portal at
    # <code>.<TENANT_CAREERS_BASE_DOMAIN>, e.g. acme.jobs.staunchhrms.com.
    TENANT_CAREERS_BASE_DOMAIN: str = ""
    # Days a customer stays in Deleting (data kept, export possible) before
    # its database may be dropped.
    TENANT_DELETION_GRACE_DAYS: int = 30
    # Folder with pg_dump / pg_restore when they are not on PATH.
    PG_BIN_DIR: str = ""
    # Nightly encrypted backups by the worker (blank BACKUP_DIR = off). Each
    # customer's dump is encrypted with its own data key; the control
    # database's with TENANCY_MASTER_KEY. BACKUP_UPLOAD_COMMAND copies each
    # file off the server, e.g.
    #   az storage blob upload --auth-mode login --account-name X --container-name hrms-backups --file {file} --name {name}
    BACKUP_DIR: str = ""
    BACKUP_TIME: str = "01:30"
    BACKUP_KEEP_DAILY: int = 30
    BACKUP_KEEP_MONTHLY: int = 12
    BACKUP_UPLOAD_COMMAND: str = ""
    # Provider console (multi mode only). CONSOLE_HOSTS: comma-separated host
    # names that serve /control-api/ (e.g. admin.hr.staunchtec.com); blank
    # turns the console API off. SERVER_PUBLIC_IPS: the addresses a customer's
    # own domain must resolve to before it is verified and routed.
    CONSOLE_HOSTS: str = ""
    CONSOLE_TOKEN_HOURS: int = 8
    SUPPORT_ACCESS_MAX_HOURS: int = 4
    SERVER_PUBLIC_IPS: str = ""
    # Company-code lookup for the mobile app (multi mode only), served at
    # /api/discover/<code> on DISCOVERY_HOSTS (e.g. app.staunchhrms.com);
    # blank turns it off. DISCOVERY_API_URL builds the API address handed to
    # the app from the customer's primary host name. Callers that try more
    # than DISCOVERY_FAILURE_LIMIT unknown codes in 10 minutes are refused.
    DISCOVERY_HOSTS: str = ""
    DISCOVERY_API_URL: str = "https://{host}/api/v1"
    DISCOVERY_FAILURE_LIMIT: int = 10

    # --- ICICI Composite Pay API (bulk salary disbursement) -----------------
    # All default to empty/safe values so nothing breaks until the user's
    # ICICI relationship manager provides real onboarding credentials. See
    # app/services/icici_api/client.py's module docstring â€” every one of
    # these (except ICICI_BASE_URL/ICICI_ENCRYPTION_ENABLED) MUST be set to a
    # real value from ICICI before any live or UAT-sandbox call can succeed.
    ICICI_API_KEY: str = ""
    ICICI_CORP_ID: str = ""
    ICICI_USER_ID: str = ""
    ICICI_AGGR_ID: str = ""
    ICICI_AGGR_NAME: str = ""
    ICICI_URN: str = ""
    # UAT sandbox by default â€” LIVE must never be the accidental default.
    ICICI_BASE_URL: str = "https://apibankingonesandbox.icicibank.com"
    # Whether to wrap request/response bodies in the documented hybrid
    # RSA+AES encryption envelope (PDF "ENCRYPTION-DECRYPTION PROCESS",
    # pages 76-78). Defaults OFF: plain JSON is a common sandbox convenience,
    # but confirm with the RM whether UAT actually requires encryption before
    # relying on this default. Flipping this on with no key material below
    # configured raises a clear config error rather than failing silently.
    ICICI_ENCRYPTION_ENABLED: bool = False
    # PEM-encoded keys for the encryption envelope above (only needed once
    # ICICI_ENCRYPTION_ENABLED=True). ICICI_RSA_PUBLIC_KEY_PEM encrypts the
    # outgoing session key; ICICI_RSA_PRIVATE_KEY_PEM decrypts ICICI's
    # encrypted responses. Both come from the RSA key-exchange step in
    # onboarding â€” not available yet.
    ICICI_RSA_PUBLIC_KEY_PEM: str = ""
    ICICI_RSA_PRIVATE_KEY_PEM: str = ""
    # The same keys as files instead (easier than multi-line PEM in .env):
    # ICICI_BANK_CERT_PATH = the certificate ICICI sends (.cer, PEM or DER);
    # ICICI_CLIENT_PRIVATE_KEY_PATH = our 4096-bit private key (never shared).
    # A *_PEM value wins over its path. See docs/icici/onboarding.md.
    ICICI_BANK_CERT_PATH: str = ""
    ICICI_CLIENT_PRIVATE_KEY_PATH: str = ""
    # Callback ICICI posts payment results to: POST /api/v1/icici/callback/<token>.
    # Blank token = callback switched off (404). ICICI_CALLBACK_ALLOWED_IPS is
    # a comma-separated list of ICICI source IPs; blank accepts any address.
    ICICI_CALLBACK_TOKEN: str = ""
    ICICI_CALLBACK_ALLOWED_IPS: str = ""

    # --- Matrix COSEC (vyom) attendance API ---------------------------------
    MATRIX_API_BASE_URL: str = "https://staunchtec.matrixvyom.com/api.svc/v2/event-ta-date"
    MATRIX_API_USERNAME: str = ""
    MATRIX_API_PASSWORD: str = ""
    MATRIX_API_TIMEOUT_SECONDS: float = 30.0
    # Daily background sync (APScheduler, local server time). The window is
    # today minus LOOKBACK_DAYS .. today, because Matrix filters by server
    # receive time and late-synced punches belong to the previous day.
    ATTENDANCE_SYNC_ENABLED: bool = True
    ATTENDANCE_SYNC_TIME: str = "23:30"
    ATTENDANCE_SYNC_LOOKBACK_DAYS: int = 3
    # Monthly leave credit (monthly-by-service types such as CL) on the 1st
    # of each month at 00:30 server local time.
    LEAVE_CREDIT_ENABLED: bool = True

    # --- Recruitment ----------------------------------------------------------
    # RECRUITMENT_JOBS_ENABLED runs its background jobs (reminders, retention).
    # RECRUITMENT_WEB_INDEX: the built frontend index.html, served for /careers.
    # RECRUITMENT_PRIVATE_ROOT: folder for candidate files (blank = default).
    # RECRUITMENT_CLAMD_HOST/PORT: the ClamAV daemon that scans uploads.
    # RECRUITMENT_SCAN_MODE: "required" holds every upload until ClamAV says
    # it is clean; "fallback" accepts PDF and image files unscanned (marked
    # "Not scanned" for HR) while ClamAV cannot be reached. Word files always
    # need the scanner. Unscanned files are scanned once ClamAV is running.
    RECRUITMENT_JOBS_ENABLED: bool = False
    RECRUITMENT_WEB_INDEX: str = "../frontend/build/index.html"
    # Multi mode: the candidate build's index.html (npm run build:candidate),
    # used for /careers pages on a customer's careers host name.
    RECRUITMENT_CANDIDATE_WEB_INDEX: str = "../frontend/build-candidate/index.html"
    RECRUITMENT_PRIVATE_ROOT: str = ""
    RECRUITMENT_CLAMD_HOST: str = "127.0.0.1"
    RECRUITMENT_CLAMD_PORT: int = 3310
    RECRUITMENT_SCAN_MODE: str = "fallback"
    # Cloudflare Turnstile on the public apply form and pre-joining code
    # request. Both keys from the Cloudflare dashboard; blank turns it off.
    TURNSTILE_SITE_KEY: str = ""
    TURNSTILE_SECRET_KEY: str = ""

    # --- Email (SMTP settings are stored in the database, Settings > Email) --
    # Base URL used for links inside emails.
    APP_BASE_URL: str = "http://localhost:3001"
    # Background outbox sender and the daily reminder / summary emails.
    EMAIL_JOBS_ENABLED: bool = True
    EMAIL_SMTP_TIMEOUT_SECONDS: float = 20.0
    EMAIL_SMTP_AUTH_MODE: str = "PASSWORD"
    EMAIL_OAUTH_TENANT_ID: str = ""
    EMAIL_OAUTH_CLIENT_ID: str = ""
    EMAIL_OAUTH_CLIENT_SECRET: str = ""
    EMAIL_OTP_SECRET: str = ""
    EMAIL_OTP_EXPIRE_MINUTES: int = 5
    EMAIL_OTP_RESEND_SECONDS: int = 60
    EMAIL_OTP_MAX_ATTEMPTS: int = 5
    EMAIL_OTP_EMAIL_LIMIT_PER_HOUR: int = 5
    EMAIL_OTP_IP_LIMIT_PER_HOUR: int = 20
    # Work accounts on this domain sign in with Microsoft; everyone else uses Email OTP.
    COMPANY_EMAIL_DOMAIN: str = "staunchtec.com"
    # Recruitment/onboarding uploads live here, outside any static mount.
    RECRUITMENT_FILES_DIR: str = "storage/recruitment"
    RECRUITMENT_MAX_UPLOAD_MB: int = 5
    # --- Microsoft Entra ID SSO --------------------------------------------
    MICROSOFT_SSO_TENANT_ID: str = ""
    MICROSOFT_SSO_CLIENT_ID: str = ""

    @property
    def console_hosts(self) -> list[str]:
        return [h.strip().lower().rstrip(".") for h in self.CONSOLE_HOSTS.split(",") if h.strip()]

    @property
    def discovery_hosts(self) -> list[str]:
        return [h.strip().lower().rstrip(".") for h in self.DISCOVERY_HOSTS.split(",") if h.strip()]

    @property
    def server_public_ips(self) -> list[str]:
        return [ip.strip() for ip in self.SERVER_PUBLIC_IPS.split(",") if ip.strip()]

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]


settings = Settings()
