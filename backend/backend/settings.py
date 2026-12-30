"""Settings for the Zayra API. Every secret comes from the environment (see .env.example)."""

from pathlib import Path

import environ
from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(DEBUG=(bool, False))
environ.Env.read_env(BASE_DIR.parent / ".env")

DEBUG = env("DEBUG")
SECRET_KEY = env("SECRET_KEY")
SECRET_KEY_FALLBACKS = env.list("SECRET_KEY_FALLBACKS", default=[])
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "corsheaders",
    "rest_framework",
    "drf_spectacular",
    # Phase 1
    "accounts",
    "businesses",
    "staff",
    "bookings",
    "notifications",
    "reviews",
    "billing",
    "audit",
    # Phase 2
    "finance",
    "inventory",
    # Phase 3: its tables are added when it starts (docs/development/delivery.md)
    "growth",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "backend.urls"
WSGI_APPLICATION = "backend.wsgi.application"
APPEND_SLASH = False

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# PostgreSQL only: overlapping bookings are refused by its exclusion constraints.
DATABASES = {"default": env.db("DATABASE_URL")}
if DATABASES["default"]["ENGINE"] != "django.db.backends.postgresql":
    raise environ.ImproperlyConfigured("Zayra needs PostgreSQL. Check DATABASE_URL.")

REDIS_URL = env("REDIS_URL")
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": REDIS_URL}
}

# --- Sign-in ----------------------------------------------------------------------------

AUTH_USER_MODEL = "accounts.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{name}"}
    for name in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]
REQUIRE_OWNER_TWO_STEP = env.bool("REQUIRE_OWNER_TWO_STEP", default=not DEBUG)

DASHBOARD_URL = env("DASHBOARD_URL", default="http://localhost:5173")
# Where a shop's own link lives: zayra.app/<shop>.
PUBLIC_URL = env("PUBLIC_URL", default="https://zayra.app")
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_HEADERS = ["accept", "authorization", "content-type", "idempotency-key", "x-csrftoken"]
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 60 * 60 * 24 * 365
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True

# --- API --------------------------------------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_PAGINATION_CLASS": "common.pagination.CursorPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "common.exceptions.exception_handler",
    "DEFAULT_THROTTLE_RATES": {
        "login": "10/min",
        "login_email": "10/hour",
        "sign_up": "10/hour",
        "email": "5/hour",
        "public": "120/min",
        "client": "120/min",
        "otp": "20/hour",
    },
    "NUM_PROXIES": env.int("NUM_PROXIES", default=0),
    "TEST_REQUEST_DEFAULT_FORMAT": "json",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Zayra API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": r"/v1",
    "ENUM_NAME_OVERRIDES": {
        "AppointmentStatusEnum": "bookings.models.Appointment.Status",
        "RequestStatusEnum": "bookings.models.BookingRequest.Status",
        "WaitlistStatusEnum": "bookings.models.WaitlistEntry.Status",
        "BookingRequestKindEnum": "bookings.models.BookingRequest.Kind",
        "SocialPlatformEnum": "businesses.models.SocialLink.Platform",
        "DevicePlatformEnum": "notifications.models.ClientDevice.Platform",
        "LanguageEnum": "backend.settings.LANGUAGES",
        "SubscriptionStatusEnum": "billing.models.Subscription.Status",
        "PaymentKindEnum": "finance.models.Payment.Kind",
        "PaymentMethodEnum": "finance.models.Payment.Method",
        "ExpenseKindEnum": "finance.models.ExpenseKind",
        "PaidFromEnum": "finance.models.PaidFrom",
        "ProductKindEnum": "inventory.models.Product.Kind",
        "PurchaseStatusEnum": "inventory.models.Purchase.Status",
        "StockCountStatusEnum": "inventory.models.StockCount.Status",
    },
}

# --- Jobs -------------------------------------------------------------------------------

CELERY_BROKER_URL = REDIS_URL
# Without a limit, an unreachable Redis holds a webhook past Polar's 10-second timeout.
CELERY_BROKER_TRANSPORT_OPTIONS = {"socket_connect_timeout": 1}
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_TIME_LIMIT = 120
CELERY_TIMEZONE = "UTC"
CELERY_BEAT_SCHEDULE = {
    "expire-holds": {"task": "bookings.tasks.expire_holds", "schedule": 60},
    "expire-requests": {"task": "bookings.tasks.expire_requests", "schedule": 300},
    "send-due-messages": {"task": "notifications.tasks.send_due", "schedule": 60},
    "check-push-delivery": {"task": "notifications.tasks.check_push_delivery", "schedule": 120},
    # Hourly, so a trial email arrives at the hour of day the owner signed up.
    "billing-notices": {
        "task": "billing.tasks.send_billing_notices",
        "schedule": crontab(minute=15),
    },
    # 09:00 in Riyadh
    "shop-alerts": {
        "task": "inventory.tasks.send_shop_alerts",
        "schedule": crontab(hour=6, minute=0),
    },
    # 11:00 in Riyadh
    "win-backs": {
        "task": "growth.tasks.send_win_backs",
        "schedule": crontab(hour=8, minute=0),
    },
    "sync-subscriptions": {
        "task": "billing.tasks.sync_all_subscriptions",
        "schedule": crontab(hour=1, minute=0),
    },
}

# --- Polar: owners paying Zayra, and nothing else ---------------------------------------

POLAR_ENVIRONMENT = env("POLAR_ENVIRONMENT", default="sandbox")
POLAR_ACCESS_TOKEN = env("POLAR_ACCESS_TOKEN", default="")
POLAR_WEBHOOK_SECRET = env("POLAR_WEBHOOK_SECRET", default="")
# Polar product ID -> (plan, billing interval)
POLAR_PRODUCTS = {
    product_id: (plan, interval)
    for plan in ("starter", "pro", "business")
    for interval in ("month", "year")
    if (product_id := env(f"POLAR_PRODUCT_{plan}_{interval}".upper(), default=""))
}
# Sell Starter only until phase 2 ships (docs/marketing/pricing.md).
SELLABLE_PLANS = env.list("SELLABLE_PLANS", default=["starter"])

# --- Messages: Telnyx for WhatsApp, Expo for push ---------------------------------------

MESSAGES_LIVE = env.bool("MESSAGES_LIVE", default=False)
TELNYX_API_KEY = env("TELNYX_API_KEY", default="")
TELNYX_PUBLIC_KEY = env("TELNYX_PUBLIC_KEY", default="")
TELNYX_WHATSAPP_FROM = env("TELNYX_WHATSAPP_FROM", default="")
TELNYX_MESSAGING_PROFILE_ID = env("TELNYX_MESSAGING_PROFILE_ID", default="")
WHATSAPP_DAILY_PEOPLE_ALERT = env.int("WHATSAPP_DAILY_PEOPLE_ALERT", default=150)
OTP_DAILY_LIMIT = env.int("OTP_DAILY_LIMIT", default=500)

# Without EMAIL_HOST, emails are printed to the console. `check --deploy` refuses that.
MAILERS = {"default": {"BACKEND": "django.core.mail.backends.console.EmailBackend"}}
if email_host := env("EMAIL_HOST", default=""):
    MAILERS["default"] = {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": email_host,
            "port": env.int("EMAIL_PORT", default=587),
            "username": env("EMAIL_USERNAME", default=""),
            "password": env("EMAIL_PASSWORD", default=""),
            "use_tls": True,
            "timeout": 10,
        },
    }
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="Zayra <hello@zayra.app>")

# --- Everything else --------------------------------------------------------------------

LANGUAGE_CODE = "en"
LANGUAGES = [("en", "English"), ("ar", "العربية")]
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    # Receipts and purchase photos. With several servers, use a shared folder or a private bucket.
    "private": {
        "BACKEND": "common.private_files.PrivateStorage",
        "OPTIONS": {"location": env("PRIVATE_FILES_DIR", default=str(BASE_DIR / "private"))},
    },
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    # These libraries log full request URLs, which can carry IDs and phone numbers.
    "loggers": {name: {"level": "WARNING"} for name in ("httpx", "httpx2", "telnyx")},
}
