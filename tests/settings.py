"""Isolated test site. Keep AA's real middleware, theme, templates and URL hooks."""

from pathlib import Path

from allianceauth.project_template.project_name.settings.base import *  # noqa: F403

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = "local-testing-only"
SITE_URL = "http://127.0.0.1:8000"
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "testserver"]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "test.sqlite3"}}
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
LOGGING = {"version": 1, "disable_existing_loggers": False}
STATIC_ROOT = BASE_DIR / ".review" / "static"
STATICFILES_DIRS = []
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
ESI_SSO_CLIENT_ID = "test-only"
ESI_SSO_CLIENT_SECRET = "test-only"
ESI_SSO_CALLBACK_URL = SITE_URL + "/sso/callback/"
ESI_USER_CONTACT_EMAIL = "dev@example.test"
CELERY_BROKER_URL = BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
WSGI_APPLICATION = None
INSTALLED_APPS = [  # noqa: F405
    {
        "allianceauth": "tests.apps.LocalAA",
        "allianceauth.authentication": "tests.apps.LocalAuthentication",
    }.get(name, name)
    for name in INSTALLED_APPS  # noqa: F405
] + ["aamazon"]
