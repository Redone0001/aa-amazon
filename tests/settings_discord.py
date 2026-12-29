"""Opt-in integration tests with Multiverse's real models and no external bot."""

from .settings import *  # noqa: F403

INSTALLED_APPS = [*INSTALLED_APPS, "tests.multiverse.LocalMultiverse"]  # noqa: F405
DISCORD_BOT_TOKEN = "test-bot-only"
SITE_URL = "https://auth.example.test"
