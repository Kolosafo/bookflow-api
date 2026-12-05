"""Explicitly local SQLite settings. Never imports deployment settings or .env.

Use --settings=bookflow_api.reading_goals_dev_settings for local migrations.
Set BOOKFLOW_LOCAL_DB to change the SQLite file, never DATABASE_URL.
"""
import os
from pathlib import Path
from django.apps import AppConfig


class LocalBooksConfig(AppConfig):
    """Local migrations/server never start the deployment's background jobs."""
    name = "books"
    default_auto_field = "django.db.models.BigAutoField"

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = "bookflow-local-development-only-not-for-deployment"
DEBUG = True
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"] + [host.strip() for host in os.environ.get("BOOKFLOW_LOCAL_HOSTS", "").split(",") if host.strip()]
AUTH_USER_MODEL = "account.User"
USE_TZ = True
TIME_ZONE = "UTC"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": os.environ.get("BOOKFLOW_LOCAL_DB", "/tmp/bookflow-reading-goals-dev.sqlite3")}}
INSTALLED_APPS = [
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "rest_framework", "rest_framework.authtoken", "rest_framework_simplejwt.token_blacklist",
    "account", "bookflow_api.reading_goals_dev_settings.LocalBooksConfig", "notifications", "vendor", "blog", "django_apscheduler",
]
ROOT_URLCONF = "bookflow_api.urls"
MIDDLEWARE = ["django.contrib.sessions.middleware.SessionMiddleware", "django.contrib.auth.middleware.AuthenticationMiddleware", "django.contrib.messages.middleware.MessageMiddleware"]
TEMPLATES = [{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True, "OPTIONS": {"context_processors": ["django.template.context_processors.request", "django.contrib.auth.context_processors.auth", "django.contrib.messages.context_processors.messages"]}}]
STATIC_URL = "static/"
MEDIA_URL = "/media/"
MEDIA_ROOT = "/tmp/bookflow-reading-goals-media"
GOOGLE_API_KEY = "local-development-disabled"
GOOGLE_BOOKS_API_KEY = ""
REST_FRAMEWORK = {"DEFAULT_AUTHENTICATION_CLASSES": ["account.authentication.BookFlowJWTAuthentication"]}
EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
EMAIL_HOST_USER = "local@example.test"
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
# Placeholder configuration keeps model imports local; no credentials or calls.
CLOUDINARY_STORAGE = {"CLOUD_NAME": "local", "API_KEY": "local", "API_SECRET": "local"}
