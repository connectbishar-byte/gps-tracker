"""
Meltice FleetConnect 360 prototype settings. Everything deployment-specific comes from environment
variables (see .env.example). The production database is Microsoft SQL Server
(FLEET_DB_ENGINE=mssql, the default); set FLEET_DB_ENGINE=sqlite for a quick single-file trial.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name, default=None):
    return os.environ.get(name, default)


def env_bool(name, default=False):
    return str(env(name, default)).lower() in ("1", "true", "yes", "on")


def env_list(name, default=""):
    return [x.strip() for x in str(env(name, default)).split(",") if x.strip()]


# Optional .env file next to manage.py (simple KEY=VALUE lines)
_envfile = Path(env("FLEET_ENV_FILE", BASE_DIR / ".env"))
if _envfile.exists():
    for line in _envfile.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

SECRET_KEY = env("FLEET_SECRET_KEY", "dev-only-insecure-key-change-me")
DEBUG = env_bool("FLEET_DEBUG", True)
ALLOWED_HOSTS = env_list("FLEET_ALLOWED_HOSTS", "127.0.0.1,localhost")
CSRF_TRUSTED_ORIGINS = env_list("FLEET_CSRF_TRUSTED_ORIGINS", "")
if not CSRF_TRUSTED_ORIGINS:
    # Behind an HTTPS proxy (Cloudflare/Nginx) trust https://<each public host> unless set explicitly.
    CSRF_TRUSTED_ORIGINS = [f"https://{h.lstrip('.')}" if not h.startswith(".") else f"https://*{h}"
                            for h in ALLOWED_HOSTS if h not in ("*", "127.0.0.1", "localhost", "[::1]")]
# Stale or expired forms (common on phones restoring old tabs) go back to a fresh page, not a bare 403.
CSRF_FAILURE_VIEW = "tracking.csrf.csrf_failure"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework.authtoken",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "companies",
    "tracking",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "companies.middleware.CompanyMiddleware",  # picks the company's database; before anything reads the user
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tracking.access.AccessMiddleware",  # role permissions and vehicle access
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "fleet_project.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "tracking.views.fleet_context",
        "tracking.access.context",
    ]},
}]
WSGI_APPLICATION = "fleet_project.wsgi.application"

# ---------------------------------------------------------------------------
# Database: mssql (default, Microsoft SQL Server 2019/2022) | sqlite | postgres | mysql
# ---------------------------------------------------------------------------
DB_ENGINE = env("FLEET_DB_ENGINE", "mssql").lower()
if DB_ENGINE == "mssql":
    DATABASES = {"default": {
        "ENGINE": "mssql",
        "NAME": env("FLEET_DB_NAME", "meltice_gps_tracker"),
        "USER": env("FLEET_DB_USER", ""),
        "PASSWORD": env("FLEET_DB_PASSWORD", ""),
        "HOST": env("FLEET_DB_HOST", "127.0.0.1"),
        "PORT": env("FLEET_DB_PORT", "1433"),
        "OPTIONS": {"driver": env("FLEET_DB_ODBC_DRIVER", "ODBC Driver 18 for SQL Server"),
                    "extra_params": env("FLEET_DB_EXTRA", "TrustServerCertificate=yes")},
        "CONN_MAX_AGE": int(env("FLEET_DB_CONN_MAX_AGE", "60")),
        "CONN_HEALTH_CHECKS": True,
        "TEST": {"NAME": env("FLEET_DB_TEST_NAME", "test_meltice_gps_tracker")},
    }}
elif DB_ENGINE in ("postgres", "postgresql"):
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("FLEET_DB_NAME", "meltice_gps_tracker"),
        "USER": env("FLEET_DB_USER", ""),
        "PASSWORD": env("FLEET_DB_PASSWORD", ""),
        "HOST": env("FLEET_DB_HOST", "127.0.0.1"),
        "PORT": env("FLEET_DB_PORT", "5432"),
    }}
elif DB_ENGINE == "mysql":
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.mysql",
        "NAME": env("FLEET_DB_NAME", "meltice_gps_tracker"),
        "USER": env("FLEET_DB_USER", ""),
        "PASSWORD": env("FLEET_DB_PASSWORD", ""),
        "HOST": env("FLEET_DB_HOST", "127.0.0.1"),
        "PORT": env("FLEET_DB_PORT", "3306"),
        "OPTIONS": {"charset": "utf8mb4"},
    }}
else:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": env("FLEET_SQLITE_PATH", str(BASE_DIR / "data" / "fleet.sqlite3")),
        # web + receiver are separate processes: WAL + busy timeout avoid "database is locked"
        "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE",
                    "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"},
    }}
    Path(DATABASES["default"]["NAME"]).parent.mkdir(parents=True, exist_ok=True)

# One database per company: the router sends queries to the signed-in company's database (companies/tenancy.py)
DATABASE_ROUTERS = ["companies.router.CompanyRouter"]
# SQLite only: folder for the company databases (default: "companies" next to the main file)
FLEET_COMPANY_SQLITE_DIR = env("FLEET_COMPANY_SQLITE_DIR", "")
# Name and sign-in code of the main company, used once when the companies table is created
FLEET_MAIN_COMPANY_NAME = env("FLEET_MAIN_COMPANY_NAME", "Meltice Technology")
FLEET_MAIN_COMPANY_CODE = env("FLEET_MAIN_COMPANY_CODE", "meltice")

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"

LANGUAGE_CODE = "en-us"
TIME_ZONE = env("FLEET_DISPLAY_TZ", "Asia/Dubai")   # UTC stored, UAE time displayed
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Behind Nginx with HTTPS (Hostinger)
if env_bool("FLEET_BEHIND_HTTPS_PROXY", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 3600
SESSION_COOKIE_AGE = 60 * 60 * 12
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
# SAMEORIGIN (not DENY) so the car view can show the live map and driver pages in its pop-ups.
X_FRAME_OPTIONS = "SAMEORIGIN"
SECURE_CONTENT_TYPE_NOSNIFF = True
# Send the site origin as Referer to other sites (Django's default "same-origin" sends none), so a
# Google Maps key restricted to https://gps.melticetech.com/* is accepted.
SECURE_REFERRER_POLICY = env("FLEET_REFERRER_POLICY", "strict-origin-when-cross-origin")

# Shared cache (login lockout counters, API throttles) in the main database so every gunicorn worker sees it.
# Created by `manage.py createcachetable` (run by the install/update scripts and the Docker entrypoint).
CACHES = {"default": {"BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "fleet_cache",
                      "KEY_FUNCTION": "companies.tenancy.cache_key"}}
# Only trust X-Forwarded-For when Nginx in front of gunicorn sets it (Hostinger deployment)
FLEET_TRUST_X_FORWARDED_FOR = env_bool("FLEET_BEHIND_HTTPS_PROXY", False) or env_bool("FLEET_TRUST_X_FORWARDED_FOR", False)
LOGIN_MAX_FAILURES = int(env("FLEET_LOGIN_MAX_FAILURES", "5"))
LOGIN_LOCKOUT_MINUTES = int(env("FLEET_LOGIN_LOCKOUT_MINUTES", "15"))

# ---------------------------------------------------------------------------
# REST API (Django REST Framework) - /api/v1/, docs at /api/docs/
# ---------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",   # Authorization: Token <key>
        "rest_framework.authentication.SessionAuthentication",  # browser (same login as the web UI)
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_RATES": {"login": env("FLEET_API_LOGIN_RATE", "10/min")},
    "DATETIME_FORMAT": "iso-8601",
}
SPECTACULAR_SETTINGS = {
    "TITLE": "Meltice FleetConnect 360 API",
    "DESCRIPTION": "Devices, decoded AVL records, raw Teltonika packets, the live port event stream and "
                   "connectivity tests. Authenticate with POST /api/v1/auth/token/ then send "
                   "`Authorization: Token <key>`.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAuthenticated"],
    "SWAGGER_UI_DIST": "SIDECAR", "SWAGGER_UI_FAVICON_HREF": "SIDECAR", "REDOC_DIST": "SIDECAR",
    "COMPONENT_SPLIT_REQUEST": True,
}

# ---------------------------------------------------------------------------
# Fleet / receiver
# ---------------------------------------------------------------------------
FLEET = {
    "SITE_NAME": env("FLEET_SITE_NAME", "Meltice FleetConnect 360"),
    "ENVIRONMENT": env("FLEET_ENVIRONMENT_LABEL", "Local"),
    "RECEIVER_BIND_HOST": env("FLEET_RECEIVER_HOST", "0.0.0.0"),
    "RECEIVER_PORT": int(env("FLEET_RECEIVER_PORT", "5027")),
    # host/port the web self-test connects to (inside docker this is the receiver service name)
    "SELFTEST_HOST": env("FLEET_SELFTEST_HOST", "127.0.0.1"),
    "SELFTEST_PORT": int(env("FLEET_SELFTEST_PORT", env("FLEET_RECEIVER_PORT", "5027"))),
    "SELFTEST_IMEI": env("FLEET_SELFTEST_IMEI", "356307042441013"),
    # what the device must be configured with (shown on Settings page)
    "PUBLIC_GPS_HOST": env("FLEET_PUBLIC_GPS_HOST", "your-public-ip-or-tunnel"),
    "PUBLIC_GPS_PORT": int(env("FLEET_PUBLIC_GPS_PORT", env("FLEET_RECEIVER_PORT", "5027"))),
    "MAX_FRAME_BYTES": int(env("FLEET_MAX_FRAME_BYTES", "65536")),
    "RAW_HEX_STORE_LIMIT": int(env("FLEET_RAW_HEX_STORE_LIMIT", "16384")),
    "MAX_CONNECTIONS": int(env("FLEET_MAX_CONNECTIONS", "50")),
    "CONNECTS_PER_MINUTE_PER_IP": int(env("FLEET_CONNECTS_PER_MINUTE_PER_IP", "30")),
    "HANDSHAKE_TIMEOUT": float(env("FLEET_HANDSHAKE_TIMEOUT", "30")),
    "READ_TIMEOUT": float(env("FLEET_READ_TIMEOUT", "360")),
    "STALE_AFTER_SECONDS": int(env("FLEET_STALE_AFTER_SECONDS", "900")),
    "OFFLINE_AFTER_SECONDS": int(env("FLEET_OFFLINE_AFTER_SECONDS", "3600")),
    "POLL_SECONDS": int(env("FLEET_POLL_SECONDS", "5")),
    "FAULT_INJECT_IMEIS": set(env_list("FLEET_FAULT_INJECT_IMEIS", "")),
    # Port terminal: log every connection / byte in / byte out / decoded frame to the PortEvent table
    "PORT_LOG": env_bool("FLEET_PORT_LOG", True),
    "PORT_LOG_RETENTION_HOURS": int(env("FLEET_PORT_LOG_RETENTION_HOURS", "72")),
    "TERMINAL_POLL_MS": int(env("FLEET_TERMINAL_POLL_MS", "1000")),
    # Commissioning mode: accept any well-formed IMEI and auto-register it (default off)
    "AUTO_REGISTER_UNKNOWN": env_bool("FLEET_AUTO_REGISTER_UNKNOWN", False),
    # Data retention: default for new vehicles (each vehicle has its own value on its Device page);
    # also used for traffic that belongs to no vehicle (rejected / unknown IMEIs)
    "DEFAULT_RETENTION_DAYS": int(env("FLEET_DEFAULT_RETENTION_DAYS", "60")),
    # Trips and visits are small and are kept longer than the raw records they come from
    "TIMELINE_RETENTION_DAYS": int(env("FLEET_TIMELINE_RETENTION_DAYS", "730")),
    # Geofences: metres beyond the edge before a vehicle counts as having left (stops GPS jitter alerts),
    # crossings older than this are logged but not sent by WhatsApp, and the minimum gap between two alerts
    # for the same zone and vehicle
    "GEOFENCE_HYSTERESIS_M": float(env("FLEET_GEOFENCE_HYSTERESIS_M", "30")),
    "GEOFENCE_ALERT_MAX_AGE_MIN": float(env("FLEET_GEOFENCE_ALERT_MAX_AGE_MIN", "30")),
    "GEOFENCE_ALERT_COOLDOWN_S": float(env("FLEET_GEOFENCE_ALERT_COOLDOWN_S", "60")),
}

LOG_DIR = Path(env("FLEET_LOG_DIR", BASE_DIR / "logs"))
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"std": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"}},
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "std"},
        # one file per process role (web / receiver) - rotating handlers must not be shared between processes
        "file": {"class": "logging.handlers.RotatingFileHandler",
                 "filename": str(LOG_DIR / f"{env('FLEET_PROCESS', 'fleet')}.log"),
                 "maxBytes": 5 * 1024 * 1024, "backupCount": 5, "formatter": "std"},
    },
    "loggers": {"fleet": {"handlers": ["console", "file"], "level": env("FLEET_LOG_LEVEL", "INFO")}},
}
