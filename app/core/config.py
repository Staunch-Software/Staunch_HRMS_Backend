"""Application settings, loaded from environment variables (with a .env
file read for local dev). All local-dev defaults below are safe fallbacks;
override every one of them with real values outside local development.
"""
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Resolve .env relative to this file's location (backend/.env), not the
# process's current working directory — a bare relative path silently finds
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

    # --- ICICI Composite Pay API (bulk salary disbursement) -----------------
    # All default to empty/safe values so nothing breaks until the user's
    # ICICI relationship manager provides real onboarding credentials. See
    # app/services/icici_api/client.py's module docstring — every one of
    # these (except ICICI_BASE_URL/ICICI_ENCRYPTION_ENABLED) MUST be set to a
    # real value from ICICI before any live or UAT-sandbox call can succeed.
    ICICI_API_KEY: str = ""
    ICICI_CORP_ID: str = ""
    ICICI_USER_ID: str = ""
    ICICI_AGGR_ID: str = ""
    ICICI_AGGR_NAME: str = ""
    ICICI_URN: str = ""
    # UAT sandbox by default — LIVE must never be the accidental default.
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
    # onboarding — not available yet.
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

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]


settings = Settings()
